"""Local driver invariants. No credentials or running sandboxes required."""

import io
import json
import threading
import unittest
from types import SimpleNamespace

from benchmarks.checkpoint_restore.cohort import cohort, parent_indices, percentiles
from benchmarks.checkpoint_restore.gates import compare, zero_writes
from benchmarks.checkpoint_restore.run import (
    GOLD,
    ORACLE,
    IntegrityError,
    Run,
    private_edit,
    query,
)


class CohortTest(unittest.TestCase):
    def test_failure_in_denominator(self):
        barrier = threading.Barrier(4, timeout=3)

        def op(i):
            barrier.wait()
            if i == 2:
                raise TimeoutError("sensitive exception")

        result = cohort("G2", 4, op)
        self.assertEqual((result["planned"], result["sent"], result["ok"]), (4, 4, 3))
        self.assertEqual(result["rows"][2]["error"], "TimeoutError")
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertLessEqual(
            result["released"], min(r["start"] for r in result["rows"])
        )
        self.assertEqual(percentiles(range(1, 101)), [50, 95, 99])
        self.assertEqual(percentiles([]), [])
        self.assertEqual(cohort("reported", 1, lambda i: {"ok": False})["ok"], 0)

    def test_ancestry_and_branch_hashes(self):
        self.assertEqual(len(GOLD), 104)
        for parents in (1, 10, 100):
            owners = parent_indices(parents, 100)
            self.assertEqual(
                [owners.count(i) for i in range(parents)], [100 // parents] * parents
            )
        with self.assertRaises(ValueError):
            parent_indices(10, 16)
        for count in (10, 100):
            marks = [
                tuple(private_edit(parent, i % (100 // count))[1])
                for i, parent in enumerate(parent_indices(count, 100))
            ]
            self.assertEqual(len(set(marks)), 100)

    def test_nonce_and_hash_are_both_required(self):
        sb = SimpleNamespace()
        sb.commands = SimpleNamespace(
            run=lambda *a, **kw: SimpleNamespace(
                exit_code=0, stdout="f" * 16 + " " + GOLD[3][0]
            )
        )
        query(sb, 5, GOLD[3], "f" * 16)
        with self.assertRaises(IntegrityError):
            query(sb, 5, GOLD[3], "a" * 16)
        with self.assertRaises(IntegrityError):
            query(sb, 0, GOLD[1], "f" * 16)

    def test_no_retry_after_ambiguous_capture(self):
        class Driver(Run):
            def start(self, i):
                self.live[str(i)] = SimpleNamespace(
                    kill=lambda: killed.append(i), create_snapshot=capture
                )
                return dict(instance=str(i), marker=str(i))

        def capture(name, timeout):
            attempts.append(name)
            raise TimeoutError

        attempts, killed = [], []
        config = SimpleNamespace(
            probe=ORACLE,
            shape="checkpoint",
            concurrency=2,
            generation=3,
            source="a",
            target="b",
        )
        log = io.StringIO()
        with self.assertRaises(RuntimeError):
            Driver(None, config, log).execute()
        self.assertEqual(killed, [])
        cleanup = json.loads(log.getvalue().splitlines()[-1])
        self.assertCountEqual(cleanup["pending"], attempts)
        self.assertCountEqual(cleanup["remaining"], ["0", "1"])
        self.assertEqual(len(attempts), 2)
        self.assertNotIn('"stage": "complete"', log.getvalue())

    def test_release_gate(self):
        self.assertEqual(compare([(1, 1)] * 4)["status"], "inconclusive")
        self.assertEqual(compare([(1, 1.01)] * 6)["status"], "pass")
        self.assertEqual(compare([(1, 1.05)] * 6)["status"], "pass")
        self.assertEqual(compare([(1, 1.1)] * 6)["status"], "regression")
        self.assertEqual(compare([(1, 1.1), (1, 1)] * 3)["status"], "inconclusive")
        with self.assertRaises(ValueError):
            compare([(0, 0)])

    def test_absent_write_counters_never_exonerate(self):
        self.assertEqual(zero_writes([{}]), "inconclusive")
        self.assertEqual(zero_writes([{"rw.mutations": 1}]), "fail")
        metrics = {
            f"{v}.{k}": 0
            for v in ("ro", "rw")
            for k in (
                "put_count",
                "put_bytes",
                "compact_count",
                "compact_bytes",
                "fuse_write_count",
                "fuse_write_bytes",
                "mutations",
            )
        }
        self.assertEqual(zero_writes([metrics]), "pass")
        metrics["ro.put_bytes"] = -1
        self.assertEqual(zero_writes([metrics]), "inconclusive")
