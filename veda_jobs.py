"""Persistent SQLite jobs for the local Veda service."""

from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


_LOG = logging.getLogger(__name__)


class JobError(Exception):
    """A job error whose message is safe for diagnostics and persistence."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


def ensure_jobs_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
            run_after TEXT NOT NULL,
            last_error TEXT,
            cost_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cost_tokens >= 0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status, run_after, created_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            paused INTEGER NOT NULL CHECK (paused IN (0, 1))
        )
    """)
    conn.execute("INSERT OR IGNORE INTO job_settings (id, paused) VALUES (1, 0)")


def _timestamp(when: datetime | None = None) -> str:
    return (when or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="microseconds")


def enqueue(conn, job_type, payload, *, job_id=None, max_attempts=3, run_after=None) -> str:
    """Add a job in the caller's transaction. Replaying a job id is idempotent."""
    now = _timestamp()
    job_id = job_id or uuid.uuid4().hex
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if run_after is not None and run_after.utcoffset() is None:
        raise ValueError("job run_after requires a timezone")
    cursor = conn.execute("""
        INSERT INTO jobs (id, job_type, payload_json, status, max_attempts, run_after, created_at, updated_at)
        VALUES (?, ?, ?, 'queued', ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
    """, (job_id, job_type, payload_json, max_attempts, _timestamp(run_after) if run_after else now, now, now))
    if cursor.rowcount == 0:
        original = conn.execute("SELECT job_type, payload_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if tuple(original) != (job_type, payload_json):
            raise ValueError("job id already refers to a different operation")
    return job_id


def queue_status(store) -> dict:
    from veda_capture import capture_processing_counts

    with store._read_transaction() as conn:
        counts = dict(conn.execute("SELECT status, count(*) FROM jobs GROUP BY status"))
        paused = conn.execute("SELECT paused FROM job_settings WHERE id = 1").fetchone()[0]
        processing_counts = capture_processing_counts(conn)
    return {"paused": bool(paused), "counts": counts, "processing_counts": processing_counts}


def list_jobs(store, *, limit=50) -> list[dict]:
    from veda_capture import capture_processing_state

    with store._read_transaction() as conn:
        rows = conn.execute("""
            SELECT j.id, j.job_type, j.status, j.attempts, j.max_attempts, j.run_after, j.last_error, j.cost_tokens,
                   j.created_at, j.updated_at, e.status AS event_status, e.metadata_json AS event_metadata
              FROM jobs j LEFT JOIN capture_events e ON j.job_type = 'capture' AND e.id = substr(j.id, 9)
             ORDER BY j.updated_at DESC, j.id LIMIT ?
        """, (max(1, min(int(limit), 200)),)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        status, metadata = item.pop("event_status"), item.pop("event_metadata")
        if status is not None:
            item["processing_state"] = capture_processing_state(status, json.loads(metadata), item["status"])
        result.append(item)
    return result


def set_paused(store, paused: bool) -> dict:
    with store._transaction(write=True) as conn:
        conn.execute("UPDATE job_settings SET paused = ? WHERE id = 1", (int(paused),))
    return queue_status(store)


def retry_job(store, job_id: str) -> dict:
    from veda_store import StoreError

    now = _timestamp()
    with store._transaction(write=True) as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise StoreError("作业不存在", 404)
        if row["status"] not in ("failed", "queued"):
            raise StoreError("只有待运行或失败的作业可重试", 409)
        conn.execute("""
            UPDATE jobs SET status = 'queued', attempts = 0, run_after = ?, last_error = NULL, updated_at = ?
            WHERE id = ?
        """, (now, now, job_id))
    return {"id": job_id, "status": "queued"}


def _recover(store) -> None:
    now = _timestamp()
    with store._transaction(write=True) as conn:
        conn.execute("""
            UPDATE jobs SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'queued' END,
                            run_after = ?, last_error = '服务在作业完成前停止', updated_at = ?
            WHERE status = 'running'
        """, (now, now))


def _next_job(conn, now):
    return conn.execute("""
        SELECT id, job_type, payload_json, attempts, max_attempts FROM jobs
        WHERE status = 'queued' AND run_after <= ? AND (SELECT paused FROM job_settings WHERE id = 1) = 0
        ORDER BY CASE WHEN job_type = 'capture' THEN 0 ELSE 1 END, run_after, created_at, id LIMIT 1
    """, (now,)).fetchone()


def _claim(store) -> dict | None:
    now = _timestamp()
    with store._read_transaction() as conn:
        if _next_job(conn, now) is None:
            return None
    with store._transaction(write=True) as conn:
        row = _next_job(conn, now)
        if row is None:
            return None
        conn.execute("UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
                     (now, row["id"]))
        return {**dict(row), "attempts": row["attempts"] + 1}


def _finish(store, job, cost_tokens, failure=None) -> None:
    completed = datetime.now(timezone.utc)
    when = _timestamp(completed)
    if failure is None:
        status = "succeeded"
        message = None
    elif failure.retryable and job["attempts"] < job["max_attempts"]:
        status = "queued"
        message = str(failure)
        when = _timestamp(completed + timedelta(seconds=min(2 ** min(job["attempts"], 10), 60)))
    else:
        status = "failed"
        message = str(failure)
    with store._transaction(write=True) as conn:
        conn.execute("""
            UPDATE jobs SET status = ?, run_after = ?, last_error = ?, cost_tokens = ?, updated_at = ?
            WHERE id = ? AND status = 'running'
        """, (status, when, message, cost_tokens, _timestamp(completed), job["id"]))


@contextmanager
def _worker_lock(folder):
    # Separate service instances can share one vault. The OS releases this
    # single-worker lock on exit, making interrupted jobs recoverable at once.
    path = folder / ".veda-jobs-worker.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)


def _capture(store, payload):
    from veda_core import process_capture_job

    return process_capture_job(store, payload)


def _embedding(store, payload):
    from veda_embeddings import index_record

    return index_record(store, payload)


class Worker:
    """Poll and execute handlers after the queue transaction has closed."""

    def __init__(self, store, *, handlers=None, poll_interval=.5):
        self.store = store
        self.seed_embeddings = handlers is None
        self.handlers = handlers if handlers is not None else {"capture": _capture, "embedding": _embedding}
        self.poll_interval = poll_interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(name="veda-jobs", target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.ident is not None:
            self.thread.join(2)

    def _run_job(self, job):
        cost_tokens = 0
        failure = None
        try:
            handler = self.handlers.get(job["job_type"])
            if handler is None:
                raise JobError("不支持此作业类型", retryable=False)
            cost_tokens = handler(self.store, json.loads(job["payload_json"])) or 0
            if type(cost_tokens) is not int or cost_tokens < 0:
                cost_tokens = 0
                raise JobError("作业返回的用量无效", retryable=False)
        except JobError as error:
            failure = error
        except Exception as error:
            failure = JobError(f"作业执行失败（{type(error).__name__}）")
        if failure is not None:
            _LOG.warning("Veda 作业 %s（%s）未完成：%s", job["id"], job["job_type"], failure)
        while True:
            try:
                _finish(self.store, job, cost_tokens, failure)
                break
            except sqlite3.OperationalError as error:
                _LOG.warning("Veda 作业回执保存失败（%s）", type(error).__name__)
                if self.stop_event.wait(self.poll_interval):
                    break

    def _run(self):
        while not self.stop_event.is_set():
            try:
                with _worker_lock(self.store.vault_path) as acquired:
                    if acquired:
                        _recover(self.store)
                        if self.seed_embeddings:
                            from veda_embeddings import queue_missing

                            queue_missing(self.store)
                        while not self.stop_event.is_set():
                            job = _claim(self.store)
                            if job is None:
                                self.stop_event.wait(self.poll_interval)
                            else:
                                self._run_job(job)
            except (sqlite3.Error, OSError) as error:
                _LOG.warning("Veda 作业队列暂时不可用（%s）", type(error).__name__)
            self.stop_event.wait(self.poll_interval)
