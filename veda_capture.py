"""Append-only capture, Inbox routing and reviewable ChatGPT imports."""
from __future__ import annotations

import hashlib
import io
import json
import re
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath

from veda_auth import principal, require_capture, require_project, require_write
from veda_conversation import parse_markdown_transcript
from veda_store import StoreError


SOURCES = {"chatgpt_capture", "chatgpt_export", "grok", "manual", "agent"}
EXTERNAL_RETURN = "external_agent_return"
SENSITIVITIES = {"public", "internal", "confidential"}
EVENT_STATUSES = {"inbox", "queued", "proposed", "triaged", "archived"}
_PROCESSING_STATES = ("awaiting_host", "policy_blocked", "candidate_generated", "failed")
MAX_IMPORT_BYTES = 16 * 1024 * 1024
MAX_CAPTURE_CHARS = 100_000
MAX_PAGE = 200
MAX_SIMILAR = 3
_IMPORT_MEMBER = re.compile(r"conversations(?:-\d+)?\.json", re.IGNORECASE)
_BULLET = re.compile(r"^(?:[-*+] |\d+[.)] )(.+)$")


_EVENT_SCHEMA = """
        CREATE TABLE IF NOT EXISTS {table} (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL CHECK (source IN ('chatgpt_capture','chatgpt_export','grok','manual','agent','external_agent_return')),
            source_ref TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            project_id TEXT REFERENCES projects(id),
            actor_id TEXT NOT NULL,
            content_blob_sha256 TEXT NOT NULL REFERENCES blobs(sha256),
            excerpt TEXT NOT NULL,
            sensitivity TEXT NOT NULL DEFAULT 'internal' CHECK (sensitivity IN ('public','internal','confidential')),
            status TEXT NOT NULL CHECK (status IN ('inbox','queued','proposed','triaged','archived')),
            metadata_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(source, idempotency_key)
        )"""


def migrate_return_source(conn):
    old = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='capture_events'").fetchone()
    if old is None or EXTERNAL_RETURN in old[0]:
        return
    # Keep the referenced table name stable while rebuilding the CHECK constraint.
    conn.execute(_EVENT_SCHEMA.format(table="capture_events_v6"))
    conn.execute("INSERT INTO capture_events_v6 SELECT * FROM capture_events")
    conn.execute("DROP TABLE capture_events")
    conn.execute("ALTER TABLE capture_events_v6 RENAME TO capture_events")


