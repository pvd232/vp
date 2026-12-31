"""Reject malformed retention records before selecting any deletion."""

import unittest

from vp import runtime_inputs
from vp.cache_retention import validate_rows


def record(region="us-central1", revision="a"):
    return {
        "evidence": {
            "region": region,
            "boot": "image-id",
            "revision": revision * 40,
            "kind": "cpu",
            "exact": True,
            "layers": {"1" * 64: "2" * 64},
        },
        "profiles": ["default"],
        "workers": {"vp-cpu-123-456": region + "-a"},
        "until": 0,
        "pin": False,
        "recovery": False,
        "retired_at": None,
    }


def inventory(*rows):
    return {runtime_inputs.fingerprint(row["evidence"]): row for row in rows}


class RetentionValidation(unittest.TestCase):
    def test_profiles_are_unique_per_region(self):
        first = record()
        validate_rows(inventory(first, record("us-east1")))
        with self.assertRaises(ValueError):
            validate_rows(inventory(first, record(revision="b")))
        first["profiles"].append("default")
        with self.assertRaises(ValueError):
            validate_rows(inventory(first))

    def test_invalid_protection_fails_closed(self):
        for change in (
            {"pin": None},
            {"recovery": 0},
            {"until": False},
            {"profiles": None},
            {"profiles": ["a/b"]},
            {"retired_at": 0},
            {"profiles": [], "retired_at": -1},
            {"profiles": [], "retired_at": True},
            {"workers": {"vp-cpu-123-456": "us-east1-a"}},
            {"workers": {"other": "us-central1-a"}},
            {"unknown": False},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_rows(inventory(record() | change))
        retired = record() | {"profiles": [], "retired_at": 0}
        validate_rows(inventory(retired))
        del retired["workers"]
        with self.assertRaises(ValueError):
            validate_rows(inventory(retired))

    def test_invalid_evidence_even_with_matching_hash(self):
        for change in (
            {"boot": ""},
            {"revision": "bad"},
            {"layers": {}},
            {"layers": {"1" * 64: None}},
            {"exact": False},
            {"extra": 1},
        ):
            row = record()
            row["evidence"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_rows(inventory(row))
        rows = inventory(row := record())
        row["evidence"]["boot"] = "different"
        with self.assertRaises(ValueError):
            validate_rows(rows)

    def test_both_lean_workspaces(self):
        row = record()
        row["evidence"].update(exact=False, layers={c * 64: c * 64 for c in "abcde"})
        validate_rows(inventory(row))
