"""Offline checks for optional VIPER storage and worker diagnostics."""

import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from dgcloud import environment, metadata, project, viper_setup
from dgcloud.cloud import ApiError

CONFIG = """# keep this comment
[storage]
destination = "viper://team/my_workspace"
[viper_cloud]
provider = "gcs"
bucket = "existing-store"
prefix = "nested/artifacts"
"""


class Cloud:
    """In-memory bucket with separate operator and worker credentials."""

    project = "sample-project"
    account = "operator"
    service_account = "worker"

    def __init__(self):
        self.calls = []
        self.info = None
        self.permissions = []

    def call(self, path, method="GET", body=None, *, missing=False):
        self.calls.append((method, path))
        if path == f"{project.STORAGE}?project={self.project}" and method == "POST":
            self.info = dict(body, projectNumber="42")
            return self.info
        if method != "GET":
            raise AssertionError(path)
        if (
            path
            == "https://cloudresourcemanager.googleapis.com/v1/projects/sample-project"
        ):
            return {"projectNumber": "42"}
        if "/iam/testPermissions?" in path:
            return {"permissions": self.permissions}
        if "/iam?" in path:
            return {
                "bindings": [
                    {
                        "members": ["serviceAccount:worker"],
                        "role": "roles/storage.objectAdmin",
                    }
                ]
            }
        if path.startswith(project.STORAGE + "/") and (missing or self.info):
            return self.info
        raise AssertionError(path)


