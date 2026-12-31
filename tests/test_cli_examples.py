"""Run the printed examples through vp's entry point with isolated services."""

import io
import json
import re
import runpy
import shlex
import signal
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from vp import __version__, lifecycle, onboarding, restore, seed
from vp.cloud import ApiError
from vp.config import Settings
from vp.examples import EXAMPLES
from vp.nomenclature import PLACEHOLDERS
from vp.worker import Source, tunnel_label

CLI = Path(__file__).resolve().parents[1] / "vp/cli.py"
FAMILY = "vp-demo-cpu"
VALUES = {
    "SCOPE": PLACEHOLDERS["SCOPE"],
    "RUNTIME": PLACEHOLDERS["RUNTIME"],
    "SAVE_ID": "70c85efa29ad",
    "VM_NAME": "vp-gpu-1700000000-12",
    "IMAGE_NAME": FAMILY + "-" + "a" * 16,
}
REPO = Path("/projects/demo")
REVISION = "a" * 40


class ExampleInvocations(unittest.TestCase):
    """Invoke the displayed commands and verify their effects at service boundaries."""

    def setUp(self):
        """Replace external I/O while keeping parsing, validation and dispatch real."""
        for target in (
            "subprocess.Popen",
            "os.execv",
            "urllib.request.urlopen",
            "socket.create_connection",
        ):
            self.enterContext(patch(target, side_effect=AssertionError(target)))
        self.enterContext(patch("os.umask"))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.effects = {}

        def stub(path, result=None):
            mock = self.enterContext(
                patch("vp." + path, autospec=True, return_value=result)
            )
            self.effects[path] = mock
            return mock

        self.settings = Settings(project="research-lab", account="user@example.org")
        self.client = self.enterContext(patch("vp.cloud.Cloud", autospec=True))
        self.cloud = self.client.return_value
        self.cloud.account = self.settings.account
        self.cloud.service_account = self.settings.service_account
        self.cloud.project = self.settings.project
        self.cloud.settings = self.settings
        self.cloud.workflow = "test-workflow"
        self.cloud.wait.return_value = {}
        stub("catalog.show").side_effect = lambda *a, **kw: print("[]")
        stub("gcp_setup.check_tunnel_secret")
        self.enterContext(patch.object(Settings, "save_tunnel"))
        stub("gcp_setup.worker_is_owner", False)
        stub("gcp_setup.set_worker_owner")
        stub("accounts.run")
        stub("config.resolve", self.settings)
        stub("onboarding.repository", REPO)
        # Keep the actual command renderers, including their JSON output.
        stub("onboarding.run").side_effect = onboarding.run
        self.enterContext(patch.object(onboarding, "Cloud", return_value=self.cloud))
        for probe in (
            "git_access.inspect",
            "gcp_setup.initialize",
            "onboarding._network",
            "onboarding._image",
            "onboarding._remember",
            "viper_setup.initialize",
            "viper_setup.inspect",
        ):
            stub(probe, [])
        stub("network.ready", False)
        stub("network.setup", True)
        stub("transfer.existing")
        stub("lifecycle.local_name")
        for name in ("status", "time_left", "cost"):
            handler = getattr(lifecycle, name)
            stub("lifecycle." + name).side_effect = handler
        stub("lifecycle.local", {})
        stub("lifecycle.update_runtime")
        stub("peers.pair")
        stub("ssh_config.schedule_rtt")
        stub("telemetry.refresh")
        stub(
            "lifecycle.inventory",
            [
                {"name": name, "zone": "us-east4-a", "status": "PENDING"}
                for name in ("vp-cpu-1700000000-42", VALUES["VM_NAME"])
            ],
        )
        for target in (
            "save",
            "manage",
            "refresh",
            "connection",
            "connect",
        ):
            stub("lifecycle." + target)
        stub(
            "network.inventory",
            [
                {
                    "create": False,
                    "managed": False,
                    "region": "asia-east1",
                    "nat": "shared",
                    "router": "router",
                    "workers": [],
                }
            ],
        )
        stub("iap.setup")
        stub("iap.verify")
        stub("pricing.compare", {"machine": "test", "usd_per_hour": {}})
        stub(
            "project.selection",
            {
                "project": "demo",
                "revision": REVISION,
                "image": "Ubuntu",
                "match": "fallback",
                "reason": "No cache",
                "link": None,
            },
        )
        stub("project.build")
        stub("project.verify_gpu_cache")
        image = {
            "name": VALUES["IMAGE_NAME"],
            "family": FAMILY,
            "id": "1",
            "creationTimestamp": "2026-01-01",
            "status": "READY",
            "labels": {"managed-by": "vp", "verified": "yes"},
        }
        stub(
            "project.inventory",
            [dict(image, id="2", name=FAMILY + "-" + "b" * 16), image],
        )
        self.source = Source(
            name="demo",
            branch="main",
            revision=REVISION,
            origin="",
            bundle=REPO / "source.bundle",
            manifests={
                "pyproject.toml": b'[project]\nname = "demo"\n',
                "uv.lock": b"version = 1",
                ".python-version": b"3.13",
            },
        )
        stub("worker.prepare", self.source)
        # The demo checkout has no committed VIPER configuration.
        stub("environment._manifest", {})
        self.restored = replace(self.source, recovery=REPO / "recovery.tar.gz")
        stub("restore.run").side_effect = restore.run
        self.saved = {"id": VALUES["SAVE_ID"], "head": "b" * 40, "base": REVISION}
        stub(
            "restore._rows",
            [
                dict(
                    self.saved,
                    compatible=True,
                    saved="2026-01-01T10:00:00Z",
                    worker=VALUES["VM_NAME"],
                    uri="gs://demo/save",
                )
            ],
        )
        stub("publisher.run")
        stub("restore._download", self.restored.recovery)
        stub("recovery.apply", dict(self.saved, changes=1, pointers=2))
        stub("restore.prepare", (self.restored, self.saved))
        stub("buckets.ensure")
        stub("buckets.run").side_effect = lambda cloud, args: print("{}")
        stub("worker.fetch_url")
        stub("worker.package")
        stub("worker.install", [])
        net = {"create": False, "subnet": "default", "nat": "shared"}
        zone = {
            "region": "us-east4",
            "zone": "us-east4-a",
            "network": net,
            "source": "test",
            "obtainability": None,
            "estimated_spot_seconds": None,
        }
        base = {
            "project": "test",
            "machine": "test",
            "model": "STANDARD",
            "seconds": 3600,
        }
        stub("pricing.placement").side_effect = lambda *_: dict(
            base, ranked=[zone], excluded={}
        )
        stub(
            "leases.admit",
            dict(
                base,
                name=VALUES["VM_NAME"],
                zone=zone["zone"],
                status="allocated",
                deadline=1700000000,
                image="test",
                id="1",
                disk_id="2",
                lease="test",
                owner="a" * 32,
                attempts=[],
                network=net,
            ),
        )
        stub("leases.release").side_effect = AssertionError("unexpected rollback")

    def check_route(self, words):
        """Validate the route, forwarded options and which operations may mutate."""
        command = words[0]
        if command in ("account", "project"):
            self.client.assert_not_called()
            self.effects["config.resolve"].assert_not_called()
            value = words[2] if len(words) > 2 else None
            self.effects["accounts.run"].assert_called_once_with(
                command,
                words[1],
                value if command == "account" else None,
                value if command == "project" else None,
                **({"email": words[-1]} if "--account" in words else {}),
            )
            return
        if command == "--version":
            self.client.assert_not_called()
            self.effects["config.resolve"].assert_not_called()
            return
        if command == "cache":
            self.effects["onboarding.repository"].assert_not_called()
            self.effects["cache_launch.profile"].assert_called_once_with(self.cloud, words[2])
            call = self.effects["cache_retention.run"]
            call.assert_called_once()
            self.assertEqual(call.call_args.args[1], words[1])
            return
        if command == "handoff":
            self.client.assert_not_called()
            self.effects["config.resolve"].assert_called_once_with(
                gcp_project=words[words.index("--gcp") + 1] if "--gcp" in words else None
            )
            return
        if command == "access":
            self.effects["gcp_setup.worker_is_owner"].assert_called_once_with(self.cloud)
            self.effects["gcp_setup.set_worker_owner"].assert_not_called()
            return
        if "--handoff" in words or (
            command == "init" and ("--owner" in words or "--worker" in words)
        ):
            self.assertEqual(self.effects["config.resolve"].call_count, 2)
            self.effects["config.resolve"].assert_called_with(gcp_project=None)
        else:
            self.assertEqual(self.effects["config.resolve"].call_count, 1)
        self.effects["config.resolve"].assert_any_call(
            gcp_project=words[words.index("--gcp") + 1]
            if "--gcp" in words
            else None,
            repository=None if "--bare" in words else REPO,
            discover=words[:2] != ["doctor", "git"],
        )
        if command == "tunnel":
            if words == ["tunnel", "set", "cpu-tunnel"]:
                self.client.assert_called_once_with(self.settings)
                self.effects["gcp_setup.check_tunnel_secret"].assert_called_once_with(
                    self.cloud,
                    "projects/research-lab/secrets/cpu-tunnel/versions/latest",
                )
            else:
                self.client.assert_not_called()
            return
        if command in ("init", "doctor"):
            self.client.assert_not_called()
            onboarding = self.effects["onboarding.run"]
            onboarding.assert_called_once()
            args, settings, repo = onboarding.call_args.args
            self.assertIs(settings, self.settings)
            self.assertEqual(repo, REPO)
            self.assertEqual(args.kind, command)
            for name in ("admin", "plan", "viper", "non_interactive", "json", "push"):
                self.assertEqual(
                    getattr(args, name, False), ("--batch" if name == "non_interactive" else "--" + name) in words
                )
            if command == "init":
                mode = next(
                    (flag[2:] for flag in words if flag in ("--owner", "--worker")),
                    None,
                )
                self.assertEqual(args.access, mode)
                if mode == "owner" and "--plan" not in words:
                    self.effects["gcp_setup.set_worker_owner"].assert_called_once_with(
                        self.cloud, True
                    )
                else:
                    self.effects["gcp_setup.set_worker_owner"].assert_not_called()
            if command == "doctor":
                self.assertEqual(
                    args.section,
                    words[1]
                    if len(words) > 1 and not words[1].startswith("-")
                    else None,
                )
            return
        self.client.assert_called_once_with(self.settings)
        if command == "target":
            self.effects["lifecycle.inventory"].assert_called_once_with(self.cloud)
            return
        if command in ("cpu", "gpu", "region", "zone") and words[1:2] == ["list"]:
            self.effects["catalog.show"].assert_called_once_with(
                self.cloud, command, None if command == "region" else words[2], as_json="--json" in words
            )
            self.effects["leases.admit"].assert_not_called()
            return
        if command in ("cpu", "gpu"):
            self.effects["pricing.placement"].assert_called_once()
            req = self.effects["pricing.placement"].call_args.args[1]
            self.assertEqual(req.kind, command)
            default = (
                "auto" if "--bare" in words and "--tunnel" not in words else "ephemeral"
            )
            self.assertEqual(
                req.nat,
                words[words.index("--nat") + 1] if "--nat" in words else default,
            )
            if "--region" in words:
                self.assertEqual(req.region, words[words.index("--region") + 1])
            for flag, model in (
                ("--spot", "SPOT"),
                ("--standard", "STANDARD"),
                ("--flex", "FLEX_START"),
            ):
                if flag in words:
                    self.assertEqual(req.model, model)
            if "--machine" in words:
                self.assertEqual(req.machine, words[words.index("--machine") + 1])
            for target in (
                "leases.admit",
                "worker.install",
                "worker.package",
                "lifecycle.connect",
            ):
                self.assertEqual(
                    self.effects[target].call_count, int("--plan" not in words)
                )
            source = None if "--bare" in words else self.source
            restore = self.effects["restore.prepare"]
            if "--restore" in words:
                restore.assert_called_once_with(
                    self.cloud,
                    self.source,
                    self.effects["worker.prepare"].call_args.args[2],
                    VALUES["SAVE_ID"] if VALUES["SAVE_ID"] in words else "latest",
                )
                source = self.restored
            else:
                restore.assert_not_called()
            if "--plan" in words:
                self.effects["iap.setup"].assert_not_called()
                self.effects["iap.verify"].assert_not_called()
            else:
                install = self.effects["worker.install"].call_args
                self.assertIs(install.kwargs["cloud"], self.cloud)
                self.assertEqual(install.kwargs["verbose"], "--verbose" in words)
                if source:
                    from vp import buckets

                    source = replace(source, bucket=buckets.default(self.cloud))
                self.assertEqual(install.args[2], source)
                self.assertIs(
                    self.effects["worker.package"].call_args.args[1], install.args[2]
                )
            prepare = self.effects["worker.prepare"]
            if "--bare" in words:
                prepare.assert_not_called()
                self.effects["onboarding.repository"].assert_not_called()
            else:
                prepare.assert_called_once()
                if "--plan" in words:
                    self.effects["worker.fetch_url"].assert_not_called()
                self.assertEqual(
                    prepare.call_args.args[:2],
                    (
                        "." if "." in words else str(REPO),
                        "main" if "--branch" in words else None,
                    ),
                )
        elif command == "restore":
            run = self.effects["restore.run"]
            run.assert_called_once()
            cloud, repo, args = run.call_args.args
            self.assertIs(cloud, self.cloud)
            self.assertEqual(repo, REPO)
            self.assertEqual(
                args.selector,
                VALUES["SAVE_ID"] if VALUES["SAVE_ID"] in words else "latest",
            )
            self.assertEqual(args.list, "list" in words)
            self.assertEqual(args.plan, "--plan" in words)
            self.assertEqual(args.json, "--json" in words)
            self.effects["leases.admit"].assert_not_called()
        elif command == "save" and words[1:2] == ["pending"]:
            self.effects["publisher.run"].assert_called_once_with(
                self.cloud, REPO, words[2] if len(words) == 3 else None
            )
        elif command == "save":
            mode = next(
                (w for w in words if w in ("hush", "watch", "status")), None
            )
            self.effects["lifecycle.save"].assert_called_once_with(
                [arg for arg in words[1:] if not arg.startswith("--") and arg != mode],
                dry_run="--plan" in words,
                cloud=self.cloud,
                **({"mode": mode} if mode else {}),
            )
        elif command in ("status", "time", "cost"):
            action = "time_left" if command == "time" else command
            targets = [word for word in words[1:] if word != "--json"]
            seconds = None
            if "--duration" in targets:
                index = targets.index("--duration")
                duration = targets[index + 1]
                seconds = (
                    int(duration[:-1]) * {"m": 60, "h": 3600, "d": 86400}[duration[-1]]
                )
                del targets[index : index + 2]
            self.effects["lifecycle." + action].assert_called_once_with(
                self.cloud,
                targets,
                *([seconds] if command == "cost" else []),
                **({"as_json": True} if "--json" in words else {}),
            )
        elif command == "renew":
            self.effects["lifecycle.update_runtime"].assert_called_once_with(
                self.cloud,
                words[1],
                int(words[words.index("--duration") + 1][:-1])
                * {"s": 1, "m": 60, "h": 3600, "d": 86400}[
                    words[words.index("--duration") + 1][-1]
                ],
                plan="--plan" in words,
                restart="--restart" in words,
            )
        elif command in ("start", "stop", "release"):
            self.effects["lifecycle.manage"].assert_called_once_with(
                self.cloud, command, words[1], no_save="--discard" in words
            )
        elif command == "bucket":
            routed = self.effects["buckets.run"]
            routed.assert_called_once()
            self.assertEqual(
                routed.call_args.args[1].action, words[1] if len(words) > 1 else "list"
            )
            return
        elif command == "image":
            if words[1:2] == ["build"]:
                self.effects["project.build"].assert_called_once()
                self.assertEqual(
                    self.effects["project.build"].call_args.kwargs["preview"],
                    "--plan" in words,
                )
            elif words[1:2] == ["verify"]:
                self.effects["project.verify_gpu_cache"].assert_called_once()
            elif words[1:3] == ["inspect", "."]:
                if "--cuda" not in words:
                    self.effects["project.selection"].assert_called_once()
            else:
                self.assertTrue(self.effects["project.inventory"].called)
            if "." in words:
                prepare = self.effects["worker.prepare"]
                prepare.assert_called_once()
                self.effects["worker.package"].assert_not_called()
        elif command == "nat":
            if words[1:2] == ["setup"]:
                if "--plan" in words:
                    self.effects["network.ready"].assert_called_once_with(self.cloud)
                    self.effects["network.setup"].assert_not_called()
                else:
                    self.effects["network.setup"].assert_called_once_with(self.cloud)
            else:
                self.effects["network.inventory"].assert_called_once_with(
                    self.cloud,
                    words[2] if words[1:2] == ["inspect"] else None,
                )
        elif command == "spot":
            self.effects["pricing.compare"].assert_called_once_with(
                self.cloud,
                words[1],
                words[words.index("--region") + 1] if "--region" in words else None,
                "--refresh" in words,
                machine_type=words[words.index("--machine") + 1] if "--machine" in words else None,
                accelerator=words[words.index("--gpu") + 1] if "--gpu" in words else None,
                accelerator_count=int(words[words.index("--count") + 1]) if "--count" in words else None,
            )
        elif command == "scp":
            self.effects["transfer.existing"].assert_called_once_with(
                self.cloud, words[1], words[2], "--plan" in words
            )
        elif command == "ssh":
            if "--pair" in words or "--peer" in words:
                self.effects["peers.pair"].assert_called_once_with(
                    self.cloud, VALUES["VM_NAME"], enable_shell="--pair" in words,
                    **({"peer_name": words[words.index("--peer") + 1]} if "--peer" in words else {}),
                )
                self.effects["lifecycle.refresh"].assert_not_called()
            else:
                self.effects["lifecycle.refresh"].assert_called_once_with(
                    self.cloud, words[1], words[2] if len(words) > 2 and not words[2].startswith("--") else None
                )
        else:
            self.fail(f"Missing dispatch check for {command}")
        if (
            command == "image"
            and words[1:2] in (["delete"], ["prune"])
            and "--plan" not in words
        ):
            self.cloud.call.assert_called_once_with(
                "/global/images/" + VALUES["IMAGE_NAME"], "DELETE"
            )
        elif command == "gpu" and "--handoff" in words and "--run" not in words:
            self.cloud.call.assert_called_once_with(
                f"https://cloudresourcemanager.googleapis.com/v1/projects/{self.cloud.project}"
                ":getEffectiveOrgPolicy",
                "POST",
                {"constraint": "constraints/compute.vmExternalIpAccess"},
            )
        else:
            self.cloud.call.assert_not_called()

    def test_restore_before_image_selection_and_admission(self):
        """Previews and launch receipts name the exact save sent to the installer."""
        for plan in (False, True):
            for as_json in (False, True):
                words = ["cpu", "--restore", VALUES["SAVE_ID"]]
                if plan:
                    words.append("--plan")
                if as_json:
                    words.append("--json")
                with (
                    self.subTest(words=words),
                    patch.object(sys, "argv", [str(CLI), *words]),
                    patch(
                        "vp.worker.select_image", return_value=(None, "", None)
                    ) as select,
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                    self.assertIs(select.call_args.args[3], self.restored)
                    if as_json:
                        self.assertEqual(
                            json.loads(out.getvalue())["restore"], self.saved
                        )
                    else:
                        self.assertIn(VALUES["SAVE_ID"], out.getvalue())
                        self.assertIn("HEAD " + self.saved["head"][:12], out.getvalue())

    def test_failed_restore_prevents_launch(self):
        """Reject incompatible saves before selecting an image or allocating compute."""
        self.effects["restore.prepare"].side_effect = ValueError("Incompatible save")
        with (
            patch.object(
                sys, "argv", [str(CLI), "gpu", "--duration", "1h", "--restore"]
            ),
            patch("vp.worker.select_image", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as out,
            self.assertRaisesRegex(SystemExit, "Incompatible save"),
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.assertEqual(out.getvalue(), "")
        self.effects["leases.admit"].assert_not_called()
        self.effects["worker.package"].assert_not_called()

    def launch_json(self, *args):
        with (
            patch.object(sys, "argv", [str(CLI), *args, "--json"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        return json.loads(out.getvalue())

    def regional_launch(self, *extra, stale=False, release_error=False):
        from tests.test_cache_install import descriptor

        item = dict(descriptor("source", b"bundle"), build="build-id")
        self.effects["project.selection"].return_value.update(
            match="exact", link="test", image_id="1", cache_capable=True
        )
        self.source.manifests[seed.MARKER] = b""
        identity = item["identity"]
        plan = {
            "image": "test",
            "image_id": "1",
            "scope": identity["scope"],
            "layers": {"source": {"key": identity["key"]}},
        }
        self.enterContext(patch("vp.runtime.plan", return_value=plan))
        cache = self.enterContext(patch("vp.cache_launch.configured")).return_value
        cache.build_seconds = 0.0
        cache.registry.remember.return_value = "d" * 64
        if release_error:
            cache.registry.reading.return_value.__exit__.side_effect = RuntimeError(
                "reader cleanup"
            )
        cache.image = identity["image"]
        cache.policy.bucket.return_value = item["bucket"]
        cache.fill.return_value = item
        admission = self.effects["leases.admit"]
        lease = admission.return_value
        lease["network"]["private_google_access"] = True

        def allocate(cloud, req, report, *, prepare, check_cancel):
            self.assertEqual(req.nat, "private")
            prepare(lease["zone"])
            return lease

        def readback(*args, **kwargs):
            manifest = self.effects["worker.install"].call_args.args[2].runtime
            return json.dumps(
                {
                    "kind": "cpu",
                    "revision": REVISION,
                    "region": "us-east4",
                    "verified": True,
                    "layers": {"source": identity["key"]},
                    "fingerprint": "stale" if stale else seed.fingerprint(manifest),
                }
            )

        admission.side_effect = allocate
        self.effects["lifecycle.connection"].return_value = ("host", ["ssh"], [])
        self.effects["leases.release"].side_effect = None
        with (
            patch("vp.source_cache.stage", side_effect=AssertionError),
            patch("vp.cache_refresh.schedule", side_effect=AssertionError),
            patch("vp.cache_launch.subprocess.check_output", side_effect=readback),
        ):
            return self.launch_json("cpu", ".", "--ssh", *extra)

    def submitted_launch(self):
        self.enterContext(patch("vp.regional.load", return_value={"repository": "lab/data"}))
        self.enterContext(patch("vp.regional.check_project"))
        return self.regional_launch(
            "--json", "--nat", "private", "--handoff", "publisher.json",
            "--run", "train.py", "--account", "literal",
        )

    def test_submission_waits_for_readback(self):
        proof = {"publication": {"commit": "c" * 40}}
        with (
            patch("vp.submission.execute") as execute,
            patch("vp.submission.wait", return_value=proof) as wait,
            patch("vp.receipt.emit", side_effect=AssertionError),
        ):
            result = self.submitted_launch()
        # launch_json appends --json, which also belongs to the script here.
        self.assertEqual(execute.call_args.args[2], ["train.py", "--account", "literal", "--json"])
        self.effects["lifecycle.manage"].assert_called_once_with(
            self.cloud, "release", VALUES["VM_NAME"]
        )
        wait.assert_called_once()
        self.assertEqual(result["publication"], proof["publication"])

    def test_failed_submission_does_not_release_or_rollback(self):
        with patch("vp.submission.execute", side_effect=RuntimeError("failed")), self.assertRaises(SystemExit):
            self.submitted_launch()
        self.effects["lifecycle.manage"].assert_not_called()
        self.effects["leases.release"].assert_not_called()

    def test_regional_worker_receipt(self):
        result = self.regional_launch()
        self.assertEqual(result["runtime"]["layers"]["source"]["generation"], "14")
        self.effects["leases.release"].assert_not_called()

    def test_failed_reader_release_rolls_back_before_success(self):
        with patch("vp.receipt.emit") as emit, self.assertRaises(SystemExit):
            self.regional_launch(release_error=True)
        emit.assert_not_called()
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )

    def test_stale_regional_receipt_rolls_back(self):
        with self.assertRaises(SystemExit):
            self.regional_launch(stale=True)
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )
        self.effects["lifecycle.connect"].assert_not_called()

    def test_cost_inputs_reach_plan_and_admission(self):
        self.source.manifests["pyproject.toml"] += (
            b'\n[tool.vp.cost]\nlocation="US"\ninput_bytes=123\n'
        )
        plan = self.launch_json("gpu", ".", "--plan")
        self.assertEqual(plan["workload"]["input_bytes"], 123)
        self.launch_json("gpu", ".")
        req = self.effects["leases.admit"].call_args.args[1]
        self.assertEqual(req.workload.input_bytes, 123)

    def test_region_denial_keeps_provider_message(self):
        """An explicit region denial reaches the caller without a retry elsewhere."""
        message = "Location asia-east1 denied by policy.\nRequest ID: abc."
        placement = self.effects["pricing.placement"]
        placement.side_effect = ApiError(403, message)
        argv = [str(CLI), "gpu", "--bare", "--ssh", "--region", "asia-east1"]
        for flags in ([], ["--json"]):
            with (
                patch.object(sys, "argv", argv + flags),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                runpy.run_path(str(CLI), run_name="__main__")
            if flags:
                self.assertEqual(json.loads(out.getvalue()), {"error": message})
                self.assertEqual(caught.exception.code, 1)
            else:
                self.assertEqual(caught.exception.code, message)
            placement.assert_called_once()
            placement.reset_mock()
        self.effects["leases.admit"].assert_not_called()

    def test_network_follows_resolved_project_and_connection(self):
        placement = self.effects["pricing.placement"]
        for flags in (["--ssh"], ["--bare", "--tunnel", "research"]):
            with self.assertRaises(SystemExit):
                self.launch_json("gpu", *flags, "--nat", "private", "--plan")
        placement.assert_not_called()
        for flags in (["--ssh"], ["--bare", "--tunnel", "research"]):
            self.launch_json("gpu", *flags, "--nat", "auto", "--plan")
            self.assertEqual(placement.call_args.args[1].nat, "ephemeral")
        self.effects["onboarding.repository"].return_value = None
        for kind in ("cpu", "gpu"):
            self.launch_json(kind, "--ssh", "--plan")
            self.assertEqual(placement.call_args.args[1].nat, "auto")
        self.effects["config.resolve"].return_value = replace(self.settings, nat="existing")
        self.launch_json("gpu", "--ssh", "--plan")
        self.assertEqual(placement.call_args.args[1].nat, "existing")

    def test_private_project_checkout_selects_transport_at_admission(self):
        files = self.source.manifests
        pin = "b" * 40
        url = "https://github.com/example/viper.git"
        files["pyproject.toml"] += f'dependencies=["viper-provenance @ git+{url}@{pin}"]'.encode()
        files["uv.lock"] += f"""
[[package]]
name="demo"
source={{editable="."}}
dependencies=[{{name="viper-provenance"}}]
[[package]]
name="viper-provenance"
source={{git="{url}?rev={pin}#{pin}"}}
""".encode()
        files[seed.MARKER] = json.dumps(seed.identity(REPO, REVISION, "demo", files)).encode()
        source = replace(self.source, origin="https://github.com/example/demo.git")
        self.effects["worker.prepare"].return_value = source
        image = "projects/research-lab/global/images/demo"
        selection = {"match": "exact", "link": image, "image": image, "image_id": "123", "reason": "verified"}
        self.cloud.call.return_value = {"status": "READY", "id": "123", "architecture": "X86_64"}
        placement = self.effects["pricing.placement"]
        net = self.effects["leases.admit"].return_value["network"]
        with (
            patch("vp.worker.select_image", return_value=(image, REVISION, selection)),
            patch("vp.source_cache.stage", return_value={"generation": "1"}) as stage,
            patch("vp.deploy_keys.provision") as provision,
        ):
            preview = self.launch_json("cpu", "--ssh", "--plan")["runtime"]
            self.assertEqual(preview["layers"]["python"]["action"], "reuse")
            self.assertEqual(preview["region"], "us-east4")
            self.cloud.call.assert_called_once_with(
                "https://compute.googleapis.com/compute/v1/" + image, missing=True
            )
            self.effects["leases.admit"].assert_not_called()
            self.effects["leases.admit"].return_value["zone"] = "asia-east1-a"
            self.assertEqual(placement.call_args.args[1].nat, "auto")
            stage.assert_not_called()
            net.update(private_google_access=True)
            receipt = self.launch_json("cpu", "--ssh")
            self.assertEqual(receipt["runtime"], dict(preview, region="asia-east1"))
            self.assertTrue(receipt["connect"].endswith(" -- -a"))
            stage.assert_called_once()
            provision.assert_not_called()
            self.effects["worker.fetch_url"].assert_not_called()
            selected = self.effects["worker.install"].call_args.args[2]
            self.assertEqual(selected.cached_source, stage.return_value)
            self.launch_json("cpu", "--ssh", "--nat", "private", "--plan")
            self.assertEqual(placement.call_args.args[1].nat, "private")

    def test_invalid_private_runtime_blocks_plan_and_admission(self):
        self.source.manifests[seed.MARKER] = b"{}"
        del self.source.manifests[".python-version"]
        selection = {"match": "exact", "link": "image", "image": "image"}
        with patch("vp.worker.select_image", return_value=("image", REVISION, selection)):
            for flags in (["--plan"], []):
                with self.subTest(flags=flags), self.assertRaises(SystemExit):
                    self.launch_json("cpu", "--ssh", "--nat", "private", *flags)
        self.effects["leases.admit"].assert_not_called()

    def test_bare_network_defaults_and_location_overrides(self):
        """Keep pinned placements intact while allowing a forced NAT policy."""
        self.launch_json(
            "gpu", "--bare", "--ssh", "--region", "asia-east1", "--refresh", "--plan"
        )
        placement = self.effects["pricing.placement"]
        request = placement.call_args.args[1]
        self.assertEqual(
            (request.nat, request.region, request.refresh), ("auto", "asia-east1", True)
        )
        self.launch_json(
            "cpu",
            "--bare",
            "--ssh",
            "--zone",
            "us-east4-a",
            "--nat",
            "ephemeral",
            "--plan",
        )
        request = placement.call_args.args[1]
        self.assertEqual(
            (request.nat, request.zone, request.refresh),
            ("ephemeral", "us-east4-a", False),
        )

    def test_github_grant_runs_during_install_and_failure_rolls_back(self):
        from threading import Event

        started, installed = Event(), Event()
        self.effects["worker.prepare"].return_value = replace(
            self.source, origin="https://github.com/example/demo.git"
        )

        def grant(*args, **kwargs):
            started.set()
            self.assertTrue(installed.wait(5))
            raise RuntimeError("grant denied")

        def install(*args, **kwargs):
            self.assertTrue(started.wait(5))
            installed.set()
            return []

        self.effects["worker.install"].side_effect = install
        self.effects["leases.release"].side_effect = None
        with (
            patch("vp.deploy_keys.reap"),
            patch("vp.deploy_keys.provision", side_effect=grant),
            self.assertRaises(SystemExit) as error,
        ):
            self.launch_json("cpu", ".", "--ssh")
        self.assertEqual(error.exception.code, 1)
        self.assertTrue(installed.is_set())
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )
        self.effects["lifecycle.connect"].assert_not_called()

    def test_private_fetch_waits_for_grant_and_rolls_back_on_denial(self):
        url = "git@github.com:example/demo.git"
        self.effects["worker.prepare"].return_value = replace(self.source, origin=url)
        self.effects["worker.fetch_url"].return_value = url
        self.effects["leases.release"].side_effect = None
        with (
            patch("vp.deploy_keys.reap"),
            patch("vp.deploy_keys.provision", side_effect=RuntimeError("denied")),
            self.assertRaises(SystemExit),
        ):
            self.launch_json("cpu", ".", "--ssh")
        self.effects["worker.install"].assert_not_called()
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )

    def test_private_google_access_does_not_require_github_connectivity(self):
        self.launch_json("cpu", "--bare", "--ssh", "--nat", "auto")
        self.effects["worker.fetch_url"].assert_not_called()
        self.assertIsNone(self.effects["worker.install"].call_args.args[2])

    def test_packaging_runs_during_placement_but_finishes_before_admission(self):
        from threading import Event

        started, planned = Event(), Event()
        original = self.effects["pricing.placement"].side_effect

        def package(*args):
            started.set()
            self.assertTrue(planned.wait(5))
            return Path("/tmp/worker.tar")

        def placement(*args):
            self.assertTrue(started.wait(5))
            planned.set()
            return original(*args)

        self.effects["worker.package"].side_effect = package
        self.effects["pricing.placement"].side_effect = placement
        self.launch_json("cpu", ".", "--ssh")
        self.assertEqual(self.effects["worker.install"].call_args.args[1], Path("/tmp/worker.tar"))
        self.effects["leases.admit"].assert_called_once()

    def test_github_name_precedes_checkout_for_cpu_and_gpu(self):
        url = "git@github.com:owner/viper.git"
        for kind in ("cpu", "gpu"):
            for preview in (True, False):
                with (
                    self.subTest(kind=kind, preview=preview),
                    patch(
                        "vp.git_access.github_project", return_value=url
                    ) as lookup,
                ):
                    admit = self.effects["leases.admit"]
                    admit.reset_mock()
                    self.launch_json(
                        kind,
                        "viper",
                        "--branch",
                        "topic",
                        "--duration",
                        "16h",
                        "--spot",
                        *(["--plan"] if preview else []),
                    )
                    lookup.assert_called_once_with("viper")
                    self.effects["onboarding.repository"].assert_called_with(url)
                    call = self.effects["worker.prepare"].call_args
                    self.assertEqual(call.args[:2], (url, "topic"))
                    self.assertNotIn("bundle", call.kwargs)
                    self.assertEqual(admit.call_count, int(not preview))

    def configure_handoff(self):
        from tests.test_save_handoff import OPTIONS

        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=home))
        path = home / "private.json"
        options = dict(
            OPTIONS,
            service_account="vp-continuation@research-lab.iam.gserviceaccount.com",
            token_secret="projects/research-lab/secrets/hub/versions/7",
        )
        path.write_text(json.dumps(options))
        path.chmod(0o600)
        self.launch_json("handoff", "configure", "Owner/Rico-Rebuild", str(path))
        self.client.assert_not_called()
        self.effects["onboarding.repository"].assert_not_called()
        self.effects["worker.prepare"].return_value = replace(
            self.source,
            origin="git@github.com:owner/rico-rebuild.git",
            viper_manifest=(
                b'[viper_cloud]\nprovider="gcs"\nbucket="demo-bucket"\n'
                b'[storage]\ndestination="viper://owner/demo"\n'
            ),
        )
        self.cloud.call.return_value = {"id": options["image_id"], "status": "READY"}
        return path, options

    def test_handoff_matches_remote_and_checkout_for_plan_and_admission(self):
        _, options = self.configure_handoff()
        prepare = self.effects["worker.prepare"]
        url = "https://github.com/OWNER/rico-rebuild.git"
        with (
            patch("vp.regional.check_isolation") as check,
            patch("vp.deploy_keys.provision"),
            patch("vp.deploy_keys.reap"),
        ):
            for project in ("rico-rebuild", "."):
                remote = project != "."
                self.effects["onboarding.repository"].return_value = (
                    None if remote else REPO
                )
                prepare.return_value = replace(
                    prepare.return_value,
                    origin=url if remote else "git@github.com:owner/rico-rebuild.git",
                )
                with patch(
                    "vp.git_access.github_project", return_value=url if remote else "."
                ):
                    plan = self.launch_json("gpu", project, "--plan")
                    self.assertEqual(plan["handoff"], options)
                    check.assert_called_with(self.cloud, options)
                    self.launch_json("gpu", project)
                    report = self.effects["leases.admit"].call_args.args[2]
                    self.assertEqual(report["handoff"], options)
            self.assertEqual(check.call_count, 2)

    def test_handoff_policy_changes_estimate_and_admission(self):
        self.configure_handoff()
        self.source.manifests["pyproject.toml"] += (
            b'\n[tool.vp.cost]\nlocation="US"\ninput_bytes=123\n'
        )
        self.cloud.call.return_value["listPolicy"] = {"allValues": "DENY"}
        with (
            patch("vp.regional.check_isolation"),
            patch("vp.deploy_keys.provision"),
            patch("vp.deploy_keys.reap"),
        ):
            plan = self.launch_json("gpu", ".", "--plan")
            self.assertEqual(plan["publisher_network"], "cloud-nat")
            self.assertTrue(plan["workload"]["publisher_nat"])
            self.launch_json("gpu", ".")
            _, req, report = self.effects["leases.admit"].call_args.args[:3]
            self.assertTrue(req.workload.publisher_nat)
            self.assertEqual(report["publisher_network"], "cloud-nat")

    def test_handoff_override_and_only_fresh_gpu(self):
        path, options = self.configure_handoff()
        override = path.with_name("override.json")
        override.write_text(json.dumps(dict(options, disk_gib=300)))
        override.chmod(0o600)
        path.unlink()
        with patch("vp.regional.check_isolation"):
            report = self.launch_json("gpu", ".", "--plan", "--handoff", str(override))
            self.assertEqual(report["handoff"]["disk_gib"], 300)
        for args in (
            ("gpu", ".", "--no-handoff"),
            ("cpu", "."),
            ("gpu", "--bare"),
            ("gpu", ".", "--restore"),
            ("gpu", ".", "--scp", str(CLI)),
        ):
            with self.subTest(args=args):
                self.assertNotIn("handoff", self.launch_json(*args, "--plan"))
        with self.assertRaises(SystemExit):
            self.launch_json("gpu", ".", "--plan")
        with self.assertRaises(SystemExit) as conflict:
            self.launch_json("gpu", ".", "--no-handoff", "--handoff", str(override))
        self.assertEqual(conflict.exception.code, 2)

    def test_handoff_scope_and_removal(self):
        path, _ = self.configure_handoff()
        resolve = self.effects["config.resolve"]
        for other in (
            replace(self.settings, account="another@example.org"),
            Settings(project="other-project", account=self.settings.account),
        ):
            resolve.return_value = other
            self.assertEqual(self.launch_json("handoff", "show")["defaults"], {})
        resolve.return_value = self.settings
        self.assertEqual(
            self.launch_json("handoff", "show", "--account", "lab")["defaults"],
            {"owner/rico-rebuild": str(path)},
        )
        resolve.assert_called_with(gcp_project=None, account_label="lab")
        self.launch_json(
            "handoff", "remove", "ssh://git@github.com/owner/rico-rebuild.git"
        )
        self.assertEqual(self.launch_json("handoff", "show")["defaults"], {})
        self.assertTrue(path.exists())
        self.client.assert_not_called()

    def test_handoff_rejects_checkout_and_unsafe_reference(self):
        path, _ = self.configure_handoff()
        checkout = path.parent / "checkout"
        checkout.mkdir()
        (checkout / ".git").mkdir()
        local = checkout / "settings.json"
        local.write_bytes(path.read_bytes())
        local.chmod(0o600)
        alias = path.with_name("link.json")
        alias.symlink_to(path)
        for repo, file in (
            ("owner/rico-rebuild", local),
            ("owner/rico-rebuild", alias),
            ("rico-rebuild", path),
            ("https://example.org/owner/rico-rebuild", path),
        ):
            with self.subTest(repo=repo, file=file), self.assertRaises(SystemExit):
                self.launch_json("handoff", "configure", repo, str(file))
        (binding,) = (path.parent / ".config/vp/handoffs").glob("*/*.json")
        self.assertEqual(binding.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(binding.read_text()), str(path))
        binding.chmod(0o644)
        with self.assertRaises(SystemExit):
            self.launch_json("gpu", "--plan")
        self.effects["pricing.placement"].assert_not_called()

    def test_handoff_rechecks_trust_and_ignores_forks(self):
        path, _ = self.configure_handoff()
        path.chmod(0o644)
        with self.assertRaises(SystemExit):
            self.launch_json("gpu", ".", "--plan")
        prepare = self.effects["worker.prepare"]
        original = prepare.return_value
        for origin in (
            "",
            "git@github.com:fork/rico-rebuild.git",
            "https://elsewhere/owner/rico-rebuild",
        ):
            prepare.return_value = replace(original, origin=origin)
            self.assertNotIn("handoff", self.launch_json("gpu", ".", "--plan"))
        prepare.return_value = original
        path.chmod(0o600)
        self.cloud.service_account = "other@research-lab.iam.gserviceaccount.com"
        with self.assertRaises(SystemExit):
            self.launch_json("gpu", ".")
        self.effects["leases.admit"].assert_not_called()

    def test_direct_worker_access_skips_setup(self):
        change = self.effects["gcp_setup.set_worker_owner"]
        for flag, owner in (("worker", False), ("owner", True)):
            self.effects["gcp_setup.worker_is_owner"].return_value = not owner
            self.launch_json("access", flag, "--plan")
            change.assert_not_called()
            with (
                patch.object(sys, "argv", ["vp", "access", flag]),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                runpy.run_path(str(CLI), run_name="__main__")
            change.assert_called_once_with(self.cloud, owner)
            change.reset_mock()
        self.effects["onboarding.run"].assert_not_called()
        self.effects["gcp_setup.initialize"].assert_not_called()
        self.effects["accounts.run"].assert_not_called()

    def test_project_upload_and_preview(self):
        for kind in ("cpu", "gpu"):
            with patch("vp.transfer.copy", return_value=None) as copy:
                args = [kind, ".", "--duration", "1h", "--scp", str(CLI)]
                self.launch_json(*args, "--plan")
                copy.assert_not_called()
                self.launch_json(*args)
                self.assertTrue(
                    self.effects["worker.install"].call_args.kwargs["minimal"]
                )
                copy.assert_called_once_with(
                    self.cloud,
                    self.effects["leases.admit"].return_value,
                    CLI,
                    ".",
                    True,
                    shell=False,
                )

    def test_cpu_default_and_overrides(self):
        for options, model in (
            ([], "SPOT"),
            (["--plan"], "SPOT"),
            (["--standard", "--duration", "30m"], "STANDARD"),
        ):
            self.launch_json("cpu", *options)
            self.assertEqual(
                self.effects["pricing.placement"].call_args.args[1].model, model
            )
        self.settings.cpu.update(spot=False)
        self.launch_json("cpu")
        self.assertEqual(
            self.effects["pricing.placement"].call_args.args[1].model, "STANDARD"
        )

    def test_cpu_bucket_denial_uses_private_storage(self):
        from vp.cloud import ApiError

        bucket = "demo-viper-123456789012"
        self.effects["worker.prepare"].return_value = replace(
            self.source, bucket=bucket
        )
        self.cloud.call.side_effect = ApiError(403, "storage.buckets.get denied")
        from vp import buckets

        selected = buckets.default(self.cloud)
        self.launch_json("cpu", "--plan")
        self.effects["buckets.ensure"].assert_not_called()
        self.launch_json("cpu")
        self.effects["buckets.ensure"].assert_called_once_with(self.cloud, selected)
        self.assertEqual(
            self.effects["worker.package"].call_args.args[1].bucket, selected
        )

    def test_automatic_cpu_cache(self):
        """Build on a miss, refresh placement, and consume the verified image."""
        name = VALUES["IMAGE_NAME"]
        miss = {
            "project": "demo",
            "revision": REVISION,
            "expected": name,
            "link": None,
            "match": "fallback",
            "reason": "missing",
        }
        hit = dict(miss, match="exact", link="images/" + name, image=name)
        self.effects["project.selection"].side_effect = [miss, miss, hit]
        plan = self.launch_json("cpu", "--plan")
        self.assertEqual(plan["image"], name)
        self.assertEqual(plan["image_selection"]["match"], "build")
        self.assertIn("charges", plan["image_selection"]["reason"])
        self.effects["project.build"].assert_not_called()
        self.effects["leases.admit"].assert_not_called()
        self.effects["project.build"].side_effect = lambda *a, **kw: print(
            "builder output"
        )
        result = self.launch_json("cpu", "--nat", "existing")
        self.effects["project.build"].assert_called_once_with(
            self.cloud,
            "demo",
            self.source.manifests,
            REVISION,
            "us-east4",
            with_tunnel=False,
            nat="existing",
            verbose=False,
        )
        self.assertEqual(self.effects["pricing.placement"].call_count, 3)
        self.assertEqual(
            self.effects["leases.admit"].call_args.args[1].image, hit["link"]
        )
        self.assertTrue(self.effects["worker.install"].call_args.kwargs["seed"])
        self.assertEqual(result["image_selection"]["match"], "exact")
        self.assertNotIn("tunnel", result)

    def running_tunnel_worker(self):
        from vp.ownership import owner_id

        self.egress = self.enterContext(patch("vp.network.egress"))
        owner = owner_id(self.cloud)
        vm = {
            "name": "vp-cpu-123-45",
            "id": "42",
            "zone": "us-west4-a",
            "status": "RUNNING",
            "labels": {"vp-owner": owner, "keep": "yes"},
            "metadata": {"items": [{"key": "vp-owner", "value": owner}]},
            "serviceAccounts": [{"email": self.cloud.service_account}],
            "labelFingerprint": "fingerprint",
        }
        self.effects["lifecycle.inventory"].return_value = [vm]
        self.effects["lifecycle.connection"].return_value = (vm, ["ssh"], ["-T"])
        self.effects["leases.admit"].side_effect = AssertionError("Unexpected launch")
        return vm

    def test_tunnel_requires_internet_before_reservation(self):
        vm = self.running_tunnel_worker()
        self.cloud.call.return_value = vm
        self.egress.side_effect = ValueError("No existing Cloud NAT")
        with self.assertRaises(SystemExit):
            self.launch_json("cpu", "--tunnel", "demo")
        self.egress.assert_called_once_with(self.cloud, "us-west4", "existing")
        self.cloud.call.assert_called_once_with("/zones/us-west4-a/instances/" + vm["name"])
        self.effects["lifecycle.connection"].assert_not_called()

    def test_tunnel_only_attaches_and_repeats_without_relabeling(self):
        vm = self.running_tunnel_worker()
        ref = "projects/research-lab/secrets/bami-cpu-personal/versions/latest"
        labels = {**vm["labels"], "vp-tunnel": tunnel_label(ref)}
        attached = dict(vm, labels=labels)
        page = {"items": {"zones/us-west4-a": {"instances": [attached]}}}
        self.cloud.call.side_effect = [
            vm,
            {},
            self.tunnel_policy(),
            {},
            page,
            attached,
            page,
            self.tunnel_policy(),
        ]
        with patch("vp.progress.run_setup") as setup:
            for _ in range(2):
                with (
                    patch.object(
                        sys, "argv", ["vp", "cpu", "--tunnel", "bami-cpu-personal"]
                    ),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                self.assertIn("Tunnel ready", out.getvalue())
                self.assertIn("setup " + ref + " 42", setup.call_args.args[0][1])
        self.assertEqual(setup.call_count, 2)
        self.assertEqual(
            self.cloud.call.call_args_list[3].args,
            (
                "/zones/us-west4-a/instances/vp-cpu-123-45/setLabels",
                "POST",
                {"labels": labels, "labelFingerprint": "fingerprint"},
            ),
        )
        self.cloud.wait.assert_called_once()
        for key in (
            "onboarding.repository",
            "pricing.placement",
            "leases.admit",
            "leases.release",
            "worker.install",
        ):
            self.effects[key].assert_not_called()

    def test_worker_tunnel_uses_local_installer_without_compute_or_ssh(self):
        self.cloud.account = self.cloud.service_account
        secret = "bami-cpu-personal"
        self.cloud.call.return_value = {
            "permissions": ["secretmanager.versions.access"]
        }
        for kind, name in (
            ("cpu", "vp-cpu-123-45"),
            ("gpu", "vp-gpu-456-78"),
        ):
            self.effects["lifecycle.local_name"].return_value = name
            fields = {
                "instance/name": name,
                "instance/id": "42",
                "instance/service-accounts/default/email": self.cloud.account,
                "project/project-id": self.cloud.project,
                "project/numeric-project-id": "123",
                "instance/attributes/vp-owner": "a" * 32,
            }
            with (
                patch(
                    "vp.metadata.read",
                    side_effect=lambda path, fields=fields: (fields[path], ""),
                ),
                patch("vp.progress.run_setup") as setup,
            ):
                self.cloud.call.reset_mock()
                self.assertEqual(
                    self.launch_json(kind, "--tunnel", secret, "--plan")["name"], name
                )
                self.cloud.call.assert_not_called()
                setup.assert_not_called()
                with (
                    patch.object(sys, "argv", ["vp", kind, "--tunnel", secret]),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                self.assertIn("Tunnel ready", out.getvalue())
                self.cloud.call.assert_called_once_with(
                    f"https://secretmanager.googleapis.com/v1/projects/research-lab/secrets/{secret}:testIamPermissions",
                    "POST",
                    {"permissions": ["secretmanager.versions.access"]},
                )
                setup.assert_called_once()
                self.assertEqual(setup.call_args.args[0][0], "flock")
                self.assertEqual(
                    setup.call_args.args[0][-3:],
                    [
                        "setup",
                        f"projects/research-lab/secrets/{secret}/versions/latest",
                        "42",
                    ],
                )
                self.assertEqual(
                    setup.call_args.kwargs["cwd"], Path.home() / "tools/vp/vp"
                )
                setup.reset_mock()
                self.cloud.call.return_value = {}
                with self.assertRaises(SystemExit):
                    self.launch_json(kind, "--tunnel", secret)
                self.cloud.call.return_value = {
                    "permissions": ["secretmanager.versions.access"]
                }
                fields["project/project-id"] = "other-project"
                with self.assertRaises(SystemExit):
                    self.launch_json(kind, "--tunnel", secret)
                setup.assert_not_called()
        for key in (
            "lifecycle.inventory",
            "lifecycle.connection",
            "pricing.placement",
            "leases.admit",
            "leases.release",
            "worker.install",
        ):
            self.effects[key].assert_not_called()

    def test_attach_fails_closed(self):
        vm = self.running_tunnel_worker()
        for rows in (
            [],
            [dict(vm, status="TERMINATED")],
            [vm, dict(vm, name="vp-cpu-987-65")],
        ):
            self.effects["lifecycle.inventory"].return_value = rows
            with self.assertRaises(SystemExit):
                self.launch_json("cpu", "--tunnel", "demo")
        self.cloud.call.assert_not_called()
        self.effects["lifecycle.inventory"].return_value = [vm]
        for change in (
            {"id": "43"},
            {"serviceAccounts": []},
            {"labels": {}},
            {"labels": {**vm["labels"], "vp-tunnel": "other"}},
        ):
            self.cloud.call.return_value = dict(vm, **change)
            with self.assertRaises(SystemExit):
                self.launch_json("cpu", "--tunnel", "demo")
        self.cloud.call.side_effect = [vm, {}, RuntimeError("denied")]
        with self.assertRaises(SystemExit):
            self.launch_json("cpu", "--tunnel", "demo")
        self.effects["lifecycle.connection"].assert_not_called()
        self.effects["leases.admit"].assert_not_called()
        self.effects["leases.release"].assert_not_called()

    def test_attach_plan_is_read_only(self):
        vm = self.running_tunnel_worker()
        self.cloud.call.side_effect = [vm, {}]
        self.assertEqual(
            self.launch_json("cpu", "--tunnel", "demo", "--plan")["tunnel"], "planned"
        )
        self.assertEqual(self.cloud.call.call_count, 2)
        self.effects["lifecycle.connection"].assert_not_called()
        self.effects["leases.admit"].assert_not_called()

    def test_missing_secret_blocks_planning_and_launch(self):
        check = self.effects["gcp_setup.check_tunnel_secret"]
        check.side_effect = ValueError("missing")
        for kind in ("cpu", "gpu"):
            for args in ([], ["--bare"]):
                with self.subTest(kind=kind, args=args), self.assertRaises(SystemExit):
                    self.launch_json(
                        kind,
                        *args,
                        *(["--duration", "4h"] if args else []),
                        "--tunnel",
                        "missing",
                        "--plan",
                    )
        self.assertEqual(check.call_count, 4)
        self.cloud.call.assert_not_called()
        self.effects["leases.admit"].assert_not_called()
        self.effects["worker.install"].assert_not_called()

    def test_tunnel_plan_and_activation(self):
        """The secret reference reaches installation after a private preview."""
        self.effects["config.resolve"].return_value = replace(
            self.settings,
            tunnel_project="secret-project",
            tunnel_secret="cpu-secret",
            tunnel_version="2",
        )
        preview = self.launch_json("cpu", ".", "--tunnel", "--plan")
        self.assertEqual(preview["tunnel"], "planned")
        self.assertNotIn("cpu-secret", json.dumps(preview))
        self.effects["gcp_setup.check_tunnel_secret"].assert_called_once_with(
            self.cloud, "projects/secret-project/secrets/cpu-secret/versions/2"
        )
        self.cloud.call.assert_not_called()
        self.effects["worker.install"].assert_not_called()
        for args, secret in [
            (("cpu", "--bare", "--tunnel"), "cpu-secret"),
            (("gpu", ".", "--duration", "4h", "--tunnel", "gpu-secret"), "gpu-secret"),
        ]:
            with self.subTest(args=args):
                reference = (
                    "projects/secret-project/secrets/cpu-secret/versions/2"
                    if secret == "cpu-secret"
                    else "projects/research-lab/secrets/gpu-secret/versions/latest"
                )
                holder = dict(
                    self.effects["leases.admit"].return_value,
                    labels={"vp-tunnel": tunnel_label(reference)},
                )
                self.cloud.call.side_effect = [
                    {},
                    *([self.tunnel_policy()] if secret == "gpu-secret" else []),
                    {"items": {"zones/us-east4-a": {"instances": [holder]}}},
                ]
                receipt = self.launch_json(*args)
                self.assertEqual(receipt["tunnel"], "ready")
                self.assertNotIn(secret, json.dumps(receipt))
                self.assertEqual(
                    self.effects["worker.install"].call_args.kwargs["tunnel"],
                    reference,
                )
        self.effects["project.build"].assert_not_called()

    def test_default_gpu_pool_skips_reserved_slot_before_admission(self):
        self.effects["config.resolve"].return_value = replace(
            self.settings, machine_tunnels={"gpu": ("gpu-first", "gpu-second")}
        )
        first, second = (
            f"projects/research-lab/secrets/{name}/versions/latest"
            for name in ("gpu-first", "gpu-second")
        )
        self.cloud.call.side_effect = [
            {"items": {"zones/us-east4-a": {"instances": [
                {"name": "vp-gpu-1-2", "id": "42", "labels": {
                    "vp-tunnel": tunnel_label(first)
                }}
            ]}}},
            {},
        ]
        self.assertEqual(
            self.launch_json("gpu", ".", "--tunnel", "--plan")["tunnel"], "planned"
        )
        self.effects["gcp_setup.check_tunnel_secret"].assert_called_once_with(self.cloud, second)
        self.effects["leases.admit"].assert_not_called()
        self.effects["worker.install"].assert_not_called()
        self.assertEqual(self.cloud.call.call_count, 2)
        self.cloud.call.reset_mock()
        self.effects["gcp_setup.check_tunnel_secret"].reset_mock()
        self.assertEqual(
            self.launch_json("gpu", ".", "--tunnel", "gpu-first", "--plan")["tunnel"], "planned"
        )
        self.effects["gcp_setup.check_tunnel_secret"].assert_called_once_with(self.cloud, first)
        self.cloud.call.assert_not_called()

    def tunnel_policy(self):
        return {
            "bindings": [
                {
                    "role": "roles/secretmanager.secretAccessor",
                    "members": ["serviceAccount:" + self.cloud.service_account],
                }
            ]
        }

    def test_named_tunnel_grant_precedes_launch_and_repeats_without_write(self):
        import subprocess

        secret = "demo-personal"
        reference = f"projects/research-lab/secrets/{secret}/versions/latest"
        holder = dict(
            self.effects["leases.admit"].return_value,
            labels={"vp-tunnel": tunnel_label(reference)},
        )
        inventory = {"items": {"zones/us-east4-a": {"instances": [holder]}}}
        self.cloud.call.side_effect = [
            {},
            {},
            self.tunnel_policy(),
            inventory,
            {},
            self.tunnel_policy(),
            inventory,
        ]

        def grant(command, **kwargs):
            self.effects["leases.admit"].assert_not_called()
            self.effects["worker.install"].assert_not_called()
            self.assertEqual(
                command[:4], ["gcloud", "secrets", "add-iam-policy-binding", secret]
            )
            self.assertIn("--account=user@example.org", command)
            self.assertIn("--project=research-lab", command)
            self.assertIn(
                "--member=serviceAccount:vp-worker@research-lab.iam.gserviceaccount.com",
                command,
            )
            self.assertIn("--role=roles/secretmanager.secretAccessor", command)
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("vp.network.subprocess.run", side_effect=grant) as run:
            for _ in range(2):
                self.launch_json("cpu", ".", "--tunnel", secret)
            run.assert_called_once()
        calls = self.cloud.call.call_args_list
        for i in (1, 2, 5):
            self.assertEqual(
                calls[i].args,
                (
                    "https://secretmanager.googleapis.com/v1/projects/research-lab/secrets/demo-personal:getIamPolicy?options.requestedPolicyVersion=3",
                ),
            )
        self.assertEqual(self.effects["worker.install"].call_count, 2)
        self.assertEqual(
            self.effects["worker.install"].call_args.kwargs["tunnel"], reference
        )

    def test_tunnel_failed_or_unconfirmed_grant_blocks_launch(self):
        import subprocess

        for code in (1, 0):
            self.cloud.call.side_effect = [{}, {}, {}]
            with (
                self.subTest(code=code),
                patch(
                    "vp.network.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        [], code, "", "ERROR: denied"
                    ),
                ) as run,
                self.assertRaises(SystemExit),
            ):
                self.launch_json("cpu", ".", "--tunnel", "demo-personal")
            run.assert_called_once()
            for task in ("project.build", "leases.admit", "worker.install"):
                self.effects[task].assert_not_called()

    def test_tunnel_checkout_cannot_redirect_worker(self):
        self.effects["config.resolve"].side_effect = [
            replace(
                self.settings,
                service_account="other@research-lab.iam.gserviceaccount.com",
            ),
            self.settings,
        ]
        with self.assertRaises(SystemExit):
            self.launch_json("cpu", ".", "--tunnel", "demo-personal")
        self.client.assert_not_called()
        self.effects["worker.install"].assert_not_called()

    def test_tunnel_conflict_during_admission_releases_new_worker(self):
        self.effects["leases.release"].side_effect = None
        label = tunnel_label("projects/research-lab/secrets/research/versions/latest")
        holder = dict(
            self.effects["leases.admit"].return_value, labels={"vp-tunnel": label}
        )
        self.cloud.call.side_effect = [
            {},
            self.tunnel_policy(),
            {
                "items": {"zones/us-east4-a": {"instances": [holder]}},
                "nextPageToken": "2",
            },
            {"items": {"zones/us-east4-b": {"instances": [dict(holder, id="3")]}}},
        ]
        with self.assertRaises(SystemExit):
            self.launch_json("cpu", "--bare", "--tunnel", "research")
        self.assertEqual(self.cloud.call.call_count, 4)
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )
        self.effects["worker.install"].assert_not_called()
        self.effects["lifecycle.connect"].assert_not_called()

    def test_tunnel_image_build_failure_precedes_admission(self):
        self.cloud.call.side_effect = [{}, self.tunnel_policy()]
        self.effects["project.selection"].return_value = {
            "project": "demo",
            "expected": VALUES["IMAGE_NAME"],
            "revision": REVISION,
            "link": None,
            "match": "fallback",
            "reason": "missing",
        }
        self.effects["project.build"].side_effect = RuntimeError(
            "offline verification failed"
        )
        with self.assertRaises(SystemExit):
            self.launch_json("cpu", ".", "--tunnel", "terminal")
        self.assertTrue(self.effects["project.build"].call_args.kwargs["with_tunnel"])
        self.effects["leases.admit"].assert_not_called()
        self.effects["worker.install"].assert_not_called()

    def test_auto_cache_opt_out_and_restore(self):
        self.effects["project.selection"].return_value = {
            "project": "demo",
            "expected": VALUES["IMAGE_NAME"],
            "revision": REVISION,
            "link": None,
            "match": "fallback",
            "reason": "missing",
        }
        for cmd in [
            ("cpu", "--image", "ubuntu"),
            ("cpu", "--bare"),
            ("cpu", "--restore"),
            ("gpu", "--duration", "1h"),
        ]:
            with self.subTest(cmd=cmd):
                self.launch_json(*cmd)
        self.effects["project.build"].assert_not_called()

    def test_cache_policy_reaches_installer_and_receipt(self):
        """Implicit and explicit checkouts receive the same image decision."""
        for match in ("compatible", "exact", "fallback"):
            details = {
                "match": match,
                "revision": REVISION,
                "reason": "test",
                "link": None if match == "fallback" else "image",
            }
            self.effects["project.selection"].return_value = details
            for target in ([], ["."]):
                with (
                    self.subTest(match=match, target=target),
                    patch.object(
                        sys,
                        "argv",
                        [str(CLI), "cpu", *target, "--branch", "main", "--json"],
                    ),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["image_selection"], details)
                    self.assertEqual(result["revision"], REVISION)
                    install = self.effects["worker.install"].call_args
                    self.assertEqual(install.kwargs["match"], match)
                    self.assertEqual(install.kwargs["seed"], match != "fallback")

    def test_launch_outside_git_uses_bare_worker(self):
        """A missing checkout never creates an implicit project."""
        self.effects["onboarding.repository"].return_value = None
        for kind in ("cpu", "gpu"):
            with (
                self.subTest(kind=kind),
                patch.object(
                    sys, "argv", [str(CLI), kind, "--duration", "2h", "--json"]
                ),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                runpy.run_path(str(CLI), run_name="__main__")
                self.effects["worker.prepare"].assert_not_called()
                self.assertIsNone(self.effects["worker.install"].call_args.args[2])
                self.assertNotIn("code_project", json.loads(out.getvalue()))

    def test_reject_conflicting_source_before_account_lookup(self):
        """An explicit repository or branch cannot accompany a bare launch."""
        for kind in ("cpu", "gpu"):
            for option in (["."], ["--branch", "main"], ["--project", "."]):
                with (
                    self.subTest(kind=kind, option=option),
                    patch.object(
                        sys,
                        "argv",
                        [str(CLI), kind, "--bare", *option, "--duration", "2h"],
                    ),
                    redirect_stderr(io.StringIO()) as err,
                    self.assertRaises(SystemExit) as stop,
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--bare", err.getvalue())
                self.effects["config.resolve"].assert_not_called()
                self.client.assert_not_called()

    def test_machine_plans_forward_exact_hardware_without_admission(self):
        for kind, machine, flags, gpu, count in (
            ("cpu", "e2-standard-8", ["--zone", "us-west4-a"], None, 1),
            ("gpu", "a3-highgpu-1g", ["--region", "us-central1"], None, 1),
            ("gpu", "n1-standard-8", ["--gpu", "nvidia-tesla-t4", "--count", "2"], "nvidia-tesla-t4", 2),
        ):
            with self.subTest(machine=machine):
                self.launch_json(kind, "--plan", "--machine", machine, *flags)
                req = self.effects["pricing.placement"].call_args.args[1]
                self.assertEqual(req.seconds, 4 * 3600)
                self.assertEqual((req.kind, req.machine), (kind, machine))
                self.assertEqual((req.accelerator, req.accelerator_count), (gpu, count))
                self.assertEqual(req.zone, "us-west4-a" if "--zone" in flags else None)
                self.assertEqual(req.region, "us-central1" if "--region" in flags else None)
                self.effects["leases.admit"].assert_not_called()
                self.effects["worker.package"].assert_not_called()

    def test_gpu_uses_configured_defaults_before_cli_overrides(self):
        """The same launch accepts inferred settings and explicit replacements."""
        self.settings.gpu.update(duration="2h", spot=False)
        for options, seconds, model in (
            ([], 7200, "STANDARD"),
            (["--spot", "--duration", "1h"], 3600, "SPOT"),
        ):
            with (
                self.subTest(options=options),
                patch.object(
                    sys, "argv", [str(CLI), "gpu", *options, "--plan", "--json"]
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                runpy.run_path(str(CLI), run_name="__main__")
            req = self.effects["pricing.placement"].call_args.args[1]
            self.assertEqual((req.seconds, req.model), (seconds, model))
            self.effects["leases.admit"].assert_not_called()

    def test_dirty_checkout_reports_selected_commit(self):
        """Local edits remain visible in diagnostics and stay outside the launch revision."""
        self.effects["worker.prepare"].return_value = replace(self.source, dirty=True)
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        report = json.loads(out.getvalue())
        self.assertTrue(report["dirty"])
        self.assertEqual(report["revision"], REVISION)
        self.assertIn("excluded", err.getvalue())
        self.assertEqual(
            self.effects["worker.install"].call_args.args[2].revision, REVISION
        )

    def test_setup_signals_restore_handlers_and_allow_one_rollback(self):
        """Restore every signal handler even when cancellation repeats during rollback."""
        setup_lease = runpy.run_path(str(CLI))["setup_lease"]
        signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        release = self.effects["leases.release"]
        args = (self.cloud, None, {})

        def interrupt(sig):
            signal.getsignal(sig)(sig, None)

        with setup_lease(*args):
            pass
        release.assert_not_called()
        self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, previous)

        for sig in signals:
            release.reset_mock()
            release.side_effect = lambda *_: interrupt(signal.SIGTERM)
            with (
                self.subTest(sig=sig),
                self.assertRaises(SystemExit) as stop,
                setup_lease(*args),
            ):
                interrupt(sig)
            self.assertEqual(stop.exception.code, 128 + sig)
            release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])
            self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, previous)

    def test_termination_as_setup_failure_unwinds_still_cleans_up(self):
        """Preserve rollback if termination races with an installer failure."""
        setup_lease = runpy.run_path(str(CLI))["setup_lease"]
        release = self.effects["leases.release"]
        release.side_effect = None
        error = RuntimeError("installation failed")
        sent = False

        def terminate(frame, event, arg):
            nonlocal sent
            if (
                not sent
                and frame.f_code is setup_lease.__wrapped__.__code__
                and event == "line"
                and sys.exception() is error
            ):
                sent = True
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, frame)
            return terminate

        previous = sys.gettrace()
        try:
            sys.settrace(terminate)
            with (
                self.assertRaises((RuntimeError, SystemExit)),
                setup_lease(self.cloud, None, {}),
            ):
                raise error
        finally:
            sys.settrace(previous)
        self.assertTrue(sent)
        release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])

    def test_signal_during_admission_releases_before_setup(self):
        """Release an admitted lease even if cancellation arrived before the result."""
        admit = self.effects["leases.admit"]
        release = self.effects["leases.release"]
        release.side_effect = None

        def interrupted(*args, **kwargs):
            # The VM exists but the caller has yet to receive its lease.
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return admit.return_value

        admit.side_effect = interrupted
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            self.assertRaises(SystemExit) as stop,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.assertEqual(stop.exception.code, 143)
        self.assertEqual(out.getvalue(), "")
        release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])
        self.effects["worker.install"].assert_not_called()

    def test_setup_failure_rolls_back_before_receipt(self):
        """An installation failure releases the admitted VM exactly once."""
        self.effects["leases.release"].side_effect = None
        self.effects["worker.install"].side_effect = RuntimeError("bootstrap failed")
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", ".", "ubuntu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stop,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )
        self.effects["lifecycle.connect"].assert_not_called()
        self.assertEqual(stop.exception.code, 1)
        self.assertEqual(json.loads(out.getvalue()), {"error": "bootstrap failed"})

    def test_empty_and_missing_monitor_targets(self):
        """An empty inventory succeeds. An explicit missing worker fails clearly."""
        self.effects["lifecycle.inventory"].return_value = []
        for command in ("status", "cost", "time"):
            for targets in ([], ["gpu"]):
                with (
                    self.subTest(command=command, targets=targets),
                    patch.object(sys, "argv", ["vp", command, *targets, "--json"]),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    if targets:
                        with self.assertRaises(SystemExit) as stop:
                            runpy.run_path(str(CLI), run_name="__main__")
                        self.assertEqual(stop.exception.code, 1)
                        self.assertIn("gpu", json.loads(out.getvalue())["error"])
                    else:
                        runpy.run_path(str(CLI), run_name="__main__")
                        self.assertEqual(json.loads(out.getvalue()), [])

    def test_every_printed_invocation(self):
        """Exercise every distinct printed example through the executable CLI."""
        examples = sorted({cmd for rows in EXAMPLES.values() for cmd, _ in rows})
        self.effects["cache_launch.profile"] = self.enterContext(
            patch("vp.cache_launch.profile")
        )
        self.effects["cache_retention.run"] = self.enterContext(
            patch("vp.cache_retention.run", return_value={})
        )
        self.check_invocations(map(shlex.split, examples))

    def test_first_worker_guide(self):
        """Dispatch only vp commands from the guide’s shell examples."""
        guide = (CLI.parents[1] / "docs/first-worker.md").read_text()
        commands = [
            shlex.split(line, comments=True)[1:]
            for block in re.findall(r"(?ms)^```sh[ \t]*\n(.*?)^```[ \t]*$", guide)
            for line in block.splitlines()
            if line.startswith("vp ")
        ]
        self.assertIn(["doctor"], commands)
        self.assertIn(["release", "cpu"], commands)
        self.assertEqual(
            {"--plan" in cmd for cmd in commands if cmd[:1] == ["cpu"]},
            {False, True},
            "Show both a CPU preview and a launch",
        )
        self.check_invocations(commands)

    def check_invocations(self, commands):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=home))
        for command in commands:
            words = [VALUES.get(token, token) for token in command]
            for mock in [self.client, *self.effects.values()]:
                mock.reset_mock()
            out, err = io.StringIO(), io.StringIO()
            if "--handoff" in words:
                self.effects["worker.prepare"].return_value = replace(
                    self.source,
                    viper_manifest=(
                        b'[viper_cloud]\nprovider="gcs"\nbucket="demo-bucket"\n'
                        b'[storage]\ndestination="viper://owner/demo"\n'
                    ),
                )
            else:
                self.effects["worker.prepare"].return_value = self.source
            image = nullcontext()
            plan = nullcontext()
            if "--run" in words:
                link = "projects/test/global/images/demo"
                selection = {
                    "match": "exact", "cache_capable": True, "image_id": "1",
                    "link": link, "image": link, "reason": "Verified image",
                }
                plan = patch("vp.runtime.plan", return_value={"layers": {}, "action": "reuse", "reason": "test"})
                if words[0] == "gpu":
                    selection.update(cache_image=link, cache_image_id="2", cache_disk_gib=40)
                image = patch("vp.worker.select_image", return_value=(link, REVISION, selection))
            with (
                self.subTest(command=command),
                image,
                plan,
                patch("vp.cache_launch.configured", return_value=True if "--run" in words else None),
                patch("vp.cache_launch.Launch"),
                patch("vp.regional.manage", side_effect=lambda *_: print("{}")) as manage,
                patch("vp.regional.load", return_value={"disk_gib": 120, "repository": "lab/results"}) as handoff,
                patch("vp.regional.check_isolation") as isolation,
                patch.object(sys, "argv", ["vp", *words]),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                try:
                    runpy.run_path(str(CLI), run_name="__main__")
                except SystemExit as stop:
                    self.assertEqual(stop.code, 0, err.getvalue())
                self.check_route(words)
                if words[0] == "handoff":
                    manage.assert_called_once()
                    self.assertEqual(manage.call_args.args[1].action, words[1])
                if "--handoff" in words:
                    handoff.assert_called_once_with(
                        self.cloud, Path(words[words.index("--handoff") + 1])
                    )
                    isolation.assert_called_once_with(self.cloud, handoff.return_value)
                    self.assertIn("120 GiB retained workspace", out.getvalue())
                else:
                    handoff.assert_not_called()
                if "--json" in words:
                    result = json.loads(out.getvalue())
                    self.assertIsInstance(result, (list, dict))
                    if words[0] in ("status", "time", "cost"):
                        self.assertTrue(result)
                        for row in result:
                            self.assertIn("name", row)
                            self.assertIn(
                                "cost_usd"
                                if words[0] == "cost"
                                else "remaining_seconds",
                                row,
                            )
                if words == ["--version"]:
                    self.assertEqual(out.getvalue(), f"vp {__version__}\n")
