"""Verify that the first worker carries only its own shell opt-in to a child."""

import json
import shlex
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vp import peers


def vm(role, n):
    return {
        "name": f"vp-{role}-1-{n}",
        "status": "RUNNING",
        "id": str(n),
        "networkInterfaces": [{"networkIP": f"10.0.0.{n}"}],
    }


class PairLaunch(unittest.TestCase):
    def test_cpu_then_nested_gpu(self):
        cpu, gpu, unrelated = vm("cpu", 1), vm("gpu", 2), vm("cpu", 3)
        owner = "a" * 32
        repo = "b" * 64
        calls = []

        def configure(machine, peer, scope):
            calls.append((machine["id"], peer, scope))
            return {
                "repo": repo,
                "public": "ssh-ed25519 aaa",
                "shell": "ssh-ed25519 bbb",
                "host": "ssh-ed25519 ccc",
            }

        def invoke(cmd, **kwargs):
            return SimpleNamespace(
                stdout=json.dumps(configure(*json.loads(shlex.split(cmd[-1])[-1])))
            )

        with (
            tempfile.TemporaryDirectory() as home,
            patch.object(Path, "home", return_value=Path(home)),
            patch("vp.ownership.owner_id", return_value=owner) as identity,
            patch("vp.lifecycle.inventory", return_value=[cpu]) as rows,
            patch("vp.lifecycle.local_name", return_value=None) as local,
            patch("vp.transfer.route_for", return_value=("worker", "Host worker")),
            patch.object(peers, "configure", side_effect=configure),
            patch.object(peers.subprocess, "run", side_effect=invoke),
        ):
            peers.remember(owner, repo)
            peers.pair(None, cpu["name"])
            self.assertEqual(calls[-1], ("1", {"repo": repo}, owner))
            rows.return_value = [unrelated, cpu, gpu]
            local.return_value = cpu["name"]
            for scope in [owner, "c" * 32]:
                identity.return_value = scope
                calls.clear()
                peers.pair(None, gpu["name"])
                grants = [(i, peer, s) for i, peer, s in calls if peer]
                self.assertEqual(
                    {(i, peer["id"]) for i, peer, s in grants}, {("1", "2"), ("2", "1")}
                )
                for i, peer, s in grants:
                    self.assertEqual("shell" in peer, scope == owner)
                    self.assertEqual(s, owner if scope == owner else None)
