"""Check provisioning, retry and release against a simulated GitHub key list."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import deploy_keys, leases


class DeployKeys(unittest.TestCase):
    def setUp(self):
        self.lease = {
            "name": "vp-cpu-10-1",
            "id": "101",
            "owner": "a" * 32,
            "project": "demo",
            "zone": "us-west4-a",
        }
        self.host = (self.lease, [], [])
        self.origin = "git@github.com:example/demo.git"
        self.public = "ssh-ed25519 " + "a" * 68
        self.keys = [
            {"title": "other", "id": 3, "key": self.public, "read_only": False}
        ]

        def api(path, method="GET", data=None):
            if method == "POST":
                self.keys.append(dict(data, id=4))
                return self.keys[-1]
            if method == "DELETE":
                self.assertEqual(path, "repos/example/demo/keys/4")
                self.keys.pop()
                return
            return [self.keys]

        self.enterContext(
            patch.object(
                leases, "STATE", Path(self.enterContext(tempfile.TemporaryDirectory()))
            )
        )
        self.enterContext(patch.object(deploy_keys, "_api", side_effect=api))
        self.remote = self.enterContext(
            patch.object(deploy_keys, "_public_key", return_value=self.public)
        )

    def test_idempotent_grant_scoped_revocation(self):
        for _ in range(2):
            deploy_keys.provision(self.host, self.lease, self.origin)
        self.assertEqual(len(self.keys), 2)
        self.assertFalse(self.keys[-1]["read_only"])
        deploy_keys.revoke(self.lease)
        deploy_keys.revoke(self.lease)
        self.assertEqual([key["id"] for key in self.keys], [3])

    def test_expired_worker_requires_absent_disk_and_vm(self):
        deploy_keys.provision(self.host, self.lease, self.origin)
        current = dict(self.lease, name="vp-gpu-10-2")
        cloud = Mock(project="demo")
        cloud.call.return_value = {}
        with patch.object(leases, "resources", side_effect=[(None, {}), (None, None)]):
            deploy_keys.reap(cloud, current)
            self.assertEqual(len(self.keys), 2)
            deploy_keys.reap(cloud, current)
            self.assertEqual(len(self.keys), 1)

    def test_keep_parent_key_until_last_child_disappears(self):
        deploy_keys.provision(self.host, self.lease, self.origin)
        current = dict(self.lease, name="vp-gpu-10-2")
        cloud = Mock(project="demo")
        cloud.call.return_value = {
            "items": {"zone": {"instances": [{"name": "child"}]}}
        }
        with patch.object(leases, "resources", return_value=(None, None)):
            deploy_keys.reap(cloud, current)
            self.assertEqual(len(self.keys), 2)
            self.assertIn(
                deploy_keys.fingerprint(self.public), cloud.call.call_args.args[0]
            )
            cloud.call.return_value = {}
            deploy_keys.reap(cloud, current)
            self.assertEqual(len(self.keys), 1)

    def test_no_foreign_or_unrelated_access(self):
        deploy_keys.provision(self.host, self.lease, "")
        with self.assertRaises(ValueError):
            deploy_keys.provision(self.host, dict(self.lease, id="103"), self.origin)
        self.remote.assert_not_called()
        self.assertEqual(len(self.keys), 1)
