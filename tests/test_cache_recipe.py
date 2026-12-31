"""Exercise the submitted recipe and trusted builder without live credentials."""

import base64
import hashlib
import json
import os
import sys
import tarfile
import tempfile
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from vp.cache_recipe import recipe
from vp.scripts import cache_builder as builder
from vp.scripts import cache_tools
from vp.worker import Source

IMAGE = "us-docker.pkg.dev/example/build/runner@sha256:" + "b" * 64
ACCOUNT = "projects/example/serviceAccounts/builder@example.iam.gserviceaccount.com"
SECRET = "projects/example/secrets/github-read/versions/3"
BUCKET = "vp-runtime-" + "c" * 40
OBJECT = "candidate/" + "d" * 32 + ".tar.zst"


class CacheRecipeTests(unittest.TestCase):
    def setUp(self):
        self.source = Source(
            "demo",
            "main",
            "a" * 40,
            "git@github.com:lab/demo.git",
            Path("unused.bundle"),
            {
                "pyproject.toml": b'[project]\nname="demo"\n[tool.vp]\nlean-targets=["Proof"]\n',
                "uv.lock": b'version=1\n[[package]]\nname="demo"\nsource={editable="."}',
            },
        )

    def request(self, layer="source", **changes):
        config = {
            "source": self.source,
            "layer": layer,
            "bucket": BUCKET,
            "object_name": OBJECT,
            "service_account": ACCOUNT,
            "image": IMAGE,
            "github_secret": SECRET,
        }
        return recipe(**{**config, **changes})

    def test_tools_bootstrap_never_receives_a_checkout_or_git_secret(self):
        obj = OBJECT.removesuffix("zst") + "gz"
        request = self.request("tools", source=None, object_name=obj)
        self.assertNotIn("availableSecrets", request)
        fetch, build, verify, publish = request["steps"]
        self.assertEqual(
            base64.b64decode(fetch["args"][-1]), Path(cache_tools.__file__).read_bytes()
        )
        self.assertEqual(build["args"], ["-I", "tools.py", "build"])
        self.assertEqual(verify["args"], ["-I", "tools.py", "verify"])
        self.assertEqual(json.loads(publish["args"][-1])["object"], obj)
        for step in request["steps"]:
            self.assertEqual(step["name"], IMAGE)
            self.assertNotIn("secretEnv", step)
        with self.assertRaises(ValueError):
            self.request("tools")
        with self.assertRaises(ValueError):
            self.request("python", object_name=obj)

    def test_pinned_steps_and_secret_boundary(self):
        for layer in ("source", "python", "lean/project-lake"):
            request = self.request(layer)
            self.assertEqual(request["serviceAccount"], ACCOUNT)
            self.assertEqual(request["options"], {"logging": "NONE"})
            fetch, build, verify, publish = request["steps"]
            for runner in (build, verify):
                self.assertEqual(runner["env"], ["DOCKER_API_VERSION=1.41"])
            self.assertEqual(fetch["secretEnv"], ["VP_TOKEN"])
            self.assertEqual(
                json.loads(fetch["args"][-1])["source"],
                {"repository": "lab/demo", "revision": self.source.revision},
            )
            self.assertEqual(
                json.loads(publish["args"][-1]), {"bucket": BUCKET, "object": OBJECT}
            )
            for step in (build, verify, publish):
                self.assertNotIn("secretEnv", step)
                self.assertEqual(step["name"], IMAGE)
            self.assertNotIn("unused.bundle", json.dumps(request))
            self.assertNotIn("uv.lock", json.dumps(request))
        self.assertNotIn("availableSecrets", self.request(github_secret=None))

    def test_git_viper_pin_can_be_prefetched_without_forwarding_a_token(self):
        pin = "e" * 40
        origin = "https://github.com/lab/viper.git"
        self.source.manifests["uv.lock"] += (
            f'\ndependencies=[{{name="viper-provenance"}}]\n[[package]]\n'
            f'name="viper-provenance"\nsource={{git="{origin}?rev={pin}#{pin}"}}'
        ).encode()
        request = self.request("python")
        step = request["steps"][1]
        inputs = json.loads(step["args"][-1])
        self.assertEqual(inputs["viper"], {"repository": "lab/viper", "revision": pin})
        self.assertEqual(inputs["viper_git"], origin)
        self.assertNotIn("VP_TOKEN", json.dumps(step))

    def test_online_runner_starts_only_after_metadata_deny_rules(self):
        with patch.object(builder, "run") as command:
            command.return_value.stdout = "holder"
            with builder.network(True, IMAGE) as network:
                self.assertEqual(network, "container:holder")
                rules = [entry.args for entry in command.call_args_list]
                self.assertTrue(any("169.254.0.0/16" in rule for rule in rules))
                self.assertIn("--sysctl=net.ipv6.conf.all.disable_ipv6=1", rules[0])
            command.assert_called_with("docker", "rm", "-f", "holder")
            command.side_effect = [Mock(stdout="holder"), RuntimeError("denied"), None]
            with (
                self.assertRaisesRegex(RuntimeError, "denied"),
                builder.network(True, IMAGE),
            ):
                self.fail("An egress setup failure must not run untrusted code")
            command.assert_called_with("docker", "rm", "-f", "holder")

    def test_rejects_mutable_and_unsafe_inputs(self):
        for change in (
            {"layer": "inputs"},
            {"layer": "lean/viper-lake"},
            {
                "source": replace(
                    self.source, origin="https://token@github.com/lab/demo.git"
                )
            },
            {"source": replace(self.source, revision="main")},
            {"image": "builder:latest"},
            {"github_secret": SECRET[:-1] + "latest"},
            {"object_name": "committed/out"},
            {"bucket": "workspace"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.request(**change)

    def test_source_fetch_never_checks_out_code_with_credentials(self):
        inputs = json.loads(self.request()["steps"][0]["args"][-1])
        with (
            patch.dict(os.environ, VP_TOKEN="private"),
            patch.object(builder, "run") as command,
        ):
            builder.fetch(inputs)
        init, fetch, bundle = command.call_args_list
        self.assertIn("--bare", init.args)
        self.assertIn("http.followRedirects=false", fetch.args)
        self.assertIn(self.source.revision + ":refs/heads/vp-source", fetch.args)
        self.assertIn("bundle", bundle.args)
        self.assertNotIn("private", str(fetch.args))

    def test_offline_replay_uses_actual_archive_without_host_mounts(self):
        inputs = json.loads(self.request("python")["steps"][1]["args"][-1])

        def inspect(*command, stdin):
            for flag in (
                "--network=none",
                "--cap-drop=ALL",
                "--user=10001:10001",
                "--security-opt=no-new-privileges",
            ):
                self.assertIn(flag, command)
            for forbidden in ("-v", "--mount", "--privileged", "VP_TOKEN"):
                self.assertNotIn(forbidden, command)
            with tarfile.open(fileobj=stdin) as archive:
                self.assertEqual(
                    archive.extractfile(str(builder.CANDIDATE)).read(), b"exact"
                )

        with (
            tempfile.TemporaryDirectory() as tmp,
            chdir(tmp),
            patch.object(builder, "run", side_effect=inspect) as run,
        ):
            Path("source.bundle").write_bytes(b"git")
            builder.CANDIDATE.write_bytes(b"exact")
            builder.sandbox(inputs, verify=True)
            run.assert_called_once()

    def test_offline_tools_and_target_selection(self):
        with patch.dict(os.environ), patch.object(builder, "run") as run:
            builder.python_layer({}, True)
            self.assertEqual(os.environ["UV_OFFLINE"], "1")
            self.assertIn(
                ("uv", "sync", "--locked"), [call.args for call in run.call_args_list]
            )
            inputs = {"layer": "lean/viper-lake", "targets": ["Verify"]}
            builder.lean_layer(inputs, True)
            self.assertEqual(run.call_args.args[1:], ("--no-build", "build", "Verify"))
            self.assertEqual(run.call_args.kwargs["cwd"], builder.HOME / "viper/lean")

    def test_only_the_verified_candidate_is_uploaded_create_only(self):
        cloud = Mock()
        blob = cloud.storage.Client.return_value.bucket.return_value.blob.return_value
        blob.generation = 23
        with (
            tempfile.TemporaryDirectory() as tmp,
            chdir(tmp),
            patch.dict(sys.modules, {"google.cloud": cloud}),
            patch.dict(os.environ, BUILDER_OUTPUT=tmp),
        ):
            builder.CANDIDATE.write_bytes(b"tested")
            builder.publish({"bucket": BUCKET, "object": OBJECT})
            blob.upload_from_filename.assert_called_once_with(
                str(builder.CANDIDATE), if_generation_match=0, checksum="crc32c"
            )
            self.assertEqual(
                json.loads(Path("output").read_text()),
                {
                    "generation": "23",
                    "size": 6,
                    "sha256": hashlib.sha256(b"tested").hexdigest(),
                },
            )
