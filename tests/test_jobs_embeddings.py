import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import veda_embeddings as embeddings
import veda_jobs as jobs
from veda_store import Store


@pytest.fixture
def store(tmp_path):
    vault = Store(tmp_path / "vault")
    with vault._transaction(write=True) as conn:
        jobs.ensure_jobs_schema(conn)
        embeddings.ensure_embedding_schema(conn)
    return vault


def eventually(predicate, *, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.02)
    raise AssertionError("expected durable queue state was not reached")


def job_row(store, job_id):
    return next(row for row in jobs.list_jobs(store) if row["id"] == job_id)


def test_worker_restart_recovers_interrupted_job_and_respects_persisted_pause(store):
    with store._transaction(write=True) as conn:
        jobs.enqueue(conn, "test", {"content_ref": "fixed-source"}, job_id="recover")
    first = jobs._claim(store)
    assert first["attempts"] == 1
    assert jobs.set_paused(store, True)["paused"]
    restarted = Store(store.vault_path)
    received = []

    def process(_store, payload):
        received.append(payload)
        return 13

    worker = jobs.Worker(restarted, handlers={"test": process}, poll_interval=.02)
    worker.start()
    try:
        eventually(lambda: job_row(store, "recover")["status"] == "queued")
        assert jobs.queue_status(restarted)["paused"]
        assert received == []
        jobs.set_paused(restarted, False)
        eventually(lambda: job_row(store, "recover")["status"] == "succeeded")
    finally:
        worker.stop()
    assert received == [{"content_ref": "fixed-source"}]
    assert job_row(store, "recover")["attempts"] == 2
    assert job_row(store, "recover")["cost_tokens"] == 13


def test_worker_retries_and_only_logs_safe_diagnostics(store, caplog):
    with store._transaction(write=True) as conn:
        jobs.enqueue(conn, "test", {"ref": "synthetic"}, job_id="retry", max_attempts=2)
    calls = []

    def process(_store, payload):
        calls.append(payload)
        if len(calls) <= 2:
            raise ValueError("sensitive source text from provider")

    worker = jobs.Worker(store, handlers={"test": process}, poll_interval=.02)
    worker.start()
    try:
        eventually(lambda: job_row(store, "retry")["status"] == "failed")
        assert len(calls) == 2
        assert "ValueError" in job_row(store, "retry")["last_error"]
        assert "sensitive source text" not in job_row(store, "retry")["last_error"]
        assert "sensitive source text" not in caplog.text
        jobs.retry_job(store, "retry")
        eventually(lambda: job_row(store, "retry")["status"] == "succeeded")
        assert job_row(store, "retry")["attempts"] == 1
    finally:
        worker.stop()


def test_competing_workers_do_not_recover_a_live_claim(store):
    with store._transaction(write=True) as conn:
        jobs.enqueue(conn, "test", {}, job_id="once")
    started, release = threading.Event(), threading.Event()
    calls = []

    def process(_store, payload):
        calls.append(payload)
        started.set()
        assert release.wait(5)

    workers = [jobs.Worker(store, handlers={"test": process}, poll_interval=.02) for _ in range(2)]
    try:
        workers[0].start()
        assert started.wait(3)
        workers[1].start()
        # The second worker uses a different SQLite connection from the first.
        time.sleep(.1)
        assert job_row(store, "once")["status"] == "running"
        assert len(calls) == 1
        release.set()
        eventually(lambda: job_row(store, "once")["status"] == "succeeded")
    finally:
        release.set()
        for worker in reversed(workers):
            worker.stop()


