"""Exercise regional worker admission, its IAP payload and the offline shell path."""

import json
import os
import shutil
import subprocess
import tarfile
from dataclasses import replace
from unittest.mock import Mock, patch

from tests.test_worker import WorkerCase, git
from vp import cli, worker
from vp.capacity_advisor import Request


class RuntimeWorker(WorkerCase):
    def setUp(self):
        super().setUp()
        self.source = worker.Source(
            "demo",
            "experiment/main",
            self.revision,
            "https://github.com/demo/project",
            self.root / "source",
            {},
            runtime={
                "kind": "cpu",
                "revision": self.revision,
                "region": "asia-east1",
                "layers": {"source": {}, "python": {}, "tools": {}},
            },
        )

    def test_network_requires_verified_tools_and_never_falls_back(self):
        for kind in ("cpu", "gpu"):
            req = Request(kind, "STANDARD", 3600, nat="auto")
            self.assertEqual(cli.project_network(req, self.source).nat, "private")
            for nat in ("existing", "ephemeral"):
                with self.assertRaisesRegex(ValueError, "private"):
                    cli.project_network(replace(req, nat=nat), self.source)
            self.assertIs(cli.project_network(req, None), req)

    def test_only_receipts_cross_iap_even_with_sibling(self):
        with (
            patch.object(worker, "adjacent_viper", return_value=("origin", "pin")),
            tarfile.open(worker.package(self.root, self.source)) as archive,
        ):
            self.assertEqual(archive.getnames(), [*worker.tools(), "runtime.json"])
            self.assertEqual(
                json.load(archive.extractfile("runtime.json")), self.source.runtime
            )

    def test_mixed_transports_and_changed_revision_fail(self):
        for source in (
            replace(self.source, runtime=None),
            replace(self.source, runtime=dict(self.source.runtime, exact=True)),
            replace(
                self.source, runtime=dict(self.source.runtime, layers={"source": {}})
            ),
            replace(self.source, revision="a" * 40),
        ):
            with self.assertRaisesRegex(ValueError, "manifest"):
                worker.package(self.root, source)

    def test_reject_stale_region_network_and_direct_tunnel_before_ssh(self):
        vm = {
            "name": "vp-cpu-1-2",
            "model": "STANDARD",
            "zone": "asia-east1-b",
            "network": {"private_google_access": True},
        }
        with (
            patch.object(worker.config, "render_for_worker", return_value=""),
            patch.object(worker.progress, "run_setup") as run,
        ):
            for update, tunnel in [
                ({"zone": "us-east4-a"}, None),
                ({"network": {}}, None),
                ({}, "secret"),
                ({"name": "vp-gpu-1-2"}, None),
            ]:
                with self.assertRaisesRegex(ValueError, "private worker lease"):
                    worker.install(
                        (dict(vm, **update), [], []),
                        self.root / "absent",
                        self.source,
                        cloud=Mock(),
                        tunnel=tunnel,
                    )
            run.assert_not_called()

    def test_install_cannot_choose_a_runtime_route(self):
        vm = {
            "name": "vp-cpu-1-2",
            "model": "STANDARD",
            "zone": "asia-east1-b",
            "network": {"private_google_access": True},
        }
        with (
            patch.object(worker.config, "render_for_worker", return_value=""),
            patch.object(worker.progress, "run_setup") as run,
        ):
            worker.install(
                (vm, ["ssh"], []),
                worker.package(self.root, self.source),
                self.source,
                cloud=Mock(),
            )
            command = run.call_args.args[0][1]
            self.assertNotIn("VP_RUNTIME=", command)
            self.assertNotIn("VP_TUNNEL_RESOURCE=", command)

    def test_install_from_shared_bundle_uses_launch_branch(self):
        """Only the regional downloader is stubbed. Exercise real checkout and provision."""
        home = self.root / "home"
        infra = home / "tools/vp"
        scripts = infra / "vp/scripts"
        scripts.mkdir(parents=True)
        for name in ("environment.py", "provision.py", "cli.py"):
            shutil.copyfile(worker.ROOT / "vp" / name, infra / "vp" / name)
        git(self.repo, "branch", "vp-source")
        git(self.repo, "bundle", "create", home / "input", "refs/heads/vp-source")
        (infra / "runtime.json").write_text(json.dumps(self.source.runtime))
        (scripts / "cache_install.py").write_text("""
import os, sys
from pathlib import Path
home = Path.home()
assert os.environ["UV_OFFLINE"] == "1"
assert os.environ["UV_PYTHON_DOWNLOADS"] == "never"
if sys.argv[1] == "stage":
    Path("source.bundle").symlink_to(home / "input")
elif sys.argv[1] == "verify":
    assert Path("file").read_text() == "committed\\n"
    (home / "checked").touch()
else:
    raise AssertionError("Unexpected installer action")
""")
        for command in ("sudo", "uv", "rsync", "zstd", "curl"):
            path = home / command
            path.write_text('#!/bin/sh\ntest "$1" = --version\n')
            path.chmod(0o700)
        env = dict(
            os.environ,
            HOME=str(home),
            PATH=str(home) + os.pathsep + os.environ["PATH"],
        )
        result = subprocess.run(
            [
                "bash",
                worker.ROOT / "vp/scripts/worker.sh",
                "",
                "STANDARD",
                self.source.name,
                self.source.branch,
                self.revision,
                self.source.origin,
                "",
                "",
                "",
            ],
            env=env,
            cwd=infra,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        checkout = home / "projects/demo"
        self.assertEqual(git(checkout, "branch", "--show-current"), self.source.branch)
        self.assertEqual(git(checkout, "rev-parse", "@{u}"), self.revision)
        self.assertEqual(
            git(checkout, "config", "--local", "remote.origin.url"), self.source.origin
        )
        self.assertTrue((home / "checked").is_file())
        self.assertTrue((infra / "private-project").is_file())
        self.assertFalse((infra / "source.bundle").is_symlink())
