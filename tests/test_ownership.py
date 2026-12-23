"""Keep worker selection, leases and deletion local to one launch principal."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tests.test_vp import CPU, GATEWAY, GPU, Simulated, placement
from vp import leases, lifecycle, metadata, network
from vp.ownership import owner_id


class Ownership(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(directory.name)))
        self.enterContext(patch.object(network, "ensure", return_value=GATEWAY))
        self.alice = Simulated()
        self.bob = Simulated()
        self.bob.account = "bob@example.invalid"

    def launch(self, cloud, request=CPU):
        zone = "us-east4-a" if cloud is self.alice else "us-east4-b"
        record = leases.admit(
            cloud,
            request,
            {
                "project": cloud.project,
                "ranked": [placement(zone)],
                "repository_id": "d" * 32,
            },
        )
        cloud.vm.update(zone=zone, status="RUNNING")
        return record

    def test_owner_scope(self):
        # Even a name collision in different zones must leave both leases usable.
        with (
            patch.object(leases.secrets, "randbits", return_value=11),
            patch.object(leases.time, "time", return_value=10000),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first, second = pool.map(self.launch, [self.alice, self.bob])
        self.assertEqual(first["name"], second["name"])
        self.assertNotEqual(first["owner"], second["owner"])
        rows = [self.alice.vm, self.bob.vm]
        with patch.object(lifecycle, "instances", return_value=rows):
            for cloud, record in ((self.alice, first), (self.bob, second)):
                vm = lifecycle.select(cloud, "cpu")
                self.assertEqual(vm["id"], cloud.vm["id"])
                self.assertEqual(vm["zone"], cloud.vm["zone"])
                self.assertEqual(
                    vm["metadata"]["items"],
                    [{"key": "vp-owner", "value": record["owner"]}],
                )
                self.assertEqual(vm["labels"]["vp-owner"], record["owner"])
                self.assertEqual(lifecycle.local(cloud, vm), record)
        leases.release(self.alice, first["name"])
        self.assertEqual(self.alice.removals, 1)
        self.assertEqual(lifecycle.local(self.bob, self.bob.vm), second)
        self.assertEqual(self.bob.removals, 0)

    def test_project_and_account_determine_scope(self):
        original = owner_id(self.alice)
        self.alice.account = self.alice.account.upper()
        self.assertEqual(owner_id(self.alice), original)
        self.alice.project = "another-project"
        self.assertNotEqual(owner_id(self.alice), original)
        self.alice.account = ""
        with self.assertRaisesRegex(ValueError, "account"):
            owner_id(self.alice)

    def test_reject_foreign(self):
        record = self.launch(self.alice)
        name = record["name"]
        rows = [self.alice.vm]
        foreign = leases.path_for(name, owner_id(self.bob))
        foreign.parent.mkdir()
        foreign.write_text(json.dumps(record))
        with (
            patch.object(lifecycle, "instances", return_value=rows),
            patch.object(lifecycle, "connect") as connect,
            patch.object(lifecycle, "save_one") as save,
            patch.object(self.bob, "call") as call,
        ):
            self.assertEqual(lifecycle.inventory(self.bob), [])
            with self.assertRaisesRegex(RuntimeError, "No matching"):
                lifecycle.refresh(self.bob, "cpu", name)
            with self.assertRaisesRegex(ValueError, "No matching"):
                lifecycle.save([name], cloud=self.bob)
            for action in ("stop", "start", "release"):
                for target in ("cpu", name):
                    with (
                        self.subTest(action=action, target=target),
                        self.assertRaises(RuntimeError),
                    ):
                        lifecycle.manage(self.bob, action, target)
            with self.assertRaisesRegex(RuntimeError, "Wrong lease"):
                lifecycle.manage(self.bob, "release", name, no_save=True)
            connect.assert_not_called()
            save.assert_not_called()
            call.assert_not_called()

    def test_mislabeled_worker_cannot_be_selected_for_ssh_or_save(self):
        name = self.launch(self.alice)["name"]
        vm = self.alice.vm
        foreign = {"key": "vp-owner", "value": owner_id(self.bob)}
        for attributes in (None, {"items": []}, {"items": [foreign]}):
            with (
                self.subTest(metadata=attributes),
                patch.object(
                    lifecycle,
                    "instances",
                    return_value=[dict(vm, metadata=attributes)],
                ),
                patch.object(lifecycle, "connect") as connect,
                patch.object(lifecycle, "save_one") as save,
            ):
                self.assertEqual(lifecycle.inventory(self.alice), [])
                with self.assertRaisesRegex(RuntimeError, "No matching"):
                    lifecycle.refresh(self.alice, "cpu", name)
                with self.assertRaisesRegex(ValueError, "No matching"):
                    lifecycle.save([name], cloud=self.alice)
                connect.assert_not_called()
                save.assert_not_called()

    def test_unverified_worker_cannot_assume_an_owner(self):
        worker = self.bob
        worker.account = worker.service_account
        values = {
            "instance/service-accounts/default/email": worker.account,
            "project/project-id": worker.project,
            "project/numeric-project-id": "123",
            "instance/attributes/vp-owner": owner_id(self.alice),
        }
        with patch.object(
            metadata, "read", side_effect=lambda key: (values[key], None)
        ):
            for key, wrong in (
                ("project/project-id", "other-project"),
                ("instance/service-accounts/default/email", "other@example.invalid"),
                ("instance/attributes/vp-owner", ""),
                ("instance/attributes/vp-owner", "../outside"),
            ):
                with patch.dict(values, {key: wrong}), self.assertRaises(RuntimeError):
                    self.launch(worker)
        with (
            patch.object(metadata, "read", side_effect=TimeoutError),
            self.assertRaisesRegex(RuntimeError, "verify"),
        ):
            self.launch(worker)
        self.assertFalse(worker.attempts)

    def test_nested_gpu_inherits_launch_principal_and_its_own_repository(self):
        parent = self.launch(self.alice)
        worker = self.bob
        worker.account = worker.service_account
        values = {
            "instance/service-accounts/default/email": worker.account,
            "project/project-id": worker.project,
            "project/numeric-project-id": "123",
            "instance/attributes/vp-owner": parent["owner"],
        }
        with (
            patch.object(metadata, "read", side_effect=lambda key: (values[key], None)),
            patch.object(leases.socket, "gethostname", return_value=parent["name"]),
        ):
            child = self.launch(worker, GPU)
        self.assertEqual(child["owner"], parent["owner"])
        self.assertEqual(worker.vm["labels"]["vp-parent"], parent["name"])
        attributes = {
            item["key"]: item["value"] for item in worker.vm["metadata"]["items"]
        }
        self.assertEqual(attributes["vp-owner"], parent["owner"])
        self.assertEqual(attributes["vp-repository"], child["repository_id"])
        self.assertEqual(attributes["install-nvidia-driver"], "True")

    def test_release_rejects_duplicate_full_name(self):
        record = self.launch(self.alice)
        rows = [self.alice.vm, dict(self.alice.vm, zone="us-east4-b", id="99")]
        with (
            patch.object(lifecycle, "inventory", return_value=rows),
            self.assertRaisesRegex(RuntimeError, "Multiple VMs named"),
        ):
            lifecycle.manage(self.alice, "release", record["name"], no_save=True)
        self.assertEqual(self.alice.removals, 0)

    def test_live_identity_required_even_without_save(self):
        record = self.launch(self.alice)
        name = record["name"]
        for target, key, value in (
            (self.alice.vm["labels"], "vp-owner", owner_id(self.bob)),
            (self.alice.vm["metadata"], "items", []),
            (self.alice.vm, "id", "77"),
            (self.alice.disk, "id", "77"),
        ):
            with (
                self.subTest(key=key),
                patch.dict(target, {key: value}),
                patch.object(
                    lifecycle,
                    "instances",
                    return_value=[self.alice.vm],
                ),
                self.assertRaisesRegex(
                    RuntimeError, "identity changed|No matching local lease"
                ),
            ):
                lifecycle.manage(self.alice, "release", name, no_save=True)
        # A timed-out creation still lacks evidence that the live pair is ours.
        record["status"] = "requesting"
        del record["id"], record["disk_id"]
        leases.save(record)
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            leases.release(self.alice, name)
        self.assertEqual(self.alice.removals, 0)
