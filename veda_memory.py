"""Record feedback, conflict evidence and filtered hybrid retrieval."""
from __future__ import annotations

import json
import re
import uuid
import time
from unicodedata import normalize

from veda_auth import principal, require_project, require_write, require_writer_type
from veda_embeddings import nearest
from veda_evidence import check_fields
from veda_store import StoreError, business_date

_RECORD_COLUMNS = {
    "memory_type": "TEXT NOT NULL DEFAULT 'judgment' CHECK (memory_type IN ('fact','decision','judgment'))",
    "source_event_id": "TEXT",
    "disputed_by": "TEXT",
    "sensitivity": "TEXT NOT NULL DEFAULT 'internal' CHECK (sensitivity IN ('public','internal','confidential'))",
    "outcome_refs_json": "TEXT NOT NULL DEFAULT '[]'",
}
_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+)*|[\u3400-\u9fff]+")
_NUMERIC = re.compile(r"[0-9]+(?:\.[0-9]+)?\s*(?:%|万元|元|天|小时|万元/年|USD|CNY)", re.I)


def ensure_memory_schema(conn):
    columns = {column[1] for column in conn.execute("PRAGMA table_info(record_versions)")}
    for name, declaration in _RECORD_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE record_versions ADD COLUMN {name} {declaration}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS record_versions_capture ON record_versions(source_event_id)"
        " WHERE source_event_id IS NOT NULL"
    )


def _query_terms(value):
    return list(dict.fromkeys(_TOKEN.findall(normalize("NFKC", value).casefold())))[:120]


def _safe_limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise StoreError("limit 必须为 1 至 100 的整数。")
    return value


def _evidence(store, conn, project_id, record):
    evidence = {"source": record["source"], "quote": record["quote"], "source_type": record["source_type"]}
    if asset_id := record["source_asset_id"]:
        asset = store._asset_row(conn, project_id, asset_id)
        evidence["asset"] = store._asset_from_row(asset)
    if record.get("evidence_stale"):
        evidence.update(evidence_stale=True, stale_evidence=record["stale_evidence"])
    if event_id := record.get("source_event_id"):
        event = conn.execute(
            "SELECT id,source,source_ref,content_blob_sha256,excerpt FROM capture_events WHERE id=? AND project_id=?",
            (event_id, project_id),
        ).fetchone()
        evidence["capture"] = dict(event) if event is not None else {"id": event_id}
    return evidence


def search(store, query, project_id=None, *, limit=20, as_of=None):
    require_writer_type()
    started = time.perf_counter()
    limit = _safe_limit(limit)
    day = business_date(as_of)
    query = store._text(query, "query", 2000, allow_empty=False).strip()
    if project_id is not None:
        project_id = store._project_id(project_id)
        require_project(project_id)
    projects = store.projects()
    if project_id is not None:
        projects = [project for project in projects if project["id"] == project_id]
        if not projects:
            raise StoreError("项目不存在", 404)
    ids = [project["id"] for project in projects]
    words = _query_terms(query)
    scored = {}
    for pid in ids:
        hits = store.search_records_fts(pid, words)
        if hits:
            scored.update({(pid, rid): score for rid, score in hits.items()})
    embedding = {}
    semantic = nearest(store, query, ids, limit=max(limit * 4, 50), diagnostics=embedding)
    results = []
    project_index = {project["id"]: project for project in projects}
    with store._read_transaction() as conn:
        selected = {(pid, record["id"]): record for pid in ids for record in store._business_records(conn, pid, day)}
        for key, record in selected.items():
            if record.get("latest_revision"):
                # The FTS index covers latest edits. Score the operative
                # revision independently when it differs from the index.
                scored.pop(key, None)
                if store._business_text_score(record, words):
                    scored[key] = 0.0001  # Use the same positive floor as FTS5.
        lexical = sorted((key for key in scored if key in selected),
                         key=lambda key: (-scored[key], key))[:max(limit * 4, 50)]
        vectors = []
        for vector in semantic or ():
            key = (vector["project_id"], vector["record_id"])
            if key in selected and vector["revision"] == selected[key]["revision"]:
                vectors.append(key)
        rr_scores = {}
        for ranking in (lexical, vectors):
            for rank, key in enumerate(ranking, 1):
                rr_scores[key] = rr_scores.get(key, 0.0) + 1 / (60 + rank)
        for key, score in sorted(rr_scores.items(), key=lambda pair: (-pair[1], pair[0])):
            pid, _ = key
            record = selected[key]
            results.append({
                "project": project_index[pid], "record": record,
                "evidence": _evidence(store, conn, pid, record),
                "conflict_status": "Disputed" if record.get("disputed_by") else "Clear",
                "rrf_score": round(score, 8),
            })
            if len(results) == limit:
                break
    if semantic and not vectors:
        embedding["status"] = "no_eligible_vectors"
    mode = "hybrid" if vectors else "fts5"
    return {"query": query, "as_of": day, "mode": mode, "retrieval_mode": mode,
            "degrade_reason": None if vectors else embedding.get("detail") or embedding.get("status", "unavailable"),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "embedding": embedding, "results": results}


