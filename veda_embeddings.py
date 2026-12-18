"""Loopback Ollama vectors for the current Veda record revisions."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import sqlite3
import struct
from urllib.parse import urlsplit

from veda_jobs import JobError, enqueue


DEFAULT_URL = "http://127.0.0.1:18466/api/embeddings"
DEFAULT_MODEL = "bge-m3:latest"
MAX_DIMENSIONS = 8192
MAX_RESPONSE = 4 * 1024 * 1024


def ensure_embedding_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS record_embeddings (
            project_id TEXT NOT NULL,
            record_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            model TEXT NOT NULL,
            dimensions INTEGER NOT NULL CHECK (dimensions BETWEEN 1 AND 8192),
            vector BLOB NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, record_id, revision, model),
            FOREIGN KEY (project_id, record_id, revision)
                REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
        )
    """)


def _configured_model() -> str | None:
    url = os.getenv("VEDA_EMBED_URL", DEFAULT_URL).strip()
    model = os.getenv("VEDA_EMBED_MODEL", DEFAULT_MODEL).strip()
    return None if not url or not model or "off" in (url.lower(), model.lower()) else model


def _endpoint():
    url = os.getenv("VEDA_EMBED_URL", DEFAULT_URL).strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            raise ValueError
        # Resolve the common name ourselves to keep the operation strictly
        # on loopback without DNS, system proxy settings or HTTP redirects.
        host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
        if not ipaddress.ip_address(host).is_loopback or parsed.fragment:
            raise ValueError
        port = parsed.port
    except ValueError as error:
        raise JobError("向量索引仅接受本机回环 Ollama 地址", retryable=False) from error
    path = parsed.path or "/api/embeddings"
    if parsed.query:
        path += "?" + parsed.query
    return parsed.scheme, host, port, path


def _normalized(values) -> tuple[float, ...]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_DIMENSIONS:
        raise ValueError
    if any(type(value) not in (int, float) for value in values):
        raise ValueError
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError
    return tuple(value / norm for value in values)


def _embed(text: str, model: str, *, timeout: float) -> tuple[float, ...]:
    scheme, host, port, path = _endpoint()
    connection_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = connection_class(host, port, timeout=min(timeout, 0.75))
    try:
        connection.connect()
        connection.sock.settimeout(timeout)
        body = json.dumps({"model": model, "prompt": text}, ensure_ascii=False).encode("utf-8")
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise JobError(f"本机 Ollama 向量接口返回 HTTP {response.status}")
            encoded = response.read(MAX_RESPONSE + 1)
            if len(encoded) > MAX_RESPONSE:
                raise ValueError
        payload = json.loads(encoded)
        if not isinstance(payload, dict):
            raise ValueError
        return _normalized(payload.get("embedding"))
    except TimeoutError as error:
        raise JobError("本机 Ollama 读取或连接超时") from error
    except (OSError, http.client.HTTPException) as error:
        raise JobError("本机 Ollama 向量接口不可达或超时") from error
    except (ValueError, OverflowError) as error:
        raise JobError("本机 Ollama 返回的向量无效") from error
    finally:
        connection.close()


def queue_index(conn, project_id: str, record_id: str, revision: int) -> str | None:
    model = _configured_model()
    if model is None:
        return None
    payload = {"project_id": project_id, "record_id": record_id, "revision": revision, "model": model}
    key = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    job_id = "embedding:" + hashlib.sha256(key).hexdigest()
    return enqueue(conn, "embedding", payload, job_id=job_id)


