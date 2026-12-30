"""Exercise the same NAT policy at placement, launch and release."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import network
from vp.cloud import ApiError

PROJECT = "research-lab"
WORKFLOW = f"projects/{PROJECT}/locations/europe-west1/workflows/vp-nat-cleanup"
WORKER = f"vp-worker@{PROJECT}.iam.gserviceaccount.com"
CLEANUP = f"vp-cleanup@{PROJECT}.iam.gserviceaccount.com"
REGION = "asia-east1"
VPC = "project/global/networks/default"
SUBNET = f"project/regions/{REGION}/subnetworks/default"
SUB = {"network": VPC, "selfLink": SUBNET}
ID = "abc12345-1234-4321-8000-abcdef123456"
NAME = "vp-" + ID
NAT = {
    "name": NAME,
    "natIpAllocateOption": "AUTO_ONLY",
    "sourceSubnetworkIpRangesToNat": "LIST_OF_SUBNETWORKS",
    "subnetworks": [{"name": SUBNET, "sourceIpRangesToNat": ["PRIMARY_IP_RANGE"]}],
}
ROUTER = {"id": "42", "name": NAME, "description": NAME, "network": VPC, "nats": [NAT]}
ACTIVE = {"state": "ACTIVE", "argument": json.dumps({"region": REGION})}


def client(*responses):
    result = Mock(
        project=PROJECT,
        account="operator@example.org",
        service_account=WORKER,
        workflow=WORKFLOW,
    )
    result.settings.workflow_region = "europe-west1"
    result.call.side_effect = responses
    return result


def instances(public=False):
    nic = {"subnetwork": SUBNET}
    if public:
        nic["accessConfigs"] = [{"type": "ONE_TO_ONE_NAT"}]
    vm = {"name": "other", "status": "TERMINATED", "networkInterfaces": [nic]}
    return {"items": {"zones/asia-east1-a": {"instances": [vm]}}}


class NetworkTests(unittest.TestCase):
    def setUp(self):
        """Keep subnet hints local to each simulated project."""
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))

    def test_preview_cache_expires_and_admission_preserves_denial(self):
        """Only planning may reuse a hint; an explicit provider denial wins."""
        private = dict(SUB, privateIpGoogleAccess=True)
        refusal = ApiError(403, "Region restricted by policy.\nRequest ID: abc.")
        cloud = client(private, private, refusal)
        with patch.object(network.time, "time", return_value=100) as clock:
            network.egress(cloud, REGION, "auto", cached=True)
            clock.return_value += network.SUBNET_TTL - 1
            network.egress(cloud, REGION, "auto", cached=True)
            self.assertEqual(cloud.call.call_count, 1)
            clock.return_value += 1
            network.egress(cloud, REGION, "auto", cached=True)
            self.assertEqual(cloud.call.call_count, 2)
            with self.assertRaises(ApiError) as caught:
                network.ensure(cloud, REGION, "auto")
            self.assertIs(caught.exception, refusal)

    def test_cache_scope_corruption_and_refresh(self):
        """Separate identities, tolerate a partial file and refresh changed access."""
        private = dict(SUB, privateIpGoogleAccess=True)
        cloud = client(private, private, private, private, SUB, {})
        network.egress(cloud, REGION, "auto", cached=True)
        next(self.home.rglob("*.json")).write_text("{")
        network.egress(cloud, REGION, "auto", cached=True)
        cloud.project = "other-project"
        network.egress(cloud, REGION, "auto", cached=True)
        cloud.account = "other@example.org"
        network.egress(cloud, REGION, "auto", cached=True)
        self.assertEqual(cloud.call.call_count, 4)
        self.assertTrue(network.egress(cloud, REGION, "auto", cached=False)["create"])

    def test_auto_rechecks_private_access_at_admission(self):
        """A disabled subnet needs the managed gateway even after a private preview."""
        cloud = client(
            dict(SUB, privateIpGoogleAccess=True), SUB, {"items": [ROUTER]}, ACTIVE
        )
        self.assertEqual(
            network.summary(network.ensure(cloud, REGION, "auto")), "Private"
        )
        self.assertEqual(cloud.call.call_count, 1)
        self.assertEqual(network.ensure(cloud, REGION, "auto")["nat"], NAME)

    def test_private_rechecks_access_without_falling_back_to_nat(self):
        cloud = client(dict(SUB, privateIpGoogleAccess=True), SUB)
        self.assertFalse(network.egress(cloud, REGION, "private")["create"])
        with self.assertRaisesRegex(ValueError, "Private Google Access is disabled"):
            network.ensure(cloud, REGION, "private")
        self.assertEqual(cloud.call.call_count, 2)

    def test_private_access_does_not_replace_existing_policy(self):
        """A job requiring general internet access still needs the requested gateway."""
        cloud = client(dict(SUB, privateIpGoogleAccess=True), {})
        with self.assertRaisesRegex(ValueError, "No existing"):
            network.ensure(cloud, REGION, "existing")

    def test_only_live_owner_and_unchanged_router_qualify(self):
        for router, execution in (
            (ROUTER, None),
            (ROUTER, dict(ACTIVE, state="FAILED")),
            (ROUTER, dict(ACTIVE, argument='{"region":"us-east4"}')),
            (dict(ROUTER, interfaces=[{}]), ACTIVE),
            (dict(ROUTER, description="changed"), ACTIVE),
            (dict(ROUTER, nats=[NAT, NAT]), ACTIVE),
        ):
            with self.subTest(router=router, execution=execution):
                cloud = client(SUB, {"items": [router]}, execution)
                with self.assertRaisesRegex(ValueError, "--nat existing"):
                    network.ensure(cloud, REGION)
                self.assertTrue(
                    all(len(call.args) == 1 for call in cloud.call.call_args_list)
                )

    def test_existing_never_provisions_after_a_plan(self):
        cloud = client(SUB, {})
        with self.assertRaisesRegex(ValueError, "No existing"):
            network.ensure(cloud, REGION, "existing")
        self.assertEqual(cloud.call.call_count, 2)

    @patch.object(network.time, "sleep")
    def test_temporary_router_is_shared_with_cleanup_execution(self, sleep):
        route = {"items": [ROUTER]}
        cloud = client(
            SUB,
            {},
            {"name": WORKFLOW + "/executions/" + ID},
            ACTIVE,
            SUB,
            route,
            ACTIVE,
            SUB,
            route,
            ACTIVE,
        )
        first = network.ensure(cloud, REGION)
        self.assertTrue(first["managed"])
        self.assertEqual(first["execution"], ID)
        self.assertEqual(first, network.ensure(cloud, REGION))
        writes = [call for call in cloud.call.call_args_list if len(call.args) > 1]
        self.assertEqual(len(writes), 1)
        url = f"https://workflowexecutions.googleapis.com/v1/{WORKFLOW}/executions"
        self.assertEqual(writes[0].args[:2], (url, "POST"))
        self.assertEqual(cloud.call.call_args.args[0], f"{url}/{ID}")
        self.assertEqual(json.loads(writes[0].args[2]["argument"]), {"region": REGION})

    def test_list_tracks_private_stopped_workers_across_pages(self):
        cloud = client(
            {"items": {"regions/asia-east1": {"routers": [ROUTER]}}},
            ACTIVE,
            dict(instances(public=True), nextPageToken="more"),
            instances(),
        )
        (row,) = network.inventory(cloud)
        self.assertEqual(row["nat"], NAME)
        self.assertEqual(
            row["workers"],
            [{"zone": "asia-east1-a", "name": "other", "status": "TERMINATED"}],
        )
        self.assertIn("pageToken=more", cloud.call.call_args.args[0])

    def test_release_never_deletes_a_router_or_masks_cloud_failure(self):
        prior = network.gateway(client(ACTIVE), REGION, ROUTER, SUBNET)
        for calls, expected in (
            ([ROUTER, ACTIVE, instances()], "retained for 1 private VM"),
            (
                [ROUTER, ACTIVE, {}],
                (
                    f"Cloud NAT in {REGION} is idle. The workflow checks for private VMs every 4 minutes.\n"
                    "If it finds none, it checks again 30 seconds later before removing the gateway and router."
                ),
            ),
            ([None], "removed"),
            ([ROUTER, ACTIVE, {"unreachables": ["zone"]}], "Could not confirm"),
            ([ROUTER, dict(ACTIVE, state="FAILED")], "Could not confirm"),
            ([ApiError(403, "access denied")], "Could not confirm"),
        ):
            cloud = client(*calls)
            self.assertIn(expected, network.after_release(cloud, REGION, prior))
            self.assertTrue(
                all(len(call.args) == 1 for call in cloud.call.call_args_list)
            )

    def test_existing_policy_requires_no_workflow_permissions(self):
        cloud = client(SUB, {"items": [ROUTER]})
        self.assertEqual(network.ensure(cloud, REGION, "existing")["nat"], NAME)
        self.assertEqual(cloud.call.call_count, 2)

    def test_existing_policy_reuses_external_nat_without_cleanup(self):
        router = dict(ROUTER, name="shared", nats=[dict(NAT, name="external")])
        cloud = client(SUB, {"items": [router]})
        net = network.ensure(cloud, REGION, "existing")
        self.assertFalse(net["managed"])
        self.assertEqual(
            network.after_release(cloud, REGION, net),
            "Existing NAT external left in place.",
        )
        self.assertEqual(cloud.call.call_count, 2)

    def test_launch_surfaces_workflow_remediation_without_repairing_iam(self):
        for status in (403, 404):
            cloud = client(SUB, {}, ApiError(status, "workflow unavailable"))
            with (
                patch.object(network.subprocess, "run", side_effect=AssertionError),
                self.assertRaisesRegex(RuntimeError, "vp init --admin"),
            ):
                network.ensure(cloud, REGION)
            self.assertEqual(cloud.call.call_count, 3)


class NatSetup(unittest.TestCase):
    def setUp(self):
        self.runner = self.enterContext(patch.object(network.subprocess, "run"))
        self.runner.return_value = subprocess.CompletedProcess(
            [], 0, stdout='{"bindings":[]}'
        )
        self.manager = {
            "state": "ACTIVE",
            "labels": {"managed_by": "vp"},
            "serviceAccount": f"projects/{PROJECT}/serviceAccounts/123456",
            "sourceContents": network.SOURCE.read_text(),
        }
        self.account = {"email": CLEANUP, "uniqueId": "123456"}
        self.roles = [
            {"includedPermissions": list(group)}
            for group in (network.CLEANUP, network.INVOKE)
        ]
        self.grants = [
            {
                "role": f"projects/{PROJECT}/roles/{name}",
                "members": ["serviceAccount:" + identity],
            }
            for name, identity in (
                ("vpNatCleanup", CLEANUP),
                ("vpNatInvoker", WORKER),
            )
        ]

    def test_admin_installs_missing_resources_with_bound_identity(self):
        cloud = client(None, None, None, None)
        self.assertTrue(network.setup(cloud))
        self.assertEqual(
            [request.args[0] for request in cloud.call.call_args_list],
            [
                f"https://workflows.googleapis.com/v1/{WORKFLOW}",
                f"https://iam.googleapis.com/v1/projects/{PROJECT}/serviceAccounts/{CLEANUP}",
                f"https://iam.googleapis.com/v1/projects/{PROJECT}/roles/vpNatCleanup",
                f"https://iam.googleapis.com/v1/projects/{PROJECT}/roles/vpNatInvoker",
            ],
        )
        calls = [call.args[0] for call in self.runner.call_args_list]
        for command in calls:
            self.assertIn("--account=operator@example.org", command)
            self.assertIn(f"--project={PROJECT}", command)
        self.assertEqual(
            calls[1][1:5], ["iam", "service-accounts", "create", "vp-cleanup"]
        )
        self.assertIn("--member=serviceAccount:" + CLEANUP, calls[3])
        self.assertIn(
            "--permissions=workflows.executions.create,workflows.executions.get",
            calls[4],
        )
        self.assertIn("--member=serviceAccount:" + WORKER, calls[5])
        self.assertEqual(
            calls[-1][1:4], ["workflows", "deploy", "vp-nat-cleanup"]
        )
        self.assertIn("--service-account=" + CLEANUP, calls[-1])
        self.assertIn("--location=europe-west1", calls[-1])
        self.assertIn("--labels=managed_by=vp", calls[-1])
        self.assertIn("--source=" + str(network.SOURCE), calls[-1])

    def test_readiness_and_repeat_setup_use_only_reads(self):
        self.runner.return_value.stdout = json.dumps({"bindings": self.grants})
        cloud = client(*([self.manager, self.account, *self.roles] * 2))
        self.assertTrue(network.ready(cloud))
        self.assertFalse(network.setup(cloud))
        self.assertTrue(all(len(c.args) == 1 for c in cloud.call.call_args_list))
        self.assertEqual(
            [c.args[0][1:3] for c in self.runner.call_args_list],
            [["projects", "get-iam-policy"]] * 2,
        )

    def test_doctor_flags_missing_grants_and_admin_repairs_only_the_grant(self):
        self.runner.return_value.stdout = json.dumps({"bindings": self.grants[:1]})
        cloud = client(*([self.manager, self.account, *self.roles] * 2))
        self.assertFalse(network.ready(cloud))
        self.assertEqual(self.runner.call_count, 1)
        self.assertTrue(network.setup(cloud))
        self.assertEqual(self.runner.call_count, 3)
        self.assertIn(
            "--member=serviceAccount:" + WORKER, self.runner.call_args.args[0]
        )

    def test_foreign_workflow_or_worker_identity_stops_before_mutation(self):
        cloud = client(dict(self.manager, labels={}))
        with self.assertRaisesRegex(ValueError, "outside vp"):
            network.setup(cloud)
        cloud.account = WORKER
        with self.assertRaisesRegex(ValueError, "Workers cannot"):
            network.setup(cloud)
        self.runner.assert_not_called()

    def test_conflicting_role_refused_before_creating_account(self):
        with self.assertRaisesRegex(ValueError, "Conflicting role"):
            network.setup(
                client(
                    None, None, {"includedPermissions": ["compute.instances.delete"]}
                )
            )
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(
            self.runner.call_args.args[0][1:3], ["projects", "get-iam-policy"]
        )

    def test_cleanup_project_comes_from_execution(self):
        source = network.SOURCE.read_text()
        self.assertIn('project: ${sys.get_env("GOOGLE_CLOUD_PROJECT_ID")}', source)
        self.assertIn(
            'owner: ${"vp-" + sys.get_env("GOOGLE_CLOUD_WORKFLOW_EXECUTION_ID")}',
            source,
        )
        self.assertNotIn("args.project", source)
        self.assertIn("current.id != original.id", source)
        self.assertIn("seconds: 240", source)
        self.assertIn("seconds: 30", source)