class SetupTests(unittest.TestCase):
    """Exercise plans, exclusive creation, safety checks and access evidence."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "123 New-Repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.path = self.repo / "viper.toml"
        self.cloud = Cloud()

    def check_rows(self, rows):
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(set(row), {"name", "status", "detail", "fix"})
            self.assertIn(row["status"], ("ok", "warning", "error"))
        return {row["name"]: row for row in rows}

    def test_absent_optional_and_read_only_plan(self):
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER config"]["status"], "ok")
        self.assertFalse(self.cloud.calls)
        rows = self.check_rows(viper_setup.initialize(self.repo, self.cloud))
        self.assertIn("Would create", rows["VIPER bucket"]["detail"])
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))
        self.assertFalse(self.path.exists())

    def test_apply_then_repeat(self):
        with redirect_stdout(StringIO()) as output:
            rows = self.check_rows(
                viper_setup.initialize(self.repo, self.cloud, apply=True)
            )
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(rows["VIPER bucket"]["status"], "ok")
        config = tomllib.loads(self.path.read_text())
        self.assertEqual(config["viper_cloud"]["bucket"], self.cloud.info["name"])
        self.assertEqual(
            config["storage"]["destination"], "viper://sample_project/repo_123_new_repo"
        )
        self.assertFalse(config["storage"]["offload"])
        project.verify_bucket(self.cloud.info["name"], self.cloud.info, "42")
        self.cloud.calls.clear()
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))

    def test_authoritative_config_and_caller_separation(self):
        self.path.write_text(CONFIG)
        rows = self.check_rows(
            viper_setup.initialize(self.repo, self.cloud, apply=True)
        )
        self.assertEqual(self.path.read_text(), CONFIG)
        self.assertEqual(self.cloud.info["name"], "existing-store")
        self.assertIn("nested/artifacts", rows["VIPER config"]["detail"])
        self.assertIn("team/my_workspace", rows["VIPER config"]["detail"])
        self.assertEqual(rows["VIPER worker"]["status"], "warning")
        self.assertIn("objectAdmin", rows["VIPER worker"]["detail"])
        self.assertFalse(any("testPermissions" in path for _, path in self.cloud.calls))
        self.assertEqual(rows["VIPER recovery"]["status"], "warning")

    def _as_worker(self):
        self.cloud.account = self.cloud.service_account
        values = {
            "instance/service-accounts/default/email": self.cloud.account,
            "project/project-id": self.cloud.project,
            "project/numeric-project-id": "42",
        }
        self.enterContext(
            patch.object(
                metadata, "read", side_effect=lambda path: (values[path], None)
            )
        )
        return values

    def test_worker_permission_check_without_object_io(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        self.cloud.calls.clear()
        self._as_worker()
        self.cloud.permissions = ["storage.buckets.get", "storage.objects.get"]
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER worker"]["status"], "error")
        self.assertIn("storage.objects.create", rows["VIPER worker"]["detail"])
        self.cloud.permissions.append("storage.objects.create")
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER worker"]["status"], "error")
        self.assertEqual(rows["VIPER worker"]["detail"], "Missing storage.objects.list")
        self.cloud.permissions.append("storage.objects.list")
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertFalse(any("resourcemanager" in path for _, path in self.cloud.calls))
        query = parse_qs(urlparse(self.cloud.calls[-1][1]).query)
        self.assertCountEqual(query["permissions"], self.cloud.permissions)
        self.assertEqual(rows["VIPER worker"]["status"], "ok")
        self.assertEqual(rows["VIPER recovery"]["status"], "warning")
        self.assertTrue(
            all(
                method == "GET" and "/o/" not in path
                for method, path in self.cloud.calls
            )
        )

    def test_invalid_or_local_config_stays_intact(self):
        for source in (
            "[",
            CONFIG.replace("gcs", "s3"),
            CONFIG.replace("existing-store", "../bad"),
            CONFIG.replace("nested/artifacts", "../unsafe"),
            '[storage]\ndestination="local"',
        ):
            with self.subTest(source=source):
                self.path.write_text(source)
                rows = self.check_rows(
                    viper_setup.initialize(self.repo, self.cloud, apply=True)
                )
                self.assertIn(rows["VIPER config"]["status"], ("warning", "error"))
                self.assertEqual(self.path.read_text(), source)
                self.assertFalse(self.cloud.calls)

    def test_worker_rejects_unrelated_or_invalid_metadata(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        values = self._as_worker()
        for key, value in (
            ("instance/service-accounts/default/email", "other"),
            ("project/project-id", "unrelated-project"),
            ("project/numeric-project-id", "invalid"),
        ):
            with self.subTest(key=key), patch.dict(values, {key: value}):
                self.cloud.calls.clear()
                rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
                self.assertEqual(rows["VIPER project"]["status"], "error")
                self.assertNotIn("VIPER worker", rows)
                self.assertNotIn("VIPER bucket", rows)
                self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))
        values["project/numeric-project-id"] = "99"
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER bucket"]["status"], "error")

    def test_project_denial_does_not_implicate_the_bucket(self):
        self.path.write_text(CONFIG)
        for apply in (True, False):
            for worker in (True, False):
                self.cloud.account = (
                    self.cloud.service_account if worker else "operator"
                )
                denial = ApiError(403, "access denied")
                replies = [] if apply else [{"projectNumber": "42"}]
                if not worker:
                    replies.append(denial)
                with (
                    self.subTest(apply=apply, worker=worker),
                    patch.object(
                        metadata, "read", side_effect=TimeoutError("timed out")
                    ),
                    patch.object(self.cloud, "call", side_effect=replies),
                ):
                    rows = self.check_rows(
                        viper_setup.initialize(self.repo, self.cloud, apply=apply)
                    )
                    finding = rows["VIPER project"]
                    self.assertEqual(finding["status"], "error")
                    self.assertIn(
                        "VM metadata" if worker else "Resource Manager",
                        finding["detail"],
                    )
                    self.assertNotIn("VIPER bucket", rows)

    def test_foreign_bucket_blocks_config(self):
        self.cloud.info = {"projectNumber": "99", "name": "foreign"}
        for apply in (False, True):
            rows = self.check_rows(
                viper_setup.initialize(self.repo, self.cloud, apply=apply)
            )
            self.assertEqual(rows["VIPER bucket"]["status"], "error")
            self.assertFalse(self.path.exists())

    def test_concurrent_file_wins(self):
        with patch.object(
            project, "bucket", side_effect=lambda *_: self.path.write_text(CONFIG)
        ):
            rows = self.check_rows(
                viper_setup.initialize(self.repo, self.cloud, apply=True)
            )
        self.assertEqual(rows["VIPER config"]["status"], "error")
        self.assertEqual(self.path.read_text(), CONFIG)

    def test_dangling_symlink_is_preserved(self):
        target = self.repo / "elsewhere"
        self.path.symlink_to(target)
        rows = self.check_rows(
            viper_setup.initialize(self.repo, self.cloud, apply=True)
        )
        self.assertEqual(rows["VIPER config"]["status"], "error")
        self.assertFalse(target.exists())
        self.assertFalse(self.cloud.calls)

    def test_private_policy_required_even_in_preview(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        self.cloud.info["iamConfiguration"]["publicAccessPrevention"] = "inherited"
        self.cloud.calls.clear()
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER bucket"]["status"], "error")
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))

    def test_iam_unavailable_leaves_access_unverified(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        with patch.object(
            self.cloud,
            "call",
            side_effect=[
                self.cloud.info,
                {"projectNumber": "42"},
                RuntimeError("denied"),
            ],
        ):
            rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER worker"]["status"], "warning")
        self.assertEqual(rows["VIPER bucket"]["status"], "ok")

    def test_committed_recovery_settings_and_edited_checkout(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        self.cloud.calls.clear()
        with patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, CONFIG.encode()),
        ) as git:
            rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
            self.assertIn("matches HEAD", rows["VIPER recovery"]["detail"])
            self.assertIn("vp save --plan", rows["VIPER recovery"]["fix"])
            self.assertEqual(git.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertIn("--no-replace-objects", git.call_args.args[0])
            self.path.write_text(CONFIG.replace("nested/artifacts", "updated"))
            rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
            self.assertIn("Commit", rows["VIPER recovery"]["fix"])
            self.assertIn("updated", rows["VIPER config"]["detail"])
            self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))

    def test_committed_bucket_denied_uses_active_project_without_rewriting(self):
        self.path.write_text(CONFIG)
        from dgcloud import buckets

        active = buckets.default(self.cloud)
        info = {
            "name": active,
            "projectNumber": "42",
            "iamConfiguration": {
                "uniformBucketLevelAccess": {"enabled": True},
                "publicAccessPrevention": "enforced",
            },
        }
        with (
            patch.object(viper_setup, "_head_config", return_value=CONFIG.encode()),
            patch.object(
                self.cloud,
                "call",
                side_effect=[
                    ApiError(403, "denied"),
                    info,
                    {"projectNumber": "42"},
                    {},
                ],
            ),
        ):
            rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertIn(active, rows["VIPER config"]["detail"])
        self.assertEqual(rows["VIPER bucket"]["status"], "ok")
        self.assertEqual(self.path.read_text(), CONFIG)

    def test_only_explicit_apply_can_create_storage(self):
        for value in (False, None, "false", 1):
            with self.subTest(value=value):
                rows = self.check_rows(
                    viper_setup.initialize(self.repo, self.cloud, apply=value)
                )
                self.assertIn("vp init --viper", rows["VIPER bucket"]["fix"])
                self.assertFalse(self.path.exists())
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))

    def test_existing_missing_bucket_stays_read_only_in_doctor(self):
        self.path.write_text(CONFIG)
        rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertIn("Missing", rows["VIPER bucket"]["detail"])
        self.assertIn("vp init --viper", rows["VIPER bucket"]["fix"])
        self.assertEqual(self.path.read_text(), CONFIG)
        self.assertTrue(all(method == "GET" for method, _ in self.cloud.calls))

    def test_invalid_configuration_cannot_direct_bucket_calls(self):
        for source in (
            CONFIG.replace("nested/artifacts", "nested//artifacts"),
            CONFIG.replace("nested/artifacts", "nested/./artifacts"),
            CONFIG.replace('"existing-store"', "42"),
            CONFIG.replace('"viper://team/my_workspace"', "false"),
            "storage = false",
        ):
            with self.subTest(source=source):
                self.path.write_text(source)
                with self.assertRaises((TypeError, ValueError)):
                    environment.viper_settings(tomllib.loads(source))
                rows = self.check_rows(
                    viper_setup.initialize(self.repo, self.cloud, apply=True)
                )
                self.assertEqual(rows["VIPER config"]["status"], "error")
                self.assertFalse(self.cloud.calls)

    def test_conditional_operator_policy_cannot_establish_worker_access(self):
        self.path.write_text(CONFIG)
        viper_setup.initialize(self.repo, self.cloud, apply=True)
        policy = {
            "bindings": [
                {
                    "members": ["serviceAccount:worker"],
                    "role": "roles/storage.admin",
                    "condition": {},
                },
                {
                    "members": ["serviceAccount:other"],
                    "role": "roles/storage.objectAdmin",
                },
            ]
        }
        with patch.object(
            self.cloud,
            "call",
            side_effect=[
                self.cloud.info,
                {"projectNumber": "42"},
                policy,
            ],
        ):
            rows = self.check_rows(viper_setup.inspect(self.repo, self.cloud))
        self.assertEqual(rows["VIPER worker"]["status"], "warning")
        self.assertNotIn("roles/", rows["VIPER worker"]["detail"])
        self.assertIn("vp doctor viper", rows["VIPER worker"]["fix"])

    def test_opt_in_requires_a_repository(self):
        (self.repo / ".git").rmdir()
        rows = self.check_rows(
            viper_setup.initialize(self.repo, self.cloud, apply=True)
        )
        self.assertEqual(rows["VIPER config"]["status"], "error")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.cloud.calls)

    def test_removed_file_cannot_silently_redirect_existing_checkout(self):
        with patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, CONFIG.encode()),
        ):
            for rows in (
                viper_setup.inspect(self.repo, self.cloud),
                viper_setup.initialize(self.repo, self.cloud, apply=True),
            ):
                result = self.check_rows(rows)["VIPER config"]
                self.assertEqual(result["status"], "warning")
                self.assertIn("git show HEAD:viper.toml", result["fix"])
        self.assertFalse(self.cloud.calls)
        self.assertFalse(self.path.exists())
