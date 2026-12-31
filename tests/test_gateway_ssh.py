"""Check gateway worker selection and SSH arguments without opening a tunnel."""

import shlex
import unittest

from vp import gateway_ssh

OWNER = "a" * 32
ZONE = "us-central1-a"


def worker(role="cpu", number=1, zone=ZONE):
    return {
        "name": f"vp-{role}-1700000000-{number}",
        "id": str(1000 + number),
        "zone": zone,
        "status": "RUNNING",
        "metadata": {"items": [{"key": "vp-owner", "value": OWNER}]},
        "labels": {"vp-owner": OWNER, "vp-lease": "b" * 32, "workload": f"vp-{role}"},
    }


class GatewaySSH(unittest.TestCase):
    def test_select_by_role_and_normalize_zone(self):
        cpu = worker(
            zone=f"https://www.googleapis.com/compute/v1/projects/lab/zones/{ZONE}"
        )
        gpu = worker("gpu", 2)
        tunnel = worker(number=3)
        tunnel["labels"]["vp-tunnel"] = "reserved"
        rows = [tunnel, gpu, cpu]
        for role, row in (("cpu", cpu), ("gpu", gpu)):
            with self.subTest(role=role):
                self.assertEqual(
                    gateway_ssh.select(rows, OWNER, role),
                    (row["name"], row["id"], ZONE),
                )

    def test_exact_name_disambiguates_only_one_instance(self):
        gpu = worker("gpu", 2)
        rows = [worker("gpu"), gpu]
        with self.assertRaises(ValueError):
            gateway_ssh.select(rows, OWNER, "gpu")
        self.assertEqual(
            gateway_ssh.select(rows, OWNER, gpu["name"]), (gpu["name"], gpu["id"], ZONE)
        )
        rows.append(dict(gpu, id="1003", zone="us-central1-b"))
        with self.assertRaises(ValueError):
            gateway_ssh.select(rows, OWNER, gpu["name"])

    def test_exact_name_still_requires_an_eligible_worker(self):
        for key, value in (
            ("status", "TERMINATED"),
            ("metadata", {}),
            ("id", "invalid"),
            ("zone", ""),
            ("vp-owner", "c" * 32),
            ("vp-lease", "z" * 32),
            ("vp-lease", "b" * 31),
            ("workload", "vp-gpu"),
            ("vp-tunnel", "reserved"),
        ):
            row = worker()
            fields = row if key in row else row["labels"]
            fields[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                gateway_ssh.select([row], OWNER, row["name"])

    def test_missing_or_invalid_target(self):
        for target in ("gpu", "vp-cpu-1700000000-2", "vp-cpu-1", "cpu*"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                gateway_ssh.select([worker()], OWNER, target)

    def test_noninteractive_iap_command_preserves_remote_argument(self):
        name = worker()["name"]
        remote = "printf '%s\\n' 'two words' \"$HOME\""
        args = gateway_ssh.command("research-lab", "alice", name, "1001", ZONE, remote)
        self.assertIsInstance(args, list)
        self.assertEqual(args[0], "ssh")
        self.assertIn("-T", args)
        self.assertEqual(args[-1], remote)
        options = [arg.removeprefix("-o") for arg in args[:-1]]
        self.assertIn("BatchMode=yes", options)
        (proxy,) = [arg for arg in options if arg.startswith("ProxyCommand=")]
        tunnel = shlex.split(proxy.removeprefix("ProxyCommand="))
        self.assertEqual(tunnel[0].rsplit("/", 1)[-1], "gcloud")
        self.assertEqual(tunnel[1:4], ["compute", "start-iap-tunnel", name])
        self.assertIn("--project=research-lab", tunnel)
        self.assertIn(f"--zone={ZONE}", tunnel)
        self.assertIn("--listen-on-stdin", tunnel)