def check_conflict(store, project_id, candidate, *, limit=10, as_of=None):
    require_writer_type()
    project_id = store._project_id(project_id)
    require_project(project_id)
    limit = _safe_limit(limit)
    if not isinstance(candidate, dict):
        raise StoreError("candidate 必须是包含 title、scope、body 的对象。")
    title = store._text(candidate.get("title", ""), "title", 1000).strip()
    scope = store._text(candidate.get("scope", ""), "scope", 2000).strip()
    body = store._text(candidate.get("body", ""), "body", 20000, allow_empty=False).strip()
    explicit_id = candidate.get("id")
    if explicit_id is not None:
        explicit_id = store._entity_id(explicit_id, "record_id")
    business_day = business_date(as_of)
    words = _query_terms(" ".join((title, scope)))
    ranked = store.search_records_fts(project_id, words)
    ranked = ranked or {}
    numbers = {re.sub(r"\s+", "", value.casefold()) for value in _NUMERIC.findall(body)}
    conflicts = []
    with store._read_transaction() as conn:
        if store._project_row(conn, project_id) is None:
            raise StoreError("项目不存在", 404)
        for record in store._business_records(conn, project_id, business_day):
            if record["time_status"] not in ("active", "recorded"):
                continue
            if record["kind"] != "adopted" and record["confirmation"] == "none" and not record.get("disputed_by"):
                continue
            equal_title = bool(title) and normalize("NFKC", title).casefold() == normalize("NFKC", record["title"]).casefold()
            equal_scope = bool(scope) and normalize("NFKC", scope).casefold() == normalize("NFKC", record["scope"]).casefold()
            strong_match = explicit_id == record["id"] or equal_title or equal_scope
            lexical_score = (store._business_text_score(record, words) if record.get("latest_revision")
                             else ranked.get(record["id"], 0))
            if not strong_match and not lexical_score:
                continue
            existing_numbers = {re.sub(r"\s+", "", value.casefold()) for value in _NUMERIC.findall(record["body"])}
            if record.get("disputed_by"):
                reason = "该判断已有待核对反馈。"
            elif body == record["body"].strip():
                continue
            elif numbers and existing_numbers and numbers != existing_numbers:
                reason = "同一主题的金额、时限或比例存在差异。"
            elif strong_match:
                reason = "同一判断或适用范围的表述发生变化，需核对证据。"
            else:
                continue
            conflicts.append((not strong_match, -lexical_score, {
                "record": record, "evidence": _evidence(store, conn, project_id, record), "reason": reason,
                "conflict_status": "Disputed" if record.get("disputed_by") else "Potential conflict",
            }))
    conflicts.sort(key=lambda item: (item[0], item[1], item[2]["record"]["id"]))
    return {"project_id": project_id, "as_of": business_day, "conflicts": [item[2] for item in conflicts[:limit]]}


