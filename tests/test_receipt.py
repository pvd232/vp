"""Worker receipts for human launches and scripted invocations."""

import io
import json
import unittest
from contextlib import redirect_stdout

from vp import accounts, config, receipt


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        network = {"subnet": "default", "create": False, "nat": "shared"}
        attempt = {
            "placement": {
                "region": "us-east4",
                "zone": "us-east4-a",
                "source": "capacity advisor",
                "checked_at": 100,
            },
            "network": network,
            "status": "allocated",
            "request_id": "request",
            "operation": "operation",
            "queue_seconds": 0,
        }
        self.lease = {
            "name": "worker",
            "project": "test",
            "zone": "us-east4-a",
            "machine": "machine",
            "model": "SPOT",
            "status": "allocated",
            "seconds": 3600,
            "deadline": 3700,
            "image": "ubuntu",
            "id": "1",
            "disk_id": "2",
            "lease": "lease",
            "attempts": [attempt],
            "network": network,
        }

    def render(self, kind="cpu", **options):
        with redirect_stdout(io.StringIO()) as output:
            receipt.emit(kind, self.lease, "direct command", **options)
        return output.getvalue()

    def test_override_management_commands(self):
        settings = config.Settings(
            label="lab", account="user@example.org", project="lab-project"
        )
        with accounts.credentials(settings, temporary=True):
            text = self.render()
            for cmd in ("release worker", "save worker --plan", "status worker"):
                self.assertIn(f"vp {cmd} --account lab", text)
        self.assertNotIn("--account lab", self.render())

    def test_generic_receipt_preserves_placement_network_and_connection(self):
        for kind in ("cpu", "gpu"):
            with self.subTest(kind=kind):
                self.lease["accelerators"] = (
                    [{"type": "nvidia-l4", "count": 1}] if kind == "gpu" else []
                )
                text = self.render(kind)
                self.assertIn(f"{kind.upper()} worker", text)
                self.assertRegex(text, r"VM name\s+worker")
                self.assertRegex(text, r"GCP instance ID\s+1")
                self.assertIn("vp release worker", text)
                self.assertEqual("1 × nvidia-l4" in text, kind == "gpu")
                self.assertIn("Placement 1 · allocated", text)
                self.assertIn("Queue limit     00:00:00", text)
                self.assertIn("Cleanup         external", text)
                self.assertNotIn("\nSetup\n", text)
                self.assertTrue(text.endswith("Direct SSH\ndirect command\n\n"))

    def test_spot_forecast_and_probability_are_compact(self):
        self.lease["attempts"][0]["placement"].update(
            obtainability=0.9, estimated_spot_seconds=3600
        )
        for kind in ("cpu", "gpu"):
            text = self.render(kind)
            self.assertRegex(text, r"Obtainable +90%")
            self.assertRegex(text, r"Spot forecast +1h")

    def test_project_fallback_without_revision(self):
        self.lease.update(
            code_project="demo",
            branch="research",
            image_selection={"match": "fallback", "reason": "No verified image."},
            setup=["Environment ready · 118 packages"],
        )
        text = self.render()
        self.assertIn("Fallback · No verified image.", text)
        self.assertIn("Branch          research", text)
        self.assertNotIn("Commit", text)
        self.assertEqual(text.count("Environment ready · 118 packages"), 1)

    def test_library_versions_wrap_as_pairs_and_json_keeps_the_full_list(self):
        names = [f"package-{i} 1.2.3" for i in range(12)]
        setup = ["Libraries · " + " · ".join(names)]
        self.lease["setup"] = setup
        text = self.render()
        self.assertEqual(text.count("Libraries"), 1)
        for name in names:
            self.assertIn(name, text)
        rows = text.split("\nSetup\n")[1].split("\n\n")[0].splitlines()
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(len(line) <= 88 for line in rows))
        self.assertEqual(json.loads(self.render(as_json=True))["setup"], setup)

    def test_only_the_human_receipt_abbreviates_changes(self):
        selection = {
            "match": "compatible",
            "reason": "Matching runtime.",
            "changes": [f"package{i}  1 → 2" for i in range(7)],
        }
        self.lease.update(
            code_project="project",
            branch="main",
            revision="a" * 40,
            image_selection=selection,
        )
        text = self.render()
        self.assertIn("a" * 40, text)
        self.assertIn("Compatible · Matching runtime.", text)
        self.assertIn("package4", text)
        self.assertNotIn("package5", text)
        self.assertIn("… and 2 more", text)
        with redirect_stdout(io.StringIO()) as plan:
            receipt.show_selection(selection)
        self.assertIn("package6", plan.getvalue())
        self.assertEqual(
            json.loads(self.render(as_json=True)),
            {**self.lease, "connect": "direct command"},
        )
        self.assertNotIn("connect", self.lease)


class SaveReceiptTests(unittest.TestCase):
    def test_complete_save(self):
        message = (
            "saved · a112eed0f4ce · 35 tracked changes · 151 VIPER pointers · "
            "9 untracked files · gs://example · 0 retried · 19 published"
        )
        self.assertEqual(
            receipt.save("cpu", message),
            "✓ Saved cpu · a112eed0f4ce\n\n"
            "  Git     35 changed · 9 new\n"
            "  VIPER   151 references · 0 retried · 19/19 publications complete\n"
            "  Bucket  gs://example",
        )

    def test_untracked_total_includes_new_pointers_only(self):
        msg = (
            "saved · a112eed0f4ce · 35 tracked changes · 151 VIPER pointers · "
            "9 untracked files · 22 untracked VIPER pointers · gs://example"
        )
        self.assertIn(
            "31 total · 22 VIPER pointers + 9 other files", receipt.save("cpu", msg)
        )

    def test_preview_and_partial_keep_warnings(self):
        counts = "1 tracked change · 1 VIPER pointer · 1 untracked file skipped · gs://example"
        preview = receipt.save("gpu", f"preview · {counts} · 2 to retry · 1 pending")
        self.assertIn("1 reference · 2 to retry · 1 pending", preview)
        partial = receipt.save("gpu", f"partial · saved · abc · {counts}")
        self.assertIn("partial save for gpu · abc", partial)
        for text in (preview, partial):
            self.assertNotIn("✓", text)
            self.assertIn("1 untracked file skipped", text)
