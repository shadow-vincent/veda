"""Generalized consulting methods and independently fixed source excerpts."""
from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid

from veda_auth import principal, require_project, require_unrestricted, require_write, require_writer_type
from veda_content import extract_citation_text, verify_asset_quote
from veda_profiles import _includes_project_name, _project_names, generalized_text, reject_project_names, require_profile_human
from veda_store import StoreError


_FIELDS = {"title": 120, "statement": 320, "applies_when": 240, "limits": 240, "check": 240}
_REF_FIELDS = {"name", "text", "location", "quote"}
_IDENTIFIERS = re.compile(
    r"[\u3400-\u9fffA-Za-z0-9]{2,}(?:股份有限公司|有限责任公司|有限公司|集团公司)"
    r"|\b[A-Z][A-Za-z0-9.,&' -]{2,}\s(?:Inc\.?|Ltd\.?|Corp\.?|LLC)\b"
    r"|\b[A-Za-z0-9_-]{40,}\b"
    r"|(?:客户|甲方|乙方)(?:已|未|没有|尚未|正式)?(?:签认|签字|签批|签署|确认通过)"
    r"|(?:已签认|已签批|已签字|已签署|经客户确认|经甲方确认|经乙方确认)"
)


def ensure_foundation_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS foundation_references (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            content BLOB NOT NULL,
            location TEXT NOT NULL,
            quote TEXT NOT NULL,
            replaces_id TEXT REFERENCES foundation_references(id),
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS foundation_methods (
            id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version > 0),
            title TEXT NOT NULL,
            statement TEXT NOT NULL,
            applies_when TEXT NOT NULL,
            limits TEXT NOT NULL,
            check_text TEXT NOT NULL,
            reference_id TEXT NOT NULL REFERENCES foundation_references(id),
            actor_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(id, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS foundation_record_refs (
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            record_id TEXT NOT NULL,
            record_revision INTEGER NOT NULL,
            method_id TEXT NOT NULL,
            method_version INTEGER NOT NULL,
            reference_id TEXT NOT NULL REFERENCES foundation_references(id),
            PRIMARY KEY(project_id, record_id, record_revision),
            FOREIGN KEY(project_id, record_id, record_revision) REFERENCES record_versions(project_id, id, revision),
            FOREIGN KEY(method_id, method_version) REFERENCES foundation_methods(id, version)
        )
    """)


def _read_method(conn, method_id):
    return conn.execute("SELECT * FROM foundation_methods WHERE id=? ORDER BY version DESC LIMIT 1",
                        (method_id,)).fetchone()


def _method(conn, row):
    reference = conn.execute("""SELECT id,name,sha256,location,quote,replaces_id
                                FROM foundation_references WHERE id=?""", (row["reference_id"],)).fetchone()
    return {
        "id": row["id"], "version": row["version"], "title": row["title"], "statement": row["statement"],
        "applies_when": row["applies_when"], "limits": row["limits"], "check": row["check_text"],
        "reference": {
            "id": reference["id"], "name": reference["name"], "sha256": reference["sha256"],
            "location": reference["location"], "quote": reference["quote"], "replaces_id": reference["replaces_id"],
        },
    }


def _public_text(value, label, limit, *, multiline=False):
    normalized = generalized_text(value, label, limit, multiline=multiline)
    if _IDENTIFIERS.search(normalized):
        raise StoreError(f"{label} 含机构身份、长标识或客户签认信息。请只登记可共享的通用方法。")
    return normalized


def search_foundation(store, q="", *, limit=25, method_id=None):
    require_writer_type()
    require_unrestricted()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise StoreError("limit 需为 1 至 100。")
    query = store._text(q, "q", 250)
    terms = unicodedata.normalize("NFKC", query).casefold().split()
    with store._read_transaction() as conn:
        if method_id is not None:
            row = _read_method(conn, store._entity_id(method_id, "method_id"))
            if row is None:
                raise StoreError("共享方法不存在。", 404)
            return {"methods": [_method(conn, row)]}
        methods = []
        for row in conn.execute("""
            SELECT method.* FROM foundation_methods AS method
            JOIN (SELECT id, MAX(version) AS version FROM foundation_methods GROUP BY id) AS current
              ON (method.id,method.version)=(current.id,current.version)
            ORDER BY method.created_at DESC, method.id
        """):
            haystack = " ".join(row[field] for field in ("title", "statement", "applies_when", "limits", "check_text"))
            if all(term in haystack.casefold() for term in terms):
                methods.append(_method(conn, row))
                if len(methods) == limit:
                    break
        return {"methods": methods}


def portable_foundations(store):
    """Read general methods without loading their source files or reference text."""
    require_writer_type()
    require_unrestricted()
    with store._read_transaction() as conn:
        names = _project_names(conn)
        rows = conn.execute("""
            SELECT method.title, method.statement, method.applies_when, method.check_text AS "check"
            FROM foundation_methods AS method
            WHERE method.version=(SELECT MAX(new.version) FROM foundation_methods AS new WHERE new.id=method.id)
            ORDER BY method.created_at DESC, method.id
        """)
        return [dict(row) for row in rows if not _includes_project_name(names, *row)]


def read_foundation_reference(store, reference_id, *, offset=0, limit=40):
    require_writer_type()
    require_unrestricted()
    reference_id = store._entity_id(reference_id, "reference_id")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise StoreError("offset 须为非负行偏移，limit 需为 1 至 100。")
    with store._read_transaction() as conn:
        reference = conn.execute("SELECT * FROM foundation_references WHERE id=?", (reference_id,)).fetchone()
    if reference is None:
        raise StoreError("共享方法原文不存在。", 404)
    raw = bytes(reference["content"])
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise StoreError("共享方法原文完整性校验失败。", 409)
    lines = raw.decode().splitlines()
    stop = min(offset + limit, len(lines))
    return {
        "id": reference_id, "name": reference["name"], "sha256": reference["sha256"],
        "location": reference["location"], "quote": reference["quote"], "total_lines": len(lines),
        "offset": offset, "next_offset": stop if stop < len(lines) else None,
        "lines": [{"number": i + 1, "text": lines[i]} for i in range(offset, stop)],
    }


def save_foundation(store, method, *, method_id=None, expected_version=0):
    require_write()
    require_unrestricted()
    expected_version = store._version(expected_version)
    if not isinstance(method, dict) or set(method) != set(_FIELDS) | {"reference"}:
        raise StoreError("共享方法需提供 title、statement、applies_when、limits、check 和 reference。")
    fields = {key: _public_text(method[key], key, limit) for key, limit in _FIELDS.items()}
    supplied = method["reference"]
    if not isinstance(supplied, dict) or set(supplied) != _REF_FIELDS:
        raise StoreError("独立原文需提供 name、text、location 和 quote，不接收项目原件 ID。")
    name = _public_text(supplied["name"], "reference.name", 100)
    if not name.lower().endswith((".txt", ".md")) or any(char in name for char in "\\/"):
        raise StoreError("请使用 .txt 或 .md 的通用原文名称。")
    # Retain the submitted bytes for citation and digest. Normalize only for filtering.
    _public_text(supplied["text"], "reference.text", 12_000, multiline=True)
    text = supplied["text"]
    if max(map(len, text.splitlines()), default=0) > 800:
        raise StoreError("共享原件单行最多 800 字，请保留段落。")
    source = _public_text(supplied["location"], "reference.location", 100)
    quote = supplied["quote"]
    _public_text(quote, "reference.quote", 360)
    raw = text.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    reference_id = uuid.uuid4().hex
    meta = {"id": reference_id, "name": name, "sha256": digest}
    if verify_asset_quote(meta, extract_citation_text(meta, raw), source, quote)["status"] != "matched":
        raise StoreError("共享方法引文与指定原文位置不匹配。", 422)
    creating = method_id is None
    method_id = uuid.uuid4().hex if creating else store._entity_id(method_id, "method_id")
    with store._transaction(write=True) as conn:
        reject_project_names(conn, *fields.values(), name, text, quote, source)
        previous = _read_method(conn, method_id)
        if previous is None and not creating:
            raise StoreError("共享方法不存在。", 404)
        current = previous["version"] if previous else 0
        if current != expected_version:
            raise StoreError(f"共享方法的当前版本为 {current}。", 409)
        prior_reference = previous["reference_id"] if previous else None
        now = store._now()
        prior = _method(conn, previous)["reference"] if previous else {}
        if tuple(prior.get(key) for key in ("name", "sha256", "location", "quote")) == (name, digest, source, quote):
            reference_id = prior_reference
        else:
            conn.execute("""
                INSERT INTO foundation_references(id,name,sha256,content,location,quote,replaces_id,created_at)
                VALUES (?,?,?,?,?,?,?,?)
            """, (reference_id, name, digest, raw, source, quote, prior_reference, now))
        conn.execute("""
            INSERT INTO foundation_methods(id,version,title,statement,applies_when,limits,check_text,reference_id,actor_id,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (method_id, current + 1, fields["title"], fields["statement"], fields["applies_when"],
              fields["limits"], fields["check"], reference_id, principal().actor_id, now))
        return _method(conn, _read_method(conn, method_id))


def record_foundation(conn, project_id, record_id, record_revision=None):
    row = conn.execute("""
        SELECT refs.method_id, refs.method_version, refs.reference_id, refs.record_revision,
               latest.version AS current_method_version, latest.reference_id AS current_reference_id
        FROM foundation_record_refs AS refs
        JOIN foundation_methods AS latest ON latest.id=refs.method_id AND latest.version=(
            SELECT MAX(new.version) FROM foundation_methods AS new WHERE new.id=refs.method_id
        )
        WHERE refs.project_id=? AND refs.record_id=? AND (? IS NULL OR refs.record_revision<=?)
        ORDER BY refs.record_revision DESC LIMIT 1
    """, (project_id, record_id, record_revision, record_revision)).fetchone()
    return ({**dict(row), "evidence_stale": row["method_version"] != row["current_method_version"]} if row else None)


def reuse_foundation(store, project_id, expected_version, request_id, method_id, method_version, task):
    require_write()
    require_unrestricted()
    project_id = store._project_id(project_id)
    require_project(project_id)
    expected_version = store._version(expected_version)
    request_id = store._request_id(request_id)
    method_id = store._entity_id(method_id, "method_id")
    method_version = store._positive_version(method_version, "method_version")
    task = store._text(task, "task", 1200, allow_empty=False)
    payload_hash = store._payload_hash({"op": "foundation_reuse", "method_id": method_id, "method_version": method_version,
                                       "expected_version": expected_version, "task": task})
    with store._transaction(write=True) as conn:
        change, project = store._change_setup(conn, project_id, expected_version, request_id, payload_hash)
        if change == "replay":
            return project
        if change == "stale":
            raise StoreError(store._stale_message(project["version"], expected_version), 409)
        method = _read_method(conn, method_id)
        if method is None:
            raise StoreError("共享方法不存在。", 404)
        if method["version"] != method_version:
            raise StoreError("共享方法已更新，请重新读取后再引用。", 409)
        # The candidate receives only the generalized method fields. The reference stays in the shared library.
        candidate = store._normalize_record(conn, project_id, {
            "title": method["title"], "body": method["statement"], "scope": method["applies_when"],
            "counterevidence": method["limits"], "revisit": method["check_text"], "reason": task,
            "kind": "draft", "source_type": "inferred", "confirmation": "none",
        })
        candidate["verification_check"] = method["check_text"]
        candidate["revision"] = 1
        version = store._bump_project(conn, project_id, project["version"])
        store._insert_record(conn, project_id, candidate, version)
        conn.execute("INSERT INTO foundation_record_refs VALUES (?,?,?,?,?,?)",
                     (project_id, candidate["id"], 1, method_id, method_version, method["reference_id"]))
        store._fts_sync_record(conn, project_id, candidate["id"])
        reference = record_foundation(conn, project_id, candidate["id"])
        store._insert_history(conn, project_id, version, "foundation_reused", candidate["id"], "引用共享方法为候选",
                              None, candidate, request_id, reference)
        receipt = {"id": candidate["id"], "version": version, "foundation_ref": reference}
        store._store_request(conn, project_id, request_id, payload_hash, 200, receipt, None)
        return receipt


def review_foundation(store, *, project_id, expected_version, request_id, method_id, method_version,
                      record_id, record_revision, check_result):
    """Human verifies the newest method against the receiving project's own evidence."""
    require_profile_human()
    project_id = store._project_id(project_id)
    expected_version = store._version(expected_version)
    request_id = store._request_id(request_id)
    method_id = store._entity_id(method_id, "method_id")
    method_version = store._positive_version(method_version, "method_version")
    record_id = store._entity_id(record_id, "record_id")
    record_revision = store._positive_version(record_revision, "record_revision")
    check_result = store._text(check_result, "check_result", 4096, allow_empty=False)
    payload_hash = store._payload_hash({
        "op": "foundation_review", "expected_version": expected_version, "method_id": method_id,
        "method_version": method_version, "record_id": record_id, "record_revision": record_revision,
        "check_result": check_result,
    })
    with store._transaction(write=True) as conn:
        change, project = store._change_setup(conn, project_id, expected_version, request_id, payload_hash)
        if change == "replay":
            return project
        if change == "stale":
            raise StoreError(store._stale_message(project["version"], expected_version), 409)
        current = store._current_record_row(conn, project_id, record_id)
        if current is None or current["revision"] != record_revision:
            raise StoreError("项目判断已变更，请重新读取。", 409)
        prior = record_foundation(conn, project_id, record_id, record_revision)
        method = _read_method(conn, method_id)
        if not prior or prior["method_id"] != method_id or method is None or method["version"] != method_version:
            raise StoreError("方法引用已变更，请重新打开最新固定版本。", 409)
        before = store._record_from_row(current)
        record = store._normalize_record(conn, project_id, {"id": record_id, "check_result": check_result})
        record["revision"] = record_revision + 1
        conn.execute("UPDATE record_versions SET is_current=0 WHERE project_id=? AND id=? AND revision=?",
                     (project_id, record_id, record_revision))
        version = store._bump_project(conn, project_id, project["version"])
        store._insert_record(conn, project_id, record, version)
        conn.execute("INSERT INTO foundation_record_refs VALUES (?,?,?,?,?,?)",
                     (project_id, record_id, record["revision"], method_id, method_version, method["reference_id"]))
        affected = store._invalidate_affected_deliveries(conn, project_id, before, record)
        store._fts_sync_record(conn, project_id, record_id)
        reference = record_foundation(conn, project_id, record_id)
        store._insert_history(conn, project_id, version, "foundation_reviewed", record_id, "复核共享方法引用",
                              before, record, request_id, reference)
        receipt = {"id": record_id, "revision": record["revision"], "version": version, "foundation_ref": reference,
                   "check_result": record["check_result"], "affected_impacts": affected}
        store._store_request(conn, project_id, request_id, payload_hash, 200, receipt, None)
        return receipt
