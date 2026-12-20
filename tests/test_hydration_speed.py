"""Keep large-object restoration single-flight without weakening VIPER verification."""

import contextlib
import io
import threading
import unittest
from types import SimpleNamespace as NS

from vp import environment


def snapshot(name, *members):
    return name, NS(
        source_files=[NS(sha256=digest, bytes=size) for digest, size in members]
    )


class HydrationSpeed(unittest.TestCase):
    def test_large_conflicts_wait_but_independent_transfers_overlap(self):
        large = environment.RESTORE_LARGE_BYTES
        jobs = [
            snapshot("a1", ("a", 2 * large), ("common", 32)),
            snapshot("a2", ("a", 2 * large), ("common", 32)),
            snapshot("b", ("b", large), ("common", 32)),
            snapshot("bootstrap", ("common", 32)),
        ]
        lock = threading.Lock()
        overlap = threading.Barrier(2, timeout=5)
        active = set()
        started = []
        completed = []
        peak = 0

        def import_one(job):
            nonlocal peak
            name, copy = job
            keys = {
                member.sha256 for member in copy.source_files if member.bytes >= large
            }
            with lock:
                self.assertTrue(keys.isdisjoint(active))
                started.append(name)
                active.update(keys)
                peak = max(peak, len(active))
            if name in ("a1", "b"):
                overlap.wait()
            with lock:
                active.difference_update(keys)
            return name

        environment.restore_snapshots(jobs, import_one, completed.append)
        self.assertEqual(started[0], "bootstrap")
        self.assertEqual(peak, 2)
        self.assertCountEqual(completed, ("a1", "a2", "b", "bootstrap"))

    def test_all_snapshots_still_imported_even_when_payload_identity_repeats(self):
        large = environment.RESTORE_LARGE_BYTES
        jobs = [snapshot(str(i), ("unchanged", large)) for i in range(5)]
        registered = []
        environment.restore_snapshots(jobs, lambda job: job[0], registered.append)
        self.assertEqual(registered, [str(i) for i in range(5)])

    def test_transfer_budget_and_physical_bytes_are_distinct_from_logical_bytes(self):
        tracker = environment.RestoreTransfers()
        provider = NS(sliced_fetch_max_workers=16, max_workers=10, progress=None)
        tracker.configure(NS(provider=provider))
        self.assertLessEqual(
            provider.sliced_fetch_max_workers * environment.RESTORE_WORKERS,
            environment.RESTORE_RANGE_WORKERS,
        )
        self.assertEqual(provider.max_workers, 4)
        event = NS(phase="stream_fetch_done", bytes=8, bucket="bucket", key="a")
        with contextlib.redirect_stdout(io.StringIO()):
            provider.progress(event)
            provider.progress(event)
        self.assertEqual(tracker.bytes, 16)
        self.assertEqual(tracker.unique_bytes, 8)
        self.assertEqual(tracker.count, 2)


if __name__ == "__main__":
    unittest.main()
