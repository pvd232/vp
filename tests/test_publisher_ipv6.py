"""Exercise the read-only, isolated IPv6 publication route."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from vp import regional


class PublisherIPv6Tests(unittest.TestCase):
    def setUp(self):
        self.cloud = SimpleNamespace(
            project="demo",
            service_account="worker@demo.iam.gserviceaccount.com",
            account="operator@example.org",
            call=self.read,
        )
        self.stage = {
            "publisher_network": "ipv6",
            "region": "us-central1",
            "service_account": "publisher@demo.iam.gserviceaccount.com",
            "gpu_account": self.cloud.service_account,
            "machine": "e2-standard-2",
            "cpu": "vp-continuation",
            "cpu_zone": "us-central1-a",
            "boot_source": "boot",
            "source": "workspace",
            "disk_id": "1",
            "operation": "operation",
            "token_secret": "secret",
            "bucket": "stage",
            "repository": "user/results",
        }
        self.record = {
            "project": "demo",
            "lease": "lease",
            "owner": "owner",
            "code_project": "demo",
            "handoff": self.stage,
        }
        self.subnet = {
            "selfLink": "projects/demo/regions/us-central1/subnetworks/vp-gateway",
            "network": "projects/demo/global/networks/vp-gateway",
            "privateIpGoogleAccess": True,
            "stackType": "IPV4_IPV6",
            "ipv6AccessType": "EXTERNAL",
        }
        self.gateway = "vp-gateway@demo.iam.gserviceaccount.com"
        self.rule = {
            "direction": "INGRESS",
            "targetServiceAccounts": [self.gateway],
            "allowed": [{"IPProtocol": "tcp"}],
        }
        self.routers = []
        self.policies = {}
        self.enterContext(
            patch.object(regional.network, "ensure", side_effect=AssertionError)
        )

    def read(self, path):
        if path == "/regions/us-central1/subnetworks/vp-gateway":
            return self.subnet
        if path == "/regions/us-central1/routers":
            return {"nextPageToken": "more"}
        if path == "/regions/us-central1/routers?pageToken=more":
            return {"items": self.routers}
        if path == "/global/networks/vp-gateway/getEffectiveFirewalls":
            return {"firewalls": [self.rule]}
        if path.startswith(
            "/regions/us-central1/firewallPolicies/getEffectiveFirewalls?"
        ):
            return self.policies
        self.fail(path)

    def test_no_external_ipv4_or_fallback_even_after_restart(self):
        self.assertFalse(regional._direct(self.stage))
        gateway = regional._gateway(self.cloud, self.record)
        body = regional._cpu_body(self.record, gateway["subnet"])
        self.assertNotIn("tags", body)
        (nic,) = body["networkInterfaces"]
        self.assertNotIn("accessConfigs", nic)
        self.assertEqual(
            nic["ipv6AccessConfigs"],
            [{"type": "DIRECT_IPV6", "networkTier": "PREMIUM"}],
        )
        regional._check_interface(self.record, nic)
        for key, value in (
            ("accessConfigs", [{"type": "ONE_TO_ONE_NAT"}]),
            ("ipv6AccessConfigs", []),
            ("subnetwork", "wrong"),
            ("network", "wrong"),
            ("stackType", "IPV4_ONLY"),
        ):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                regional._check_interface(self.record, {**nic, key: value})

    def test_rejects_unsafe_gateway(self):
        for item, change in (
            (self.subnet, {"privateIpGoogleAccess": False}),
            (self.subnet, {"ipv6AccessType": "INTERNAL"}),
            (self.subnet, {"network": "projects/other/global/networks/vp-gateway"}),
            (self.stage, {"service_account": self.gateway}),
            (self.rule, {"targetServiceAccounts": []}),
            (self.rule, {"targetServiceAccounts": [self.stage["service_account"]]}),
            (self.policies, {"firewallPolicys": [{"rules": [{"action": "allow"}]}]}),
        ):
            with (
                self.subTest(change=change),
                patch.dict(item, change),
                self.assertRaises(ValueError),
            ):
                regional._gateway(self.cloud, self.record)

    def test_checks_all_router_pages_only_in_publisher_network(self):
        self.routers.append(
            {"network": "projects/demo/global/networks/default", "nats": [{}]}
        )
        regional._gateway(self.cloud, self.record)
        self.routers.append({"network": self.subnet["network"], "nats": [{}]})
        with self.assertRaisesRegex(ValueError, "NAT-free"):
            regional._gateway(self.cloud, self.record)
