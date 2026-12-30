"""Exercise the launcher against synthetic Compute Engine timestamps and operations."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from vp import cli, config, leases, pricing, ssh_config, transfer
from vp import lifecycle as lc
from vp.cloud import ApiError
from vp.ownership import owner_id


def at(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(leases, "STATE", Path(directory.name)))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.cloud = Mock(project="example-project", account="alice@example.invalid")
        owner = owner_id(self.cloud)
        self.vm = {
            "name": "vp-cpu-1-2",
            "zone": "us-west4-b",
            "id": "11",
            "creationTimestamp": at(100),
            "lastStartTimestamp": at(108),
            "labels": {
                "workload": "vp-cpu",
                "vp-lease": "a" * 32,
                "vp-owner": owner,
            },
            "metadata": {"items": [{"key": "vp-owner", "value": owner}]},
            "status": "RUNNING",
            "machineType": "machineTypes/e2-standard-2",
            "scheduling": {
                "provisioningModel": "SPOT",
                "maxRunDuration": {"seconds": "3600"},
                "instanceTerminationAction": "DELETE",
            },
            "disks": [
                {"boot": True, "diskSizeGb": "50", "source": "disk", "autoDelete": True}
            ],
            "networkInterfaces": [{}],
        }
        self.inventory = lc.inventory
        self.rows = self.enterContext(
            patch.object(lc, "inventory", return_value=[self.vm])
        )
        self.alias = self.enterContext(patch.object(lc, "sync"))
        leases.save(
            {
                "name": self.vm["name"],
                "project": self.cloud.project,
                "zone": self.vm["zone"],
                "id": "11",
                "lease": "a" * 32,
                "owner": owner,
                "disk_id": "22",
                "model": "SPOT",
                "seconds": 3600,
                "deadline": 3708,
            }
        )

    def test_inventory_filters_private_and_unrelated_workers(self):
        owned = self.vm
        rows = [
            owned,
            dict(owned, name="other-cpu-1-2"),
            dict(
                owned,
                labels={
                    "workload": "vp-cpu",
                    "vp-owner": owner_id(self.cloud),
                },
            ),
            dict(owned, labels=dict(owned["labels"], workload="other")),
        ]
        private = {"key": "ssh-keys", "value": "private"}
        rows[0] = dict(
            owned,
            zone="zones/us-west4-b",
            metadata={
                "items": [
                    *owned["metadata"]["items"],
                    private,
                ]
            },
        )
        self.cloud.call.side_effect = [
            {
                "nextPageToken": "page+2",
                "items": {"zones/a": {"warning": {"code": "NO_RESULTS_ON_PAGE"}}},
            },
            {"items": {"zones/us-west4-b": {"instances": rows}}},
        ]
        self.assertEqual(self.inventory(self.cloud), [owned])
        query = urlsplit(self.cloud.call.call_args.args[0])
        self.assertEqual(query.path, "/aggregated/instances")
        args = parse_qs(query.query)
        self.assertEqual(
            args["filter"], [f'labels.vp-owner = "{owner_id(self.cloud)}"']
        )
        self.assertEqual(args["pageToken"], ["page+2"])
        self.assertIn("metadata/items(key,value)", args["fields"][0])

    def test_incomplete_inventory_precedes_alias_or_lease_changes(self):
        for failure in (
            ApiError(403, "denied"),
            {"unreachables": ["zones/z"]},
            {"warning": {"code": "UNREACHABLE"}},
            {"items": {"zones/z": {"warning": {"code": "UNREACHABLE"}}}},
            {"nextPageToken": "next"},
        ):
            with (
                self.subTest(failure=failure),
                patch.object(lc, "inventory", self.inventory),
            ):
                for action in (
                    lambda: lc.refresh(self.cloud, "cpu", None),
                    lambda: lc.manage(self.cloud, "release", "cpu", no_save=True),
                ):
                    self.cloud.call.side_effect = [
                        {
                            "items": {"zones/a": {"instances": [self.vm]}},
                            "nextPageToken": "next",
                        },
                        failure,
                    ]
                    with self.assertRaisesRegex(
                        (ValueError, RuntimeError), "compute.instances.list|inventory"
                    ):
                        action()
        self.alias.assert_not_called()

    def test_denied_monitoring_is_a_cli_error(self):
        self.cloud.call.side_effect = ApiError(403, "access denied")
        for command in (["time", "cpu"], ["status"], ["cost", "cpu"]):
            with (
                self.subTest(command=command),
                patch.object(lc, "inventory", self.inventory),
                patch.object(cli, "Cloud", return_value=self.cloud),
                patch.object(config, "resolve"),
                patch.object(cli.sys, "argv", ["vp", *command, "--json"]),
                patch.object(cli.os, "umask"),
                redirect_stdout(StringIO()) as output,
                self.assertRaises(SystemExit) as raised,
            ):
                cli.entrypoint()
            self.assertEqual(raised.exception.code, 1)
            self.assertIn(
                "compute.instances.list", json.loads(output.getvalue())["error"]
            )

    def test_private_or_unknown_route_never_forwards_the_launcher_agent(self):
        self.cloud.settings = config.Settings(ssh_forward_agent=True)
        record = lc.local(self.cloud, self.vm)
        for network in ({"private_google_access": True}, {}, {"nat": "gateway"}):
            with self.subTest(network=network):
                record["network"] = network
                leases.save(record)
                allowed = "nat" in network
                for vm in (self.vm, dict(record, status="allocated")):
                    lc.connect(self.cloud, vm, ready=True, announce=False)
                    self.assertIs(self.alias.call_args.kwargs["forward_agent"], allowed)
                    with patch.object(ssh_config, "alias") as alias:
                        transfer.route_for(self.cloud, vm, shell=True)
                        self.assertIs(alias.call_args.kwargs["forward_agent"], allowed)
        self.assertFalse(lc.forward_agent(self.cloud, dict(self.vm, id="99")))

    def test_private_restart_does_not_switch_to_nat(self):
        rec = lc.local(self.cloud, self.vm)
        rec.update(nat="auto", network={"private_google_access": True})
        vm = dict(self.vm, status="TERMINATED")
        with (
            patch.object(lc, "save_stop", return_value=3600),
            patch.object(lc.network, "ensure", side_effect=ValueError("disabled")) as ensure,
            self.assertRaisesRegex(ValueError, "disabled"),
        ):
            lc.start(self.cloud, rec, vm)
        ensure.assert_called_once_with(self.cloud, "us-west4", "private")

    def test_read_only_ssh_refresh_uses_current_client(self):
        record = lc.local(self.cloud, self.vm)
        record["network"] = {"nat": "gateway"}
        leases.save(record)
        self.cloud.settings = config.Settings(ssh_forward_agent=True)
        with patch.object(lc, "connection") as establish:
            lc.refresh(self.cloud, "cpu", None)
        establish.assert_called_once_with(self.cloud, self.vm)
        self.alias.assert_called_once_with(
            "cpu",
            self.vm["name"],
            "11",
            zone=self.vm["zone"],
            project=self.cloud.project,
            account=self.cloud.account,
            forward_agent=True,
            live=unittest.mock.ANY,
        )
        self.assertEqual(self.alias.call_args.kwargs["live"](), {self.vm["name"]})

    def test_wrong_project_lease_prevents_stop_and_release(self):
        self.cloud.project = "other-project"
        with patch.object(leases, "resources") as inspect:
            for action in ("stop", "start", "release"):
                with self.assertRaisesRegex(RuntimeError, "No local lease"):
                    lc.manage(self.cloud, action, "cpu")
            with self.assertRaisesRegex(RuntimeError, "No local lease"):
                lc.manage(self.cloud, "release", self.vm["name"])
            inspect.assert_not_called()
            self.alias.assert_not_called()

    def test_cost_never_projects_past_creation(self):
        rates = {
            "e2-standard-2": {"us-west4": {"spot": 0.0104}},
            "pd-balanced": {"us-west4": 0.11},
        }
        with (
            patch.object(pricing, "price_list", return_value={"prices": rates}),
            patch.object(lc.time, "time", return_value=2500),
        ):
            for duration in (None, 7200, 300):
                lc.cost(self.cloud, ["cpu"], duration)
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                "cpu  00:40:00  ~$0.0119",
                "cpu  00:40:00  ~$0.0119",
                "cpu  00:05:00  ~$0.0015",
            ],
        )
        self.cloud.call.assert_not_called()

    def test_reports_expand_targets_once_and_include_bare_cpus(self):
        gpu = "vp-gpu-1-2"
        other = "vp-gpu-2-2"
        bare = "vp-cpu-3-4"
        self.rows.return_value = [
            self.vm,
            *(dict(self.vm, name=n) for n in (bare, gpu, other)),
        ]
        self.assertEqual(
            [label for _, label, _ in lc.report_rows(self.cloud, [])],
            [self.vm["name"], bare, gpu, other],
        )
        self.rows.assert_called_once_with(self.cloud)
        lc.status(self.cloud, ["cpu", bare])
        self.assertIn(bare, self.output.getvalue())
        self.assertIn(self.vm["name"], self.output.getvalue())
        self.assertNotIn(gpu, self.output.getvalue())
        rates = {
            "e2-standard-2": {"us-west4": {"spot": 0.0104}},
            "pd-balanced": {"us-west4": 0.11},
        }
        with patch.object(pricing, "price_list", return_value={"prices": rates}):
            lc.cost(self.cloud, ["gpu", gpu], 300)
        self.assertEqual(
            self.output.getvalue().splitlines()[-2:],
            [f"{name}  00:05:00  ~$0.0015" for name in (gpu, other)],
        )

    def test_time_uses_live_deadline_and_shows_each_worker(self):
        self.vm["resourceStatus"] = {"scheduling": {"terminationTimestamp": at(3702)}}
        queued = dict(
            self.vm,
            name="vp-gpu-1-2",
            status="PENDING",
            scheduling={"provisioningModel": "FLEX_START"},
        )
        paused = dict(
            self.vm,
            name="vp-gpu-2-2",
            status="TERMINATED",
            lastStopTimestamp=at(708),
            scheduling=dict(self.vm["scheduling"], provisioningModel="STANDARD"),
        )
        self.rows.return_value = [queued, paused, self.vm]
        with patch.object(lc.time, "time", return_value=102):
            lc.time_left(self.cloud, [])
            lc.time_left(self.cloud, ["cpu"])
            lc.time_left(self.cloud, [queued["name"]])
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                "cpu  Spot · up to 01:00:00",
                "vp-gpu-1-2  Flex-start · queued",
                "vp-gpu-2-2  Standard · paused, 00:49:54 left",
                "cpu  Spot · up to 01:00:00",
                "vp-gpu-1-2  Flex-start · queued",
            ],
        )
        self.cloud.call.assert_not_called()

    def test_time_handles_missing_and_expired_limits(self):
        vm = self.vm
        vm["scheduling"]["provisioningModel"] = "FLEX_START"
        with patch.object(lc.time, "time", return_value=108):
            self.assertEqual(lc.time_left(self.cloud, []), 0)
            vm["lastStartTimestamp"] = at(100)
            vm["scheduling"]["maxRunDuration"]["seconds"] = "5"
            self.assertEqual(lc.time_left(self.cloud, []), 0)
            del vm["scheduling"]["maxRunDuration"]
            self.assertEqual(lc.time_left(self.cloud, []), 1)
        self.assertEqual(
            self.output.getvalue().splitlines(),
            [
                "cpu  Flex-start · 01:00:00 left",
                "cpu  Flex-start · limit reached",
                "cpu  Flex-start · time unavailable",
            ],
        )

    def test_pause_retry_and_restart(self):
        vm = self.vm
        disk = {"name": vm["name"], "id": "22", "selfLink": "disk"}
        self.enterContext(patch.object(leases, "resources", return_value=(vm, disk)))
        rec = lc.local(self.cloud, vm)
        rec["nat"] = "existing"
        leases.save(rec)
        ensure = self.enterContext(patch.object(lc.network, "ensure", return_value={}))
        connect = self.enterContext(patch.object(lc, "connect"))

        def post(path, method, body):
            self.assertEqual(method, "POST")
            action = path.split("?")[0].split("/")[-1]
            if action == "stop":
                vm.update(status="TERMINATED", lastStopTimestamp=at(708))
            elif action == "setScheduling":
                self.assertEqual(body["maxRunDuration"]["seconds"], "3000")
                vm["scheduling"] = body
            elif action == "start":
                vm.update(status="RUNNING", lastStartTimestamp=at(1308))
            else:
                self.fail(action)
            return {}

        self.cloud.call.side_effect = post
        self.cloud.wait.return_value = {}
        lc.manage(self.cloud, "stop", "cpu")
        self.alias.assert_called_once_with(
            "cpu",
            released=vm["name"],
            project=self.cloud.project,
            account=self.cloud.account,
        )
        self.assertEqual(lc.usage(vm, lc.local(self.cloud, vm), 300, 1200), (300, 0))
        with (
            patch.object(lc.network, "ensure", side_effect=RuntimeError("unavailable")),
            self.assertRaises(RuntimeError),
        ):
            lc.manage(self.cloud, "start", "cpu")
        lc.manage(self.cloud, "start", "cpu")
        rec = lc.local(self.cloud, vm)
        ensure.assert_called_once_with(self.cloud, "us-west4", "existing")
        connect.assert_called_once_with(self.cloud, vm)
        self.assertEqual(rec["deadline"], 4308)
        self.assertEqual(lc.usage(vm, rec, None, 1608), (300, 300))
        self.assertEqual(lc.usage(vm, rec, 7200, 1608), (1508, 900))
        self.assertEqual(lc.usage(vm, rec, 1100, 1608), (1100, 500))

    def test_disk_replaced_while_waiting_for_nat_cannot_restart(self):
        vm = self.vm
        vm.update(status="TERMINATED", lastStopTimestamp=vm["lastStartTimestamp"])
        disk = {"name": vm["name"], "id": "22", "selfLink": "disk"}

        def wait_for_nat(*args):
            disk["id"] = "23"
            return {}

        with (
            patch.object(leases, "resources", return_value=(vm, disk)),
            patch.object(lc.network, "ensure", side_effect=wait_for_nat),
            self.assertRaisesRegex(RuntimeError, "identity changed"),
        ):
            lc.manage(self.cloud, "start", "cpu")
        self.cloud.call.assert_not_called()

    def test_ambiguous_or_changed_identity_cannot_release(self):
        with patch.object(leases, "release") as release:
            self.rows.return_value = [self.vm, dict(self.vm, name="vp-cpu-2-2")]
            with self.assertRaisesRegex(RuntimeError, "Multiple"):
                lc.manage(self.cloud, "release", "cpu")
            self.rows.return_value = [dict(self.vm, id="33")]
            with self.assertRaisesRegex(RuntimeError, "No matching"):
                lc.manage(self.cloud, "release", "cpu")
            release.assert_not_called()
            self.alias.assert_not_called()

    def test_notification_flags_persist_without_saving(self):
        from vp import preempt

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.object(lc, "local_name", return_value="vp-cpu-1-2"),
            patch.object(preempt, "save_here") as save,
        ):
            root = Path(tmp) / "tools/vp"
            root.mkdir(parents=True)
            (root / "launch-project").write_text("demo")
            (root / "launch-bucket").write_text("demo-bucket")
            self.assertEqual(preempt.launch_root(), root)
            for flag, enabled in (
                ("status", False),
                ("watch", True),
                ("status", True),
                ("hush", False),
                ("status", False),
            ):
                cli.dispatch(*cli.parse_cli(["save", flag]))
                self.assertEqual((root / "watch-saves").exists(), enabled)
            save.assert_not_called()

    def test_save_scope_and_deduplication(self):
        name = self.vm["name"]
        gpu = dict(self.vm, name="vp-gpu-1-2")
        self.rows.return_value = [self.vm, gpu]
        with (
            patch.object(lc, "local_name", return_value=name) as here,
            patch.object(lc, "Cloud", return_value=self.cloud),
            patch("vp.preempt.save_here", return_value="preview") as local,
            patch.object(lc, "save_one", return_value="saved") as save,
        ):
            lc.save([], dry_run=True)
            local.assert_called_once_with(dry_run=True)
            self.rows.assert_not_called()
            here.return_value = None
            lc.save(["cpu", name, "gpu"], dry_run=True)
            self.assertEqual(save.call_count, 2)
            save.assert_called_with(self.cloud, gpu, dry_run=True)
            with self.assertRaises(ValueError):
                lc.save(["cpu", "typo"])
            self.assertEqual(save.call_count, 2)
            lc.save([])
            self.assertEqual(save.call_count, 4)

    def test_clean_checkout_save_allows_release_but_missing_project_blocks_it(self):
        name = self.vm["name"]
        record = lc.local(self.cloud, self.vm)
        record["code_project"] = "example"
        disk = {"name": name, "id": "22", "selfLink": "disk"}
        with (
            patch.object(leases, "resources", return_value=(self.vm, disk)),
            patch.object(
                lc, "ssh_route", return_value=(["gcloud", "compute", "ssh"], [])
            ),
            patch.object(lc.subprocess, "run") as remote,
        ):
            remote.return_value = Mock(returncode=0, stdout="skipped · clean checkout")
            lc.save_before_release(self.cloud, record, name)
            remote.return_value.stdout = "skipped · no project"
            with self.assertRaisesRegex(RuntimeError, "release cancelled"):
                lc.save_before_release(self.cloud, record, name)

    def test_partial_save_is_returned_but_blocks_deletion(self):
        name = self.vm["name"]
        disk = {"name": name, "id": "22", "selfLink": "disk"}
        partial = "partial · saved · sample · 1 untracked file skipped"
        with (
            patch.object(leases, "resources", return_value=(self.vm, disk)),
            patch.object(lc, "ssh_route", return_value=(["ssh"], [])),
            patch.object(
                lc.subprocess, "run", return_value=Mock(returncode=0, stdout=partial)
            ),
            patch.object(leases, "release") as delete,
        ):
            self.assertEqual(lc.save_one(self.cloud, self.vm), partial)
            with self.assertRaisesRegex(RuntimeError, "release cancelled.*partial"):
                lc.manage(self.cloud, "release", name)
            delete.assert_not_called()

    def test_failed_save_prevents_deletion_unless_explicitly_skipped(self):
        name = self.vm["name"]
        disk = {"name": name, "id": "22", "selfLink": "disk"}
        with (
            patch.object(leases, "resources", return_value=(self.vm, disk)),
            patch.object(
                lc, "save_one", side_effect=RuntimeError("upload failed")
            ) as save,
            patch.object(leases, "release", return_value={"network": None}) as delete,
        ):
            with self.assertRaisesRegex(RuntimeError, "release cancelled"):
                lc.manage(self.cloud, "release", name)
            delete.assert_not_called()
            self.alias.assert_not_called()
            lc.manage(self.cloud, "release", "cpu", no_save=True)
            save.assert_called_once()
            delete.assert_called_once_with(self.cloud, name)

    def test_release_saves_only_after_identity_checks(self):
        name = self.vm["name"]
        disk = {"name": name, "id": "wrong", "selfLink": "disk"}
        with (
            patch.object(leases, "resources", return_value=(self.vm, disk)),
            patch.object(lc, "save_one", return_value="saved · test") as save,
            patch.object(leases, "release", return_value={"network": None}) as delete,
        ):
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                lc.manage(self.cloud, "release", name)
            save.assert_not_called()
            delete.assert_not_called()
            disk["id"] = "22"

            def release(*_):
                save.assert_called_once()
                return {
                    "region": "us-west4",
                    "network": {"nat": "shared", "managed": False},
                }

            delete.side_effect = release
            lc.manage(self.cloud, "release", "cpu")
            delete.assert_called_once_with(self.cloud, name)
            self.assertIn("Existing NAT shared left in place.", self.output.getvalue())

    def test_dependent_gpu_prevents_cpu_release(self):
        parent = self.vm["name"]
        from vp.capacity_advisor import Request

        with patch.object(
            leases.socket, "gethostname", return_value=parent + ".internal"
        ):
            child = leases.insert_body(
                Request("gpu", "SPOT", 3600),
                "vp-gpu-1-3",
                "lease2",
                "zone",
                "subnet",
                owner=owner_id(self.cloud),
                service_account="worker@example.invalid",
            )
        for state in ("RUNNING", "TERMINATED"):
            self.rows.return_value = [self.vm, dict(child, status=state)]
            with (
                patch.object(leases, "release") as delete,
                patch.object(lc, "save_before_release") as save,
            ):
                for target in ("cpu", parent):
                    with self.assertRaisesRegex(RuntimeError, "vp-gpu-1-3"):
                        lc.manage(
                            self.cloud, "release", target, no_save=target == parent
                        )
                delete.assert_not_called()
                save.assert_not_called()

    def test_child_started_during_save_cancels_release(self):
        name = self.vm["name"]
        child = {
            "name": "vp-gpu-1-3",
            "labels": {"vp-parent": name},
        }

        def save(*args):
            self.rows.return_value = [self.vm, child]

        with (
            patch.object(lc, "save_before_release", side_effect=save) as snapshot,
            patch.object(leases, "release") as delete,
            self.assertRaisesRegex(RuntimeError, "vp-gpu-1-3"),
        ):
            lc.manage(self.cloud, "release", name)
        snapshot.assert_called_once()
        delete.assert_not_called()
        self.alias.assert_not_called()

    def test_stopped_cost_on_another_host(self):
        vm = dict(
            self.vm,
            status="TERMINATED",
            lastStartTimestamp=at(1100),
            lastStopTimestamp=at(1300),
        )
        history = {"runs": {"108": 608, "1100": 1300}}
        self.assertEqual(lc.usage(vm, history, 7200, 1400), (1300, 700))
        self.assertEqual(lc.usage(vm, {}, None, 1400), (300, 200))
        self.assertEqual(lc.usage(vm, {}, 150, 1400), (150, 50))
        with self.assertRaisesRegex(ValueError, "launch computer"):
            lc.usage(vm, {}, 7200, 1400)

    def test_targets_rejected_before_reporting_or_pricing(self):
        with patch.object(pricing, "price_list") as lookup:
            for action in (lc.status, lc.time_left, lambda c, t: lc.cost(c, t, None)):
                with self.assertRaisesRegex(ValueError, "gup"):
                    action(self.cloud, ["cpu", "gup"])
            self.assertEqual(self.output.getvalue(), "")
            lookup.assert_not_called()

    def test_stop_preserves_provider_cutoff_and_elapsed_run(self):
        stopped = dict(self.vm, status="TERMINATED", lastStopTimestamp=at(708))
        record = dict(lc.local(self.cloud, stopped), boot=108, deadline=3702)
        self.assertEqual(lc.save_stop(record, stopped), 2994)
        self.assertEqual(record["runs"], {"108": 708})


class AliasTests(unittest.TestCase):
    def setUp(self):
        self.scope = {"project": "example-project", "account": "user@example.invalid"}
        self.name = "vp-cpu-123-456"
        self.enterContext(
            patch.object(ssh_config.shutil, "which", return_value="/bin/gcloud")
        )
        self.execute = self.enterContext(
            patch.object(ssh_config.subprocess, "run", return_value=Mock(returncode=0))
        )
        self.block = ssh_config.alias(
            self.name, "42", short="cpu", zone="us-west4-b", **self.scope
        )

    def test_forwarding_survives_alias_refresh_for_both_kinds(self):
        for kind in ("cpu", "gpu"):
            vm = f"vp-{kind}-123-456"
            options = dict(short=kind, zone="us-west4-b", **self.scope)
            default = ssh_config.alias(vm, "42", **options)
            enabled = ssh_config.alias(vm, "42", **options, forward_agent=True)
            self.assertEqual(
                enabled, default.replace("ForwardAgent no", "ForwardAgent yes")
            )
            self.assertEqual(
                ssh_config.update(default, enabled, kind, **self.scope), enabled
            )
            self.assertEqual(
                ssh_config.update(enabled, default, kind, **self.scope), default
            )

    def test_iap_route_and_unrelated_aliases(self):
        self.assertIn(
            "--project=example-project --account=user@example.invalid --zone=us-west4-b",
            self.block,
        )
        self.assertIn("StrictHostKeyChecking yes", self.block)
        self.assertIn("ForwardAgent no", self.block)
        old = "Host remote\n    User existing\nHost *\n    ServerAliveInterval 5\n"
        updated = ssh_config.update(old, self.block, "cpu", **self.scope)
        self.assertEqual(updated, self.block + old)
        self.assertEqual(
            ssh_config.update(updated, "", "cpu", released=self.name, **self.scope), old
        )
        self.assertEqual(
            ssh_config.update(
                updated, "", "cpu", released="vp-cpu-9-9", **self.scope
            ),
            updated,
        )

    def test_foreign_and_unmanaged_aliases_are_preserved(self):
        for override in (
            {"project": "different-project"},
            {"account": "other@example.invalid"},
        ):
            scope = self.scope | override
            self.assertEqual(
                ssh_config.update(self.block, "", "cpu", **scope), self.block
            )
            with self.assertRaisesRegex(ValueError, "different project or account"):
                ssh_config.update(self.block, self.block, "cpu", **scope)
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            ssh_config.update(
                "Host CPU another\n    User other\n", self.block, "cpu", **self.scope
            )

    def test_modified_proxy_cannot_be_overwritten_or_removed(self):
        foreign = self.block.replace(self.name, "other-cpu-1-2")
        for replacement in ("", self.block):
            with self.assertRaisesRegex(ValueError, "proxy"):
                ssh_config.update(foreign, replacement, "cpu", **self.scope)

    def test_wrong_worker_and_invalid_route_rejected_before_ssh(self):
        self.execute.reset_mock()
        for vm, zone in (
            ("other-cpu-123-456", "us-west4-b"),
            (self.name, "zone\n    User invalid"),
        ):
            with self.assertRaises(ValueError):
                ssh_config.alias(vm, "42", short="cpu", zone=zone, **self.scope)
        self.execute.assert_not_called()

    def test_global_forwarding_cannot_override_a_private_alias(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.object(ssh_config, "_verify") as verify,
        ):
            path = Path(tmp) / ".ssh/config"
            path.parent.mkdir()
            original = "ForwardAgent yes\n"
            path.write_text(original)
            self.execute.return_value.stdout = "forwardagent yes\n"
            with self.assertRaisesRegex(RuntimeError, "override ForwardAgent"):
                ssh_config.sync("cpu", self.name, "42", zone="us-west4-b", **self.scope)
            verify.assert_not_called()
            self.assertEqual(path.read_text(), original)

    def test_failed_probe_preserves_original_config(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
        ):
            path = Path(tmp) / ".ssh/config"
            path.parent.mkdir()
            original = b"Host remote\n    User existing\n"
            path.write_bytes(original)
            self.execute.return_value.stdout = "wrong-host"
            with self.assertRaisesRegex(RuntimeError, "wrong host"):
                ssh_config.sync("cpu", self.name, "42", zone="us-west4-b", **self.scope)
            self.assertEqual(path.read_bytes(), original)
