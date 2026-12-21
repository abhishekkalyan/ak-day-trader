import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

from daytrader.store import Store, TaskState

SRC = os.path.join(os.path.dirname(__file__), "..", "src")


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "store.db")
        self.store = Store(self.path)
        self.addCleanup(self.store.close)


class TestTasks(StoreTestCase):
    def test_new_task_is_pending(self):
        tid = self.store.create_task("scan", {"market": "US"})
        task = self.store.get_task(tid)
        self.assertEqual(task["state"], TaskState.PENDING)
        self.assertEqual(task["payload"], {"market": "US"})

    def test_idempotency_key_prevents_duplicate_tasks(self):
        a = self.store.create_task("scan", {}, idempotency_key="scan-2026-12-21")
        b = self.store.create_task("scan", {}, idempotency_key="scan-2026-12-21")
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_claim_is_atomic_and_exclusive(self):
        self.store.create_task("scan", {})
        first = self.store.claim_task("w1")
        second = self.store.claim_task("w2")
        self.assertIsNotNone(first)
        self.assertEqual(first["state"], TaskState.CLAIMED)
        self.assertEqual(first["claimed_by"], "w1")
        self.assertIsNone(second)

    def test_claim_filters_by_kind_and_is_fifo(self):
        a = self.store.create_task("scan", {})
        b = self.store.create_task("risk", {})
        c = self.store.create_task("scan", {})
        self.assertEqual(self.store.claim_task("w", kinds=["risk"])["id"], b)
        self.assertEqual(self.store.claim_task("w")["id"], a)
        self.assertEqual(self.store.claim_task("w")["id"], c)

    def test_concurrent_claims_never_double_claim(self):
        for _ in range(20):
            self.store.create_task("scan", {})
        other = Store(self.path)
        self.addCleanup(other.close)
        got = []
        for i in range(30):
            s = self.store if i % 2 else other
            t = s.claim_task("w%d" % i)
            if t:
                got.append(t["id"])
        self.assertEqual(len(got), 20)
        self.assertEqual(len(set(got)), 20)

    def test_fail_and_block(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        self.store.fail_task(a, "boom", worker="w")
        t = self.store.get_task(a)
        self.assertEqual(t["state"], TaskState.FAILED)
        self.assertEqual(t["error"], "boom")
        b = self.store.create_task("scan", {})
        self.store.claim_task("w")
        self.store.block_task(b, "needs human", worker="w")
        self.assertEqual(self.store.get_task(b)["state"], TaskState.BLOCKED)

    def test_only_claimed_tasks_can_complete(self):
        a = self.store.create_task("scan", {})
        with self.assertRaises(ValueError):
            self.store.complete_task(a, "signal", {"x": 1}, worker="w")


class TestRecords(StoreTestCase):
    def test_common_fields(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        rid = self.store.complete_task(a, "signal", {"symbol": "AAPL"}, worker="w")
        rec = self.store.get_record(rid)
        self.assertEqual(rec["schema_version"], 1)
        self.assertEqual(rec["task_id"], a)
        self.assertEqual(rec["kind"], "signal")
        self.assertEqual(rec["payload"], {"symbol": "AAPL"})
        self.assertTrue(rec["created_at"])
        self.assertEqual(len(rec["content_hash"]), 64)

    def test_hash_is_stable_across_key_order(self):
        a = self.store.create_task("scan", {})
        b = self.store.create_task("scan", {})
        self.store.claim_task("w")
        self.store.claim_task("w")
        r1 = self.store.complete_task(a, "signal", {"a": 1, "b": 2}, worker="w")
        r2 = self.store.complete_task(b, "signal", {"b": 2, "a": 1}, worker="w")
        self.assertEqual(
            self.store.get_record(r1)["content_hash"],
            self.store.get_record(r2)["content_hash"],
        )

    def test_records_are_append_only(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        rid = self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        import sqlite3

        with self.assertRaises(sqlite3.DatabaseError):
            self.store._conn.execute("UPDATE records SET payload='{}' WHERE id=?", (rid,))
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._conn.execute("DELETE FROM records WHERE id=?", (rid,))

    def test_insert_or_replace_cannot_overwrite_a_record(self):
        import sqlite3

        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        rid = self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        old = self.store.get_record(rid)
        cols = "(seq, id, schema_version, content_hash, created_at, task_id, kind, payload)"
        for verb in ("INSERT OR REPLACE INTO", "REPLACE INTO"):
            for seq, new_id in ((old["seq"], "other-id"), (None, rid), (old["seq"], rid)):
                with self.assertRaises(sqlite3.DatabaseError):
                    self.store._conn.execute(
                        verb + " records " + cols + " VALUES (?,?,1,'h','t',?,'signal','{}')",
                        (seq, new_id, a))
        self.assertEqual(self.store.get_record(rid), old)
        self.assertEqual(len(self.store.records_for_task(a)), 1)

    def test_plain_duplicate_id_is_rejected(self):
        import sqlite3

        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        rid = self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._conn.execute(
                "INSERT INTO records (id, schema_version, content_hash, created_at,"
                " task_id, kind, payload) VALUES (?,1,'h','t',?,'signal','{}')", (rid, a))
        self.assertEqual(len(self.store.records_for_task(a)), 1)

    def test_complete_writes_record_and_marks_done_together(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        self.assertEqual(self.store.get_task(a)["state"], TaskState.DONE)
        self.assertEqual(len(self.store.records_for_task(a)), 1)

    def test_completing_twice_does_not_duplicate(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        r1 = self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        r2 = self.store.complete_task(a, "signal", {"x": 1}, worker="w")
        self.assertEqual(r1, r2)
        self.assertEqual(len(self.store.records_for_task(a)), 1)


class TestWorkerFencing(StoreTestCase):
    def _stale_setup(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("old")
        self.store.resume()
        self.store.claim_task("new")
        return a

    def test_stale_worker_cannot_complete_a_reclaimed_task(self):
        a = self._stale_setup()
        with self.assertRaises(ValueError):
            self.store.complete_task(a, "signal", {"x": 1}, worker="old")
        self.assertEqual(self.store.records_for_task(a), [])
        self.assertEqual(self.store.get_task(a)["state"], TaskState.CLAIMED)
        self.assertTrue(self.store.complete_task(a, "signal", {"x": 1}, worker="new"))

    def test_stale_worker_cannot_fail_or_block_a_reclaimed_task(self):
        a = self._stale_setup()
        with self.assertRaises(ValueError):
            self.store.fail_task(a, "boom", worker="old")
        with self.assertRaises(ValueError):
            self.store.block_task(a, "why", worker="old")
        self.assertEqual(self.store.get_task(a)["state"], TaskState.CLAIMED)
        self.store.fail_task(a, "boom", worker="new")
        self.assertEqual(self.store.get_task(a)["state"], TaskState.FAILED)

    def test_worker_is_required(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        with self.assertRaises(TypeError):
            self.store.complete_task(a, "signal", {})
        with self.assertRaises(TypeError):
            self.store.fail_task(a, "boom")
        with self.assertRaises(TypeError):
            self.store.block_task(a, "why")
        self.assertEqual(self.store.get_task(a)["state"], TaskState.CLAIMED)

    def test_owner_retry_after_done_returns_the_same_record(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        r1 = self.store.complete_task(a, "signal", {}, worker="w")
        self.assertEqual(self.store.complete_task(a, "signal", {}, worker="w"), r1)


class TestResume(StoreTestCase):
    def test_resume_requeues_claimed_tasks(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("dead-worker")
        self.assertEqual(self.store.resume(), [a])
        t = self.store.get_task(a)
        self.assertEqual(t["state"], TaskState.PENDING)
        self.assertIsNone(t["claimed_by"])
        self.assertEqual(t["attempts"], 1)

    def test_resume_leaves_finished_tasks_alone(self):
        a = self.store.create_task("scan", {})
        self.store.claim_task("w")
        self.store.complete_task(a, "signal", {}, worker="w")
        self.assertEqual(self.store.resume(), [])
        self.assertEqual(self.store.get_task(a)["state"], TaskState.DONE)

    def test_kill_worker_mid_task_then_restart_finishes_exactly_once(self):
        a = self.store.create_task("scan", {"n": 1}, idempotency_key="k")
        self.store.close()
        worker = textwrap.dedent(
            """
            import os, sys
            sys.path.insert(0, %r)
            from daytrader.store import Store
            s = Store(%r)
            t = s.claim_task("worker-1")
            os._exit(9)  # killed mid-task, before completing
            """
        ) % (os.path.abspath(SRC), self.path)
        proc = subprocess.run([sys.executable, "-c", worker])
        self.assertEqual(proc.returncode, 9)

        store = Store(self.path)
        self.addCleanup(store.close)
        self.assertEqual(store.get_task(a)["state"], TaskState.CLAIMED)
        store.resume()
        # Restart creates the same task again (idempotent) and runs the loop.
        self.assertEqual(store.create_task("scan", {"n": 1}, idempotency_key="k"), a)
        while True:
            t = store.claim_task("worker-2")
            if t is None:
                break
            store.complete_task(t["id"], "signal", {"done": True}, worker="worker-2")
        self.assertEqual(store.get_task(a)["state"], TaskState.DONE)
        self.assertEqual(len(store.list_tasks()), 1)
        self.assertEqual(len(store.records_for_task(a)), 1)


if __name__ == "__main__":
    unittest.main()
