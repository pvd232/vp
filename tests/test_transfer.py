"""Exercise project-scoped upload, download, and nested save identity."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vp import deploy_keys, transfer


class Transfers(unittest.TestCase):
    runtime_dirs = (
        "lean/.lake",
        ".venv",
        ".elan",
        ".vp",
        "__pycache__",
        ".viper-fetch.tmp",
    )

    def test_endpoints(self):
        self.assertEqual(
            transfer.endpoint("./data", "gpu:"), ("gpu", ".", Path.cwd() / "data", True)
        )
        self.assertEqual(
            transfer.endpoint("cpu:results/", "./results"),
            ("cpu", "results/", Path.cwd() / "results", False),
        )
        for a, b in [
            ("cpu:", "gpu:"),
            ("x", "y"),
            ("x", "gpu:../../x"),
            ("gpu:/tmp", "x"),
            ("x", "gpu:.git/config"),
            ("x", "gpu:x;ls"),
            ("gpu:.env", "x"),
        ]:
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                transfer.endpoint(a, b)

    def test_reject_direct_runtime_transfers(self):
        for name in self.runtime_dirs:
            with self.subTest(name=name):
                path = f"{name}/file"
                with self.assertRaises(ValueError):
                    transfer.launch_source(None, f"cpu:{path}")
                with self.assertRaises(ValueError):
                    transfer.endpoint("file", f"gpu:{path}")
                with (
                    patch("vp.transfer.shutil.which", return_value="rsync"),
                    self.assertRaises(ValueError),
                ):
                    transfer.check(Path(path).absolute(), False)

    @unittest.skipUnless(shutil.which("rsync"), "requires rsync")
    def test_recursive_transfer_preserves_runtime_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, target = root / "source", root / "worker"
            cache = root / "verified"
            cache.mkdir()
            (target / "lean").mkdir(parents=True)
            link = target / "lean/.lake"
            link.symlink_to(cache, target_is_directory=True)
            for name in self.runtime_dirs:
                directory = source / name
                directory.mkdir(parents=True)
                (directory / "payload").touch()
            (source / "lean/lake-manifest.json").write_text("{}")
            subprocess.run(
                [*transfer.options(), "--", f"{source}/", target],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            self.assertEqual(link.readlink(), cache)
            self.assertEqual(list(cache.iterdir()), [])
            self.assertEqual(list(target.rglob("payload")), [])
            self.assertEqual((target / "lean/lake-manifest.json").read_text(), "{}")

    def test_plan_does_not_connect(self):
        with (
            patch(
                "vp.lifecycle.select",
                return_value={"name": "vp-gpu-1-1", "status": "RUNNING"},
            ),
            patch("vp.lifecycle.connection") as connect,
        ):
            transfer.existing(
                SimpleNamespace(account="user", project="test"),
                "gpu:data",
                "./data",
                True,
            )
            connect.assert_not_called()

    def test_copy_pins_identity_and_disables_agent(self):
        cloud = SimpleNamespace(project="project", account="user")
        vm = {"name": "vp-gpu-1-2", "id": "123", "zone": "us-west4-a"}

        def run(cmd, **kwargs):
            wrapper = Path(cmd[cmd.index("-e") + 1]).read_text()
            for token in [
                "-a gpu",
                vm["name"],
                "launch-project",
                "--partial-dir",
                "--temp-dir",
            ]:
                self.assertIn(token, wrapper)
            self.assertIn("--exclude=.git", cmd)
            self.assertIn("--progress", cmd)
            return SimpleNamespace(returncode=0)

        with (
            patch("vp.ssh_config.alias", return_value="Host gpu") as alias,
            patch("vp.accounts.ssh_name", return_value="gpu"),
            patch("vp.transfer.subprocess.run", side_effect=run),
        ):
            transfer.copy(cloud, vm, Path("/tmp/data"), ".", True)
            alias.assert_called_once_with(
                vm["name"],
                "123",
                short="gpu",
                project="project",
                account="user",
                zone=vm["zone"],
                forward_agent=False,
            )

    def test_nested_key_scoped_to_one_owner_project_and_worker(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("vp.deploy_keys.subprocess.run") as send,
            patch("vp.leases.save"),
        ):
            key = Path(tmp) / "fixture"
            key.write_text("fixture")
            identity = deploy_keys.WorkerIdentity(
                "owner", "lab", "example/repo", key, key.stat(), "fp"
            )
            lease = {
                "owner": "owner",
                "project": "lab",
                "id": "10",
                "name": "vp-gpu-2-1",
                "save_key": "fp",
            }
            host = (lease.copy(), ["ssh"], [])
            for field in ("owner", "project", "id", "save_key"):
                with self.assertRaises((RuntimeError, ValueError)):
                    deploy_keys.inherit(host, dict(lease, **{field: "other"}), identity)
            send.assert_not_called()
            deploy_keys.inherit(host, lease, identity)
            self.assertEqual(send.call_count, 1)
            self.assertNotIn("fixture", str(send.call_args.args))
            self.assertNotIn("github_deploy_key", lease)
            self.assertEqual(lease["github_parent_repository"], "example/repo")

    def test_worker_uses_private_route_from_either_end(self):
        rows = [
            {"name": f"vp-{kind}-1-2", "id": str(i), "status": "RUNNING"}
            for i, kind in enumerate(("cpu", "gpu"))
        ]
        cloud = SimpleNamespace(account="worker", project="test")
        for i in (0, 1):
            with (
                patch("vp.lifecycle.inventory", return_value=rows),
                patch("vp.lifecycle.local_name", return_value=rows[i]["name"]),
                patch(
                    "vp.metadata.read",
                    side_effect=[(str(i), None), ("test", None)],
                ),
                patch("vp.peers.root", return_value=Path.cwd()),
                patch(
                    "vp.peers.transport", return_value=(["ssh", "-a"], "10.1.1.1")
                ) as route,
                patch("vp.transfer.subprocess.run") as run,
                patch("vp.lifecycle.connection") as iap,
            ):
                transfer.existing(cloud, "cpu:README.md", "gpu:README.md", False)
                iap.assert_not_called()
                route.assert_called_once_with(rows[i], rows[1 - i])
                self.assertEqual(run.call_args.args[0][-1 - i], "10.1.1.1:README.md")

    def test_permanent_denial_stops_immediately(self):
        from vp import project

        denied = SimpleNamespace(
            returncode=1, stderr=b"Required 'compute.instances.get' permission"
        )
        with (
            patch.object(project, "ssh_route", return_value=([], [])),
            patch.object(project.subprocess, "run", return_value=denied) as run,
            patch.object(project.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "compute.instances.get"):
                project.connection(None, None)
            run.assert_called_once()
            sleep.assert_not_called()

    def test_pairing_preserves_temporary_account_in_parallel_queries(self):
        import json
        import os

        from vp import accounts, config, peers

        rows = [
            {"name": f"vp-{kind}-1-2", "id": str(i + 1), "status": "RUNNING",
             "networkInterfaces": [{"networkIP": f"10.0.0.{i + 1}"}]}
            for i, kind in enumerate(("cpu", "gpu"))
        ]
        settings = config.Settings(
            label="work", account="worker@example.org", project="test-project"
        )
        cloud = SimpleNamespace(project=settings.project, account=settings.account)
        routes = []

        def route(cloud, vm):
            routes.append(accounts.sdk_prefix())
            return accounts.ssh_name(vm["name"].split("-")[1]), "Host dummy"

        def invoke(*args, **kwargs):
            return SimpleNamespace(stdout=json.dumps({
                "repo": "a" * 64,
                "public": "ssh-ed25519 AAAA",
                "shell": "ssh-ed25519 AAAA",
                "host": "ssh-ed25519 AAAA",
            }))

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {}, clear=True),
            patch("vp.lifecycle.inventory", return_value=rows + [
                dict(rows[0], name="vp-cpu-3-4", id="3")
            ]),
            patch("vp.lifecycle.local_name", return_value=None),
            patch("vp.ownership.owner_id", return_value="a" * 32),
            patch("vp.transfer.route_for", side_effect=route),
            patch("vp.peers.subprocess.run", side_effect=invoke),
            accounts.credentials(settings, temporary=True),
        ):
            with self.assertRaisesRegex(ValueError, "Expected one running peer"):
                peers.pair(cloud, rows[1]["name"], enable_shell=True)
            with self.assertRaisesRegex(ValueError, "opposite-role peer"):
                peers.pair(cloud, rows[1]["name"], peer_name=rows[1]["name"])
            self.assertEqual(routes, [])
            peers.pair(cloud, rows[1]["name"], peer_name=rows[0]["name"])
            self.assertEqual(len(routes), 4)
            self.assertTrue(all("CLOUDSDK_ACTIVE_CONFIG_NAME=work" in r for r in routes))

    def test_shell_uses_paired_worker_only(self):
        from vp import peers

        rows = [
            {"name": f"vp-{kind}-1-2", "id": str(i), "status": "RUNNING"}
            for i, kind in enumerate(("cpu", "gpu"))
        ]
        cloud = SimpleNamespace(project="work")
        with (
            patch("vp.lifecycle.inventory", return_value=rows),
            patch("vp.lifecycle.local_name", return_value=rows[0]["name"]),
            patch(
                "vp.metadata.read", side_effect=[("0", None), ("work", None)] * 2
            ),
            patch("vp.peers.transport", return_value=None) as route,
            patch("vp.peers.subprocess.call", return_value=0) as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "vp ssh gpu --pair"):
                peers.login(cloud, "gpu", None)
            run.assert_not_called()
            route.return_value = (["ssh", "-a"], "10.1.1.1")
            self.assertEqual(peers.login(cloud, "gpu", None), 0)
            route.assert_called_with(rows[0], rows[1], shell=True)
            run.assert_called_once_with(["ssh", "-a", "10.1.1.1"])
