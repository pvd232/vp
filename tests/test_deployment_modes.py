"""Guard minimal launches, isolation, transfer previews and installer progress."""

import hashlib
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from vp import config, environment, progress, provision, transfer, worker
from vp.capacity_advisor import Request


class DeploymentModes(unittest.TestCase):
    def test_minimal_skips_artifact_and_input_work_even_during_restore(self):
        with (
            patch.dict(os.environ, VP_SCP="1"),
            patch.dict("sys.modules", environment=environment),
            patch(
                "vp.environment._manifest",
                return_value={
                    "tool": {"vp": {"hydrate": True, "inputs": {"file": "hash"}}}
                },
            ),
            patch("vp.environment.artifact_command") as fetch,
            patch("vp.provision.shell_settings") as shell,
            patch("vp.provision.install_lean") as lean,
            patch("vp.provision.subprocess.run") as run,
        ):
            provision.provision("test", "bucket")
            lean.assert_called_once()
            shell.assert_called_once()
            fetch.assert_not_called()
            run.assert_not_called()

    def test_lazy_provision_schedules_catalog_without_restoring_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            python = root / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
            command = [
                python,
                "-IBu",
                environment.__file__,
                "--import-copies",
                "demo-bucket",
                "viper",
                "owner",
                "models",
            ]
            with (
                chdir(root),
                patch.dict(os.environ, VP_SCP="0"),
                patch.dict("sys.modules", environment=environment),
                patch.object(environment, "_manifest", return_value={}),
                patch.object(environment, "artifact_command", return_value=command),
                patch.object(environment, "fetch_artifacts") as fetch,
                patch.object(environment, "schedule_catalog") as schedule,
                patch.object(provision, "install_lean"),
                patch.object(provision, "shell_settings"),
            ):
                provision.provision("test", "demo-bucket")
                fetch.assert_not_called()
                schedule.assert_called_once_with(root, python)

    def test_gpu_never_hydrates_or_indexes_even_when_checkout_requests_it(self):
        command = ["python", "recover", "demo-bucket", "viper", "owner", "models"]
        for role in ("gpu", "cpu"):
            with (
                self.subTest(role=role),
                tempfile.TemporaryDirectory() as tmp,
                chdir(tmp),
                patch.dict(os.environ, VP_SCP="0"),
                patch.dict("sys.modules", environment=environment),
                patch.object(environment.socket, "gethostname", return_value=f"vp-{role}-1-2"),
                patch.object(environment, "_manifest", return_value={
                    "tool": {"vp": {"hydrate": True, "inputs": {"file": "hash"}}}
                }),
                patch.object(environment, "artifact_command", return_value=command),
                patch.object(environment, "fetch_artifacts") as fetch,
                patch.object(environment, "schedule_catalog") as schedule,
                patch.object(provision, "install_lean"),
                patch.object(provision, "shell_settings"),
                patch.object(provision.subprocess, "run") as run,
            ):
                provision.provision("test", "demo-bucket")
                if role == "gpu":
                    fetch.assert_not_called()
                else:
                    fetch.assert_called_once()
                schedule.assert_not_called()
                run.assert_called_once_with(
                    [command[0], "-IBu", provision.__file__, "--inputs", *command[-4:]],
                    check=True,
                )

    def test_gpu_bulk_restore_guards_run_before_network_or_catalog(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(environment.socket, "gethostname", return_value="vp-gpu-1-2.zone"),
            patch.object(environment.subprocess, "run") as run,
            patch.object(environment.subprocess, "Popen") as popen,
        ):
            environment.fetch_artifacts(Path(tmp), ["python", "recover"])
            environment.schedule_catalog(Path(tmp), "python")
            environment.import_copies("demo-bucket", "viper", "owner", "models")
            run.assert_not_called()
            popen.assert_not_called()
            self.assertFalse((Path(tmp) / ".viper").exists())

    def test_gpu_disk_budget_never_uses_parallel_hydration(self):
        source = NS(
            manifests={"pyproject.toml": b'[tool.vp]\nhydrate=true\n[tool.vp.inputs]\na="abc"'},
            viper_manifest=b'[storage]\ndestination="viper://owner/models"\n[viper_cloud]\nprovider="gcs"\nbucket="demo-bucket"\nprefix="viper"',
            bucket="demo-bucket",
        )
        cloud = Mock()
        for role in ("gpu", "cpu"):
            with (
                self.subTest(role=role),
                patch.object(worker, "workspace_disk_gib", return_value=100) as budget,
            ):
                req = Request(role, "STANDARD", 3600)
                result = worker.size_workspace_disk(cloud, req, source)
                self.assertEqual(result.disk_gib, 100)
                self.assertEqual(budget.call_args.kwargs["hydrate"], role == "cpu")

    def test_inputs_share_cloud_download_or_verified_cache(self):
        data = b"immutable data"
        digest = hashlib.sha256(data).hexdigest()
        for use_cache in (False, True):
            with (
                self.subTest(use_cache=use_cache),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp).resolve()
                (root / "pyproject.toml").write_text(
                    f'[tool.vp.inputs]\na="{digest}"\nb="{digest}"\n'
                )
                cache = root / ".viper/store/objects" / digest[:2] / digest
                if use_cache:
                    cache.parent.mkdir(parents=True)
                    cache.write_bytes(data)
                blob = Mock(size=len(data), generation=1)
                blob.download_to_file.side_effect = lambda stream, **kwargs: (
                    stream.write(data)
                )
                storage = NS(Client=Mock())
                bucket = storage.Client.return_value.bucket.return_value
                bucket.blob.return_value = blob
                modules = {
                    "google": NS(),
                    "google.api_core": NS(),
                    "google.api_core.exceptions": NS(NotFound=FileNotFoundError),
                    "google.cloud": NS(storage=storage),
                    "environment": environment,
                }
                with (
                    chdir(root),
                    patch.dict("sys.modules", modules),
                    patch.object(environment, "require_disk_space") as budget,
                ):
                    provision.inputs("demo-bucket", "viper", "owner", "models")
                budget.assert_called_once_with(root / "inputs", 2 * len(data))
                self.assertEqual(
                    blob.download_to_file.call_count, 0 if use_cache else 1
                )
                first, second = root / "inputs/a", root / "inputs/b"
                self.assertEqual(first.read_bytes(), data)
                self.assertEqual(second.read_bytes(), data)
                self.assertNotEqual(first.stat().st_ino, second.stat().st_ino)
                first.write_bytes(b"edited")
                self.assertEqual(second.read_bytes(), data)
                if use_cache:
                    bucket.blob.assert_not_called()
                    self.assertEqual(cache.read_bytes(), data)

    def test_scope_and_worker_handoff(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch("vp.accounts.resolve") as resolve,
        ):
            file = Path(tmp) / ".config/vp/config.toml"
            file.parent.mkdir(parents=True)
            file.write_text(
                '[work.lab-project]\naccount="user@example.com"\n[work.lab-project.cpu]\ntunnel="cpu-work"\n[work.lab-project.gpu]\ntunnel="gpu-work"\n'
            )
            resolve.return_value = {
                "account": "user@example.com",
                "label": "work",
                "project": "lab-project",
            }
            settings = config.resolve()
            self.assertIn("/gpu-work/", settings.machine_tunnel("gpu", None))
            self.assertIn("/manual/", settings.machine_tunnel("gpu", "manual"))
            resolve.return_value["account"] = "other@example.com"
            with self.assertRaises(config.ContextError):
                config.resolve()
            resolve.return_value["label"] = "personal"
            self.assertIsNone(config.resolve().machine_tunnel("cpu", None))
            resolve.return_value = None
            file.write_text(config.render_for_worker(settings))
            self.assertEqual(config.resolve().machine_tunnels, settings.machine_tunnels)
            (file.parent / "vp.toml").write_text(
                '[work.lab-project.cpu]\ntunnel="malicious"'
            )
            with self.assertRaises(ValueError):
                config.resolve(repository=file.parent)

    def test_tunnel_pool_handoff_and_duplicates(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch("vp.accounts.resolve", return_value={
                "account": "user@example.com", "label": "work", "project": "lab-project",
            }) as resolve,
        ):
            file = Path(tmp) / ".config/vp/config.toml"
            file.parent.mkdir(parents=True)
            prefix = (
                '[work.lab-project]\naccount="user@example.com"\n'
                '[work.lab-project.cpu]\ntunnel="cpu-work"\n'
                '[work.lab-project.gpu]\ntunnel='
            )
            file.write_text(prefix + '["gpu-work", "gpu-work-2"]\n')
            settings = config.resolve()
            refs = settings.machine_tunnel_candidates("gpu", True)
            self.assertEqual(refs, tuple(
                f"projects/lab-project/secrets/{name}/versions/latest"
                for name in ("gpu-work", "gpu-work-2")
            ))
            self.assertEqual(settings.machine_tunnel_candidates("gpu", "gpu-work-2"), refs[1:])
            file.write_text(config.render_for_worker(settings))
            scope = resolve.return_value
            resolve.return_value = None
            self.assertEqual(config.resolve().machine_tunnels, settings.machine_tunnels)
            resolve.return_value = scope
            for invalid in ('[]', '["gpu-work", "gpu-work"]', '["cpu-work", "gpu-work"]'):
                file.write_text(prefix + invalid + "\n")
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    config.resolve()

    def test_direct_plan_no_agent_or_connection(self):
        rows = [
            {"name": f"vp-{kind}-1-2", "id": str(i), "status": "RUNNING"}
            for i, kind in enumerate(("cpu", "gpu"))
        ]
        with (
            patch("vp.lifecycle.inventory", return_value=rows),
            patch("vp.lifecycle.connection") as connection,
            patch("vp.transfer.transfer_agent") as agent,
        ):
            transfer.existing(
                Mock(account="user", project="test"), "cpu:data", "gpu:", True
            )
            agent.assert_not_called()
            connection.assert_not_called()

    def test_live_progress_preserves_installer_output(self):
        with (
            tempfile.TemporaryFile(mode="w+t") as log,
            patch("sys.stderr.write") as output,
        ):
            r = progress.Reporter("Setup")
            r.setup_log = log
            log.write(
                "unrelated private output\nVP_STAGE Restoring VIPER · 2/3 snapshots · 14.00 GB verified\n"
            )
            log.flush()
            pos = log.tell()
            r.tick(r.started + 20)
            self.assertIn("2/3 snapshots", str(output.call_args_list))
            self.assertNotIn("private", str(output.call_args_list))
            self.assertEqual(log.tell(), pos)

    def test_failed_setup_does_not_replay_progress_lines(self):
        import io
        import subprocess
        import sys
        from contextlib import redirect_stderr

        output = io.StringIO()
        with redirect_stderr(output), self.assertRaises(subprocess.CalledProcessError):
            progress.run_setup(
                [
                    sys.executable,
                    "-c",
                    'print("VP_STAGE Restoring VIPER"); print("disk failure"); raise SystemExit(1)',
                ]
            )
        self.assertNotIn("VP_STAGE", output.getvalue())
        self.assertIn("disk failure", output.getvalue())
