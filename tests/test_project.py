"""No cloud access. Exercise the setup and image selection boundaries."""

import contextlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import project as p
from vp.cloud import ApiError
from vp.leases import insert_body, verify

CLOUD_PROJECT = "lab-project"
SERVICE_ACCOUNT = "worker@example.org"
FAMILY = "vp-demo-cpu"
READY = {
    "family": FAMILY,
    "name": FAMILY + "-" + "a" * 16,
    "status": "READY",
    "selfLink": "image",
    "labels": {"managed-by": "vp", "verified": "yes"},
}
SOURCE = {"id": "1234", "selfLink": "ubuntu"}
STORE = {
    "name": "my-bucket",
    "projectNumber": "456",
    "location": "US",
    "iamConfiguration": {
        "publicAccessPrevention": "enforced",
        "uniformBucketLevelAccess": {"enabled": True},
    },
}


class ProjectTests(unittest.TestCase):
    def test_readable_foreign_recovery_bucket(self):
        cloud = Mock(service_account=None)
        cloud.call.side_effect = [STORE, {"projectNumber": "999"}]
        with self.assertRaisesRegex(ValueError, "foreign bucket"):
            p.check_recovery_bucket(cloud, STORE["name"])

    def test_worker_cannot_create_recovery_objects(self):
        cloud = Mock()
        cloud.call.side_effect = [STORE, {"permissions": ["storage.buckets.get"]}]
        with (
            patch.object(p.metadata, "worker_project_number", return_value="456"),
            self.assertRaisesRegex(RuntimeError, "storage.objects.create"),
        ):
            p.check_recovery_bucket(cloud, STORE["name"], worker=True)

    def test_rejects_ambiguous_bucket_references_before_lookup(self):
        cloud = Mock()
        for value in (
            None,
            3,
            "ab",
            "gs://private",
            "path/to/bucket",
            "another?project=x",
            "x" * 64,
        ):
            self.assertFalse(p.valid_bucket_name(value))
            with self.assertRaises(ValueError):
                p.bucket(cloud, value)
        cloud.call.assert_not_called()
        self.assertTrue(p.valid_bucket_name("private-abc_123"))
        with self.assertRaises(ValueError):
            p.verify_bucket("my-bucket", dict(STORE, projectNumber=None), None)

    def test_missing_bucket_is_created_and_rechecked(self):
        c = Mock(project=CLOUD_PROJECT)
        c.call.side_effect = [{"projectNumber": "456"}, None, {}, STORE]
        self.assertEqual(p.bucket(c, "my-bucket"), STORE)
        url, method, body = c.call.call_args_list[2].args
        self.assertIn("?project=" + CLOUD_PROJECT, url)
        self.assertEqual(method, "POST")
        self.assertEqual(body["iamConfiguration"], STORE["iamConfiguration"])
        self.assertEqual(body["softDeletePolicy"]["retentionDurationSeconds"], "604800")
        c.call.assert_called_with(p.STORAGE + "/my-bucket")

    def test_existing_bucket_never_mutated(self):
        for info in (
            STORE,
            {**STORE, "projectNumber": "987"},
            {**STORE, "iamConfiguration": {}},
            {
                **STORE,
                "iamConfiguration": {
                    **STORE["iamConfiguration"],
                    "publicAccessPrevention": "inherited",
                },
            },
        ):
            c = Mock(project=CLOUD_PROJECT)
            c.call.side_effect = [{"projectNumber": "456"}, info]
            with (
                self.subTest(info=info),
                (
                    contextlib.nullcontext()
                    if info == STORE
                    else self.assertRaises(ValueError)
                ),
            ):
                p.bucket(c, "my-bucket")
            self.assertEqual(c.call.call_count, 2)

    def test_access_denied_is_not_a_missing_bucket(self):
        c = Mock(project=CLOUD_PROJECT)
        c.call.side_effect = [{"projectNumber": "456"}, ApiError(403, "no access")]
        with self.assertRaises(ApiError):
            p.bucket(c, "my-bucket")
        self.assertEqual(c.call.call_count, 2)

    def test_only_published_image_is_selected(self):
        c = Mock(project=CLOUD_PROJECT)
        for info in (
            None,
            {**READY, "deprecated": {"state": "DEPRECATED"}},
            {**READY, "family": "other"},
            {**READY, "status": "PENDING"},
            {**READY, "labels": {"managed-by": "vp", "verified": "no"}},
            {**READY, "labels": {"verified": "yes"}},
        ):
            c.call.return_value = {
                "items": [dict(info, creationTimestamp="1")] if info else []
            }
            self.assertIsNone(p.selected(c, "demo"))
        c.call.return_value = {"items": [dict(READY, creationTimestamp="1")]}
        self.assertEqual(p.selected(c, "demo"), "image")
        self.assertEqual(
            insert_body(
                p.Request("cpu", "SPOT", 3600, image="image"),
                "one",
                "lease",
                "a",
                "b",
                owner="a" * 32,
                service_account=SERVICE_ACCOUNT,
            )["disks"][0]["initializeParams"]["sourceImage"],
            "image",
        )

    def test_automatic_selection_uses_build_inputs(self):
        c = Mock(project=CLOUD_PROJECT)
        manifests = {path: b"original" for path in p.MANIFESTS}
        c.call.return_value = SOURCE
        name, _, _ = p.image_spec(c, "demo", manifests)
        image = {**READY, "name": name, "creationTimestamp": "today"}
        for changed in (None, *p.MANIFESTS):
            with self.subTest(changed=changed):
                files = dict(manifests)
                if changed:
                    files[changed] = b"changed"
                c.call.side_effect = [SOURCE, {"items": [image]}]
                result = p.selection(c, "demo", files, "abc")
                self.assertEqual(result["expected"] == name, changed is None)
                self.assertEqual(result["link"], None if changed else "image")
                self.assertEqual(result["revision"], "abc")
        for info in (None, {**image, "labels": {**image["labels"], "verified": "no"}}):
            c.call.side_effect = [SOURCE, {"items": [info] if info else []}]
            result = p.selection(c, "demo", manifests, "def")
            self.assertEqual((result["match"], result["revision"]), ("fallback", "def"))

    def test_manifest_order_preserves_digest_and_excludes_other_files(self):
        cloud = Mock(call=Mock(return_value=SOURCE))
        manifests = {path: path.encode() for path in p.MANIFESTS}
        reordered = dict(reversed(list(manifests.items())))
        reordered[".env"] = b"private"
        name, _, files = p.image_spec(cloud, "demo", reordered)
        self.assertEqual(name, p.image_spec(cloud, "demo", manifests)[0])
        self.assertEqual(set(files), {*p.RECIPE, *p.MANIFESTS})
        self.assertEqual(
            p.RECIPE,
            (
                "build_image.sh",
                "claim_image.sh",
                "install_uv.sh",
                "build_tools.sh",
                "check_image.sh",
            ),
        )
        for script in p.RECIPE:
            with self.subTest(script=script):
                self.assertNotEqual(
                    p.runtime_key(SOURCE, files),
                    p.runtime_key(SOURCE, {**files, script: b"changed"}),
                )
                subprocess.run(["bash", "-n", p.SCRIPTS / script], check=True)

    def test_seed_allows_locked_source_builds_and_caches_build_requirements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "pyproject.toml").write_text(
                '[build-system]\nrequires=["setuptools>=75", "wheel"]\n'
            )
            uv = root / "uv"
            uv.write_text('#!/bin/bash\necho "$*" >> commands\n')
            uv.chmod(0o700)
            seed = root / "seed"
            subprocess.run(
                ["bash", p.SCRIPTS / "check_image.sh", "seed", seed],
                cwd=root,
                check=True,
            )
            self.assertEqual(
                (root / "commands").read_text().splitlines(),
                [
                    "python install --no-bin",
                    "sync --locked --no-install-project --quiet",
                    f"pip install --python {seed}/check/bin/python --target {seed}/check/build-check -- setuptools>=75 wheel",
                ],
            )

    def test_locked_source_prerequisites(self):
        for name, source, expected in (
            ("demo", 'registry = "https://pypi.org/simple"', []),
            ("viper-provenance", 'url = "https://github.com/example/viper.whl"', []),
            (
                "demo",
                'git = "https://github.com/example/demo.git#abc"',
                ["git", "build-essential"],
            ),
            (
                "viper-provenance",
                'url = "https://github.com/pvd232/viper/archive/abc.tar.gz"',
                ["git", "build-essential", "clang", "elan", "zstd"],
            ),
            (
                "viper-provenance",
                'git = "https://github.com/pvd232/viper.git#abc"',
                ["git", "build-essential", "clang", "elan", "zstd"],
            ),
        ):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "uv.lock").write_text(
                    f'[[package]]\nname = "{name}"\nsource = {{ {source} }}\n'
                )
                (root / "python3").symlink_to(sys.executable)
                sudo = root / "sudo"
                sudo.write_text('#!/bin/bash\necho "$*" >> commands\n')
                sudo.chmod(0o700)
                subprocess.run(
                    ["/bin/bash", p.SCRIPTS / "build_tools.sh"],
                    cwd=root,
                    env={"PATH": str(root)},
                    check=True,
                )
                commands = root / "commands"
                if expected:
                    self.assertEqual(
                        commands.read_text()
                        .splitlines()[-1]
                        .split("--no-install-recommends ")[1]
                        .split(),
                        expected,
                    )
                else:
                    self.assertFalse(commands.exists())

    def test_uv_verification_failure_stops_before_extraction(self):
        # Stub network and checksum commands, and mark any attempt to use the archive.
        command = """
            curl() { return 0; }
            sha256sum() { cat >/dev/null; return 7; }
            tar() { touch extracted; }
            install() { touch installed; }
            source "$1" "$2"
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    command,
                    "verify",
                    p.SCRIPTS / "install_uv.sh",
                    root / "uv",
                ],
                cwd=root,
                check=False,
            )
            self.assertEqual(result.returncode, 7)
            self.assertEqual(list(root.iterdir()), [])

    def test_ssh_route_scopes_account_and_project(self):
        cloud = Mock(project=CLOUD_PROJECT, account="owner@example.org")
        ssh, flags = p.ssh_route(cloud, {"name": "worker", "zone": "us-west1-a"})
        self.assertIn("--project=lab-project", ssh)
        self.assertIn("--account=owner@example.org", ssh)
        self.assertIn("--tunnel-through-iap", ssh)
        self.assertIn("-a", flags)

    def test_target_lifetime_and_identity(self):
        req = p.Request("cpu", "STANDARD", 1800, image=p.DEBIAN, build_source="ubuntu")
        vm = insert_body(
            req,
            "vp-cpu-123-4",
            "f" * 32,
            "zone",
            "subnet",
            owner="a" * 32,
            service_account=SERVICE_ACCOUNT,
        )
        self.assertNotIn("serviceAccounts", vm)
        self.assertIn("vp-ssh", vm["tags"]["items"])
        boot, target = vm["disks"]
        self.assertEqual(boot["initializeParams"]["sourceImage"], p.DEBIAN)
        self.assertTrue(target["autoDelete"])
        self.assertFalse(target["boot"])
        self.assertEqual(target["initializeParams"]["sourceImage"], "ubuntu")
        vm["id"] = "1"
        boot["source"] = "a"
        target["source"] = "a-target"
        record = {
            "project": CLOUD_PROJECT,
            "lease": "f" * 32,
            "owner": "a" * 32,
            "name": "vp-cpu-123-4",
            "build_source": "ubuntu",
            "id": "1",
            "disk_id": "2",
        }
        disk = {"name": "vp-cpu-123-4", "id": "2", "selfLink": "a"}
        verify(record, vm, disk, project=CLOUD_PROJECT, owner="a" * 32)
        target["source"] = "someone-else"
        with self.assertRaises(RuntimeError):
            verify(record, vm, disk, project=CLOUD_PROJECT, owner="a" * 32)

    @patch.object(p, "machine")
    @patch.object(p, "create")
    def test_idempotency_and_manifest_change(self, create, machine):
        c = Mock(project=CLOUD_PROJECT)
        paths = []
        for content in [b"abc", b"abc", b"def"]:
            manifests = {**dict.fromkeys(p.MANIFESTS, b"3.14"), "uv.lock": content}
            name, _, files = p.image_spec(
                Mock(call=Mock(return_value=SOURCE)), "demo", manifests
            )
            labels = dict(
                READY["labels"], runtime=p.runtime_key(SOURCE, files), revision="a" * 40
            )
            c.call.side_effect = [SOURCE, dict(READY, name=name, labels=labels)]
            p.build(c, "demo", manifests, "b" * 40, "us-west4")
            paths.append(c.call.call_args.args[0])
        self.assertEqual(paths[0], paths[1])
        self.assertNotEqual(paths[0], paths[2])
        create.assert_not_called()
        machine.assert_not_called()

    @patch.object(p, "machine")
    @patch.object(p, "run_remote", side_effect=RuntimeError("failed"))
    @patch.object(p, "operation")
    def test_failed_smoke_never_publishes(self, operation, run, machine):
        c = Mock(project=CLOUD_PROJECT)
        manifests = dict.fromkeys(p.MANIFESTS, b"3.14")
        name, _, _ = p.image_spec(
            Mock(call=Mock(return_value=SOURCE)), "demo", manifests
        )
        c.call.side_effect = [
            SOURCE,
            {**READY, "name": name, "labels": {**READY["labels"], "verified": "no"}},
        ]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            p.build(c, "demo", manifests, "a" * 40, "us-west4")
        operation.assert_not_called()

    @patch.object(p, "plan", return_value={})
    @patch.object(p, "admit", return_value={"name": "test", "zone": "us-west4-a"})
    @patch.object(p, "release")
    @patch.object(p.subprocess, "run", return_value=Mock(returncode=0))
    def test_release_on_build_failure(self, run, release, admit, plan):
        c = Mock(project=CLOUD_PROJECT)
        c.settings.nat = "existing"
        with self.assertRaises(ValueError), p.machine(c, "us-west4", base="ubuntu"):
            raise ValueError("failed")
        release.assert_called_once_with(c, "test")
        self.assertEqual(admit.call_args.args[1].nat, "existing")

    def test_only_builder_and_image_test_omit_identity(self):
        for req, attached in [
            (p.Request("cpu", "STANDARD", 1800, image="image", test_image=True), False),
            (p.Request("cpu", "SPOT", 3600, image="image"), True),
            (p.Request("gpu", "SPOT", 3600), True),
        ]:
            vm = insert_body(
                req,
                "vp-cpu-123-4",
                "lease",
                "zone",
                "subnet",
                owner="a" * 32,
                service_account=SERVICE_ACCOUNT,
            )
            self.assertEqual("serviceAccounts" in vm, attached)

    def test_invalid_alias_cannot_select_another_resource(self):
        c = Mock(project=CLOUD_PROJECT)
        with self.assertRaises(ValueError):
            p.selected(c, "../other")
        with self.assertRaises(ValueError):
            p.selected(c, "demo", name="family/other")
        with self.assertRaises(ValueError):
            p.image_spec(c, "demo", {"pyproject.toml": b""})
        c.call.assert_not_called()