def queue_missing(store) -> None:
    """Seed current records from migrated vaults or a newly configured model."""
    model = _configured_model()
    if model is None:
        return
    with store._transaction(write=True) as conn:
        records = conn.execute("""
            SELECT r.project_id, r.id, r.revision
            FROM record_versions AS r
            LEFT JOIN record_embeddings AS e ON e.project_id = r.project_id AND e.record_id = r.id
                AND e.revision = r.revision AND e.model = ?
            WHERE r.is_current = 1 AND e.project_id IS NULL
        """, (model,)).fetchall()
        for record in records:
            job_id = queue_index(conn, record["project_id"], record["id"], record["revision"])
            # A job can complete without saving a vector after a model switch.
            # A later restart using that model may index the record again.
            now = store._now()
            conn.execute("""
                UPDATE jobs SET status = 'queued', attempts = 0, run_after = ?, updated_at = ?
                WHERE id = ? AND status = 'succeeded'
            """, (now, now, job_id))


def index_record(store, payload) -> int:
    model = _configured_model()
    if model is None or payload.get("model", model) != model:
        return 0
    project, record = payload["project_id"], payload["record_id"]
    with store._read_transaction() as conn:
        row = conn.execute("""
            SELECT revision, title, body, scope, quote FROM record_versions
            WHERE project_id = ? AND id = ? AND is_current = 1
        """, (project, record)).fetchone()
    if row is None or row["revision"] != payload.get("revision", row["revision"]):
        return 0
    material = "\n".join(row[key] for key in ("title", "body", "scope", "quote"))[:12000]
    vector = _embed(material, model, timeout=20.0)
    packed = struct.pack(f"<{len(vector)}f", *vector)
    with store._transaction(write=True) as conn:
        still_current = conn.execute("""
            SELECT 1 FROM record_versions WHERE project_id = ? AND id = ? AND revision = ? AND is_current = 1
        """, (project, record, row["revision"])).fetchone()
        if still_current is not None:
            conn.execute("""
                INSERT INTO record_embeddings (project_id, record_id, revision, model, dimensions, vector, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, record_id, revision, model) DO UPDATE SET
                    dimensions = excluded.dimensions, vector = excluded.vector, updated_at = excluded.updated_at
            """, (project, record, row["revision"], model, len(vector), packed, store._now()))
    return 0


def nearest(store, query: str, allowed_project_ids, *, limit=30, diagnostics=None) -> list[dict] | None:
    """Read only vectors owned by the authorized projects and current records."""
    model = _configured_model()
    if model is None:
        if diagnostics is not None:
            diagnostics["status"] = "disabled"
        return None
    projects = tuple(dict.fromkeys(allowed_project_ids))
    if not projects:
        if diagnostics is not None:
            diagnostics["status"] = "no_vectors"
        return []
    placeholders = ", ".join("?" for _ in projects)
    with store._read_transaction() as conn:
        rows = conn.execute(f"""
            SELECT e.project_id, e.record_id, e.revision, e.dimensions, e.vector
            FROM record_embeddings AS e
            JOIN record_versions AS r ON r.project_id = e.project_id AND r.id = e.record_id
                AND r.revision = e.revision AND r.is_current = 1
            WHERE e.model = ? AND e.project_id IN ({placeholders})
        """, (model, *projects)).fetchall()
    if not rows:
        if diagnostics is not None:
            diagnostics["status"] = "no_vectors"
        return []
    try:
        focus = _embed(query, model, timeout=8.0)
    except JobError as error:
        if diagnostics is not None:
            diagnostics.update(status="unavailable", detail=str(error))
        return None
    results = []
    for row in rows:
        dimension = row["dimensions"]
        if dimension != len(focus) or len(row["vector"]) != 4 * dimension:
            continue
        vector = struct.unpack(f"<{dimension}f", row["vector"])
        score = math.fsum(a * b for a, b in zip(focus, vector))
        if math.isfinite(score):
            results.append({"project_id": row["project_id"], "record_id": row["record_id"],
                            "revision": row["revision"], "score": score})
    compatible = bool(results)
    # Filter semantic candidates before rank fusion. Lexical matches remain independent.
    results = [item for item in results if item["score"] >= 0.55]
    results.sort(key=lambda item: (-item["score"], item["project_id"], item["record_id"]))
    if diagnostics is not None:
        diagnostics["status"] = "available" if results else ("below_threshold" if compatible else "incompatible_vectors")
    return results[:limit]