def ensure_capture_schema(conn):
    conn.execute(_EVENT_SCHEMA.format(table="capture_events"))
    conn.execute("""
        CREATE INDEX IF NOT EXISTS capture_by_project
            ON capture_events(project_id, status, created_at DESC, id DESC)""")
    ensure_capture_source_schema(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS capture_import_batches (
            id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL,
            project_id TEXT REFERENCES projects(id),
            import_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            rolled_back_at TEXT,
            rolled_back_by TEXT,
            rollback_json TEXT
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS capture_import_pages (
            batch_id TEXT NOT NULL REFERENCES capture_import_batches(id),
            page_offset INTEGER NOT NULL,
            page_limit INTEGER NOT NULL,
            receipt_json TEXT NOT NULL,
            PRIMARY KEY(batch_id, page_offset)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS capture_import_events (
            batch_id TEXT NOT NULL REFERENCES capture_import_batches(id),
            event_id TEXT NOT NULL REFERENCES capture_events(id),
            PRIMARY KEY(batch_id, event_id),
            UNIQUE(event_id)
        )""")


def ensure_capture_source_schema(conn):
    """Add provenance for exact duplicates without changing v4 ledger tables."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS capture_sources (
            source TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            event_id TEXT NOT NULL REFERENCES capture_events(id),
            source_ref TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            batch_id TEXT,
            created_at TEXT NOT NULL,
            rolled_back_at TEXT,
            PRIMARY KEY(source, idempotency_key)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS capture_sources_by_event ON capture_sources(event_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS capture_sources_by_batch ON capture_sources(batch_id)")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS capture_by_content
            ON capture_events(project_id, sensitivity, content_blob_sha256, created_at, id)
            WHERE status <> 'archived'""")


def upgrade_capture_sources(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='capture_sources' AND type='table'").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_capture_source_schema(conn)


def _allowed(project_id):
    return principal().permits(project_id)


def _target(store, conn, project_id):
    if project_id is not None and store._project_row(conn, project_id) is None:
        raise StoreError("项目不存在", 404)


def _selection(value, options, field):
    if not isinstance(value, str) or value not in options:
        raise StoreError(f"{field} 不在允许范围内。")
    return value


def _validate_text(store, value, field, limit, *, allow_empty=True):
    text = store._text(value, field, limit, allow_empty=allow_empty)
    try:
        text.encode("utf-8")
    except UnicodeError as error:
        raise StoreError(f"{field} 不是有效的 UTF-8 文本。") from error
    return text


def _queue(conn, event_id):
    from veda_jobs import enqueue

    enqueue(conn, "capture", {"event_id": event_id}, job_id="capture:" + event_id)


def _receipt(row, *, created):
    return {"event_id": row["id"], "project_id": row["project_id"], "status": row["status"], "created": created}


def _insert_event(store, conn, *, source, text, idempotency_key, project_id, source_ref, sensitivity, metadata,
                  queue=True):
    prior = conn.execute(
        "SELECT id, project_id, status FROM capture_events WHERE source = ? AND idempotency_key = ?",
        (source, idempotency_key),
    ).fetchone()
    if prior is not None:
        require_project(prior["project_id"])
        return _receipt(prior, created=False)

    prior_source = conn.execute("""
        SELECT event.id, event.project_id, event.status
        FROM capture_sources AS occurrence JOIN capture_events AS event ON event.id = occurrence.event_id
        WHERE occurrence.source = ? AND occurrence.idempotency_key = ?
        """, (source, idempotency_key)).fetchone()
    if prior_source is not None:
        require_project(prior_source["project_id"])
        return {**_receipt(prior_source, created=False), "duplicate_reason": "same_content"}

    current_time = store._now()
    content = text.encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()
    existing = conn.execute("""
        SELECT id, project_id, status FROM capture_events
        WHERE project_id IS ? AND sensitivity = ? AND content_blob_sha256 = ? AND status <> 'archived'
          AND (? <> 'external_agent_return' OR source = 'external_agent_return')
        ORDER BY created_at, id LIMIT 1
        """, (project_id, sensitivity, digest, source)).fetchone()
    if existing is not None:
        conn.execute("""
            INSERT INTO capture_sources
                (source, idempotency_key, event_id, source_ref, actor_id, metadata_json, batch_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (source, idempotency_key, existing["id"], source_ref, principal().actor_id,
                  store._json(metadata), metadata.get("batch_id"), current_time))
        return {**_receipt(existing, created=False), "duplicate_reason": "same_content"}

    event_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO blobs(sha256, size, content) VALUES (?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
        (digest, len(content), content),
    )
    status = "inbox" if project_id is None or source == EXTERNAL_RETURN or not queue else "queued"
    conn.execute("""
        INSERT INTO capture_events
            (id, source, source_ref, idempotency_key, project_id, actor_id, content_blob_sha256,
             excerpt, sensitivity, status, metadata_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_id, source, source_ref, idempotency_key, project_id, principal().actor_id, digest,
         text[:320], sensitivity, status, store._json(metadata), current_time, current_time),
    )
    if status == "queued":
        _queue(conn, event_id)
    return {"event_id": event_id, "project_id": project_id, "status": status, "created": True}


def capture(store, *, source, text, idempotency_key, project_id=None, source_ref="", sensitivity="internal", metadata=None):
    project_id = store._project_id(project_id) if project_id is not None else None
    require_capture(project_id)
    source = _selection(source, SOURCES, "source")
    text = _validate_text(store, text, "text", MAX_CAPTURE_CHARS, allow_empty=False)
    key = _validate_text(store, idempotency_key, "idempotency_key", 256, allow_empty=False)
    source_ref = _validate_text(store, source_ref, "source_ref", 4000)
    sensitivity = _selection(sensitivity, SENSITIVITIES, "sensitivity")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise StoreError("metadata 必须为 JSON 对象。")
        try:
            encoded_metadata = store._json(metadata).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
            raise StoreError("metadata 必须是可编码的 JSON 对象。") from error
        if len(encoded_metadata) > 16 * 1024:
            raise StoreError("metadata 超过 16 KiB。")
    # SQLite serializes the short append transaction. There is no project lock,
    # revision negotiation or model I/O on the capture path.
    with store._transaction(write=True) as conn:
        _target(store, conn, project_id)
        return _insert_event(store, conn, source=source, text=text, idempotency_key=key, project_id=project_id,
                             source_ref=source_ref, sensitivity=sensitivity,
                             metadata={"client_metadata": metadata} if metadata else {})


def capture_return(store, project_id, *, text, agent_name="", topic="", sensitivity="internal", idempotency_key=None):
    """Retain the pasted source and section coordinates for human-led candidate review."""
    from veda_export import RETURN_SECTIONS

    project_id = store._project_id(project_id)
    require_capture(project_id)
    text = _validate_text(store, text, "回流纪要", MAX_CAPTURE_CHARS, allow_empty=False)
    if not text.strip():
        raise StoreError("请粘贴外部回流纪要。")
    agent_name = _validate_text(store, agent_name, "来源助手", 120).strip()
    topic = _validate_text(store, topic, "议题", 500).strip()
    sensitivity = _selection(sensitivity, SENSITIVITIES, "sensitivity")
    headings = {title: key for key, title in RETURN_SECTIONS.items()}
    sections = []
    lines = text.splitlines()
    for number, line in enumerate(lines, start=1):
        label = re.sub(r"^\s*(?:[#>*+\-]+\s*)*(?:(?:[1-4一二三四][.)、．）]|[（(][1-4一二三四][）)])\s*)?", "", line)
        label, _, inline = re.sub(r"[*_`]+", "", label).strip().replace("：", ":", 1).partition(":")
        if key := headings.get(label.strip()):
            if sections:
                sections[-1]["end_line"] = number - 1
            sections.append({"key": key, "title": label.strip(), "heading_line": number,
                             "start_line": number if inline.strip() else number + 1, "end_line": len(lines)})
    missing = [title for key, title in RETURN_SECTIONS.items() if all(section["key"] != key for section in sections)]
    # Restrict idempotency to this project, even when an external assistant reuses a key.
    metadata = {"agent_name": agent_name, "topic": topic, "sections": sections, "missing_sections": missing}
    digest = _digest(text)
    signature = _digest(store._json([digest, agent_name, topic, sensitivity]))
    raw_key = signature if idempotency_key is None else _validate_text(store, idempotency_key, "请求编号", 256, allow_empty=False)
    key = _digest(store._json([project_id, raw_key]))
    with store._transaction(write=True) as conn:
        _target(store, conn, project_id)
        prior = conn.execute("""
            SELECT metadata_json FROM capture_events WHERE source=? AND idempotency_key=?
            UNION ALL SELECT metadata_json FROM capture_sources WHERE source=? AND idempotency_key=?
            """, (EXTERNAL_RETURN, key, EXTERNAL_RETURN, key)).fetchone()
        if prior and json.loads(prior[0]).get("return_signature") != signature:
            raise StoreError("此回流请求编号已用于一份不同的纪要。", 409)
        receipt = _insert_event(store, conn, source=EXTERNAL_RETURN, text=text, idempotency_key=key,
                                project_id=project_id, source_ref=agent_name, sensitivity=sensitivity,
                                metadata={**metadata, "return_signature": signature})
    packet = {"project_id": project_id, "event_ids": [receipt["event_id"]]}
    return {**receipt, "sections": sections, "missing_sections": missing, "prepare_packet": packet,
            "next_step": "请在授权宿主调用 veda_prepare_packet，按原文定位提炼候选并提交人工审核。"}


def capture_processing_state(status, metadata, job_status=None):
    if status in {"archived", "triaged"}:
        return status
    if status == "proposed":
        return "candidate_generated"
    if job_status == "failed" and status == "queued":
        return "failed"
    if metadata.get("egress_blocked"):
        return "policy_blocked"
    return "awaiting_host"


def capture_processing_counts(conn, scopes=("*",)):
    counts = dict.fromkeys(_PROCESSING_STATES, 0)
    if not scopes:
        return counts
    scope_predicate = ""
    parameters = []
    if "*" not in scopes:
        scope_predicate = " AND e.project_id IN (" + ",".join("?" for _ in scopes) + ")"
        parameters = list(scopes)
    rows = conn.execute("""
        SELECT e.status, e.metadata_json, jobs.status
          FROM capture_events e LEFT JOIN jobs ON jobs.id = 'capture:' || e.id
         WHERE e.status IN ('inbox', 'queued', 'proposed')
    """ + scope_predicate, parameters)
    for status, metadata, job_status in rows:
        counts[capture_processing_state(status, json.loads(metadata), job_status)] += 1
    return counts


def _view(row, *, job_status=None):
    metadata = json.loads(row["metadata_json"])
    return {key: row[key] for key in (
        "id", "source", "source_ref", "project_id", "actor_id", "content_blob_sha256", "excerpt",
        "sensitivity", "status", "created_at", "updated_at"
    )} | {"metadata": metadata, "processing_state": capture_processing_state(row["status"], metadata, job_status)}


def _source_counts(conn, ids):
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    return {row["event_id"]: row["count"] for row in conn.execute(
        f"""SELECT event_id, count(*) AS count FROM capture_sources
            WHERE event_id IN ({marks}) AND rolled_back_at IS NULL GROUP BY event_id""", ids,
    )}


def _source_details(conn, event_id):
    rows = conn.execute("""
        SELECT source, source_ref, actor_id, created_at, rolled_back_at FROM capture_sources
        WHERE event_id = ? ORDER BY created_at DESC, source, idempotency_key LIMIT ?
        """, (event_id, MAX_PAGE))
    return [dict(row) for row in rows]


def _excerpt_pairs(excerpt):
    text = "".join(char for char in excerpt.casefold() if char.isalnum())
    if len(text) < 20:
        return frozenset()
    return frozenset(text[index:index + 2] for index in range(len(text) - 1))


def _similar_events(rows):
    """Compare a bounded Inbox page, confined to one project and sensitivity."""
    scopes = defaultdict(list)
    matches = defaultdict(list)
    for row in rows:
        pairs = _excerpt_pairs(row["excerpt"])
        if not pairs:
            continue
        scope = (row["project_id"], row["sensitivity"])
        for other, other_pairs in scopes[scope]:
            shared = len(pairs & other_pairs)
            score = 2 * shared / (len(pairs) + len(other_pairs))
            if score >= .76:
                matches[row["id"]].append((score, other["id"]))
                matches[other["id"]].append((score, row["id"]))
        scopes[scope].append((row, pairs))
    return {key: [event_id for _, event_id in sorted(values, reverse=True)[:MAX_SIMILAR]]
            for key, values in matches.items()}


def _bounded_integer(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise StoreError(f"{name} 必须是 {minimum} 到 {maximum} 间的整数。")
    return value


def _require_reader():
    if principal().actor_type == "capture":
        raise StoreError("采集令牌只允许提交采集片段。", 403)


def list_inbox(store, *, status=None, limit=100):
    _require_reader()
    limit = _bounded_integer(limit, "limit", 1, MAX_PAGE)
    scopes = principal().allowed_projects
    predicates = []
    params = []
    if "*" not in scopes:
        if not scopes:
            return {"events": [], "processing_counts": dict.fromkeys(_PROCESSING_STATES, 0)}
        predicates.append("e.project_id IN (" + ",".join("?" for _ in scopes) + ")")
        params.extend(scopes)
    if status is None:
        predicates.append("e.status IN ('inbox', 'queued', 'proposed')")
    else:
        predicates.append("e.status = ?")
        params.append(_selection(status, EVENT_STATUSES, "status"))
    where = " AND ".join(predicates)
    with store._read_transaction() as conn:
        rows = conn.execute(
            f"""SELECT e.*, jobs.status AS job_status FROM capture_events e
                LEFT JOIN jobs ON jobs.id = 'capture:' || e.id
                WHERE {where} ORDER BY e.created_at DESC, e.id DESC LIMIT ?""",
            (*params, limit),
        ).fetchall()
        counts = _source_counts(conn, [row["id"] for row in rows])
        processing_counts = capture_processing_counts(conn, scopes)
    similar = _similar_events(rows) if status in (None, "inbox", "queued", "proposed") else {}
    return {"processing_counts": processing_counts, "events": [
        {**_view(row, job_status=row["job_status"]), "duplicate_source_count": counts.get(row["id"], 0),
         "possible_duplicates": similar.get(row["id"], [])}
        for row in rows
    ]}


def _get_event(store, conn, event_id):
    event_id = store._entity_id(event_id, "event_id")
    row = conn.execute("SELECT * FROM capture_events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise StoreError("采集片段不存在。", 404)
    require_project(row["project_id"])
    return row


def get_event(store, event_id):
    _require_reader()
    with store._read_transaction() as conn:
        row = _get_event(store, conn, event_id)
        blob = conn.execute("SELECT content FROM blobs WHERE sha256 = ?", (row["content_blob_sha256"],)).fetchone()
        job = conn.execute("SELECT status FROM jobs WHERE id=?", ("capture:" + event_id,)).fetchone()
        return {**_view(row, job_status=job["status"] if job else None), "text": blob["content"].decode("utf-8"),
                "duplicate_sources": _source_details(conn, event_id)}


def assign_event(store, event_id, project_id, *, prepare=False):
    _require_reader()
    require_write()
    project_id = store._project_id(project_id)
    require_project(project_id)
    with store._transaction(write=True) as conn:
        row = _get_event(store, conn, event_id)
        _target(store, conn, project_id)
        if row["project_id"] == project_id and row["status"] != "archived":
            return _assignment_receipt(row, prepare)
        if row["project_id"] is not None or row["status"] != "inbox":
            raise StoreError("只能分派未归属且仍在收件箱的片段。", 409)
        metadata = json.loads(row["metadata_json"])
        metadata["assigned_by"] = principal().actor_id
        external = metadata.get("import_format") == "external_markdown" or conn.execute("""
            SELECT 1 FROM capture_sources WHERE event_id=? AND rolled_back_at IS NULL
              AND json_extract(metadata_json, '$.import_format')='external_markdown' LIMIT 1
            """, (event_id,)).fetchone() is not None
        status = "inbox" if external or prepare else "queued"
        conn.execute(
            "UPDATE capture_events SET project_id = ?, status = ?, metadata_json = ?, updated_at = ? WHERE id = ?",
            (project_id, status, store._json(metadata), store._now(), event_id),
        )
        if status == "queued":
            _queue(conn, event_id)
        return _assignment_receipt(_get_event(store, conn, event_id), prepare)


def _assignment_receipt(row, prepare):
    result = _view(row)
    if prepare:
        result["prepare_packet"] = {"project_id": row["project_id"], "event_ids": [row["id"]]}
    return result


def archive_event(store, event_id):
    _require_reader()
    require_write()
    with store._transaction(write=True) as conn:
        row = _get_event(store, conn, event_id)
        if row["status"] in {"proposed", "triaged"}:
            raise StoreError("片段已进入正式审阅，请在候选提议中处理。", 409)
        if row["status"] != "archived":
            _archive(store, conn, row)
        return _view(_get_event(store, conn, event_id))


def _archive(store, conn, row, *, batch_id=None):
    metadata = json.loads(row["metadata_json"])
    metadata["archived_by"] = principal().actor_id
    if batch_id is not None:
        metadata["rolled_back_batch_id"] = batch_id
    conn.execute(
        "UPDATE capture_events SET status = 'archived', metadata_json = ?, updated_at = ? WHERE id = ?",
        (store._json(metadata), store._now(), row["id"]),
    )


@dataclass(frozen=True)
class _Fragment:
    key: str
    text: str
    ref: dict


def _timestamp(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            time = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, str):
            time = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if time.tzinfo is None:
                time = time.replace(tzinfo=timezone.utc)
        else:
            return None
        return time.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OSError, OverflowError):
        return None


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _fragments(text, ref, key):
    text = text.strip().replace("\x00", "\ufffd")
    # A JSON export can encode isolated surrogates. Preserve the readable
    # remainder without making the batch unusable.
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    for offset in range(0, len(text), MAX_CAPTURE_CHARS):
        index = offset // MAX_CAPTURE_CHARS
        reference = {**ref, "fragment_index": index} if len(text) > MAX_CAPTURE_CHARS else ref
        yield _Fragment(_digest(f"{key}\n{index}"), text[offset:offset + MAX_CAPTURE_CHARS], reference)


def _message_text(content):
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return content.get("text") if isinstance(content.get("text"), str) else ""
    lines = []
    for part in parts:
        if isinstance(part, str):
            lines.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            lines.append(part["text"])
    return "\n".join(lines)


def _json_conversations(content):
    try:
        conversations = json.loads(content)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise StoreError("无法读取 ChatGPT conversations.json。") from error
    if isinstance(conversations, dict):
        conversations = conversations.get("conversations")
    if not isinstance(conversations, list):
        raise StoreError("ChatGPT 会话文件应包含会话数组。")
    return conversations


def _zip_conversations(content):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as bundle:
            files = [
                entry for entry in bundle.infolist()
                if not entry.is_dir() and _IMPORT_MEMBER.fullmatch(PurePosixPath(entry.filename).name)
            ]
            if not files:
                raise StoreError("ZIP 中无 conversations.json。")
            if sum(entry.file_size for entry in files) > MAX_IMPORT_BYTES:
                raise StoreError("ZIP 中会话 JSON 解压后超过 16 MiB，请分文件导入。", 413)
            return [conversation for entry in files for conversation in _json_conversations(bundle.read(entry))]
    except (OSError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as error:
        raise StoreError("无法打开 ChatGPT 导出 ZIP。") from error


def _safe_ref(value):
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", errors="replace").decode("utf-8")[:500]


def _chat_fragments(conversations, title_filter):
    seen_conversations = set()
    timestamps = []
    fragments = []
    for chat in conversations:
        if not isinstance(chat, dict) or not isinstance(chat.get("mapping"), dict):
            continue
        cid = _safe_ref(chat.get("conversation_id") or chat.get("id"))
        if not cid:
            continue
        title = _safe_ref(chat.get("title"))
        if title_filter and title_filter not in title.casefold():
            continue
        seen_conversations.add(cid)
        created = _timestamp(chat.get("create_time"))
        updated = _timestamp(chat.get("update_time"))
        timestamps.extend(t for t in (created, updated) if t is not None)
        for node_id, node in chat["mapping"].items():
            message = node.get("message") if isinstance(node, dict) else None
            if not isinstance(message, dict):
                continue
            author = message.get("author")
            role = author.get("role") if isinstance(author, dict) else None
            if role not in ("user", "assistant"):
                continue
            text = _message_text(message.get("content"))
            if not text.strip():
                continue
            mid = _safe_ref(message.get("id") or node_id)
            timestamp = _timestamp(message.get("create_time")) or created
            if timestamp:
                timestamps.append(timestamp)
            reference = {"conversation_id": cid, "title": title, "timestamp": timestamp,
                         "message_id": mid, "role": role, "conversation_timestamp": created}
            fragments.extend(_fragments(text, reference, json.dumps(["conversation", cid, mid], ensure_ascii=False)))
    return len(seen_conversations), timestamps, fragments


def _memory_items(document):
    title = "Saved Memories"
    buffer = []
    for raw_line in document.splitlines():
        heading = re.match(r"^#{1,6}\s+(.+)$", raw_line)
        bullet = _BULLET.match(raw_line)
        if heading or bullet or not raw_line.strip():
            if buffer:
                yield title, "\n".join(buffer)
                buffer = []
        if heading:
            title = heading[1]
        elif bullet:
            buffer.append(bullet[1])
        elif raw_line.strip():
            buffer.append(raw_line.strip())
    if buffer:
        yield title, "\n".join(buffer)


def _markdown_fragments(chats, filename, title_filter):
    name = re.split(r"[/\\]", filename)[-1]
    times, titles, entries = [], [], []
    for number, (origin, messages) in enumerate(chats, 1):
        if title_filter and title_filter not in (origin["title"] or name).casefold():
            continue
        titles.append(origin["title"] or name)
        identity = origin["conversation_id"] or origin["deep_link"] or [name, number]
        for index, (role, line, body, metadata) in enumerate(messages, 1):
            source = {**origin, **metadata}
            if instant := _timestamp(source["captured_at"]):
                times.append(instant)
            key = json.dumps(["external-markdown", origin["platform"], identity, source["message_ref"] or index], ensure_ascii=False)
            ref = {"origin": source, "role": role, "file": name, "file_line": line,
                   "source_ref": f"{name} L{line}", "import_format": "external_markdown"}
            entries.extend(_fragments(body, ref, key))
    return titles, times, entries


def _parse_import(content, filename, title_filter, markdown_kind="auto"):
    if not isinstance(content, bytes) or not content:
        raise StoreError("导入文件为空。")
    if len(content) > MAX_IMPORT_BYTES:
        raise StoreError("导入文件超过 16 MiB。", 413)
    suffix = PurePosixPath(filename).suffix.casefold()
    if suffix in {".zip", ".json"}:
        chats = _zip_conversations(content) if suffix == ".zip" else _json_conversations(content)
        count, times, entries = _chat_fragments(chats, title_filter)
        kind = "conversations"
    elif suffix in {".md", ".markdown"}:
        try:
            document = content.decode("utf-8-sig")
        except UnicodeError as error:
            raise StoreError("Markdown 应为 UTF-8。") from error
        parsed = (parse_markdown_transcript(document, filename, force=markdown_kind == "conversation")
                  if markdown_kind != "saved_memories" else None)
        if parsed is not None:
            titles, times, entries = _markdown_fragments(parsed, filename, title_filter)
            return {"format": "external_markdown", "conversation_count": len(titles), "conversation_titles": titles,
                    "time_range": {"from": min(times), "to": max(times)} if times else None,
                    "input_duplicate_count": 0}, entries
        entries = [
            fragment
            for title, entry in _memory_items(document)
            if title_filter in title.casefold() or title_filter in entry.casefold()
            for fragment in _fragments(entry, {"title": title, "saved_memory": True}, f"memory:{entry.strip()}")
        ]
        count, times, kind = 0, [], "saved_memories"
    else:
        raise StoreError("请选择 ChatGPT ZIP、conversations.json 或 Markdown。")
    unique = {}
    for entry in entries:
        unique.setdefault((entry.key, _digest(entry.text)), entry)
    ordered = list(unique.values())
    return {"format": kind, "conversation_count": count,
            "time_range": {"from": min(times), "to": max(times)} if times else None,
            "input_duplicate_count": len(entries) - len(ordered)}, ordered


def _import_args(store, project_id, filename, title_filter, offset, limit):
    _require_reader()
    project_id = store._project_id(project_id) if project_id is not None else None
    require_project(project_id)
    filename = _validate_text(store, filename, "filename", 1000, allow_empty=False)
    title_filter = _validate_text(store, title_filter, "title_filter", 200).strip().casefold()
    offset = _bounded_integer(offset, "offset", 0, 1_000_000)
    limit = _bounded_integer(limit, "limit", 1, MAX_PAGE)
    return project_id, filename, title_filter, offset, limit


def _parse_import_input(store, content, filename, title_filter, markdown_kind, project_id, sensitivity):
    _selection(markdown_kind, {"auto", "conversation", "saved_memories"}, "markdown_kind")
    if isinstance(content, list):
        if not 1 <= len(content) <= 100:
            raise StoreError("批量导入需要 1 至 100 个 Markdown 文件。")
        if sum(len(data) for _, data in content) > MAX_IMPORT_BYTES:
            raise StoreError("单批导入合计上限为 16 MiB。", 413)
        infos, entries, signature = [], [], []
        for name, data in content:
            name = _validate_text(store, name, "filename", 1000, allow_empty=False)
            if PurePosixPath(name).suffix.casefold() not in {".md", ".markdown"}:
                raise StoreError("多文件批量导入仅支持 Markdown。")
            summary, fragments = _parse_import(data, name, title_filter, "conversation")
            infos.append(summary)
            entries.extend(fragments)
            signature.append([name, hashlib.sha256(data).hexdigest()])
        dates = [item["time_range"] for item in infos if item["time_range"]]
        info = {"format": "external_markdown", "conversation_count": sum(item["conversation_count"] for item in infos),
                "conversation_titles": [title for item in infos for title in item["conversation_titles"]],
                "time_range": {"from": min(item["from"] for item in dates), "to": max(item["to"] for item in dates)} if dates else None,
                "input_duplicate_count": 0}
        content_hash = store._payload_hash(signature)
    else:
        info, entries = _parse_import(content, filename, title_filter, markdown_kind)
        content_hash = hashlib.sha256(content).hexdigest()
    if info["format"] == "external_markdown":
        scoped = {}
        for item in entries:
            key = store._payload_hash([project_id, sensitivity, item.key])
            scoped.setdefault((key, _digest(item.text)), _Fragment(key, item.text, item.ref))
        info["input_duplicate_count"] = len(entries) - len(scoped)
        return info, list(scoped.values()), "manual", content_hash
    return info, entries, "chatgpt_export", content_hash


def _import_key_matches(conn, keys, source):
    placeholders = ", ".join("?" for _ in keys)
    return conn.execute(f"""
        SELECT idempotency_key, project_id, content_blob_sha256, id AS event_id, status, NULL AS rolled_back_at
        FROM capture_events WHERE source=? AND idempotency_key IN ({placeholders})
        UNION ALL
        SELECT occurrence.idempotency_key, event.project_id, event.content_blob_sha256, event.id, event.status,
               occurrence.rolled_back_at
        FROM capture_sources AS occurrence JOIN capture_events AS event ON event.id=occurrence.event_id
        WHERE occurrence.source=? AND occurrence.idempotency_key IN ({placeholders})
        """, (source, *keys, source, *keys))


def _import_requests(conn, entries, source):
    """Keep persisted source keys valid and give changed source text its own key."""
    candidates = []
    for entry in entries:
        digest = _digest(entry.text)
        candidates.append((entry, digest, _digest(f"{entry.key}\n{digest}")))
    keys = list(dict.fromkeys(key for entry, _, changed_key in candidates for key in (entry.key, changed_key)))
    previous = {}
    for offset in range(0, len(keys), 200):
        matches = _import_key_matches(conn, keys[offset:offset + 200], source)
        previous.update((row["idempotency_key"], row) for row in matches)
    first_digests = {}
    result = []
    for entry, digest, changed_key in candidates:
        original = previous.get(entry.key)
        original_digest = original["content_blob_sha256"] if original is not None else first_digests.setdefault(entry.key, digest)
        key = entry.key if digest == original_digest else changed_key
        match = previous.get(key)
        while source == "manual" and match is not None and (match["status"] == "archived" or match["rolled_back_at"]):
            # The original receipt is immutable. A later batch may import the same
            # transcript again without reactivating the rolled-back event.
            key = _digest(f"{key}\n{match['event_id']}")
            match = _import_key_matches(conn, [key], source).fetchone()
        result.append((entry, key, digest, match is not None and _allowed(match["project_id"])))
    return result


def _known_content(conn, digests, project_id, sensitivity):
    known = set()
    for offset in range(0, len(digests), 200):
        chunk = digests[offset:offset + 200]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(f"""
            SELECT DISTINCT content_blob_sha256 FROM capture_events
            WHERE project_id IS ? AND sensitivity = ? AND status <> 'archived'
                AND content_blob_sha256 IN ({placeholders})
            """, (project_id, sensitivity, *chunk))
        known.update(row["content_blob_sha256"] for row in rows)
    return known


def import_preview(store, content, filename, *, project_id=None, title_filter="", offset=0, limit=50,
                   sensitivity="internal", markdown_kind="auto"):
    project_id, filename, title_filter, offset, limit = _import_args(store, project_id, filename, title_filter, offset, limit)
    sensitivity = _selection(sensitivity, SENSITIVITIES, "sensitivity")
    info, entries, source, _ = _parse_import_input(store, content, filename, title_filter, markdown_kind, project_id, sensitivity)
    with store._read_transaction() as conn:
        _target(store, conn, project_id)
        requests = _import_requests(conn, entries, source)
        digests = list(dict.fromkeys(digest for _, _, digest, _ in requests))
        seen = _known_content(conn, digests, project_id, sensitivity)
    duplicates = {}
    for _, key, digest, replay in requests:
        if replay:
            duplicates[key] = "source_replay"
        else:
            if digest in seen:
                duplicates[key] = "same_content"
            seen.add(digest)
    page = requests[offset:offset + limit]
    return {
        **info, "title_filter": title_filter, "fragment_count": len(entries), "duplicate_count": len(duplicates),
        "content_duplicate_count": sum(reason == "same_content" for reason in duplicates.values()),
        "new_count": len(entries) - len(duplicates), "offset": offset,
        "next_offset": offset + limit if offset + limit < len(entries) else None,
        "fragments": [{"source_ref": entry.ref, "excerpt": entry.text[:160], "duplicate": key in duplicates,
                       "duplicate_reason": duplicates.get(key)} for entry, key, _, _ in page],
    }


def _check_batch_access(batch):
    require_project(batch["project_id"])
    if batch["actor_id"] != principal().actor_id and (principal().role != "admin" or "*" not in principal().allowed_projects):
        raise StoreError("仅导入人或全库管理员可操作此批次。", 403)


def import_commit(store, content, filename, *, batch_id, project_id=None, title_filter="", offset=0, limit=50,
                  sensitivity="internal", markdown_kind="auto"):
    require_write()
    project_id, filename, title_filter, offset, limit = _import_args(store, project_id, filename, title_filter, offset, limit)
    batch_id = _validate_text(store, batch_id, "batch_id", 256, allow_empty=False)
    sensitivity = _selection(sensitivity, SENSITIVITIES, "sensitivity")
    info, entries, source, digest = _parse_import_input(store, content, filename, title_filter, markdown_kind, project_id, sensitivity)
    import_hash = store._payload_hash({
        "content": digest, "project_id": project_id, "format": info["format"],
        "title_filter": title_filter, "sensitivity": sensitivity,
    })
    with store._transaction(write=True) as conn:
        _target(store, conn, project_id)
        batch = conn.execute("SELECT * FROM capture_import_batches WHERE id = ?", (batch_id,)).fetchone()
        if batch is None:
            conn.execute(
                "INSERT INTO capture_import_batches(id, actor_id, project_id, import_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (batch_id, principal().actor_id, project_id, import_hash, store._now()),
            )
        else:
            _check_batch_access(batch)
            if batch["import_hash"] != import_hash:
                raise StoreError("batch_id 已用于不同导入内容或范围。", 409)
            if batch["rolled_back_at"]:
                raise StoreError("批次已撤销。", 409)
        prior = conn.execute(
            "SELECT page_limit, receipt_json FROM capture_import_pages WHERE batch_id = ? AND page_offset = ?",
            (batch_id, offset),
        ).fetchone()
        if prior:
            if prior["page_limit"] != limit:
                raise StoreError("批次中的此分页已提交，请保持原 limit 重试。", 409)
            return json.loads(prior["receipt_json"])
        created_ids, duplicate_ids = [], []
        page = _import_requests(conn, entries, source)[offset:offset + limit]
        markdown = info["format"] == "external_markdown"
        for entry, key, _, _ in page:
            event = _insert_event(store, conn, source=source, text=entry.text,
                                  idempotency_key=key, project_id=project_id,
                                  source_ref=entry.ref["source_ref"] if markdown else store._json(entry.ref),
                                  sensitivity=sensitivity, metadata={"batch_id": batch_id, **entry.ref}, queue=not markdown)
            if event["created"]:
                created_ids.append(event["event_id"])
                conn.execute("INSERT INTO capture_import_events(batch_id, event_id) VALUES (?, ?)",
                             (batch_id, event["event_id"]))
            else:
                duplicate_ids.append(event["event_id"])
        result = {
            **info, "batch_id": batch_id, "offset": offset, "fragment_count": len(entries),
            "next_offset": offset + limit if offset + limit < len(entries) else None,
            "inserted": len(created_ids), "skipped": len(duplicate_ids), "event_ids": created_ids,
            "duplicate_event_ids": list(dict.fromkeys(duplicate_ids)),
        }
        conn.execute("INSERT INTO capture_import_pages VALUES (?, ?, ?, ?)",
                     (batch_id, offset, limit, store._json(result)))
        return result


def _reject_batch_proposals(store, conn, rows):
    event_ids_by_project = {}
    for row in rows:
        if row["project_id"] is not None:
            event_ids_by_project.setdefault(row["project_id"], set()).add(row["id"])
    rejected = []
    for project_id, event_ids in event_ids_by_project.items():
        pending = conn.execute(
            "SELECT id, plan_json FROM core_proposals WHERE project_id = ? AND status = 'proposed' ORDER BY id",
            (project_id,),
        ).fetchall()
        for row in pending:
            if json.loads(row["plan_json"]).get("source_event_id") in event_ids:
                conn.execute(
                    "UPDATE core_proposals SET status = 'rejected', updated_at = ? WHERE project_id = ? AND id = ?",
                    (store._now(), project_id, row["id"]),
                )
                rejected.append(row["id"])
    return rejected


def import_rollback(store, batch_id):
    _require_reader()
    require_write()
    batch_id = _validate_text(store, batch_id, "batch_id", 256, allow_empty=False)
    with store._transaction(write=True) as conn:
        batch = conn.execute("SELECT * FROM capture_import_batches WHERE id = ?", (batch_id,)).fetchone()
        if batch is None:
            raise StoreError("导入批次不存在。", 404)
        _check_batch_access(batch)
        if batch["rolled_back_at"]:
            return json.loads(batch["rollback_json"])
        sources = conn.execute("""
            SELECT DISTINCT event.project_id FROM capture_sources AS occurrence
            JOIN capture_events AS event ON event.id = occurrence.event_id
            WHERE occurrence.batch_id = ? AND occurrence.rolled_back_at IS NULL
            """, (batch_id,)).fetchall()
        for source in sources:
            require_project(source["project_id"])
        rows = conn.execute("""
            SELECT event.*,
                EXISTS (SELECT 1 FROM record_versions WHERE source_event_id = event.id) AS linked_record,
                EXISTS (
                    SELECT 1 FROM capture_sources AS other
                    WHERE other.event_id = event.id AND other.rolled_back_at IS NULL AND other.batch_id IS NOT ?
                ) AS retained_source
            FROM capture_events AS event
            JOIN capture_import_events AS membership ON membership.event_id = event.id
            JOIN capture_import_batches AS owner ON membership.batch_id = owner.id
            WHERE owner.id = ? OR (owner.rolled_back_at IS NOT NULL AND EXISTS (
                SELECT 1 FROM capture_sources AS occurrence
                WHERE occurrence.event_id = event.id AND occurrence.batch_id = ? AND occurrence.rolled_back_at IS NULL
            ))
            ORDER BY event.created_at, event.id
            """, (batch_id, batch_id, batch_id)).fetchall()
        for row in rows:
            require_project(row["project_id"])
        conn.execute("UPDATE capture_sources SET rolled_back_at = ? WHERE batch_id = ? AND rolled_back_at IS NULL",
                     (store._now(), batch_id))
        to_archive, kept_ids = [], []
        for row in rows:
            if row["status"] == "triaged" or row["linked_record"] or row["retained_source"]:
                kept_ids.append(row["id"])
            elif row["status"] != "archived":
                to_archive.append(row)
        rejected_ids = _reject_batch_proposals(store, conn, to_archive)
        archived_ids = []
        for row in to_archive:
            _archive(store, conn, row, batch_id=batch_id)
            archived_ids.append(row["id"])
        result = {"batch_id": batch_id, "archived": len(archived_ids), "archived_event_ids": archived_ids,
                  "kept": len(kept_ids), "kept_event_ids": kept_ids, "rejected_proposal_ids": rejected_ids}
        conn.execute("""
            UPDATE capture_import_batches SET rolled_back_at = ?, rolled_back_by = ?, rollback_json = ? WHERE id = ?
            """, (store._now(), principal().actor_id, store._json(result), batch_id))
        return result


def triage_event(store, event_id, choice):
    """Keep all source bytes; deferral is reversible and never assigns a project."""
    _require_reader()
    require_write()
    choice = _selection(choice, {"keep", "later", "resume"}, "triage")
    with store._transaction(write=True) as conn:
        row = _get_event(store, conn, event_id)
        if row["status"] not in ("inbox", "queued"):
            raise StoreError("片段已进入审阅或归档。", 409)
        metadata = json.loads(row["metadata_json"])
        metadata.update(triage=choice, triaged_by=principal().actor_id)
        conn.execute("UPDATE capture_events SET metadata_json=?, updated_at=? WHERE id=?",
                     (store._json(metadata), store._now(), event_id))
        return _view(_get_event(store, conn, event_id))
