"""Offline coverage of the streamed regional GPU startup guard."""

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vp import worker, worker_access

CPU = "projects/example-project/serviceAccounts/vp-cpu%40example-project.iam.gserviceaccount.com"
SECRET = "projects/123456/secrets/hub"
TOKEN = {"access_token": "gpu-token"}
CHECKS = [
    (
        "cloudresourcemanager",
        "projects/example-project",
        ["resourcemanager.projects.setIamPolicy"],
    ),
    (
        "secretmanager",
        SECRET,
        ["secretmanager.versions.access", "secretmanager.secrets.setIamPolicy"],
    ),
    (
        "iam",
        CPU,
        [
            "iam.serviceAccounts.actAs",
            "iam.serviceAccounts.getAccessToken",
            "iam.serviceAccounts.signBlob",
            "iam.serviceAccounts.signJwt",
            "iam.serviceAccounts.setIamPolicy",
            "iam.serviceAccountKeys.create",
        ],
    ),
]


class WorkerAccess(unittest.TestCase):
    def test_attached_identity_and_exact_resources(self):
        with patch.object(
            worker_access, "request", side_effect=[TOKEN, {}, {"permissions": []}, {}]
        ) as send:
            worker_access.check(CPU, SECRET)
        metadata, *calls = send.call_args_list
        conn, method, path, headers = metadata.args
        self.assertEqual(conn.host, "metadata.google.internal")
        self.assertEqual(method, "GET")
        self.assertEqual(
            path, "/computeMetadata/v1/instance/service-accounts/default/token"
        )
        self.assertEqual(headers, {"Metadata-Flavor": "Google"})
        for call, (service, resource, permissions) in zip(calls, CHECKS, strict=True):
            conn, method, path, headers, body = call.args
            self.assertIsInstance(conn, worker_access.http.client.HTTPSConnection)
            self.assertEqual(conn.host, service + ".googleapis.com")
            self.assertEqual(method, "POST")
            self.assertEqual(path, f"/v1/{resource}:testIamPermissions")
            self.assertEqual(headers["Authorization"], "Bearer gpu-token")
            self.assertEqual(json.loads(body), {"permissions": permissions})

    def test_fail_closed(self):
        for index, (_, _, permissions) in enumerate(CHECKS):
            results = [{"permissions": [p]} for p in permissions]
            for result in [
                *results,
                {"permissions": None},
                {"error": {}},
                None,
                TimeoutError(),
            ]:
                with (
                    self.subTest(index=index, result=result),
                    patch.object(
                        worker_access,
                        "request",
                        side_effect=[TOKEN] + [{}] * index + [result],
                    ),
                    self.assertRaises((RuntimeError, TimeoutError)),
                ):
                    worker_access.check(CPU, SECRET)
        with (
            patch.object(worker_access, "request", return_value={}),
            self.assertRaises(RuntimeError),
        ):
            worker_access.check(CPU, SECRET)

    def test_http_errors_and_invalid_json(self):
        for status, body, error in [
            (403, b"{}", RuntimeError),
            (200, b"oops", ValueError),
        ]:
            response = io.BytesIO(body)
            response.status = status
            with (
                patch("http.client.HTTPConnection") as connection,
                self.assertRaises(error),
            ):
                connection.return_value.getresponse.return_value = response
                worker_access.check(CPU, SECRET)

    def test_streamed_before_setup(self):
        stage = {
            "service_account": "vp-cpu@example-project.iam.gserviceaccount.com",
            "token_secret": SECRET + "/versions/7",
            "bucket": "stage",
            "repository": "approved/data",
        }
        vm = {"name": "gpu", "model": "SPOT", "handoff": stage}
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(worker.progress, "run_setup") as run,
            patch.object(worker.config, "render_for_worker", return_value=""),
        ):
            archive = worker.package(Path(directory))
            with tarfile.open(archive) as bundle:
                self.assertIn("vp/worker_access.py", bundle.getnames())
                script = bundle.extractfile("vp/scripts/worker.sh").read().decode()
            worker.install(
                (vm, ["ssh"], []),
                archive,
                None,
                cloud=SimpleNamespace(settings=None),
                seed=False,
                match="default",
            )
        command = run.call_args.args[0][-1]
        self.assertIn("VP_STAGE_CPU=" + CPU, command)
        self.assertIn("VP_STAGE_SECRET=" + SECRET + " ", command)
        self.assertNotIn("/versions/", command)
        guard = script.index('/usr/bin/python3 -I "$infra/vp/worker_access.py"')
        self.assertLess(guard, script.index("mkdir -p"))
        self.assertLess(guard, script.index("git clone"))
