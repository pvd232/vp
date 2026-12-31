"""Exercise configuration and client isolation without external credentials."""

import json
import subprocess
import tempfile
import tomllib
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from threading import Event
from unittest.mock import patch

from vp import cloud, config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.user = self.root / ".config/vp/config.toml"
        self.user.parent.mkdir(parents=True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.local = self.repo / "vp.toml"
        self.command = self.enterContext(patch("subprocess.check_output"))
        self.command.return_value = json.dumps(
            {"core": {"project": "active-project", "account": "active@example.org"}}
        )
        self.enterContext(patch("ssl.create_default_context"))
        self.http = self.enterContext(patch("urllib.request.urlopen"))
        self.response = self.http.return_value.__enter__.return_value
        self.response.read.return_value = b'{"status":"DONE"}'

    def test_forecast_does_not_wait_for_speculative_connections(self):
        started, release, stalled = Event(), Event(), Event()

        def wait_for_release():
            started.set()
            if not release.wait(3):
                stalled.set()

        settings = config.Settings(project="example-project", account="test@example.org")
        with patch.object(cloud.Connections, "prime_compute", side_effect=wait_for_release):
            try:
                client = cloud.Cloud(settings, forecast=True)
                self.assertTrue(started.wait(1))
                self.assertFalse(stalled.is_set())
                self.assertEqual(client.token, self.command.return_value)
            finally:
                release.set()

    def test_ssh_forwarding_is_a_local_user_choice(self):
        self.assertFalse(config.resolve().ssh_forward_agent)
        self.user.write_text("[ssh]\nforward_agent = true\n")
        settings = config.resolve(repository=self.repo)
        self.assertTrue(settings.ssh_forward_agent)
        self.assertNotIn("forward_agent", config.render_for_worker(settings))
        self.local.write_text("[ssh]\nforward_agent = true\n")
        with self.assertRaisesRegex(ValueError, "config.toml"):
            config.resolve(repository=self.repo)
        self.user.write_text('[ssh]\nforward_agent = "true"\n')
        with self.assertRaisesRegex(TypeError, "boolean"):
            config.resolve()

    def test_defaults_and_active_context(self):
        settings = config.resolve()
        self.assertEqual(settings.project, "active-project")
        self.assertEqual(settings.account, "active@example.org")
        self.assertEqual(
            settings.service_account,
            "vp-worker@active-project.iam.gserviceaccount.com",
        )
        self.assertEqual(settings.workflow_region, "us-east4")
        self.assertEqual(settings.regions, ())
        self.assertEqual((settings.nat, settings.image), ("ephemeral", "auto"))
        self.assertEqual(
            (settings.cpu, settings.gpu, settings.github_account), ({}, {}, None)
        )
        with self.assertRaises(FrozenInstanceError):
            settings.project = "changed"
        args, kwargs = self.command.call_args
        self.assertEqual(args[0], ["gcloud", "config", "list", "--format=json"])
        self.assertEqual(kwargs["env"]["CLOUDSDK_CORE_DISABLE_PROMPTS"], "1")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)

    def test_precedence_per_field(self):
        self.user.write_text("""[gcp]
project = "user-project"
account = "operator@example.org"
regions = ["us-west1", "us-east4"]
[github]
account = "test-team"
[cpu]
machine = "e2-standard-8"
spot = true
[gpu]
accelerator = "nvidia-tesla-t4"
""")
        self.local.write_text("""[gcp]
project = "repo-project"
workflow_region = "asia-east1"
[network]
nat = "existing"
[environment]
image = "cuda"
[cpu]
spot = false
[gpu]
duration = "3h"
""")
        self.assertEqual(config.resolve().project, "user-project")
        self.assertEqual(config.resolve(repository=self.repo).project, "repo-project")
        s = config.resolve(repository=self.repo, gcp_project="cli-project")
        self.assertEqual(s.project, "cli-project")
        self.assertEqual(
            s.service_account, "vp-worker@cli-project.iam.gserviceaccount.com"
        )
        self.assertEqual(s.account, "operator@example.org")
        self.assertEqual(s.github_account, "test-team")
        self.assertEqual(s.regions, ("us-west1", "us-east4"))
        self.assertEqual(
            (s.workflow_region, s.nat, s.image), ("asia-east1", "existing", "cuda")
        )
        self.assertEqual(s.cpu, {"machine": "e2-standard-8", "spot": False})
        self.assertEqual(s.gpu, {"accelerator": "nvidia-tesla-t4", "duration": "3h"})
        self.command.assert_not_called()

    def test_section_names_are_required(self):
        for entry in (
            'project = "example-project"',
            'account = "user@example.org"',
            'service_account = "worker@demo-project.iam.gserviceaccount.com"',
            'workflow_region = "us-west4"',
            'regions = ["us-west1"]',
            'github_account = "test-team"',
            'nat = "existing"',
            'image = "cuda"',
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.user.write_text(entry)
                config.resolve()
        self.command.assert_not_called()

    def test_provider_accelerator_and_gpu_only(self):
        for accelerator in ("nvidia-tesla-t4", "nvidia-l4", "future-gpu"):
            with self.subTest(accelerator=accelerator):
                self.local.write_text(f'[gpu]\naccelerator = "{accelerator}"')
                settings = config.resolve(repository=self.repo)
                self.assertEqual(settings.gpu["accelerator"], accelerator)
        for options in ({"cpu": {"accelerator": "l4"}}, {"gpu": {"accelerator": "../t4"}}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                config.Settings(**options)

    def test_project_and_worker_account_must_match_before_auth(self):
        self.user.write_text("""[gcp]
project = "user-project"
account = "operator@example.org"
service_account = "worker@user-project.iam.gserviceaccount.com"
""")
        self.local.write_text('[gcp]\nproject = "repo-project"')
        for options in ({"repository": self.repo}, {"gcp_project": "cli-project"}):
            with (
                self.subTest(options=options),
                self.assertRaisesRegex(ValueError, "service_account"),
            ):
                config.resolve(**options)
        with self.assertRaisesRegex(ValueError, "service_account"):
            config.Settings(
                project="new-project",
                service_account="worker@old-project.iam.gserviceaccount.com",
            )
        self.command.assert_not_called()
        self.http.assert_not_called()

    def test_nested_worker_identity_survives_repository_defaults(self):
        original = config.Settings(
            project="launch-project",
            account="user@example.org",
            regions=("us-east4", "us-west1"),
            nat="existing",
        )
        self.user.write_text(config.render_for_worker(original))
        self.local.write_text("""[gcp]
project = "repo-project"
account = "other@example.org"
service_account = "worker@repo-project.iam.gserviceaccount.com"
[gpu]
accelerator = "nvidia-l4"
""")
        nested = config.resolve(repository=self.repo)
        self.assertEqual(nested.account, original.service_account)
        self.assertEqual(nested.service_account, original.service_account)
        self.assertEqual(nested.project, original.project)
        self.assertEqual(nested.regions, original.regions)
        self.assertEqual(nested.nat, original.nat)
        self.assertEqual(nested.gpu, {"accelerator": "nvidia-l4"})
        with self.assertRaisesRegex(ValueError, "service_account"):
            config.resolve(repository=self.repo, gcp_project="other-project")
        self.command.assert_not_called()

    def test_partial_override(self):
        s = config.resolve(gcp_project="cli-project")
        self.assertEqual((s.project, s.account), ("cli-project", "active@example.org"))

    def test_offline_diagnostics_and_client_guard(self):
        self.command.side_effect = FileNotFoundError()
        s = config.resolve()
        self.assertEqual((s.project, s.account, s.service_account), ("", "", ""))
        self.command.reset_mock()
        for settings in (
            s,
            config.Settings(project="test-project"),
            config.Settings(account="test@example.org"),
        ):
            with self.assertRaisesRegex(ValueError, "project and account"):
                cloud.Cloud(settings)
        self.command.assert_not_called()

    def test_unavailable_context_is_distinct_from_unset(self):
        for result in ("{}", '{"core":{"account":"(unset)"}}'):
            self.command.return_value = result
            self.assertEqual(config.resolve(), config.Settings())
        for output in ("unknown", "[]", '{"core":[]}'):
            with self.subTest(output=output), self.assertRaises(config.ContextError):
                self.command.return_value = output
                config.resolve()
        self.command.side_effect = subprocess.CalledProcessError(1, "gcloud")
        with self.assertRaisesRegex(config.ContextError, "gcloud config list failed"):
            config.resolve()

    def test_invalid_values(self):
        for entry in (
            'gcp.project = "../bad"',
            "gcp.account = 4",
            'gcp.service_account = "bad"',
            'gcp.workflow_region = "../us-east4"',
            'gcp.regions = "us-east4"',
            "gcp.regions = [1]",
            "gcp.regions = []",
            'network.nat = "public"',
            'environment.image = "../image"',
            'github.account = "team/name"',
            'github.project = "repo-project"',
            'cpu.accelerator = "nvidia-l4"',
            'gpu.accelerator = "../a100"',
            'gpu.count = "2"',
            "cpu = []",
            "cpu.spot = 1",
            'gpu.duration = "8"',
            'gpu.duration = "8d"',
            "gpu.accelerator = false",
            'cpu.machine = "bad name"',
            "gpu.typo = true",
            "project = [",
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.user.write_text(entry)
                config.resolve()
        self.command.assert_not_called()

    def test_direct_settings_reject_invalid_input(self):
        for kwargs in (
            {"account": False},
            {"project": "../project"},
            {"regions": ("../us-east4",)},
            {"gpu": {"spot": "true"}},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                config.Settings(**kwargs)
        self.command.assert_not_called()

    def test_worker_identity(self):
        self.user.write_text("""[gcp]
account = "operator@example.org"
service_account = "custom@test-project.iam.gserviceaccount.com"
[github]
account = "test-team"
""")
        s = config.resolve(gcp_project="test-project")
        payload = config.render_for_worker(s)
        self.assertNotIn(s.account, payload)
        self.assertNotIn(s.github_account, payload)
        parsed = tomllib.loads(payload)
        self.assertEqual(set(parsed), {"gcp", "network"})
        self.assertEqual(parsed["gcp"]["account"], s.service_account)
        self.assertNotIn("regions", parsed["gcp"])
        self.user.write_text(payload)
        worker = config.resolve()
        self.assertEqual(worker.account, "custom@test-project.iam.gserviceaccount.com")
        self.assertEqual(worker.project, s.project)
        self.command.assert_not_called()

    def test_client_isolation_and_pricing(self):
        first = config.Settings(
            project="first-project",
            account="test@example.org",
            workflow_region="us-west1",
        )
        second = config.Settings(
            project="second-project",
            account="vp-worker@second-project.iam.gserviceaccount.com",
        )
        self.command.side_effect = ["token-one", "token-two"]
        with patch.object(config, "resolve", return_value=first):
            a = cloud.Cloud()
        b = cloud.Cloud(second)
        self.assertIs(a.settings, first)
        self.assertEqual(
            a.workflow,
            "projects/first-project/locations/us-west1/workflows/vp-nat-cleanup",
        )
        for client, invocation in zip((a, b), self.command.call_args_list, strict=True):
            self.assertGreater(invocation.kwargs["timeout"], 0)
            self.assertEqual(
                invocation.args[0],
                [
                    "gcloud",
                    "auth",
                    "print-access-token",
                    "--account=" + client.account,
                    "--project=" + client.project,
                ],
            )
        billing = "https://cloudbilling.googleapis.com/v1/services"
        for client, token, quota in (
            (a, "token-one", first.project),
            (b, "token-two", None),
        ):
            with patch("time.sleep"):
                result = client.wait("/zones/test", {"name": "op", "status": "RUNNING"})
            self.assertEqual(result["status"], "DONE")
            request = self.http.call_args.args[0]
            self.assertEqual(
                request.full_url,
                "https://compute.googleapis.com/compute/v1/projects/"
                + client.project
                + "/zones/test/operations/op",
            )
            self.assertIsNone(request.get_header("X-goog-user-project"))
            client.call(billing)
            request = self.http.call_args.args[0]
            self.assertEqual(request.full_url, billing)
            self.assertEqual(request.get_header("Authorization"), "Bearer " + token)
            self.assertEqual(request.get_header("X-goog-user-project"), quota)