def _normalize_feedback(store, conn, project_id, feedback):
    if not isinstance(feedback, list) or len(feedback) > 100:
        raise StoreError("feedback 需要不超过 100 条反馈的数组。")
    output = []
    seen = set()
    for item in feedback:
        if not isinstance(item, dict):
            raise StoreError("反馈需要 record_id、record_revision、verdict 和 note。")
        rid = store._entity_id(item.get("record_id"), "record_id")
        revision = store._positive_version(item.get("record_revision"), "record_revision")
        verdict = item.get("verdict")
        if verdict not in ("validated", "contradicted", "inconclusive", "resolved"):
            raise StoreError("反馈的 verdict 无效。")
        if (rid, revision) in seen:
            raise StoreError("同一条判断修订只能登记一条反馈。")
        seen.add((rid, revision))
        row = store._record_revision_row(conn, project_id, rid, revision)
        if row is None:
            raise StoreError("该项目中找不到指定判断修订。", 404)
        note = store._text(item.get("note"), "note", 3000, allow_empty=False)
        resolved = item.get("resolves")
        if verdict == "resolved":
            if principal().actor_type != "human":
                raise StoreError("解决冲突需要已认证的人工主体。", 403)
            if not row["is_current"] or not row["disputed_by"] or resolved != row["disputed_by"]:
                raise StoreError("要解决的冲突已变化，请重新读取现行修订和反馈。", 409)
        output.append((row, {"record_id": rid, "record_revision": revision, "verdict": verdict,
                             "note": note, **({"resolves": resolved} if verdict == "resolved" else {}),
                             **check_fields(store, item)}))
    return output


def submit_outcome(store, project_id, expected_version, request_id, summary, artifact_refs=None, feedback=None,
                   *, verification_check=None, check_result=None):
    require_write()
    project_id = store._project_id(project_id)
    require_project(project_id)
    expected_version = store._version(expected_version)
    request_id = store._request_id(request_id)
    summary = store._text(summary, "summary", 5000, allow_empty=False).strip()
    artifact_ids = store._id_list([] if artifact_refs is None else artifact_refs, "asset_ids")
    if len(artifact_ids) > 100:
        raise StoreError("artifact_refs 最多 100 个固定原件 ID。")
    feedback = [] if feedback is None else feedback
    checks = check_fields(store, {"verification_check": verification_check, "check_result": check_result})
    actor_id = principal().actor_id
    key = store._payload_hash({"op": "outcome", "actor_id": actor_id, "expected_version": expected_version,
                               "summary": summary, "artifact_refs": artifact_ids, "feedback": feedback, **checks})
    with store._transaction(write=True) as conn:
        action, value = store._change_setup(conn, project_id, expected_version, request_id, key)
        if action == "replay":
            return value
        if action == "stale":
            raise StoreError(store._stale_message(value["version"], expected_version), 409)
        artifacts = []
        for asset_id in artifact_ids:
            row = store._asset_row(conn, project_id, asset_id)
            artifacts.append({field: row[field] for field in ("id", "name", "sha256", "location")})
        validated = _normalize_feedback(store, conn, project_id, feedback)
        version = store._bump_project(conn, project_id, value["version"])
        outcome_id = uuid.uuid4().hex
        receipt = {"outcome_id": outcome_id, "project_id": project_id, "version": version, "summary": summary,
                   "actor_id": actor_id, "artifact_refs": artifacts, "feedback": [], **checks}
        for row, item in validated:
            previous = row["disputed_by"]
            disputed_by = previous
            if item["verdict"] == "contradicted":
                disputed_by = outcome_id
            elif item["verdict"] == "resolved":
                disputed_by = None
            reference = {**item, "outcome_id": outcome_id, "actor_id": actor_id, "artifact_ids": artifact_ids}
            references = [*json.loads(row["outcome_refs_json"]), reference]
            conn.execute(
                "UPDATE record_versions SET outcome_refs_json=?, disputed_by=? WHERE project_id=? AND id=? AND revision=?",
                (store._json(references), disputed_by, project_id, row["id"], row["revision"]),
            )
            receipt["feedback"].append({**item, "previous_dispute": previous, "disputed_by": disputed_by})
        store._insert_history(conn, project_id, version, "task_outcome_submitted", outcome_id,
                              summary, None, receipt, request_id, {"feedback_count": len(validated)})
        store._store_request(conn, project_id, request_id, key, 200, receipt, None)
        return receipt
