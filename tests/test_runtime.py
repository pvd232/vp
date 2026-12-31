"""Exercise the immutable launch projection with real, frozen Git trees."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from vp import runtime, runtime_inputs, worker
from vp.capacity_advisor import Request
from vp.costs import Workload


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "demo"
        self.repo.mkdir()
        runtime_inputs.git(self.repo, "init", "-q")
        (self.repo / "lean").mkdir()
        (self.repo / "lean/lean-toolchain").write_text("leanprover/lean4:v4.29.0")
        (self.repo / "lean/Foo.lean").write_text("def x := 1")
        (self.repo / ".python-version").write_text("3.13")
        (self.repo / "uv.lock").write_text(
            'version=1\n[[package]]\nname="demo"\nsource={editable="."}\n'
        )
        (self.repo / "pyproject.toml").write_text(
            '[project]\nname="demo"\n[tool.vp]\nlean-targets=["Foo"]\n'
        )
        self.source = self.commit()
        self.cloud = Mock(
            project="lab", account="reader@example.org", service_account="worker"
        )
        self.cloud.call.return_value = {
            "status": "READY",
            "id": "123",
            "name": "ubuntu",
            "architecture": "X86_64",
        }
        self.request = Request("cpu", "STANDARD", 3600, nat="private")

    def commit(self):
        runtime_inputs.git(self.repo, "add", ".")
        runtime_inputs.git(
            self.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "test",
        )
        frozen = Path(tempfile.mkdtemp(dir=self.root))
        return worker.prepare(str(self.repo), None, frozen)

    def plan(self, source=None, req=None, image_id="123"):
        return runtime.plan(
            self.cloud,
            req or self.request,
            source or self.source,
            {"image_id": image_id},
        )

    def test_frozen_layer_invalidation(self):
        previous = self.plan()["layers"]
        for name, value, changed in [
            ("experiment.py", "print(1)", {"source"}),
            ("lean/Foo.lean", "def x := 3", {"source", "lean/project-lake"}),
            ("uv.lock", "# revision", {"python", "source"}),
            (
                "pyproject.toml",
                "[project.optional-dependencies]\ntest=[]\n",
                {"python", "source"},
            ),
            (
                "pyproject.toml",
                '[tool.vp.inputs]\ndata="' + "d" * 64 + '"',
                {"inputs", "source"},
            ),
        ]:
            with self.subTest(name=name):
                path = self.repo / name
                if name == "lean/Foo.lean":
                    path.write_text(value)
                else:
                    with path.open("a") as stream:
                        stream.write(value)
                if name == "pyproject.toml" and "inputs" in value:
                    (self.repo / "viper.toml").write_text(
                        '[storage]\ndestination="viper://lab/demo"\n[viper_cloud]\nprovider="gcs"\nbucket="lab-data"\n'
                    )
                self.assertEqual(previous, self.plan()["layers"])
                self.source = self.commit()
                current = self.plan()["layers"]
                self.assertEqual(
                    {
                        key
                        for key in current
                        if previous[key]["key"] != current[key]["key"]
                    },
                    changed,
                )
                previous = current

    def test_private_rejects_stale_or_incomplete_evidence(self):
        for key in ("uv.lock", "pyproject.toml"):
            files = self.source.manifests.copy()
            files[key] += b"\n# changed"
            with self.assertRaisesRegex(ValueError, "differ from committed"):
                self.plan(replace(self.source, manifests=files))
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.plan(replace(self.source, revision="main"))
        with self.assertRaisesRegex(ValueError, "x86-64"):
            self.plan(req=replace(self.request, machine_type="t2a-standard-1"))
        self.cloud.call.return_value["architecture"] = "ARM64"
        with self.assertRaisesRegex(ValueError, "x86-64"):
            self.plan()
        self.cloud.call.side_effect = OSError("credential")
        with self.assertRaisesRegex(ValueError, "Cannot read"):
            self.plan()
        with self.assertRaisesRegex(ValueError, "Cannot read") as error:
            self.plan(req=replace(self.request, nat="ephemeral"))
        self.assertNotIn("credential", str(error.exception))

    def test_cuda_boot_without_explicit_architecture(self):
        image = self.cloud.call.return_value
        del image["architecture"]
        with self.assertRaisesRegex(ValueError, "x86-64"):
            self.plan()
        image["name"] = "common-cu129-ubuntu-2404-nvidia-580-v20261215"
        request = replace(self.request, kind="gpu")
        self.assertEqual(self.plan(req=request)["image_id"], "123")
        image["architecture"] = "ARM64"
        with self.assertRaisesRegex(ValueError, "x86-64"):
            self.plan(req=request)

    def test_graph_checks_edges_and_each_variant(self):
        project = {"project": {"name": "demo", "dependencies": ["x==1"]}}
        root = {
            "name": "demo",
            "source": {"editable": "."},
            "dependencies": [{"name": "x"}],
        }
        package = {
            "name": "x",
            "source": {"registry": "A"},
            "version": "1",
            "wheels": [{"url": "wheel", "hash": "sha256:" + "0" * 64}],
        }

        def check(*packages):
            return runtime._locked_sources(
                {"version": 1, "package": [root, *packages]}, None, project
            )

        self.assertEqual(check(package, dict(package, source={"registry": "B"})), [])
        for change in (
            {"version": "2"},
            {"dependencies": [{"name": "missing"}]},
            {"wheels": [{}]},
            {"source": {"git": "https://github.com/example/x.git#main"}},
            {"source": {"directory": "../x"}},
            {"dependencies": [{"name": "x", "source": {"registry": "B"}}]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(dict(package, **change))

    def test_boot_abi_and_scope(self):
        self.assertIn("vp/runtime.py", worker.tools())
        cpu = self.plan()["layers"]
        gpu = replace(self.request, kind="gpu")
        self.cloud.call.return_value["name"] = (
            "common-cu129-ubuntu-2404-nvidia-580-v20261215"
        )
        cuda = self.plan(req=gpu)["layers"]
        other = replace(
            gpu, image="projects/demo/global/images/common-cu130-ubuntu-2404-nvidia-580"
        )
        changed = self.plan(req=other)["layers"]
        for left, right in [(cpu, cuda), (cuda, changed)]:
            self.assertNotEqual(left["python"]["key"], right["python"]["key"])
            self.assertEqual(left["source"]["key"], right["source"]["key"])
        self.cloud.account = "other@example.org"
        self.assertNotEqual(
            cpu["python"]["key"], self.plan()["layers"]["python"]["key"]
        )

    def test_adjacent_metadata_uses_the_committed_revision(self):
        sibling = ("https://github.com/example/viper.git", "f" * 40)
        with patch(
            "vp.git_access._probe",
            side_effect=[
                ('[build-system]\nrequires=["setuptools"]', ""),
                ("b" * 40, ""),
                ("leanprover/lean4:v4.29.0", ""),
            ],
        ) as probe:
            backend, lean = runtime._adjacent(sibling, ["Verify"])
            self.assertEqual(backend["requires"], ["setuptools"])
            self.assertEqual(lean["tree"], "b" * 40)
            for call in probe.call_args_list:
                self.assertIn("?ref=" + sibling[1], call.args[-3])

    def test_actions_and_incremental_region_quotes(self):
        for req in (self.request, replace(self.request, kind="gpu")):
            with self.assertRaisesRegex(ValueError, "boot image changed"):
                self.plan(req=req, image_id="456")
        identity = self.plan()
        self.assertTrue(identity["image"].endswith("/images/ubuntu"))
        self.assertEqual(identity["image_id"], "123")
        for name in ("python", "tools", "source", "lean/project-lake"):
            self.assertIsNone(identity["layers"][name]["cost_usd"])
            self.assertEqual(identity["layers"][name]["action"], "unknown")
        self.assertNotIn(self.cloud.account, json.dumps(identity))
        work = Workload(location="us-east4", input_bytes=1024**3)
        local = runtime.for_region(identity, "us-east4", work)
        remote = runtime.for_region(identity, "asia-east1", work)
        self.assertEqual(local["layers"]["inputs"]["cost_usd"], 0)
        self.assertGreater(remote["layers"]["inputs"]["cost_usd"], 0)
        self.assertEqual(
            local["layers"]["inputs"]["key"], remote["layers"]["inputs"]["key"]
        )
        self.assertNotIn("region", identity)
