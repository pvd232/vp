"""Updating a lease must preserve owner, runtime accounting and provider cutoff."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from vp import leases
from vp import lifecycle as lc
from vp.ownership import owner_id


def at(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


class UpdateRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(temporary.name)))
        self.enterContext(patch.object(lc.time, "time", return_value=1600))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.cloud = Mock(project="test-project", account="worker@example.invalid")
        owner = owner_id(self.cloud)
        self.vm = {
            "name": "vp-cpu-1-2",
            "id": "42",
            "zone": "us-west4-a",
            "status": "RUNNING",
            "lastStartTimestamp": at(1000),
            "machineType": "machineTypes/e2-standard-2",
            "labels": {
                "vp-lease": "b" * 32,
                "vp-owner": owner,
                "workload": "vp-cpu",
            },
            "metadata": {"items": [{"key": "vp-owner", "value": owner}]},
            "networkInterfaces": [{}],
            "disks": [{"boot": True, "autoDelete": True, "source": "disk-link"}],
            "scheduling": {
                "provisioningModel": "SPOT",
                "maxRunDuration": {"seconds": "3600"},
                "instanceTerminationAction": "DELETE",
                "automaticRestart": False,
                "preemptionNoticeDuration": {"seconds": "120"},
                "onHostMaintenance": "TERMINATE",
            },
        }
        self.disk = {
            "name": self.vm["name"],
            "id": "23",
            "selfLink": "disk-link",
        }
        self.record = {
            "name": self.vm["name"],
            "id": "42",
            "disk_id": "23",
            "project": self.cloud.project,
            "owner": owner,
            "zone": self.vm["zone"],
            "lease": "b" * 32,
            "model": "SPOT",
            "seconds": 3600,
            "deadline": 4600,
            "boot": 1000,
            "nat": "existing",
            "status": "allocated",
        }
        leases.save(self.record)
        self.inventory = self.enterContext(
            patch.object(lc, "inventory", return_value=[self.vm])
        )
        self.resources = self.enterContext(
            patch.object(
                leases, "resources", side_effect=lambda *_: (self.vm, self.disk)
            )
        )
        self.enterContext(patch.object(lc, "sync"))
        self.enterContext(patch.object(lc, "connect"))
        self.enterContext(patch.object(lc.network, "ensure", return_value={}))
        self.cloud.wait.return_value = {}
        self.calls = []

        def post(url, method="GET", body=None):
            self.assertEqual(method, "POST")
            action = url.split("?", 1)[0].rsplit("/", 1)[-1]
            self.calls.append((action, body))
            if action == "stop":
                self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))
            elif action == "setScheduling":
                self.assertEqual(self.vm["status"], "TERMINATED")
                self.vm["scheduling"] = body
            elif action == "start":
                self.vm.update(status="RUNNING", lastStartTimestamp=at(1600))
            else:
                self.fail(action)
            return {"status": "DONE"}

        self.cloud.call.side_effect = post

    def updated(self):
        return json.loads(
            leases.path_for(self.vm["name"], owner_id(self.cloud)).read_text()
        )

    def test_plan_does_not_mutate_either_running_or_stopped_vm(self):
        lc.update_runtime(self.cloud, "cpu", 5400, plan=True)
        self.assertIn("total 01:00:00 -> 01:30:00", self.out.getvalue())
        self.assertIn("remaining 00:50:00 -> 01:20:00", self.out.getvalue())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.updated()["seconds"], 3600)
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))
        self.out.seek(0)
        self.out.truncate()
        lc.update_runtime(self.cloud, self.vm["name"], 5400, plan=True)
        self.assertIn("VM stays stopped", self.out.getvalue())
        self.assertEqual(self.calls, [])

    def test_running_requires_explicit_restart(self):
        with self.assertRaisesRegex(RuntimeError, "explicitly use --restart"):
            lc.update_runtime(self.cloud, "cpu", 5400)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.updated()["seconds"], 3600)

    def test_restart_refuses_unverified_project_before_network_or_schedule_changes(self):
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))
        self.record.update(code_project="example", network={"private_google_access": True})
        for fields in ({}, {"runtime_id": "invalid"}, {"runtime_id": "a" * 64, "network": {}}):
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "regional runtime"):
                lc.start(self.cloud, {**self.record, **fields}, self.vm)
        lc.network.ensure.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.updated()["status"], "allocated")

    def test_renew_refuses_unverified_project_before_stopping_it(self):
        self.record.update(code_project="example", network={"private_google_access": True})
        leases.save(self.record)
        with self.assertRaisesRegex(RuntimeError, "regional runtime"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.vm["status"], "RUNNING")

    def test_verified_project_can_restart_privately(self):
        self.record.update(
            code_project="example",
            runtime_id="a" * 64,
            network={"private_google_access": True},
        )
        leases.save(self.record)
        lc.network.ensure.return_value = self.record["network"]
        lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        lc.network.ensure.assert_called_once_with(self.cloud, "us-west4", "private")
        self.assertEqual(self.calls[-1][0], "start")
        self.assertEqual(self.updated()["runtime_id"], self.record["runtime_id"])

    def test_running_restarts_with_cumulative_not_reset_budget(self):
        lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(
            [action for action, _ in self.calls], ["stop", "setScheduling", "start"]
        )
        self.assertEqual(self.vm["scheduling"]["maxRunDuration"], {"seconds": "4800"})
        self.assertEqual(self.vm["scheduling"]["instanceTerminationAction"], "DELETE")
        self.assertEqual(
            self.vm["scheduling"]["preemptionNoticeDuration"], {"seconds": "120"}
        )
        record = self.updated()
        self.assertEqual(record["seconds"], 5400)
        self.assertEqual(record["runs"], {"1000": 1600})
        self.assertEqual(record["deadline"], 6400)
        self.assertEqual(record["status"], "allocated")
        self.assertNotIn("remaining", record)
        self.assertEqual(lc.remaining(self.vm, record), 4800)

    def test_stopped_update_shortens_and_remains_stopped(self):
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))
        lc.update_runtime(self.cloud, self.vm["name"], 3300)
        self.assertEqual([action for action, _ in self.calls], ["setScheduling"])
        self.assertEqual(self.vm["scheduling"]["maxRunDuration"], {"seconds": "2700"})
        self.assertEqual(self.updated()["seconds"], 3300)
        self.assertEqual(self.updated()["remaining"], 2700)
        self.assertEqual(self.vm["status"], "TERMINATED")
        # Existing start restores exactly the revised remaining allowance.
        lc.start(self.cloud, self.updated(), self.vm)
        self.assertEqual([action for action, _ in self.calls][-1], "start")
        self.assertEqual(self.updated()["deadline"], 4300)

    def test_literal_remaining_floor_and_policy_ceiling_reject_without_mutation(self):
        for value, expected in (
            (2999, "remaining-time floor"),
            (120 * 86400 + 1, "30s to 120d"),
            (29, "30s to 120d"),
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, expected),
            ):
                lc.update_runtime(self.cloud, "cpu", value, plan=True)
        self.assertEqual(self.calls, [])

    def test_provider_ceiling_accepts_but_never_applies_over_120_days(self):
        lc.update_runtime(self.cloud, "cpu", 120 * 86400, plan=True)
        self.assertIn("total 01:00:00 -> 2880:00:00", self.out.getvalue())
        self.assertEqual(self.calls, [])

    def test_restart_flag_does_not_start_a_previously_stopped_vm(self):
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))
        lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual([action for action, _ in self.calls], ["setScheduling"])
        self.assertEqual(self.vm["status"], "TERMINATED")

    def test_missing_lease_owner_or_disk_identity_blocks_update(self):
        self.disk["id"] = "different"
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(self.calls, [])
        self.disk["id"] = "23"
        self.cloud.project = "different"
        with self.assertRaisesRegex(RuntimeError, "No local lease"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(self.calls, [])

    def test_slow_provisioning_charges_provider_cutoff_across_boots(self):
        # Google started the 3600-second lease at 920, though it reports the
        # machine boot at 1000. At 1600 the lease has spent 680 seconds.
        self.record["deadline"] = 4520
        self.vm.update(
            creationTimestamp=at(920),
            resourceStatus={"scheduling": {"terminationTimestamp": at(4520)}},
        )
        leases.save(self.record)
        self.assertEqual(lc.consumed_runtime(self.vm, self.record), 680)
        lc.update_runtime(self.cloud, "cpu", 5400, plan=True)
        self.assertIn("remaining 00:48:40 -> 01:18:40", self.out.getvalue())
        self.assertEqual(self.calls, [])
        # The stopped provider can omit the termination timestamp. The
        # admitted cutoff remains the controlling upper bound.
        previous = self.cloud.call.side_effect

        def post(url, method="GET", body=None):
            reply = previous(url, method, body)
            if "/stop?" in url:
                self.vm.pop("resourceStatus", None)
            elif "/start?" in url:
                self.vm["resourceStatus"] = {"scheduling": {
                    "terminationTimestamp": at(1600 + 4720 - 40)
                }}
            return reply

        self.cloud.call.side_effect = post
        lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        record = self.updated()
        self.assertEqual(record["boot_overheads"], {"1000": 80})
        self.assertEqual(record["runs"], {"1000": 1600})
        self.assertEqual(record["boot_budget"], 4720)
        self.assertEqual(lc.consumed_runtime(self.vm, record), 720)
        self.assertEqual(lc.remaining(self.vm, record), 4680)
        lc.update_runtime(self.cloud, "cpu", 7200, plan=True)
        self.assertEqual(len(self.calls), 3)

    def test_unrecorded_provider_cutoff_changes_remain_rejected(self):
        self.vm["creationTimestamp"] = at(920)
        self.vm["resourceStatus"] = {
            "scheduling": {"terminationTimestamp": at(4520)}
        }
        # The launch record did not authenticate that cutoff.
        with self.assertRaisesRegex(RuntimeError, "differs from the lease"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(self.calls, [])

    def test_schedule_drift_fails_closed(self):
        self.vm["scheduling"]["maxRunDuration"]["seconds"] = "1800"
        with self.assertRaisesRegex(RuntimeError, "differs from the lease"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(self.calls, [])

    def test_set_scheduling_failure_preserves_prior_lease_and_stopped_vm(self):
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(1600))

        def fail(url, method="GET", body=None):
            self.calls.append(("setScheduling", body))
            raise RuntimeError("provider failure")

        self.cloud.call.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "provider failure"):
            lc.update_runtime(self.cloud, "cpu", 5400)
        self.assertEqual(self.vm["status"], "TERMINATED")
        self.assertEqual(self.updated()["seconds"], 3600)
        self.assertIsNone(self.updated()["deadline"])
        self.assertEqual(self.updated()["remaining"], 3000)
        self.assertEqual(self.updated()["runs"], {"1000": 1600})

    def test_restart_capacity_failure_leaves_updated_stopped_lease(self):
        original = self.cloud.call.side_effect

        def no_capacity(url, method="GET", body=None):
            if url.split("?", 1)[0].endswith("/start"):
                self.calls.append(("start", body))
                raise RuntimeError("no capacity")
            return original(url, method, body)

        self.cloud.call.side_effect = no_capacity
        with self.assertRaisesRegex(RuntimeError, "no capacity"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(
            [action for action, _ in self.calls], ["stop", "setScheduling", "start"]
        )
        record = self.updated()
        self.assertEqual(self.vm["status"], "TERMINATED")
        self.assertEqual(record["status"], "stopped")
        self.assertEqual(record["seconds"], 5400)
        self.assertEqual(record["remaining"], 4800)
        self.assertEqual(self.vm["scheduling"]["maxRunDuration"], {"seconds": "4800"})

    def test_schedule_failure_after_stop_preserves_previous_total(self):
        original = self.cloud.call.side_effect

        def scheduling_fails(url, method="GET", body=None):
            if url.split("?", 1)[0].endswith("/setScheduling"):
                self.calls.append(("setScheduling", body))
                raise RuntimeError("scheduling refused")
            return original(url, method, body)

        self.cloud.call.side_effect = scheduling_fails
        with self.assertRaisesRegex(RuntimeError, "scheduling refused"):
            lc.update_runtime(self.cloud, "cpu", 5400, restart=True)
        self.assertEqual(
            [action for action, _ in self.calls], ["stop", "setScheduling"]
        )
        record = self.updated()
        self.assertEqual(self.vm["status"], "TERMINATED")
        self.assertEqual(record["seconds"], 3600)
        self.assertEqual(record["remaining"], 3000)
        self.assertEqual(record["paused_boot"], 1000)

    def test_ambiguous_short_selector_is_rejected(self):
        self.inventory.return_value = [self.vm, dict(self.vm, name="vp-cpu-2-2")]
        with self.assertRaisesRegex(RuntimeError, "Multiple"):
            lc.update_runtime(self.cloud, "cpu", 5400, plan=True)
        self.assertEqual(self.calls, [])

    def test_same_duration_is_idempotent(self):
        lc.update_runtime(self.cloud, "cpu", 3600)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.updated()["seconds"], 3600)


if __name__ == "__main__":
    unittest.main()
