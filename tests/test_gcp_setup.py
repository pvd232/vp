"""Offline checks for project inspection and administrator bootstrap."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from vp import gcp_setup, network
from vp.cloud import ApiError

PLANNING = (
    "compute.advice.capacity",
    "compute.machineTypes.get",
    "compute.projects.get",
    "compute.regions.get",
    "compute.regions.list",
    "compute.routers.list",
    "compute.subnetworks.get",
)


class Fixture:
    project = "fixture-project"
    account = "admin@fixture-project.iam.gserviceaccount.com"
    service_account = "worker@fixture-project.iam.gserviceaccount.com"

    def __init__(self):
        self.settings = SimpleNamespace(regions=("us-east1",))
        self.enabled = set(gcp_setup.SERVICES)
        self.worker = {"email": self.service_account}
        self.billing = True
        self.writes = []
        self.denied = set()
        self.pending = False
        self.gpu_limit = 1
        self.queries = []
        self.missing = set()
        self.billing_api_required = False
        self.service_metadata = None
        self.worker_denied = False
        self.inventory_role = {"includedPermissions": ["compute.instances.list"]}
        self.planning_role = {"includedPermissions": list(PLANNING)}

    def call(self, path, method="GET", body=None, *, missing=False):
        if (
            path
            == f"{network.IAM}/projects/{self.project}/roles/vpWorkerInventory"
            and missing
        ):
            return self.inventory_role
        if (
            path
            == f"{network.IAM}/projects/{self.project}/roles/vpWorkerPlanning"
            and missing
        ):
            return self.planning_role
        if path == "/aggregated/instances?maxResults=1&fields=kind":
            if "compute.instances.list" in self.missing:
                raise ApiError(403, "compute.instances.list denied")
            return {"kind": "compute#instanceAggregatedList"}
        if method == "POST" and path.endswith(":testIamPermissions"):
            self.queries.append((path, body))
            return {"permissions": sorted(set(body["permissions"]) - self.missing)}
        if method != "GET":
            self.writes.append((path, method, body))
            if method == "POST" and path.endswith(":enable"):
                if not self.pending:
                    self.enabled.add(path.split("/")[-1].split(":")[0])
                return {"done": not self.pending}
            if method == "POST" and path.endswith("/serviceAccounts"):
                self.worker = {
                    "email": body["accountId"]
                    + "@fixture-project.iam.gserviceaccount.com"
                }
                return self.worker
            raise AssertionError(path)
        if (
            path
            == "https://cloudresourcemanager.googleapis.com/v1/projects/fixture-project"
        ):
            if self.service_metadata:
                raise ApiError(403, "Resource Manager access denied")
            return {
                "projectId": self.project,
                "projectNumber": "123",
                "lifecycleState": "ACTIVE",
            }
        if (
            path
            == "https://cloudbilling.googleapis.com/v1/projects/fixture-project/billingInfo"
        ):
            if (
                self.billing_api_required
                and "cloudbilling.googleapis.com" not in self.enabled
            ):
                raise ApiError(403, "Cloud Billing API disabled")
            return {"billingEnabled": self.billing}
        if (
            path
            == "https://serviceusage.googleapis.com/v1/projects/fixture-project/services/cloudresourcemanager.googleapis.com"
        ):
            return self.service_metadata
        if path.startswith(
            "https://serviceusage.googleapis.com/v1/projects/123/services/"
        ):
            api = path.split("/")[-1]
            if api in self.denied:
                raise ApiError(403, "denied")
            return {"state": "ENABLED" if api in self.enabled else "DISABLED"}
        if (
            path
            == f"https://iam.googleapis.com/v1/projects/{self.project}/serviceAccounts/{self.service_account}"
            and missing
        ):
            if self.worker_denied:
                raise ApiError(403, "iam.serviceAccounts.get denied")
            return self.worker
        if path == "":
            return {"quotas": [{"metric": "CPUS_ALL_REGIONS", "limit": 16, "usage": 1}]}
        if path in ("/regions/us-east1", "/regions/us-east4"):
            return {
                "quotas": [
                    {"metric": "CPUS", "limit": 8, "usage": 1},
                    {"metric": "NVIDIA_L4_GPUS", "limit": self.gpu_limit, "usage": 0},
                ]
            }
        raise AssertionError(path)


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.cloud = Fixture()
        self.grant = {
            "role": f"projects/{self.cloud.project}/roles/vpWorkerInventory",
            "members": ["serviceAccount:" + self.cloud.service_account],
        }
        self.planning = dict(
            self.grant,
            role=f"projects/{self.cloud.project}/roles/vpWorkerPlanning",
        )
        self.policy = self.enterContext(
            patch.object(network, "bindings", return_value=[self.grant, self.planning])
        )
        self.command = self.enterContext(
            patch.object(network, "_gcloud", side_effect=AssertionError)
        )

    def test_inventory_preview_apply_and_repeat(self):
        self.cloud.settings.nat = "existing"
        self.cloud.inventory_role = None
        self.policy.return_value = [self.planning]
        row = next(
            r for r in gcp_setup.inspect(self.cloud) if r["name"] == "worker inventory"
        )
        self.assertEqual(row["status"], "error")
        self.assertIn("compute.instances.list", row["detail"])
        self.assertIn(self.cloud.service_account, row["detail"])
        self.command.assert_not_called()

        def apply(cloud, *args):
            if args[:3] == ("iam", "roles", "create"):
                self.assertEqual(args[3], "vpWorkerInventory")
                self.assertEqual(args[-1], "--permissions=compute.instances.list")
                cloud.inventory_role = {
                    "includedPermissions": ["compute.instances.list"]
                }
            else:
                self.assertEqual(
                    args,
                    (
                        "projects",
                        "add-iam-policy-binding",
                        cloud.project,
                        "--member=serviceAccount:" + cloud.service_account,
                        "--role=" + self.grant["role"],
                        "--condition=None",
                    ),
                )
                self.policy.return_value = [self.grant, self.planning]

        self.command.side_effect = apply
        for _ in range(2):
            self.assertEqual(self.findings(True)["worker inventory"], "ok")
        self.assertEqual(self.command.call_count, 2)

    def test_fresh_project_grants_both_readers_once(self):
        self.cloud.inventory_role = self.cloud.planning_role = None
        policy = self.policy.return_value = []
        expected = {
            "vpWorkerInventory": (
                self.grant,
                "inventory_role",
                ("compute.instances.list",),
            ),
            "vpWorkerPlanning": (self.planning, "planning_role", PLANNING),
        }

        def apply(cloud, *args):
            if args[:3] == ("iam", "roles", "create"):
                _, field, permissions = expected[args[3]]
                self.assertEqual(args[-1], "--permissions=" + ",".join(permissions))
                setattr(cloud, field, {"includedPermissions": list(permissions)})
            else:
                grant, _, _ = expected[args[4].rsplit("/", 1)[1]]
                self.assertEqual(
                    args,
                    (
                        "projects",
                        "add-iam-policy-binding",
                        cloud.project,
                        "--member=serviceAccount:" + cloud.service_account,
                        "--role=" + grant["role"],
                        "--condition=None",
                    ),
                )
                policy.append(grant)

        self.command.side_effect = apply
        for _ in range(2):
            self.assertEqual(set(self.findings(True).values()), {"ok"})
        self.assertEqual(self.command.call_count, 4)
        self.assertCountEqual(policy, [self.grant, self.planning])

    def test_planning_upgrade_preview_apply_and_repeat(self):
        self.cloud.settings.nat = "existing"
        self.cloud.planning_role = None
        self.policy.return_value = [self.grant]
        preview = next(
            r for r in gcp_setup.inspect(self.cloud) if r["name"] == "worker planning"
        )
        self.assertEqual(preview["status"], "error")
        for name in (*PLANNING, self.cloud.service_account, "vpWorkerPlanning"):
            self.assertIn(name, preview["detail"])
        self.command.assert_not_called()

        def apply(cloud, *args):
            if args[:3] == ("iam", "roles", "create"):
                self.assertEqual(args[3], "vpWorkerPlanning")
                self.assertEqual(args[-1], "--permissions=" + ",".join(PLANNING))
                cloud.planning_role = {"includedPermissions": list(PLANNING)}
            else:
                self.assertEqual(
                    args,
                    (
                        "projects",
                        "add-iam-policy-binding",
                        cloud.project,
                        "--member=serviceAccount:" + cloud.service_account,
                        "--role=" + self.planning["role"],
                        "--condition=None",
                    ),
                )
                self.policy.return_value.append(self.planning)

        self.command.side_effect = apply
        for _ in range(2):
            self.assertEqual(self.findings(True)["worker planning"], "ok")
        self.assertEqual(self.command.call_count, 2)

    def test_planning_conflict_and_unconfirmed_binding(self):
        for role in (
            {"includedPermissions": [*PLANNING, "compute.instances.create"]},
            {"includedPermissions": list(PLANNING[:-1])},
            {"includedPermissions": list(PLANNING), "stage": "DISABLED"},
        ):
            self.cloud.planning_role = role
            self.assertEqual(self.findings(True)["worker planning"], "error")
        self.command.assert_not_called()
        self.cloud.planning_role = {"includedPermissions": list(PLANNING)}
        self.policy.return_value = [
            self.grant,
            dict(self.planning, condition={"expression": "false"}),
        ]
        self.command.side_effect = None
        self.assertEqual(self.findings(True)["worker planning"], "error")
        self.command.assert_called_once()

    def test_worker_checks_each_planning_read_without_admin_visibility(self):
        self.cloud.account = self.cloud.service_account
        self.cloud.service_metadata = {"state": "ENABLED"}
        for permission in PLANNING:
            self.cloud.missing = {permission}
            row = next(
                r
                for r in gcp_setup.inspect(self.cloud)
                if r["name"] == "worker planning"
            )
            self.assertEqual(row["status"], "error")
            self.assertIn(permission, row["detail"])
            self.assertIn("init --admin --gcp fixture-project", row["fix"])
        self.cloud.missing.clear()
        statuses = self.findings()
        self.assertEqual(statuses["worker planning"], "ok")
        self.assertEqual(statuses["project"], "warning")
        self.policy.assert_not_called()
        self.command.assert_not_called()
        self.assertEqual(self.cloud.writes, [])

    def test_inventory_conflict_and_unconfirmed_binding(self):
        self.cloud.inventory_role["includedPermissions"].append(
            "compute.instances.delete"
        )
        self.assertEqual(self.findings(True)["worker inventory"], "error")
        self.command.assert_not_called()
        self.cloud.inventory_role["includedPermissions"].pop()
        self.policy.return_value = [
            self.planning,
            dict(self.grant, condition={"expression": "false"}),
        ]
        self.command.side_effect = None
        self.assertEqual(self.findings(True)["worker inventory"], "error")
        self.command.assert_called_once()

    def test_worker_checks_live_inventory_before_project_diagnostics(self):
        self.cloud.account = self.cloud.service_account
        self.cloud.service_metadata = {"state": "ENABLED"}
        self.cloud.missing = {"compute.instances.list"}
        self.assertEqual(self.findings()["worker inventory"], "error")
        self.cloud.missing.clear()
        self.assertEqual(self.findings()["worker inventory"], "ok")
        self.policy.assert_not_called()
        self.command.assert_not_called()

    def findings(self, apply=False):
        rows = gcp_setup.initialize(self.cloud, apply=apply)
        for row in rows:
            self.assertEqual(set(row), {"name", "status", "detail", "fix"})
            self.assertIn(row["status"], ("ok", "warning", "error"))
            if row["status"] != "ok":
                self.assertTrue(row["fix"])
        return {row["name"]: row["status"] for row in rows}

    def test_inspect_and_default_are_read_only(self):
        self.cloud.worker = None
        self.cloud.enabled.clear()
        self.assertEqual(
            gcp_setup.inspect(self.cloud), gcp_setup.initialize(self.cloud)
        )
        statuses = self.findings()
        self.assertEqual(statuses["worker"], "error")
        self.assertEqual(statuses["compute.googleapis.com"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_resource_manager_bootstrap(self):
        """A disabled API can be diagnosed, then enabled during administrator setup."""
        api = "cloudresourcemanager.googleapis.com"
        self.cloud.enabled.remove(api)
        self.cloud.service_metadata = {
            "parent": "projects/123",
            "name": f"projects/123/services/{api}",
            "state": "DISABLED",
        }
        statuses = self.findings()
        self.assertEqual(statuses[api], "error")
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual(self.findings(True)[api], "ok")
        self.assertEqual(len(self.cloud.writes), 1)
        self.assertTrue(self.cloud.writes[0][0].endswith(api + ":enable"))

    def test_no_bootstrap_on_iam_denial(self):
        """A denied project lookup cannot trigger mutations when its API is active."""
        self.cloud.service_metadata = {"state": "ENABLED"}
        self.assertEqual(self.findings(True)["project"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_prepared_project(self):
        self.cloud.settings.regions = ()
        statuses = self.findings(True)
        self.assertEqual(set(statuses.values()), {"ok"})
        self.assertIn("quota/global", statuses)
        self.assertIn("quota/us-east4", statuses)
        self.assertEqual(self.cloud.writes, [])

    def test_apply_twice(self):
        self.cloud.enabled.remove("compute.googleapis.com")
        self.cloud.worker = None
        for _ in range(2):
            self.assertEqual(set(self.findings(True).values()), {"ok"})
        enable, create = self.cloud.writes
        self.assertTrue(enable[0].endswith("/compute.googleapis.com:enable"))
        self.assertEqual(create[2]["accountId"], "worker")

    def test_disabled_billing_blocks_writes(self):
        self.cloud.billing = False
        self.cloud.enabled.clear()
        self.cloud.worker = None
        self.assertEqual(self.findings(True)["billing"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_denial_and_exhausted_quota(self):
        self.cloud.denied.add("iam.googleapis.com")
        self.cloud.gpu_limit = 0
        statuses = self.findings(True)
        self.assertEqual(statuses["iam.googleapis.com"], "error")
        self.assertEqual(statuses["quota/us-east1"], "warning")
        self.assertEqual(self.cloud.writes, [])

    def test_pending_enable(self):
        self.cloud.enabled.remove("storage.googleapis.com")
        self.cloud.pending = True
        self.assertEqual(self.findings(True)["storage.googleapis.com"], "error")
        self.assertEqual(len(self.cloud.writes), 1)

    def test_cleanup_identity_is_separate(self):
        self.cloud.settings.cleanup_service_account = self.cloud.service_account
        self.assertEqual(self.findings(True)["worker"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_invalid_project_stops_before_lookup(self):
        self.cloud.project = "../invalid"
        self.assertEqual(self.findings(True), {"project": "error"})
        self.assertEqual(self.cloud.writes, [])

    def test_existing_nat_avoids_workflow_setup_and_inspection(self):
        self.cloud.settings.nat = "existing"
        self.cloud.enabled.difference_update(
            {"workflows.googleapis.com", "workflowexecutions.googleapis.com"}
        )
        for apply in (True, False):
            statuses = self.findings(apply)
            self.assertNotIn("workflows.googleapis.com", statuses)
            self.assertNotIn("workflowexecutions.googleapis.com", statuses)
            self.assertEqual(set(statuses.values()), {"ok"})
        self.assertEqual(self.cloud.writes, [])

    def test_worker_and_cleanup_identities_cannot_administer_project(self):
        self.cloud.enabled.clear()
        for identity in (
            self.cloud.service_account,
            "vp-cleanup@fixture-project.iam.gserviceaccount.com",
        ):
            self.cloud.account = identity
            self.assertEqual(self.findings(True)["worker"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_worker_scope_validated_before_any_service_changes(self):
        self.cloud.enabled.clear()
        for email in (
            "vp-cleanup@fixture-project.iam.gserviceaccount.com",
            "worker@other-project.iam.gserviceaccount.com",
        ):
            self.cloud.service_account = email
            self.assertEqual(self.findings(True)["worker"], "error")
        self.assertEqual(self.cloud.writes, [])

    def test_service_usage_denial_only_warns_for_ordinary_inspection(self):
        self.cloud.account = "developer@example.org"
        self.cloud.denied.add("iam.googleapis.com")
        self.cloud.worker_denied = True
        statuses = self.findings()
        self.assertEqual(statuses["iam.googleapis.com"], "warning")
        self.assertEqual(statuses["worker"], "warning")
        self.assertEqual(statuses["compute access"], "ok")
        self.assertEqual(self.cloud.writes, [])

    def test_billing_api_bootstrap_rechecks_billing_before_other_changes(self):
        self.cloud.billing_api_required = True
        self.cloud.enabled.clear()
        self.cloud.billing = False
        self.cloud.worker = None
        self.assertEqual(self.findings()["billing"], "warning")
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual(self.findings(True)["billing"], "error")
        self.assertEqual(len(self.cloud.writes), 1)
        self.assertTrue(
            self.cloud.writes[0][0].endswith("/cloudbilling.googleapis.com:enable")
        )

    @patch("vp.gcp_setup.time.sleep")
    def test_billing_activation_delay(self, sleep):
        self.cloud.enabled.discard("cloudbilling.googleapis.com")
        actual = self.cloud.call
        failures = [1, 2]

        def delayed(url, *args, **kwargs):
            if url.endswith("/billingInfo") and failures:
                failures.pop()
                raise ApiError(403, "activation pending")
            return actual(url, *args, **kwargs)

        with patch.object(self.cloud, "call", side_effect=delayed):
            self.assertEqual(self.findings(True)["billing"], "ok")
        sleep.assert_called_once_with(1)

    def test_iam_api_pending_blocks_worker_creation(self):
        self.cloud.enabled.remove("iam.googleapis.com")
        self.cloud.pending = True
        self.cloud.worker = None
        statuses = self.findings(True)
        self.assertEqual(statuses["iam.googleapis.com"], "error")
        self.assertEqual(statuses["worker"], "error")
        self.assertEqual(len(self.cloud.writes), 1)

    def test_nested_access_diagnostic_targets_active_principal_only(self):
        self.cloud.account = self.cloud.service_account
        self.cloud.missing = {"compute.instances.create", "iam.serviceAccounts.actAs"}
        rows = gcp_setup.inspect(self.cloud)
        probe = next(row for row in rows if row["name"] == "nested compute")
        self.assertEqual(probe["status"], "warning")
        for permission in self.cloud.missing:
            self.assertIn(permission, probe["detail"])
        self.assertIn(self.cloud.account, probe["fix"])
        planning, project, service = self.cloud.queries
        self.assertEqual(planning[1], {"permissions": list(PLANNING)})
        self.assertEqual(
            project[0],
            "https://cloudresourcemanager.googleapis.com/v1/projects/fixture-project:testIamPermissions",
        )
        self.assertEqual(
            service[0],
            f"https://iam.googleapis.com/v1/projects/fixture-project/serviceAccounts/{self.cloud.account}:testIamPermissions",
        )
        self.assertEqual(service[1], {"permissions": ["iam.serviceAccounts.actAs"]})
        self.assertEqual(self.cloud.writes, [])

    def test_pending_workflow_blocks_writes_until_ready(self):
        api = "workflows.googleapis.com"
        self.cloud.enabled.remove(api)
        self.cloud.pending = True
        self.cloud.worker = None
        self.assertEqual(self.findings(True)[api], "error")
        self.assertEqual(len(self.cloud.writes), 1)
        self.assertIsNone(self.cloud.worker)
        self.cloud.enabled.add(api)
        self.assertEqual(set(self.findings(True).values()), {"ok"})
        self.assertEqual(len(self.cloud.writes), 2)
        self.assertTrue(self.cloud.writes[1][0].endswith("/serviceAccounts"))

    @patch("vp.gcp_setup.time.sleep")
    def test_waits_for_named_activation_before_creating_worker(self, sleep):
        api = "iam.googleapis.com"
        self.cloud.enabled.remove(api)
        self.cloud.worker = None
        self.cloud.pending = True
        original = self.cloud.call

        def response(path, method="GET", body=None, **kwargs):
            if path == "https://serviceusage.googleapis.com/v1/operations/check":
                self.assertIsNone(self.cloud.worker)
                self.cloud.enabled.add(api)
                return {"done": True}
            data = original(path, method, body, **kwargs)
            if path.endswith(":enable"):
                data["name"] = "operations/check"
            return data

        with patch.object(self.cloud, "call", side_effect=response):
            self.assertEqual(set(self.findings(True).values()), {"ok"})
        sleep.assert_called_once()
        self.assertEqual(len(self.cloud.writes), 2)
