"""Replacement links and evidence rechecks for immutable project snapshots."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar


_human_recheck_allowed = ContextVar("human_evidence_recheck_allowed", default=True)


@contextmanager
def allow_human_recheck(allowed):
    marker = _human_recheck_allowed.set(allowed)
    try:
        yield
    finally:
        _human_recheck_allowed.reset(marker)


def ensure_evidence_schema(conn):
    additions = {
        "assets": {"replaces_asset_id": "TEXT"},
        "record_versions": {"verification_check": "TEXT", "check_result": "TEXT"},
        "delivery_review_results": {"verification_check": "TEXT", "check_result": "TEXT"},
    }
    for table, fields in additions.items():
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for field, declaration in fields.items():
            if field not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} {declaration}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS one_asset_replacement "
        "ON assets(project_id, replaces_asset_id) WHERE replaces_asset_id IS NOT NULL"
    )


def asset_replacements(conn, project_id):
    return dict(conn.execute(
        "SELECT replaces_asset_id, id FROM assets WHERE project_id = ? AND replaces_asset_id IS NOT NULL",
        (project_id,),
    ))


def latest_replacement(asset_id, replacements):
    replacement = asset_id
    while replacement in replacements:
        replacement = replacements[replacement]
    return replacement


def replacement_reason(case, replacements, scope_key=None):
    original = case.get("source_asset_id")
    if original not in replacements:
        return None
    reason = {"asset_id": original, "replacement_asset_id": latest_replacement(original, replacements)}
    if scope_key is not None:
        reason["scope_key"] = scope_key
    return reason


def mark_stale(view, reasons):
    if reasons:
        view["evidence_stale"] = True
        view["stale_evidence"] = reasons
    return view


def expose_record_evidence(conn, project_id, record, replacements):
    """Annotate a projection, leaving the historical revision rows untouched."""
    scopes = record.get("scope_decisions", {})
    reasons = []
    if reason := replacement_reason(record, replacements):
        reasons.append(reason)
    for key, scope in scopes.items():
        if reason := replacement_reason(scope, replacements, key):
            mark_stale(scope, [reason])
            reasons.append(reason)

    # A method is referenced by ID and version. Its contents are loaded
    # separately and the project record stores no reference-file text.
    from veda_foundation import record_foundation

    if foundation := record_foundation(conn, project_id, record["id"], record["revision"]):
        record["foundation_ref"] = foundation
        if foundation["evidence_stale"]:
            reasons.append({
                "method_id": foundation["method_id"],
                "reference_id": foundation["reference_id"],
                "replacement_reference_id": foundation["current_reference_id"],
            })
    if event_id := record.get("source_event_id"):
        from veda_conversation import source_event_origin

        if origin := source_event_origin(conn, project_id, event_id):
            record["origin"] = origin
    return mark_stale(record, reasons)


def validate_recheck(conn, project_id, previous, current, supplied):
    from veda_auth import principal
    from veda_content import extract_citation_text, verify_asset_quote
    from veda_store import StoreError

    if previous is None:
        return
    replacements = asset_replacements(conn, project_id)
    cases = [(previous, current, supplied)]
    cases.extend(
        (old, current["scope_decisions"][key], supplied.get("scope_decisions", {}).get(key, {}))
        for key, old in previous.get("scope_decisions", {}).items()
    )
    for old, after, patch in cases:
        reason = replacement_reason(old, replacements)
        if reason is None or after.get("source_asset_id") == reason["asset_id"]:
            continue
        if principal().actor_type != "human" or not _human_recheck_allowed.get():
            raise StoreError("更换已失效的判断依据须由人工复核确认，请使用核查窗或人工身份令牌。", 403)
        if (after.get("source_asset_id") != reason["replacement_asset_id"]
                or patch.get("confirmation") not in ("original", "reported")
                or not after["source"].strip() or not after["quote"].strip()):
            raise StoreError("请明确确认并填写新版原件、出处与引文。", 409)
        row = conn.execute(
            "SELECT a.id, a.name, a.sha256, b.content FROM assets AS a JOIN blobs AS b USING (sha256) "
            "WHERE a.project_id = ? AND a.id = ?", (project_id, after["source_asset_id"]),
        ).fetchone()
        original = extract_citation_text(row, bytes(row["content"]))
        if original is not None:
            result = verify_asset_quote(row, original, after["source"], after["quote"])
            if result["status"] != "matched":
                raise StoreError("新版原件在指定位置没有匹配引文，请核对后再确认。", 409)


def check_fields(store, payload):
    return {
        field: store._text(payload[field], field, 4096).strip()
        for field in ("verification_check", "check_result")
        if field in payload and payload[field] is not None
    }


def valid_check_result(previous, current, supplied):
    if previous is None or "check_result" in supplied:
        return True
    checks = ("body", "scope", "source", "quote", "source_asset_id", "verification_check")
    return all(previous.get(field) == current.get(field) for field in checks)