@contextmanager
def fake_ollama(answers):
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sent.append((self.path, data))
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/api/embeddings")
                self.end_headers()
                return
            vector = next(value for phrase, value in answers.items() if phrase in data["prompt"])
            result = json.dumps({"embedding": vector}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, _format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", sent
        finally:
            server.shutdown()
            thread.join()


def test_embedding_filters_first_by_project_and_current_revision_and_falls_back(store, monkeypatch):
    monkeypatch.setenv("VEDA_EMBED_MODEL", "bge-m3:latest")
    authorized = store.create_project("Authorized")
    restricted = store.create_project("Restricted")
    records = [
        store.save_record(authorized["id"], 1, "a", {"title": "Vector zebra", "body": "Permitted"}),
        store.save_record(restricted["id"], 1, "b", {"title": "Vector tiger", "body": "Restricted"}),
    ]
    with fake_ollama({"zebra": [3, 4], "tiger": [5, 0], "search": [5, 0]}) as (url, requests):
        monkeypatch.setenv("VEDA_EMBED_URL", url + "/api/embeddings")
        embeddings.queue_missing(store)
        for project, record in zip((authorized, restricted), records):
            embeddings.index_record(store, {"project_id": project["id"], "record_id": record["id"]})
        matches = embeddings.nearest(store, "search", [authorized["id"]])
        assert [item["record_id"] for item in matches] == [records[0]["id"]]
        assert matches[0]["score"] == pytest.approx(.6)
        assert [item["record_id"] for item in embeddings.nearest(store, "search", [
            authorized["id"], restricted["id"],
        ])] == [records[1]["id"], records[0]["id"]]
        assert all(data["model"] == "bge-m3:latest" for _, data in requests)
        monkeypatch.setenv("VEDA_EMBED_URL", url + "/redirect")
        diagnostic = {}
        assert embeddings.nearest(store, "search", [authorized["id"]], diagnostics=diagnostic) is None
        assert diagnostic["status"] == "unavailable"
        assert requests[-1][0] == "/redirect"

        store.save_record(authorized["id"], 2, "edit", {"id": records[0]["id"], "body": "New unindexed revision"})
        reads = len(requests)
        assert embeddings.nearest(store, "search", [authorized["id"]], diagnostics=diagnostic) == []
        assert diagnostic["status"] == "no_vectors"
        assert len(requests) == reads
    monkeypatch.setenv("VEDA_EMBED_URL", url + "/api/embeddings")
    diagnostic = {}
    assert embeddings.nearest(store, "search", [restricted["id"]], diagnostics=diagnostic) is None
    assert diagnostic["status"] == "unavailable"
    monkeypatch.setenv("VEDA_EMBED_URL", "https://example.invalid/api/embeddings")
    assert embeddings.nearest(store, "search", [restricted["id"]], diagnostics=diagnostic) is None
    assert diagnostic["status"] == "unavailable"
    monkeypatch.setenv("VEDA_EMBED_URL", "off")
    assert embeddings.nearest(store, "search", [restricted["id"]], diagnostics=diagnostic) is None
    assert diagnostic["status"] == "disabled"


def test_cold_query_and_noise_filter(store, monkeypatch):
    from veda_memory import search
    monkeypatch.setenv("VEDA_EMBED_URL", embeddings.DEFAULT_URL)
    monkeypatch.setenv("VEDA_EMBED_MODEL", "bge-m3:latest")
    pid = store.create_project("演练")["id"]
    record = store.save_record(pid, 1, "a", {"title": "审批节点", "body": "采购走主管复核"})
    def fake_embed(text, model, *, timeout):
        assert timeout > 1
        return (0.28, 0.96) if "星云" in text else (1., 0.)
    monkeypatch.setattr(embeddings, "_embed", fake_embed)
    embeddings.index_record(store, {"project_id": pid, "record_id": record["id"]})
    noise = search(store, "星云", pid)
    assert noise["results"] == [] and noise["degrade_reason"] == "below_threshold"
    assert noise["retrieval_mode"] == "fts5" and noise["latency_ms"] >= 0
    query = search(store, "谁来授权", pid)
    assert query["retrieval_mode"] == "hybrid" and query["degrade_reason"] is None
    assert query["results"][0]["record"]["id"] == record["id"]
