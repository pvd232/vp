"""Machine-readable monitoring uses the human report calculations."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from tests.test_lifecycle import at
from vp import lifecycle, pricing


class Monitor(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock(account="private@example.invalid", token="private-token")
        self.vm = {
            "name": "vp-cpu-1-2",
            "zone": "us-west4-b",
            "status": "RUNNING",
            "creationTimestamp": at(100),
            "lastStartTimestamp": at(108),
            "machineType": "machineTypes/e2-standard-2",
            "scheduling": {
                "provisioningModel": "SPOT",
                "maxRunDuration": {"seconds": "3600"},
            },
            "disks": [{"boot": True, "diskSizeGb": "50"}],
            "metadata": {"items": [{"key": "ssh-keys", "value": "private-key"}]},
        }
        self.inventory = self.enterContext(
            patch.object(lifecycle, "inventory", return_value=[self.vm])
        )
        self.enterContext(
            patch.object(lifecycle, "local", return_value={"lease": "private-lease"})
        )
        self.enterContext(patch.object(lifecycle.time, "time", return_value=2500))
        self.rates = {
            "e2-standard-2": {
                "us-west4": {"spot": 0.0104, "standard": 0.02, "flex_start": 0.015}
            },
            "pd-balanced": {"us-west4": 0.11},
        }
        self.lookup = self.enterContext(
            patch.object(pricing, "price_list", return_value={"prices": self.rates})
        )

    def report(self, action, *options, targets=(), exit_code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            result = action(self.cloud, targets, *options, as_json=True)
        self.assertEqual(result, exit_code)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("private", out.getvalue())
        return json.loads(out.getvalue())

    def test_structured_reports(self):
        expected = {
            "target": "cpu",
            "name": self.vm["name"],
            "zone": "us-west4-b",
            "state": "RUNNING",
            "model": "SPOT",
        }
        self.assertEqual(
            self.report(lifecycle.status),
            [dict(expected, local=True, remaining_seconds=1208)],
        )
        self.assertEqual(
            self.report(lifecycle.time_left), [dict(expected, remaining_seconds=1208)]
        )
        (cost,) = self.report(lifecycle.cost, 300, targets=["cpu", self.vm["name"]])
        self.assertAlmostEqual(cost.pop("cost_usd"), (0.0104 + 50 * 0.11 / 730) / 12)
        self.assertEqual(
            cost,
            dict(
                expected, elapsed_seconds=300, billable_seconds=300, rate_model="spot"
            ),
        )
        self.assertEqual(self.inventory.call_count, 3)
        self.lookup.assert_called_once_with(
            self.cloud,
            False,
            needed={("e2-standard-2", "us-west4", "spot")},
            kind="cpu",
        )

    def test_gpu_cost_uses_selected_compute_rate_and_actual_disk(self):
        self.rates["g2-standard-4"] = {
            "us-west4": {"standard": 0.9, "spot": 0.3, "flex_start": 0.6}
        }
        self.vm.update(
            name="vp-gpu-1-2",
            machineType="machineTypes/g2-standard-4",
            disks=[{"boot": True, "diskSizeGb": "120"}],
        )
        for model, key, hourly in (
            ("STANDARD", "standard", 0.9),
            ("FLEX_START", "flex_start", 0.6),
            ("SPOT", "spot", 0.3),
        ):
            self.vm["scheduling"]["provisioningModel"] = model
            (cost,) = self.report(lifecycle.cost, 300, targets=["gpu"])
            self.assertEqual(cost["rate_model"], key)
            self.assertAlmostEqual(cost["cost_usd"], (hourly + 120 * 0.11 / 730) / 12)

    def test_attached_and_integrated_gpu_cost(self):
        self.vm.update(
            name="vp-gpu-1-2",
            machineType="machineTypes/n1-standard-8",
            guestAccelerators=[
                {
                    "acceleratorType": "zones/us-west4-b/acceleratorTypes/nvidia-tesla-t4",
                    "acceleratorCount": 2,
                }
            ],
        )
        self.cloud.call.return_value = {"name": "n1-standard-8"}
        key = pricing.shape_key("n1-standard-8", "nvidia-tesla-t4", 2)
        self.rates[key] = {"us-west4": {"spot": 0.25}}
        (cost,) = self.report(lifecycle.cost, 300, targets=["gpu"])
        self.assertAlmostEqual(cost["cost_usd"], (0.25 + 50 * 0.11 / 730) / 12)
        self.vm["machineType"] = "machineTypes/g2-standard-4"
        self.cloud.call.return_value = {
            "accelerators": [
                {"guestAcceleratorType": "nvidia-l4", "guestAcceleratorCount": 1}
            ]
        }
        self.rates["g2-standard-4"] = {"us-west4": {"spot": 0.4}}
        (cost,) = self.report(lifecycle.cost, 300, targets=["gpu"])
        self.assertAlmostEqual(cost["cost_usd"], (0.4 + 50 * 0.11 / 730) / 12)

    def test_partial_failure(self):
        other = dict(
            self.vm,
            name="vp-gpu-1-3",
            lastStartTimestamp="private-invalid-timestamp",
        )
        self.inventory.return_value = [other, self.vm]
        for action, options, field in (
            (lifecycle.time_left, (), "remaining_seconds"),
            (lifecycle.status, (), "remaining_seconds"),
            (lifecycle.cost, (None,), "cost_usd"),
        ):
            with self.subTest(action=action.__name__):
                good, failed = self.report(action, *options, exit_code=1)
                self.assertGreater(good[field], 0)
                self.assertNotIn("error", good)
                self.assertEqual(failed["name"], other["name"])
                self.assertIsNone(failed[field])
                self.assertTrue(failed["error"])

    def test_null_fields_preserve_healthy_workers(self):
        common = [
            ({"scheduling": None}, "model"),
            ({"scheduling": {"provisioningModel": None}}, "model"),
            ({"status": None}, "state"),
            ({"lastStartTimestamp": None}, "time"),
            ({"status": "TERMINATED", "lastStopTimestamp": None}, "time"),
        ]
        schedule = [({"resourceStatus": {"scheduling": None}}, "schedule")]
        prices = [
            ({"machineType": None}, "machine type"),
            ({"disks": None}, "disk size"),
            ({"disks": [None]}, "disk size"),
            ({"creationTimestamp": None}, "creation"),
        ]
        for action, options, field, specific in (
            (lifecycle.time_left, (), "remaining_seconds", schedule),
            (lifecycle.status, (), "remaining_seconds", schedule),
            (lifecycle.cost, (None,), "cost_usd", prices),
        ):
            for values, reason in common + specific:
                with self.subTest(action=action.__name__, values=values):
                    broken = dict(self.vm, name="vp-gpu-1-3", **values)
                    self.inventory.return_value = [self.vm, broken]
                    good, failed = self.report(action, *options, exit_code=1)
                    self.assertGreater(good[field], 0)
                    self.assertIsNone(failed[field])
                    self.assertIn(reason, failed["error"].lower())
                    with (
                        redirect_stdout(io.StringIO()) as out,
                        redirect_stderr(io.StringIO()) as err,
                    ):
                        self.assertEqual(action(self.cloud, [], *options), 1)
                    self.assertIn("cpu", out.getvalue())
                    self.assertIn(failed["error"], err.getvalue())

    def test_empty_inventory(self):
        self.inventory.return_value = []
        self.assertEqual(self.report(lifecycle.status), [])
        self.assertEqual(self.report(lifecycle.time_left), [])
        self.assertEqual(self.report(lifecycle.cost, None), [])
        self.lookup.assert_not_called()

    def test_stopped_and_queued(self):
        queued = dict(
            self.vm,
            name="vp-gpu-1-3",
            status="PENDING",
            scheduling={"provisioningModel": "FLEX_START"},
        )
        self.vm.update(status="TERMINATED", lastStopTimestamp=at(708))
        self.inventory.return_value = [queued, self.vm]
        stopped, pending = self.report(lifecycle.status)
        self.assertEqual(stopped["state"], "STOPPED")
        self.assertEqual(stopped["remaining_seconds"], 3000)
        self.assertEqual(pending["state"], "PENDING")
        self.assertIsNone(pending["remaining_seconds"])
        (waiting,) = self.report(lifecycle.cost, None, targets=["gpu"])
        self.assertIsNone(waiting["cost_usd"])
        self.lookup.assert_not_called()
        queued.update(status="RUNNING", lastStartTimestamp=at(2490))
        (running,) = self.report(lifecycle.cost, None, targets=["gpu"])
        self.assertEqual(running["model"], "FLEX_START")
        self.assertEqual(running["rate_model"], "flex_start")
        self.assertEqual(running["billable_seconds"], 60)

    def test_incomplete_rates_preserve_other_costs(self):
        unpriced = dict(self.vm, name="vp-cpu-2-2", zone="us-east4-a")
        self.inventory.return_value = [self.vm, unpriced]
        good, failed = self.report(lifecycle.cost, None, exit_code=1)
        self.assertGreater(good["cost_usd"], 0)
        self.assertIn("us-east4", failed["error"])
        self.assertIsNone(failed["cost_usd"])
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(lifecycle.cost(self.cloud, [], None), 1)
        self.assertIn(self.vm["name"], out.getvalue())
        self.assertIn(unpriced["name"], err.getvalue())
