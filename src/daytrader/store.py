"""SQLite store: task lifecycle with atomic claim, resume, and append-only records.

Task states: pending, claimed, done, failed, blocked. Records are append-only
and carry the common fields: id, schema version, content hash, timestamp and
the id of the task that produced them.

Guarantees and their limits:
- Append-only records are enforced at the API level. Triggers reject UPDATE,
  DELETE and any INSERT (including INSERT OR REPLACE and REPLACE INTO) whose id
  or seq already exists. A caller with raw SQL access to the database file can
  still run DROP TRIGGER, and that is not prevented.
- complete_task, fail_task and block_task take an optional worker id. When
  given, it must match the task's claimed_by, so a stale worker cannot finish a
  task that resume() requeued and another worker claimed. Real callers must
  pass it.
- resume() is only safe when no live worker holds a claim (see its docstring).
"""
import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone

SCHEMA_VERSION = 1


class TaskState:
    PENDING = "pending"
    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    id              TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL,
    payload         TEXT NOT NULL,
    state           TEXT NOT NULL
        CHECK (state IN ('pending','claimed','done','failed','blocked')),
    idempotency_key TEXT UNIQUE,
    claimed_by      TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    id             TEXT NOT NULL UNIQUE,
    schema_version INTEGER NOT NULL,
    content_hash   TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    task_id        TEXT NOT NULL REFERENCES tasks(id),
    kind           TEXT NOT NULL,
    payload        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS records_task ON records(task_id);
CREATE TRIGGER IF NOT EXISTS records_no_update BEFORE UPDATE ON records
BEGIN SELECT RAISE(ABORT, 'records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS records_no_replace BEFORE INSERT ON records
WHEN EXISTS (SELECT 1 FROM records WHERE id = NEW.id OR seq = NEW.seq)
BEGIN SELECT RAISE(ABORT, 'records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS records_no_delete BEFORE DELETE ON records
BEGIN SELECT RAISE(ABORT, 'records are append-only'); END;
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dumps(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _task(row):
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d["payload"])
    return d


def _record(row):
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d["payload"])
    return d


class Store:
    def __init__(self, path):
        # isolation_level=None: we manage transactions explicitly.
        self._conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)

    def close(self):
        self._conn.close()

    def _tx(self):
        return _Tx(self._conn)

    # tasks

    def create_task(self, kind, payload, idempotency_key=None):
        """Create a pending task. A repeated idempotency key returns the existing id."""
        with self._tx():
            if idempotency_key is not None:
                row = self._conn.execute(
                    "SELECT id FROM tasks WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if row:
                    return row["id"]
            tid = uuid.uuid4().hex
            now = _now()
            self._conn.execute(
                "INSERT INTO tasks (id, kind, payload, state, idempotency_key,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (tid, kind, _dumps(payload), TaskState.PENDING, idempotency_key, now, now),
            )
            return tid

    def get_task(self, task_id):
        return _task(self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def list_tasks(self, state=None):
        if state is None:
            rows = self._conn.execute("SELECT * FROM tasks ORDER BY seq").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE state=? ORDER BY seq", (state,)
            ).fetchall()
        return [_task(r) for r in rows]

    def claim_task(self, worker, kinds=None):
        """Atomically claim the oldest pending task, or return None."""
        with self._tx():
            sql = "SELECT id FROM tasks WHERE state='pending'"
            args = []
            if kinds:
                sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
                args.extend(kinds)
            row = self._conn.execute(sql + " ORDER BY seq LIMIT 1", args).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE tasks SET state='claimed', claimed_by=?, updated_at=? WHERE id=?",
                (worker, _now(), row["id"]),
            )
            return self.get_task(row["id"])

    def complete_task(self, task_id, record_kind, payload, worker=None):
        """Write the result record and mark the task done in one transaction.

        If worker is given it must equal the task's claimed_by, otherwise
        ValueError is raised and nothing is written (stale-worker fence).

        Completing an already-done task returns its existing record, so a
        retry never writes a second result.
        """
        with self._tx():
            task = self.get_task(task_id)
            if task is None:
                raise ValueError("unknown task %s" % task_id)
            if worker is not None and task["claimed_by"] != worker:
                raise ValueError("task %s is claimed by %r, not %r"
                                 % (task_id, task["claimed_by"], worker))
            if task["state"] == TaskState.DONE:
                existing = self.records_for_task(task_id)
                if existing:
                    return existing[0]["id"]
            if task["state"] != TaskState.CLAIMED:
                raise ValueError("task %s is %s, not claimed" % (task_id, task["state"]))
            body = _dumps(payload)
            rid = uuid.uuid4().hex
            now = _now()
            self._conn.execute(
                "INSERT INTO records (id, schema_version, content_hash, created_at,"
                " task_id, kind, payload) VALUES (?,?,?,?,?,?,?)",
                (rid, SCHEMA_VERSION, hashlib.sha256(body.encode()).hexdigest(),
                 now, task_id, record_kind, body),
            )
            self._conn.execute(
                "UPDATE tasks SET state='done', updated_at=? WHERE id=?", (now, task_id)
            )
            return rid

    def _finish(self, task_id, state, error, worker):
        sql = "UPDATE tasks SET state=?, error=?, updated_at=? WHERE id=? AND state='claimed'"
        args = [state, error, _now(), task_id]
        if worker is not None:
            sql += " AND claimed_by=?"
            args.append(worker)
        with self._tx():
            cur = self._conn.execute(sql, args)
            if cur.rowcount != 1:
                raise ValueError("task %s is not claimed%s" % (
                    task_id, "" if worker is None else " by %r" % worker))

    def fail_task(self, task_id, error, worker=None):
        """Mark a claimed task failed. If worker is given it must match claimed_by."""
        self._finish(task_id, TaskState.FAILED, error, worker)

    def block_task(self, task_id, reason, worker=None):
        """Mark a claimed task blocked. If worker is given it must match claimed_by."""
        self._finish(task_id, TaskState.BLOCKED, reason, worker)

    def resume(self):
        """After a crash, return every claimed task to pending. Returns their ids.

        Assumes a single machine where no live worker holds a claim at startup.
        There is no lease or heartbeat: a second process calling this while
        another is working would requeue, and so steal, that live work. Worker
        id fencing stops the old worker finishing it but not the duplicate work.
        Completion is atomic, so a requeued task has written no record yet.
        """
        with self._tx():
            ids = [r["id"] for r in self._conn.execute(
                "SELECT id FROM tasks WHERE state='claimed' ORDER BY seq")]
            self._conn.execute(
                "UPDATE tasks SET state='pending', claimed_by=NULL, attempts=attempts+1,"
                " updated_at=? WHERE state='claimed'",
                (_now(),),
            )
            return ids

    # records

    def get_record(self, record_id):
        return _record(self._conn.execute(
            "SELECT * FROM records WHERE id=?", (record_id,)).fetchone())

    def records_for_task(self, task_id):
        return [_record(r) for r in self._conn.execute(
            "SELECT * FROM records WHERE task_id=? ORDER BY seq", (task_id,))]


class _Tx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        self._conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, *_):
        self._conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
