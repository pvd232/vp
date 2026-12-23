"""Exercise real commands with a temporary home and an offline SDK."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vp import accounts, cli, config, ssh_config


class Accounts(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": home,
                    "CLOUDSDK_CONFIG": home + "/shared",
                    "GOOGLE_APPLICATION_CREDENTIALS": "shared.json",
                    "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT": "shared-user",
                },
                clear=True,
            )
        )
        self.enterContext(patch.object(config, "_context", return_value={}))
        self.enterContext(patch("os.umask"))
        self.enterContext(patch("sys.stdin.isatty", return_value=True))
        self.enterContext(patch("vp.lifecycle.local_name", return_value=None))
        self.enterContext(patch("vp.onboarding.repository", return_value=None))
        self.enterContext(patch("subprocess.run", side_effect=self.provider))
        self.enterContext(
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process"))
        )
        self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("network"))
        )
        self.enterContext(
            patch("builtins.input", side_effect=AssertionError("unexpected prompt"))
        )
        self.enterContext(redirect_stdout(io.StringIO()))
        self.email = "first@example.org"
        self.visible = "one-project"
        self.denied = False
        self.logins = 0

    def test_worker_account_and_project_are_attached_identity(self):
        with (
            patch("vp.lifecycle.local_name", return_value="vp-cpu-1-2"),
            patch("vp.metadata.read", side_effect=lambda path: (
                "my-project" if path.startswith("project/") else
                "vp-worker@my-project.iam.gserviceaccount.com", None
            )),
            redirect_stdout(io.StringIO()) as output,
        ):
            accounts.run("account", "current")
            accounts.run("project", "current")
            accounts.run("account", "list")
            accounts.run("project", "list")
            self.assertIn("* worker vp-worker@my-project.iam.gserviceaccount.com my-project",
                          output.getvalue())
            self.assertEqual(output.getvalue().splitlines()[1], "my-project")
            for kind, action in (("account", "add"), ("account", "switch"),
                                 ("account", "remove"), ("project", "switch")):
                with self.assertRaisesRegex(config.ContextError, "attached Google service account"):
                    accounts.run(kind, action, "other")
            with self.assertRaisesRegex(config.ContextError, "attached Google service account"):
                accounts.run("account", "current", override="other")
            self.assertFalse(accounts.root().exists())

    def provider(self, argv, *, env, **kwargs):
        self.assertEqual(argv[0], "gcloud")
        self.assertNotIn("CLOUDSDK_ACTIVE_CONFIG_NAME", env)
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", env)
        self.assertNotIn("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", env)
        folder = Path(env["CLOUDSDK_CONFIG"])
        self.assertIn(accounts.root(), folder.parents)
        path = folder / "application_default_credentials.json"
        result = ""
        if argv[1:3] == ["auth", "login"]:
            self.assertIn("--update-adc", argv)
            self.logins += 1
            path.write_text(
                json.dumps(
                    {
                        "account": self.email,
                        "refresh_token": "fake-" + self.email,
                        "client_id": "offline",
                    }
                )
            )
        elif argv[1:3] == ["auth", "list"]:
            result = self.email
        elif argv[1:3] == ["projects", "list"]:
            result = self.visible
        elif argv[1:4] == ["auth", "application-default", "set-quota-project"]:
            if self.denied:
                raise subprocess.CalledProcessError(1, argv)
            data = json.loads(path.read_text())
            data["quota_project_id"] = argv[4]
            path.write_text(json.dumps(data))
        else:
            self.fail(str(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=result)

    def invoke(self, command):
        with patch.object(sys, "argv", ["vp", *command.split()]):
            return cli.main()

    def test_shared_sdk_shorthand_and_selection_are_local(self):
        folder = Path(os.environ["CLOUDSDK_CONFIG"])
        configs = folder / "configurations"
        configs.mkdir(parents=True)
        (folder / "active_config").write_text("personal")
        for label in ("personal", "work"):
            (configs / ("config_" + label)).write_text(
                f"[core]\naccount = {label}@example.org\nproject = {label}-project\n"
            )
        self.invoke("account list")
        self.assertIn(
            "* personal personal@example.org personal-project", sys.stdout.getvalue()
        )
        self.assertFalse(accounts.root().exists())
        with patch("subprocess.check_output", return_value="work@example.org\n"):
            self.invoke("account switch work")
            self.invoke("project current")
            self.assertEqual(config.resolve().project, "work-project")
            with accounts.credentials(config.resolve()):
                self.assertEqual(os.environ["CLOUDSDK_ACTIVE_CONFIG_NAME"], "work")
                self.assertEqual(
                    os.environ["CLOUDSDK_CORE_ACCOUNT"], "work@example.org"
                )
            self.assertNotIn("CLOUDSDK_ACTIVE_CONFIG_NAME", os.environ)
            with self.assertRaises(ValueError):
                self.invoke("account switch personal")
            self.assertEqual(config.resolve().label, "work")
        self.assertEqual((folder / "active_config").read_text(), "personal")
        self.assertFalse((accounts.root() / "selection.json").exists())
        self.assertEqual(self.logins, 0)

    def test_repair_shared_pairing_for_another_user(self):
        folder = Path(os.environ["CLOUDSDK_CONFIG"])
        configs = folder / "configurations"
        configs.mkdir(parents=True)
        source = configs / "config_research-42"
        original = "[core]\naccount = stale@example.org\nproject = telescope-345\n"
        source.write_text(original)
        with patch("subprocess.check_output", return_value="researcher@example.org\n"):
            self.invoke("account switch research-42 --account researcher@example.org")
            self.invoke("account switch research-42")
            self.assertEqual(config.resolve().account, "researcher@example.org")
            self.assertEqual(config.resolve().project, "telescope-345")
            before = accounts.selection().read_bytes()
            with self.assertRaises(ValueError):
                self.invoke("account switch research-42 --account unknown@example.org")
            self.assertEqual(accounts.selection().read_bytes(), before)
        self.assertEqual(source.read_text(), original)
        self.assertFalse((folder / "active_config").exists())

    def test_shared_project_switch_is_verified_before_persisting(self):
        folder = Path(os.environ["CLOUDSDK_CONFIG"]) / "configurations"
        folder.mkdir(parents=True)
        source = folder / "config_default"
        source.write_text(
            "[core]\naccount = user@example.org\nproject = first-project\n"
        )
        with patch(
            "subprocess.check_output", side_effect=["second-project", "mismatch"]
        ):
            self.invoke("project switch second-project")
            self.assertEqual(config.resolve().project, "second-project")
            with self.assertRaises(ValueError):
                self.invoke("project switch denied-project")
        self.assertEqual(config.resolve().project, "second-project")
        self.assertIn("first-project", source.read_text())

    def test_private_login_cannot_be_rebound(self):
        self.invoke("account add research")
        before = accounts.selection().read_bytes()
        with self.assertRaisesRegex(ValueError, "shared gcloud"):
            self.invoke("account switch research --account another@example.org")
        self.assertEqual(accounts.selection().read_bytes(), before)

    def test_one_command_private_profile_across_dispatch_paths(self):
        self.invoke("account add lab")
        self.email = "default@example.org"
        self.visible = "other-project"
        self.invoke("account add home")
        before = accounts.selection().read_bytes()

        def check(parser, args, settings, *rest):
            self.assertEqual(settings.label, "lab")
            self.assertEqual(settings.account, "first@example.org")
            self.assertEqual(os.environ["CLOUDSDK_CORE_PROJECT"], "one-project")
            self.assertEqual(os.environ["CLOUDSDK_CONFIG"], str(settings.profile))
            if args.kind == "release":
                raise RuntimeError("intentional failure")

        with patch("vp.cli._run_configured", side_effect=check) as route:
            for command in (
                "init --plan",
                "doctor",
                "doctor git",
                "cpu --bare --plan",
                "gpu --bare --plan",
                "spot cpu",
                "status",
                "time",
                "cost",
                "ssh cpu",
                "save status cpu",
                "stop cpu",
                "start cpu",
                "renew cpu --duration 2h",
                "restore list --all",
                "bucket list",
                "image list",
                "nat list",
                "access owner --plan",
                "access worker --plan",
            ):
                with self.subTest(command=command):
                    route.reset_mock()
                    self.invoke(command + " --account lab")
                    route.assert_called_once()
            with self.assertRaisesRegex(RuntimeError, "intentional failure"):
                self.invoke("--account=lab release cpu")
        self.assertEqual(accounts.selection().read_bytes(), before)
        self.assertEqual(config.resolve().label, "home")
        self.assertEqual(os.environ["CLOUDSDK_CONFIG"], str(Path.home() / "shared"))
        self.assertEqual(self.logins, 2)

    def test_shared_override_without_saved_state(self):
        folder = Path(os.environ["CLOUDSDK_CONFIG"]) / "configurations"
        folder.mkdir(parents=True)
        for name in ("default", "science"):
            (folder / ("config_" + name)).write_text(
                f"[core]\naccount = {name}@example.org\nproject = {name}-project\n"
            )
        with patch("vp.cli._run_configured") as run:
            self.invoke("bucket --account science list")
            self.assertEqual(run.call_args.args[2].account, "science@example.org")
        self.invoke("account current --account science")
        self.invoke("--account science project current")
        self.assertIn(
            "* science science@example.org science-project", sys.stdout.getvalue()
        )
        self.assertTrue(sys.stdout.getvalue().endswith("science-project\n"))
        self.assertFalse(accounts.root().exists())

    def test_override_does_not_redirect_default_or_other_projects(self):
        self.invoke("account add lab")
        self.invoke("account add home")
        self.invoke("project switch lab-project --account lab")
        self.assertEqual(config.resolve().label, "home")
        self.assertEqual(config.resolve().project, "one-project")
        self.assertEqual(config.resolve(account_label="lab").project, "lab-project")
        before = accounts.selection().read_bytes()
        self.assertEqual(self.invoke("status --account unknown"), 1)
        self.assertIn("Unknown account", sys.stdout.getvalue())
        with self.assertRaises(config.ContextError):
            config.resolve(account_label="lab", gcp_project="wrong-project")
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("status --account home --account lab")
        self.assertEqual(accounts.selection().read_bytes(), before)

    def test_tunnel_default_override(self):
        self.invoke("account add lab")
        self.invoke("account add home")
        with patch("vp.cli.Cloud") as cloud:
            cloud.return_value.call.return_value = {"state": "ENABLED"}
            self.invoke("tunnel set research --account lab")
            cloud.return_value.call.return_value = {"state": "DISABLED"}
            with self.assertRaisesRegex(ValueError, "DISABLED"):
                self.invoke("tunnel set broken --account lab")
        self.assertIn(
            "/research/", config.resolve(account_label="lab").tunnel_default()
        )
        self.assertEqual(config.resolve().label, "home")
        self.assertIsNone(config.resolve().tunnel_default())
        self.invoke("tunnel clear --account lab")
        self.assertIsNone(config.resolve(account_label="lab").tunnel_default())

    def test_override_for_tunnel_attachment(self):
        self.invoke("account add lab")
        self.invoke("account add home")
        with (
            patch("vp.cli.Cloud") as cloud,
            patch("vp.lifecycle.attach_tunnel"),
        ):
            self.invoke("cpu --tunnel lab-secret --plan --account lab")
            self.assertEqual(cloud.call_args.args[0].label, "lab")
        self.assertEqual(config.resolve().label, "home")

    def test_first_init_and_repeat(self):
        with (
            patch("builtins.input", return_value="personal"),
            patch("vp.onboarding.run", return_value=0) as setup,
        ):
            self.invoke("init")
            self.invoke("init")
            self.assertTrue(setup.call_args.args[0].admin)
            self.assertEqual(self.logins, 1)
            self.assertEqual(setup.call_args.args[1].project, "one-project")
            self.invoke("init --plan")
            self.assertFalse(setup.call_args.args[0].admin)
            self.assertEqual(self.logins, 1)

    def test_restore_project_across_accounts_and_lifecycle(self):
        self.invoke("account add personal")
        self.invoke("project switch two-project")
        self.email = "second@example.org"
        self.invoke("account add work")
        self.assertEqual(config.resolve().project, "one-project")
        self.invoke("account switch personal")
        self.assertEqual(self.logins, 2)
        for command in (
            "cpu --bare --plan",
            "gpu --bare --duration 1h --plan",
            "status",
            "start cpu",
            "stop cpu",
            "release cpu",
            "save cpu",
            "doctor gcp",
            "init --plan",
            "image list",
            "nat list",
            "ssh cpu",
            "time",
            "cost",
            "restore list",
        ):

            def verify(parser, args, settings, *rest):
                self.assertEqual(settings.account, "first@example.org")
                self.assertEqual(os.environ["CLOUDSDK_CORE_PROJECT"], "two-project")
                self.assertEqual(
                    os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"], "two-project"
                )
                self.assertNotIn(
                    "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", os.environ
                )
                self.assertIn(str(settings.profile), accounts.sdk_prefix())
                path = Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
                self.assertEqual(
                    json.loads(path.read_text())["account"], settings.account
                )
                raise RuntimeError("test failure")

            with (
                self.subTest(command=command),
                patch("vp.onboarding.repository", return_value=Path.home()),
                patch("vp.cli._run_configured", side_effect=verify),
                self.assertRaisesRegex(RuntimeError, "test failure"),
            ):
                self.invoke(command)
            self.assertEqual(
                os.environ["GOOGLE_APPLICATION_CREDENTIALS"], "shared.json"
            )
            self.assertEqual(
                os.environ["CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"], "shared-user"
            )

    def test_failed_switch_leaves_selection_and_files_unchanged(self):
        self.invoke("account add personal")
        self.invoke("account add work")
        before = accounts.read()
        self.denied = True
        for cmd in (
            "account switch personal",
            "project switch other-project",
            "account add new",
        ):
            with self.assertRaises(ValueError):
                self.invoke(cmd)
            self.assertEqual(accounts.read(), before)
        self.assertEqual(len(list(accounts.root().glob("login-*"))), 2)
        self.invoke("account remove work")
        with self.assertRaises(config.ContextError):
            config.resolve()
        self.assertEqual(len(list(accounts.root().glob("login-*"))), 1)

    def test_isolation_and_ambiguous_projects(self):
        self.visible = "one-project\ntwo-project"
        with patch("builtins.input", return_value="2"):
            self.invoke("account add me")
        user = accounts.root().parent / "config.toml"
        user.write_text('[tunnel]\nproject="old-project"\nsecret="work"')
        self.assertIsNone(config.resolve().tunnel_secret)
        self.assertEqual(config.resolve().project, "two-project")
        with self.assertRaises(config.ContextError):
            config.resolve(gcp_project="other-project")
        (Path.home() / "vp.toml").write_text('[gcp]\naccount="other@example.org"')
        with self.assertRaises(config.ContextError):
            config.resolve(repository=Path.home())
        accounts.adc(config.resolve().profile, "two-project").write_text("{}")
        with self.assertRaises(config.ContextError):
            config.resolve()

    def test_alias_keeps_original_login_and_shared_shortcut(self):
        self.invoke("account add personal")
        settings = config.resolve()
        original = "Host cpu\n    HostName other-host\n"
        with (
            accounts.credentials(settings),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
            patch("shutil.which", return_value="/bin/gcloud"),
        ):
            block = ssh_config.alias(
                "vp-cpu-123-4",
                "42",
                short="cpu",
                project=settings.project,
                account=settings.account,
                zone="us-east4-a",
            )
            self.assertIn("Host cpu-personal-one-project\n", block)
            self.assertIn(f"CLOUDSDK_CONFIG={settings.profile}", block)
            merged = ssh_config.update(
                original,
                block,
                "cpu",
                project=settings.project,
                account=settings.account,
            )
            self.assertIn(original, merged)
            self.assertEqual(
                ssh_config.update(
                    merged,
                    "",
                    "cpu",
                    project=settings.project,
                    account=settings.account,
                ),
                original,
            )

    def test_discover_known_emails_before_login(self):
        shared = Path(os.environ["CLOUDSDK_CONFIG"])
        shared.mkdir()
        (shared / "credentials.db").touch()
        with (
            patch(
                "subprocess.check_output",
                return_value="other@example.org\nfirst@example.org\n",
            ),
            patch("builtins.input", return_value="2"),
        ):
            self.invoke("account add personal")
        self.assertEqual(config.resolve().account, self.email)

    def test_read_only_commands_leave_new_customer_untouched(self):
        with (
            patch("vp.config._context", return_value={}),
            patch("vp.onboarding.run"),
        ):
            for cmd in (
                "init --plan",
                "init --json",
                "init --batch",
                "doctor",
                "account list",
            ):
                self.invoke(cmd)
        self.assertFalse(accounts.root().exists())
        self.assertEqual(self.logins, 0)

    def test_wrong_credentials_cannot_replace_active_account(self):
        self.invoke("account add personal")
        self.email = "second@example.org"
        self.invoke("account add work")
        before = accounts.read()
        folder = accounts.directory(before["accounts"]["personal"])
        path = folder / "application_default_credentials.json"
        data = json.loads(path.read_text())
        data["account"] = self.email
        path.write_text(json.dumps(data))
        with self.assertRaises(config.ContextError):
            self.invoke("account switch personal")
        self.assertEqual(accounts.read(), before)

    def test_setup_reports_access_without_role_instructions(self):
        self.invoke("account add personal")
        with (
            patch("vp.onboarding.Cloud"),
            patch(
                "vp.onboarding.gcp_setup.initialize",
                return_value=[
                    {"name": "worker", "status": "error", "detail": "403", "fix": "IAM"}
                ],
            ),
            patch("vp.onboarding._network", return_value=[]),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.invoke("init"), 1)
            self.assertIn("owner", out.getvalue())
            self.assertNotIn("IAM", out.getvalue())
            self.assertNotIn("Worker access", out.getvalue())

    def test_existing_login_skips_registration_and_browser(self):
        with (
            patch.object(
                config,
                "_context",
                return_value={"account": self.email, "project": "one-project"},
            ),
            patch("builtins.input", return_value="yes") as ask,
            patch("vp.onboarding.run", return_value=0) as setup,
            redirect_stdout(io.StringIO()) as out,
        ):
            for command in ("init --owner", "init --worker", "init"):
                ask.reset_mock()
                self.invoke(command)
                ask.assert_called_once()
                self.assertIn("[y/N]", ask.call_args.args[0])
                self.assertEqual(setup.call_args.args[1].account, self.email)
                self.assertEqual(setup.call_args.args[1].project, "one-project")
            self.assertIn(self.email, out.getvalue())
            self.assertIn("one-project", out.getvalue())
        self.assertFalse(accounts.root().exists())
        self.assertEqual(self.logins, 0)

    def test_decline_existing_owner_changes_nothing(self):
        with (
            patch.object(
                config,
                "_context",
                return_value={"account": self.email, "project": "one-project"},
            ),
            patch("builtins.input", return_value=""),
            patch("vp.onboarding.run") as setup,
        ):
            self.invoke("init --owner")
            setup.assert_not_called()
        self.assertFalse(accounts.root().exists())

    def test_switch_during_init_cancels_before_setup(self):
        with (
            patch.object(
                config,
                "_context",
                side_effect=[
                    {"account": self.email, "project": p}
                    for p in ("one-project", "other-project")
                ],
            ),
            patch("vp.onboarding.run") as setup,
        ):
            self.assertEqual(self.invoke("init --owner"), 1)
            setup.assert_not_called()


@unittest.skipUnless(shutil.which("gcloud"), "requires the local Google CLI")
class RealSdkBootstrap(unittest.TestCase):
    def test_first_property_write_in_empty_private_directory(self):
        # No authentication or API calls. Exercise the same SDK property
        # writer that persists the active account after the browser returns.
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(
                os.environ,
                {
                    "HOME": home,
                    "CLOUDSDK_CONFIG": home + "/shared",
                    "CLOUDSDK_ACTIVE_CONFIG_NAME": "work",
                    "CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK": "true",
                    "CLOUDSDK_CORE_DISABLE_USAGE_REPORTING": "true",
                },
            ),
        ):
            folder = Path(home) / "new"
            folder.mkdir()
            accounts.sdk(
                folder,
                "config",
                "set",
                "core/disable_usage_reporting",
                "true",
                "--quiet",
            )
            self.assertTrue((folder / "configurations/config_default").is_file())
            self.assertFalse((Path(home) / "shared").exists())
            self.assertEqual(os.environ["CLOUDSDK_ACTIVE_CONFIG_NAME"], "work")


class ShortcutMigration(unittest.TestCase):
    def test_temporary_ssh_does_not_repoint_the_default(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {}, clear=True),
            patch.object(ssh_config, "_verify"),
            patch("shutil.which", return_value="/bin/gcloud"),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
        ):
            path = Path(tmp) / ".ssh/config"
            ssh_config.sync(
                "cpu",
                "vp-cpu-111-22",
                "1",
                project="first-project",
                account="old@example.org",
                zone="us-west4-a",
            )
            original = path.read_text()
            settings = config.Settings(
                label="lab", account="new@example.org", project="lab-project"
            )
            with accounts.credentials(settings, temporary=True):
                ssh_config.sync(
                    "cpu",
                    "vp-cpu-333-44",
                    "2",
                    project=settings.project,
                    account=settings.account,
                    zone="us-west4-a",
                )
                self.assertIn(
                    "Host " + accounts.ssh_name("cpu") + "\n", path.read_text()
                )
            self.assertIn(original, path.read_text())
            self.assertEqual(accounts.invocation_label.get(), "")
            self.assertEqual(accounts.ssh_name("cpu"), "cpu")

    def test_active_shared_profile_has_qualified_ssh_route(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = config.Settings(label="work", project="lab-project", account="me@example.org")
            with accounts.credentials(settings):
                self.assertEqual(accounts.ssh_name("gpu"), "gpu-work-lab-project")
                self.assertIn("CLOUDSDK_ACTIVE_CONFIG_NAME=work", accounts.sdk_prefix())

    def test_multiple_workers_keep_distinct_routes_and_release_exactly_one(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {}, clear=True),
            patch.object(ssh_config, "_verify") as verified,
            patch("shutil.which", return_value="/bin/gcloud"),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
        ):
            scope = {"project": "lab-project", "account": "me@example.org", "zone": "us-east1-c"}
            settings = config.Settings(label="work", profile=accounts.root() / "login-work",
                                       **{k: scope[k] for k in ("project", "account")})
            path = Path(tmp) / ".ssh/config"
            one, two, three = "vp-gpu-1-2", "vp-gpu-3-4", "vp-gpu-5-6"
            with accounts.credentials(settings):
                first = ssh_config.sync("gpu", one, "11", **scope)
                second = ssh_config.sync("gpu", two, "22", **scope, live=lambda: {one, two})
                self.assertNotEqual(first, second)
                self.assertEqual(verified.call_args.args[0][-1], second)
                self.assertIn(f"Host {first}\n", path.read_text())
                self.assertIn(f"Host {second} gpu\n", path.read_text())
                self.assertEqual(ssh_config.sync("gpu", one, "11", **scope,
                                                 live=lambda: {one, two}), first)
                self.assertEqual(path.read_text().count("HostName compute.11"), 1)
                ssh_config.sync("gpu", released=one, **scope)
                self.assertNotIn(one, path.read_text())
                self.assertIn(f"Host {second} gpu\n", path.read_text())
                # A preempted worker is cleaned up only from the observed scope.
                third = ssh_config.sync("gpu", three, "33", **scope, live=lambda: {three})
                self.assertNotIn(two, path.read_text())
                self.assertEqual(third, first)
            self.assertIn(three, path.read_text())

    def test_legacy_migration_and_switch(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {}, clear=True),
            patch.object(ssh_config, "_verify"),
        ):
            path = Path(tmp) / ".ssh/config"
            path.parent.mkdir()
            other = (
                "Host dev work\n    HostName other\nHost *\n    ServerAliveInterval 5\n"
            )
            old = {
                "project": "old-project",
                "account": "old@example.org",
                "zone": "us-west4-a",
            }
            new = dict(old, project="new-project", account="new@example.org")
            with (
                patch("shutil.which", return_value="/bin/gcloud"),
                patch(
                    "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
                ),
            ):
                block = ssh_config.alias("vp-cpu-123-45", "1", short="cpu", **old)
                path.write_text(block + other)
                ssh_config.sync("cpu", "vp-cpu-456-78", "2", **new)
                for kind in ("cpu", "gpu"):
                    for label, scope in (("personal", new), ("work", old)):
                        settings = config.Settings(
                            label=label,
                            profile=accounts.root() / ("login-" + label),
                            project=scope["project"],
                            account=scope["account"],
                        )
                        with accounts.credentials(settings):
                            ssh_config.sync(
                                kind, f"vp-{kind}-789-10", "3", **scope
                            )
            state = {
                "accounts": {
                    "personal": dict(new, email=new["account"]),
                    "work": dict(old, email=old["account"]),
                }
            }
            for label in ("work", "personal", "work"):
                ssh_config.select_routes(dict(state, active=label))
                for kind in ("cpu", "gpu"):
                    page = subprocess.check_output(
                        ["ssh", "-G", "-F", path, kind],
                        text=True,
                        stderr=subprocess.DEVNULL,
                    )
                    self.assertIn(
                        "--account=" + state["accounts"][label]["account"], page
                    )
                    self.assertIn(
                        "--project=" + state["accounts"][label]["project"], page
                    )
            self.assertIn("vp-cpu-123-45", path.read_text())
            self.assertTrue(path.read_text().endswith(other))
