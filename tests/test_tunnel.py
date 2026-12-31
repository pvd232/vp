"""Exercise opt-in worker access with isolated credentials and simulated services."""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_images import FILES, client, seed
from vp import config, gcp_setup, leases, project, tunnel, worker
from vp.scripts import tunnel_tools

REFERENCE = "projects/secret-project/secrets/research/versions/latest"


class Tunnel(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(tunnel, "RUN", self.home))

    def test_scoped_default(self):
        settings = config.Settings(
            project="secret-project", account="lab@example.org", label="lab"
        )
        settings.save_tunnel("research")
        self.assertEqual(settings.tunnel_resource(True), REFERENCE)
        self.assertIsNone(settings.tunnel_resource(None))
        self.assertIn("/second/", settings.tunnel_resource("second"))
        for change in (
            {"project": "other-project"},
            {"account": "other@example.org"},
            {"label": "other"},
        ):
            self.assertIsNone(
                replace(settings, service_account="", **change).tunnel_default()
            )
        settings.save_tunnel(None)
        self.assertIsNone(settings.tunnel_default())
        for value in ("sk-example", "tunnel_" + "a" * 32):
            with self.assertRaisesRegex(ValueError, "Google Secret Manager") as err:
                settings.save_tunnel(value)
            self.assertNotIn(value, str(err.exception))

    def test_partial_machine_defaults_do_not_block_untunneled_launches(self):
        settings = config.Settings(
            project="secret-project", account="lab@example.org", label="lab",
            machine_tunnels={"cpu": "cpu-secret"},
        )
        self.assertIsNone(settings.machine_tunnel("gpu", None))
        self.assertIn("/cpu-secret/", settings.machine_tunnel("cpu", True))
        self.assertIn("/gpu-secret/", settings.machine_tunnel("gpu", "gpu-secret"))
        with self.assertRaisesRegex(ValueError, "No GPU tunnel.*--ssh"):
            settings.machine_tunnel("gpu", True)

    def test_pool_selects_free_slot_and_fails_closed(self):
        first, second = REFERENCE, REFERENCE.replace("/research/", "/second/")

        def page(resource, name):
            return {"items": {"zones/us-east4-a": {"instances": [
                {"name": name, "id": "42", "labels": {
                    "vp-tunnel": worker.tunnel_label(resource)
                }}
            ]}}}

        occupied = page(first, "vp-gpu-1-2")
        cloud = Mock(call=Mock(side_effect=[occupied, {}]))
        self.assertEqual(worker.available_tunnel(cloud, (first, second)), second)
        self.assertEqual(cloud.call.call_count, 2)
        cloud = Mock(call=Mock(side_effect=[occupied, page(second, "vp-gpu-3-4")]))
        with self.assertRaisesRegex(ValueError, "All configured tunnels are reserved"):
            worker.available_tunnel(cloud, (first, second))
        cloud = Mock(call=Mock(return_value={"unreachables": ["zones/east"]}))
        with self.assertRaisesRegex(ValueError, "Incomplete VM inventory"):
            worker.available_tunnel(cloud, (first, second))
        cloud.call.assert_called_once()

    def test_version_metadata_only(self):
        cloud = Mock()
        cloud.call.return_value = {"state": "ENABLED"}
        gcp_setup.check_tunnel_secret(cloud, REFERENCE)
        cloud.call.assert_called_once_with(
            f"https://secretmanager.googleapis.com/v1/{REFERENCE}?fields=state"
        )
        for state in ("DISABLED", "DESTROYED", None):
            cloud.call.return_value = {"state": state}
            with self.assertRaises(ValueError):
                gcp_setup.check_tunnel_secret(cloud, REFERENCE)
        for status in (403, 404, 500):
            cloud.call.side_effect = gcp_setup.ApiError(status, "failure")
            with self.assertRaises(ValueError if status != 500 else gcp_setup.ApiError):
                gcp_setup.check_tunnel_secret(cloud, REFERENCE)

    def test_user_defaults_and_explicit_launch(self):
        user = self.home / ".config/vp/config.toml"
        user.parent.mkdir(parents=True)
        user.write_text(
            '[gcp]\nproject="worker-project"\n[tunnel]\nproject="secret-project"\nsecret="research"\n'
        )
        settings = config.resolve(discover=False)
        self.assertIsNone(settings.tunnel_resource(None))
        self.assertEqual(settings.tunnel_resource(True), REFERENCE)
        self.assertEqual(
            settings.tunnel_resource("second"),
            "projects/worker-project/secrets/second/versions/latest",
        )
        self.assertNotIn("secret-project", config.render_for_worker(settings))
        self.assertNotIn("tunnel", config.render_for_worker(settings))
        (self.home / "vp.toml").write_text('[tunnel]\nsecret="repo"')
        with self.assertRaisesRegex(ValueError, "config.toml"):
            config.resolve(repository=self.home, discover=False)

    def test_validate_secret_and_service_inputs(self):
        settings = config.Settings(project="secret-project")
        self.assertEqual(settings.tunnel_resource("research"), REFERENCE)
        for key in (True, "", "../secret", "name\nUser=root", "x" * 256):
            with self.subTest(key=key), self.assertRaises(ValueError):
                settings.tunnel_resource(key)
        for args in ({"tunnel_version": "../key"}, {"tunnel_project": "bad/path"}):
            with self.assertRaises(ValueError):
                config.Settings(**args)
        for user, ref in [("dev", REFERENCE + "\nUser=root"), ("bad user", REFERENCE)]:
            with self.assertRaises(ValueError):
                tunnel.unit(user, ref)

    def test_service_fetches_credentials_at_start(self):
        self.addCleanup(os.umask, os.umask(0o077))
        with (
            patch.object(
                tunnel.metadata,
                "read",
                return_value=('{"access_token":"test-token"}', None),
            ) as read,
            patch.object(tunnel.http.client, "HTTPSConnection") as connection,
            patch.object(os, "execv") as execute,
        ):
            response = connection.return_value.getresponse.return_value
            response.status = 200

            def payload(value):
                response.read.return_value = json.dumps(
                    {"payload": {"data": base64.b64encode(value).decode()}}
                )

            for bad in [
                b"bad",
                b"wrong\nfake",
                b"tunnel_id\n",
                b"tunnel_id\nkey\nextra",
            ]:
                payload(bad)
                with self.assertRaises(SystemExit):
                    tunnel.serve(REFERENCE)
                execute.assert_not_called()
            payload(b"tunnel_example\nexample-value\n")
            tunnel.serve(REFERENCE)
            read.assert_called_with("instance/service-accounts/default/token")
            connection.return_value.request.assert_called_with(
                "GET",
                f"/v1/{REFERENCE}:access",
                headers={"Authorization": "Bearer test-token"},
            )
            profile = (self.home / "client.yaml").read_text()
            runtime = self.home / "runtime.key"
            self.assertEqual(runtime.read_text(), "example-value")
            self.assertEqual(runtime.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(profile)["control_plane"]["api_key"], "file:" + str(runtime)
            )
            unit = tunnel.unit("dev", REFERENCE)
            self.assertIn("User=dev\n", unit)
            self.assertIn("RuntimeDirectoryMode=0700", unit)
            self.assertIn("Restart=always", unit)
            self.assertNotIn("example-value", profile + unit + str(execute.call_args))
            self.assertNotIn("tunnel_example", unit + str(execute.call_args))
            response.status = 403
            with self.assertRaises(SystemExit):
                tunnel.serve(REFERENCE)
            execute.assert_called_once()

    def test_health_requires_local_ready_client_and_successful_poll(self):
        url = self.home / "health-url"
        with patch.object(tunnel.http.client, "HTTPConnection") as http:
            url.write_text("http://external.example:80")
            self.assertFalse(tunnel.ready())
            http.assert_not_called()
            url.write_text("http://127.0.0.1:9000\n")
            response = http.return_value.getresponse.return_value
            response.status = 200
            for ready, status, expected in [
                (False, "ok", False),
                (True, "unknown", False),
                (True, "degraded", False),
                (True, "ok", True),
            ]:
                response.read.return_value = json.dumps(
                    {
                        "ready": ready,
                        "components": {"control-plane": {"status": status}},
                    }
                )
                self.assertEqual(tunnel.ready(), expected)
            http.return_value.request.assert_called_with("GET", "/health?details=true")

    def test_secret_version_rotation_keeps_reservation(self):
        label = worker.tunnel_label(REFERENCE)
        self.assertEqual(label, worker.tunnel_label(REFERENCE.replace("latest", "3")))
        vm = leases.insert_body(
            project.Request("cpu", "STANDARD", 3600),
            "vp-cpu-1-2",
            "lease",
            "us-east4-a",
            "subnet",
            service_account="worker",
            owner="test",
            tunnel_label=label,
        )
        self.assertEqual(vm["labels"]["vp-tunnel"], label)
        self.assertNotIn(REFERENCE, json.dumps(vm))
        lease = {"name": vm["name"], "id": "42"}
        page = {
            "items": {
                "zones/us-east4-a": {
                    "instances": [dict(vm, id="42", status="TERMINATED")]
                }
            }
        }
        cloud = Mock()
        cloud.call.side_effect = [page, {"nextPageToken": "page+2"}, page]
        worker.check_tunnel(cloud, label, lease=lease)
        with self.assertRaisesRegex(ValueError, vm["name"]):
            worker.check_tunnel(cloud, label)
        self.assertIn("pageToken=page%2B2", cloud.call.call_args.args[0])

    def test_tunnel_setup_requires_observed_lease_identity(self):
        label = worker.tunnel_label(REFERENCE)
        lease = {"name": "vp-cpu-1-2", "id": "42"}
        vm = dict(lease, labels={"vp-tunnel": label})
        for instances in (
            [],
            [dict(vm, labels={})],
            [dict(vm, id=None)],
            [dict(vm, name="vp-cpu-1-3")],
            [dict(vm, id="43"), vm],
        ):
            page = {"items": {"zones/west": {"instances": instances}}}
            with self.subTest(instances=instances), self.assertRaises(ValueError):
                worker.check_tunnel(
                    Mock(call=Mock(return_value=page)), label, lease=lease
                )
        partial = {"unreachables": ["zones/east"]}
        with self.assertRaises(ValueError):
            worker.check_tunnel(Mock(call=Mock(return_value=partial)), label)

    def test_optional_image_and_automatic_build_selection(self):
        primary = seed()
        source = worker.Source("demo", "main", "rev", "", self.home / "bundle", FILES)
        _, _, missing = worker.select_image(
            client(primary), "cpu", "auto", source, with_tunnel=True
        )
        self.assertEqual(missing["match"], "build")
        name, base, files = project.image_spec(
            Mock(call=Mock(return_value={"id": "42"})), "demo", FILES, with_tunnel=True
        )
        self.assertEqual(name, missing["expected"])
        self.assertNotEqual(primary["name"], name)
        self.assertNotIn(b"tunnel_id", project.payload(files))
        self.assertIn("desktop-commander.package-lock.json", files)
        self.assertEqual(
            files["check_python.sh"], (project.SCRIPTS / "check_image.sh").read_bytes()
        )
        cached = dict(
            primary,
            name=name,
            selfLink="images/" + name,
            labels=dict(
                primary["labels"],
                tunnel="yes",
                runtime=project.runtime_key(base, files),
            ),
        )
        for requested, expected in [(False, primary), (True, cached)]:
            link, _, selection = worker.select_image(
                client(cached, primary), "cpu", "auto", source, with_tunnel=requested
            )
            self.assertEqual(link, expected["selfLink"])
            self.assertEqual(selection["match"], "exact")
        self.assertEqual(
            worker.select_image(client(cached), "cpu", "auto", source)[2]["match"],
            "build",
        )
        for checkout, cloud in [
            (None, Mock(call=Mock(return_value=cached))),
            (source, client(cached)),
        ]:
            with self.subTest(checkout=checkout), self.assertRaises(ValueError):
                worker.select_image(cloud, "cpu", name, checkout)
        cached["creationTimestamp"] = "2026-11-01"
        for requested, expected in [(False, primary), (True, cached)]:
            cloud = Mock(call=Mock(return_value={"items": [primary, cached]}))
            link, _, _ = worker.select_image(
                cloud, "cpu", "demo", with_tunnel=requested
            )
            self.assertEqual(link, expected["selfLink"])
        subprocess.run(["bash", "-n", project.SCRIPTS / "check_tunnel.sh"], check=True)

    def test_image_tunnel_uses_synced_python_for_seed_and_verify(self):
        # Fail immediately if either path calls the host interpreter.
        work = self.home.resolve()
        host = work / "python3"
        host.write_text("#!/bin/sh\nexit 99\n")
        host.chmod(0o755)
        (work / "check_python.sh").write_text("exit 0\n")
        (work / "tunnel_tools.py").write_text(
            "import sys\nprint(sys.executable, *sys.argv[1:], sep='\\n')\n"
        )
        seed = work / "seed dir"
        for args, env, action, dest in [
            (["seed", seed], seed / "check", "install", seed / "tunnel"),
            ([], work / ".venv", "claim", work / "tunnel"),
        ]:
            python = env / "bin/python"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            output = subprocess.check_output(
                ["bash", project.SCRIPTS / "check_tunnel.sh", *args],
                cwd=work,
                env=dict(os.environ, PATH=f"{work}:{os.environ['PATH']}"),
                text=True,
            )
            self.assertEqual(output.splitlines(), [str(python), action, str(dest)])

    def test_cached_and_downloaded_setup_wait_for_readiness(self):
        for cached in (True, False):
            with (
                self.subTest(cached=cached),
                patch.object(tunnel, "ROOT", Path("/home/dev/tools/vp")),
                patch.object(tunnel.pwd, "getpwuid", return_value=Mock(pw_name="dev")),
                patch.object(tunnel_tools, "claim") as claim,
                patch.object(tunnel_tools, "install") as install,
                patch.object(tunnel_tools, "check") as check,
                patch.object(tunnel_tools, "probe") as probe,
                patch.object(
                    tunnel, "ready", side_effect=[FileNotFoundError(), False, True]
                ),
                patch.object(tunnel.time, "sleep") as sleep,
                patch.object(
                    subprocess, "run", return_value=Mock(returncode=int(not cached))
                ) as run,
            ):
                if not cached:
                    self.enterContext(patch.object(Path, "is_file", return_value=True))
                    probe.side_effect = [subprocess.TimeoutExpired("node", 30), None]
                tunnel.setup(REFERENCE)
                self.assertEqual((claim.called, install.called), (cached, not cached))
                check.assert_called_once()
                self.assertEqual(probe.call_count, 1 if cached else 2)
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(
                    run.call_args.args[0][-4:],
                    ["enable", "--now", "--quiet", tunnel.SERVICE],
                )

    def test_gpu_tunnel_seed_stays_on_private_cache_disk(self):
        cache = Path("/mnt/vp-cache/opt/vp-seed/tunnel")
        with (
            patch.object(tunnel, "TOOLS", self.home / "terminal"),
            patch.object(tunnel_tools, "SEED", str(cache)),
            patch.object(tunnel_tools, "claim") as claim,
            patch("vp.seed.move_seed") as move,
            patch.object(tunnel_tools, "check"),
            patch.object(tunnel_tools, "probe"),
            patch.object(subprocess, "run", return_value=Mock(returncode=0)),
        ):
            tunnel.install_service(self.home / "service", "unit")
            move.assert_called_once_with(cache, self.home / "terminal", privileged=True, bind=True)
            claim.assert_not_called()

    def test_installer_and_local_probe(self):
        with patch.object(worker.progress, "run_setup") as install:
            archive = self.home / "worker.tar"
            archive.touch()
            for ref in [None, REFERENCE]:
                worker.install(
                    (
                        {"name": "vp-cpu-1-2", "model": "STANDARD", "id": "42"},
                        ["ssh"],
                        [],
                    ),
                    archive,
                    None,
                    cloud=Mock(settings=config.Settings(project="worker-project")),
                    seed=False,
                    match="fallback",
                    tunnel=ref,
                )
                cmd = install.call_args.args[0][-1]
                self.assertEqual("VP_TUNNEL_RESOURCE=" in cmd, bool(ref))
                self.assertEqual("VP_TUNNEL_INSTANCE=42" in cmd, bool(ref))
                self.assertEqual(REFERENCE in cmd, bool(ref))
        with (
            patch.object(
                subprocess, "check_output", return_value='{"id":1,"result":{}}\n'
            ),
            self.assertRaises(RuntimeError),
        ):
            tunnel_tools.probe(["fixture"])
        with (
            patch.object(
                tunnel_tools.urllib.request,
                "urlopen",
                return_value=io.BytesIO(b"tampered"),
            ),
            self.assertRaisesRegex(ValueError, "digest"),
        ):
            tunnel_tools.download("https://example.invalid/test", self.home, "0" * 64)
