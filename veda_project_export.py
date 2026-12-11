"""Build an independently writable portable library from one project's ledger."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from veda_store import Store, StoreError
from veda_vault import (
    DATABASE_NAME, VaultError, _check_database, _check_identity, _check_schema,
    _export_vault_folder, _open_source, _resolve_vault, _sidecars, vault_location_key,
)


# Only these tables, columns from the new schema, and rows owned by this
# project are transferred. Blob ownership is established separately below.
_PROJECT_TABLES = (
    "projects", "record_versions", "assets", "checkpoints", "history",
    "request_log", "record_methods", "record_scope_decisions", "record_effective_dates",
    "delivery_impacts", "delivery_review_results", "handoff_runs",
    "project_policies", "core_proposals", "capture_events",
)


@contextmanager
def _snapshot(folder, marker, project_id):
    database = folder / DATABASE_NAME
    try:
        with closing(_open_source(database)) as conn:
            conn.execute("BEGIN")
            _check_schema(conn)
            _check_identity(conn, marker["vault_id"])
            conn.row_factory = sqlite3.Row
            project = Store._project_row(conn, project_id)
            if project is None:
                raise StoreError("项目不存在", 404)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            yield conn, {key: project[key] for key in ("id", "name", "goal", "version")}, version, tables
    except sqlite3.DatabaseError as error:
        raise VaultError(f"无法生成 Veda 项目快照：{database}。") from error


def _snapshot_key(conn, project, version, tables, folder, marker):
    project_id = project["id"]
    # Conflict receipts and staged handoff plans may change with no project
    # version bump. Include their committed state in the preview key.
    history_tip = conn.execute(
        "SELECT e.event_id, e.entity_id, e.created_at, r.payload_hash "
        "FROM history AS e LEFT JOIN request_log AS r "
        "ON (e.project_id, e.request_id) = (r.project_id, r.request_id) "
        "WHERE e.project_id = ? ORDER BY e.event_id DESC LIMIT 1", (project_id,),
    ).fetchone()
    handoff_state = []
    if "handoff_runs" in tables:
        handoff_state = [tuple(row) for row in conn.execute(
            "SELECT id, payload_hash, failure_json FROM handoff_runs WHERE project_id = ? ORDER BY id",
            (project_id,),
        )]
    gateway_state = {
        table: [tuple(row) for row in conn.execute(
            f"SELECT {fields} FROM {table} WHERE project_id = ? ORDER BY 1", (project_id,),
        )]
        for table, fields in (
            ("capture_events", "id, content_blob_sha256, status, updated_at"),
            ("core_proposals", "id, status, updated_at"),
            ("project_policies", "allow_external_model, default_model, updated_at"),
        )
        if table in tables
    }
    if "capture_sources" in tables:
        gateway_state["capture_sources"] = [tuple(row) for row in conn.execute("""
            SELECT occurrence.source, occurrence.idempotency_key, occurrence.event_id,
                   occurrence.created_at, occurrence.rolled_back_at
            FROM capture_sources AS occurrence JOIN capture_events AS event ON event.id = occurrence.event_id
            WHERE event.project_id = ? ORDER BY occurrence.source, occurrence.idempotency_key
            """, (project_id,))]
    return Store._payload_hash([
        marker["vault_id"], vault_location_key(folder), version, project_id,
        project["version"], tuple(history_tip) if history_tip else None, handoff_state, gateway_state,
    ])


def _asset_manifest(conn, project_id, tables):
    """Collect file metadata and the digests authorized by this project's registrations and handoffs."""
    blobs = {}
    files = []
    for row in conn.execute(
        "SELECT id AS asset_id, name, sha256, size, created_version FROM assets "
        "WHERE project_id = ? ORDER BY created_version, id", (project_id,),
    ):
        digest, size = row["sha256"], row["size"]
        if blobs.setdefault(digest, size) != size:
            raise VaultError(f"项目固定原件大小登记不一致：{digest}。")
        files.append({**dict(row), "staged": False})
    if "handoff_runs" in tables:
        for row in conn.execute(
            "SELECT plan_json FROM handoff_runs WHERE project_id = ? ORDER BY created_at, id", (project_id,),
        ):
            for asset in json.loads(row["plan_json"])["assets"]:
                step_id = asset["step_id"]
                if step_id is None:
                    continue
                digest, size = asset["sha256"], asset["size"]
                if blobs.setdefault(digest, size) != size:
                    raise VaultError(f"项目交接原件大小登记不一致：{digest}。")
                receipt = conn.execute(
                    "SELECT 1 FROM request_log WHERE project_id = ? AND request_id = ? AND status = 200",
                    (project_id, step_id),
                ).fetchone()
                if receipt is None:
                    files.append({
                        "asset_id": None, "name": asset["name"], "sha256": digest, "size": size,
                        "created_version": None, "staged": True,
                    })
    return blobs, files


def _capture_manifest(conn, project_id, tables, blobs):
    if "capture_events" not in tables:
        return []
    rows = conn.execute("""
        SELECT e.id AS event_id, e.content_blob_sha256 AS sha256, b.size, e.sensitivity, e.status
        FROM capture_events AS e LEFT JOIN blobs AS b ON b.sha256 = e.content_blob_sha256
        WHERE e.project_id = ? ORDER BY e.created_at, e.id
        """, (project_id,)).fetchall()
    for row in rows:
        digest, size = row["sha256"], row["size"]
        if size is None or blobs.setdefault(digest, size) != size:
            raise VaultError(f"项目采集原件缺失或大小不符：{digest}。")
    return [dict(row) for row in rows]


def _copy_project_rows(source, target, project_id, tables, version):
    for table in _PROJECT_TABLES:
        if table not in tables:
            continue
        source_columns = {row[1] for row in source.execute(f"PRAGMA table_info({table})")}
        columns = [row[1] for row in target.execute(f"PRAGMA table_info({table})") if row[1] in source_columns]
        names = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        owner = "id" if table == "projects" else "project_id"
        target.executemany(
            f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
            source.execute(f"SELECT {names} FROM {table} WHERE {owner} = ?", (project_id,)),
        )
    if "capture_events" in tables:
        # The destination has an independent queue. Copied source material is
        # ready for manual review, without automatically replaying a model job.
        target.execute("UPDATE capture_events SET status = 'inbox' WHERE status = 'queued'")
    if "capture_sources" in tables:
        target.executemany("""
            INSERT INTO capture_sources
                (source, idempotency_key, event_id, source_ref, actor_id, metadata_json, created_at, rolled_back_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, source.execute("""
            SELECT occurrence.source, occurrence.idempotency_key, occurrence.event_id, occurrence.source_ref,
                   occurrence.actor_id, json_remove(occurrence.metadata_json, '$.batch_id'),
                   occurrence.created_at, occurrence.rolled_back_at
            FROM capture_sources AS occurrence JOIN capture_events AS event ON event.id = occurrence.event_id
            WHERE event.project_id = ?
            """, (project_id,)))
    if version < 3:
        Store._migrate_legacy_impacts(target)


def _prepare_preview(conn, project, blobs, files):
    project_id = project["id"]

    def count(table, condition="1"):
        return conn.execute(
            f"SELECT count(*) FROM {table} WHERE project_id = ? AND ({condition})", (project_id,),
        ).fetchone()[0]

    def pending(row):
        return row["kind"] in ("open", "draft") or (row["kind"] == "trial" and bool(row["revisit"]))

    scope_count = pending_scopes = 0
    for row in conn.execute(
        "SELECT s.decisions_json, r.is_current FROM record_scope_decisions AS s "
        "JOIN record_versions AS r ON (r.project_id, r.id, r.revision) = (s.project_id, s.record_id, s.record_revision) "
        "WHERE s.project_id = ?", (project_id,),
    ):
        decisions = json.loads(row["decisions_json"])
        scope_count += len(decisions)
        if row["is_current"]:
            pending_scopes += sum(pending(decision) for decision in decisions.values())

    checkpoint = conn.execute(
        "SELECT c.unchecked, h.plan_json FROM checkpoints AS c "
        "LEFT JOIN history AS e ON c.project_id = e.project_id AND c.id = e.entity_id "
        "AND e.event_type = 'checkpoint_saved' "
        "LEFT JOIN handoff_runs AS h ON e.project_id = h.project_id AND e.request_id = h.checkpoint_request_id "
        "WHERE c.project_id = ? ORDER BY c.created_version DESC, c.created_at DESC, c.id DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    plan = json.loads(checkpoint["plan_json"]) if checkpoint and checkpoint["plan_json"] else {}
    staged = sum(file["staged"] for file in files)
    return {
        "project": project,
        "counts": {
            "assets": len(files) - staged, "staged_assets": staged, "blobs": len(blobs),
            "records": count("record_versions", "is_current = 1"),
            "record_revisions": count("record_versions"),
            "methods": count("record_methods"),
            "method_history": count("history", "event_type IN ('method_saved', 'method_withdrawn')"),
            "checkpoints": count("checkpoints"), "history": count("history"),
            "request_receipts": count("request_log"), "handoffs": count("handoff_runs"),
            "scope_decisions": scope_count, "delivery_impacts": count("delivery_impacts"),
            "review_results": count("delivery_review_results"),
        },
        "blob_bytes": sum(blobs.values()),
        "files": files,
        "pending": {
            "records": count(
                "record_versions", "is_current = 1 AND (kind IN ('open', 'draft') OR (kind = 'trial' AND revisit != ''))",
            ),
            "scope_decisions": pending_scopes,
            "delivery_reviews": count("delivery_impacts AS i", f"""
                NOT ({Store._SUPERSEDED}) AND coalesce((
                    SELECT result FROM delivery_review_results AS r
                    WHERE (r.project_id, r.impact_id, r.record_revision) = (i.project_id, i.id, i.required_revision)
                    ORDER BY r.created_version DESC LIMIT 1
                ), 'unchecked') != 'passed'
            """),
            "handoffs": count("handoff_runs AS h", """
                NOT EXISTS (SELECT 1 FROM request_log AS r
                    WHERE (r.project_id, r.request_id) = (h.project_id, h.checkpoint_request_id) AND r.status = 200)
            """),
            "checkpoint_unchecked": checkpoint["unchecked"] if checkpoint else "",
            "items": plan.get("pending_items", []),
        },
        "scope": {
            "other_projects": False, "worktree_files": False,
            "cross_project_method_references": count(
                "history", "event_type IN ('method_reused', 'method_reuse_conflict_proposal')",
            ),
        },
    }


def project_export_preview(source_vault, project_id) -> dict:
    """Describe the selected project's scope using the committed snapshot's metadata."""
    folder, _, _, marker = _resolve_vault(source_vault)
    project_id = Store._project_id(project_id)
    with _snapshot(folder, marker, project_id) as (conn, project, version, tables):
        key = _snapshot_key(conn, project, version, tables, folder, marker)
        blobs, files = _asset_manifest(conn, project_id, tables)
        captures = _capture_manifest(conn, project_id, tables, blobs)
        if version >= 3:
            preview = _prepare_preview(conn, project, blobs, files)
        else:
            # Reconstruct legacy delivery positions from metadata only. The
            # source database and its schema remain read-only.
            with closing(sqlite3.connect(":memory:")) as migrated:
                migrated.row_factory = sqlite3.Row
                Store._ensure_schema(migrated, ":memory:")
                _copy_project_rows(conn, migrated, project_id, tables, version)
                preview = _prepare_preview(migrated, project, blobs, files)
        return {
            **preview, "snapshot": key,
            "capture": {"count": len(captures), "events": captures, "includes_global": False,
                        "includes_other_projects": False, "queued_on_copy": "inbox"},
        }


def _copy_database(source, target, project_id, version, tables, database):
    Store._ensure_schema(target, database)
    if "project_policies" in tables or "core_proposals" in tables:
        from veda_core import ensure_core_schema

        ensure_core_schema(target)
    target.execute("PRAGMA foreign_keys = ON")
    blobs, _ = _asset_manifest(source, project_id, tables)
    _capture_manifest(source, project_id, tables, blobs)
    with target:
        for digest, expected_size in blobs.items():
            row = source.execute("SELECT sha256, size, content FROM blobs WHERE sha256 = ?", (digest,)).fetchone()
            if row is None or row["size"] != expected_size:
                raise VaultError(f"项目固定原件缺失或大小不符：{digest}。")
            target.execute("INSERT INTO blobs(sha256, size, content) VALUES (?, ?, ?)", row)
        _copy_project_rows(source, target, project_id, tables, version)
        Store._fts_rebuild(target)


def export_project(source_vault, project_id, destination, program_root, *, expected_snapshot=None) -> Path:
    """Write a portable one-project copy with its own vault ID to a new folder."""
    folder, _, _, marker = _resolve_vault(source_vault)
    project_id = Store._project_id(project_id)

    def write_database(database):
        fd = os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.close(fd)
            with _snapshot(folder, marker, project_id) as (conn, project, version, tables):
                if expected_snapshot is not None and expected_snapshot != _snapshot_key(
                    conn, project, version, tables, folder, marker,
                ):
                    raise StoreError("项目已变更，请重新预览分享范围。", 409)
                with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as target:
                    _copy_database(conn, target, project_id, version, tables, database)
            _check_database(database, full=True)
        except BaseException:
            for file in (*_sidecars(database), database):
                file.unlink(missing_ok=True)
            raise

    return _export_vault_folder(folder, destination, program_root, write_database)


def _read_vault_projects(vault_path, project_id=None):
    folder, _, _, marker = _resolve_vault(vault_path)
    database = folder / DATABASE_NAME
    try:
        with closing(_open_source(database)) as conn:
            conn.execute("BEGIN")
            _check_schema(conn)
            _check_identity(conn, marker["vault_id"])
            conn.row_factory = sqlite3.Row
            schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if project_id is not None:
                rows = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM projects ORDER BY created_at, id").fetchall()
            projects = {}
            for row in rows:
                pid = row["id"]
                if "record_scope_decisions" in tables and "record_effective_dates" in tables:
                    rec_rows = conn.execute(
                        Store._RECORD_SELECT + " WHERE r.project_id = ? AND r.is_current = 1 ORDER BY r.created_at, r.id",
                        (pid,),
                    ).fetchall()
                elif "record_scope_decisions" in tables:
                    rec_rows = conn.execute(
                        "SELECT r.*, s.decisions_json AS scope_decisions_json, NULL AS effective_from "
                        "FROM record_versions AS r LEFT JOIN record_scope_decisions AS s "
                        "ON (s.project_id, s.record_id, s.record_revision) = (r.project_id, r.id, r.revision) "
                        "WHERE r.project_id = ? AND r.is_current = 1 ORDER BY r.created_at, r.id",
                        (pid,),
                    ).fetchall()
                else:
                    rec_rows = conn.execute(
                        "SELECT *, NULL AS scope_decisions_json, NULL AS effective_from FROM record_versions "
                        "WHERE project_id = ? AND is_current = 1 ORDER BY created_at, id",
                        (pid,),
                    ).fetchall()
                records = {rec["id"]: Store._record_from_row(rec) for rec in rec_rows}
                methods = {}
                if "record_methods" in tables:
                    methods = {
                        mrow["record_id"]: Store._method_from_row(mrow)
                        for mrow in conn.execute("SELECT * FROM record_methods WHERE project_id = ?", (pid,))
                    }
                assets = {
                    arow["id"]: Store._asset_from_row(arow)
                    for arow in conn.execute("SELECT * FROM assets WHERE project_id = ? ORDER BY created_at, id", (pid,))
                }
                cp_row = conn.execute(
                    "SELECT * FROM checkpoints WHERE project_id = ? "
                    "ORDER BY created_version DESC, created_at DESC, id DESC LIMIT 1",
                    (pid,),
                ).fetchone()
                checkpoint = Store._checkpoint_from_row(cp_row) if cp_row is not None else None
                impacts = {}
                if "delivery_impacts" in tables and "delivery_review_results" in tables:
                    impact_rows = conn.execute(
                        f"SELECT i.*, a.name AS asset_name, a.sha256 AS asset_sha256, ({Store._SUPERSEDED}) AS superseded "
                        "FROM delivery_impacts AS i JOIN assets AS a ON (a.project_id, a.id) = (i.project_id, i.asset_id) "
                        "WHERE i.project_id = ? ORDER BY i.created_version, i.id",
                        (pid,),
                    ).fetchall()
                    for irow in impact_rows:
                        if irow["superseded"]:
                            continue
                        latest = conn.execute(
                            "SELECT result, reviewer, conclusion FROM delivery_review_results "
                            "WHERE project_id = ? AND impact_id = ? AND record_revision = ? "
                            "ORDER BY created_version DESC LIMIT 1",
                            (pid, irow["id"], irow["required_revision"]),
                        ).fetchone()
                        impacts[irow["id"]] = {
                            "id": irow["id"],
                            "asset_id": irow["asset_id"],
                            "asset_name": irow["asset_name"],
                            "record_id": irow["record_id"],
                            "required_revision": irow["required_revision"],
                            "location": {"kind": irow["location_kind"], "value": irow["location_value"]},
                            "scope_key": irow["scope_key"] or None,
                            "status": "unchecked" if latest is None else latest["result"],
                        }
                projects[pid] = {
                    "project": {k: row[k] for k in ("id", "name", "goal", "version")},
                    "records": records,
                    "methods": methods,
                    "assets": assets,
                    "checkpoint": checkpoint,
                    "impacts": impacts,
                }
            return {
                "path": str(folder),
                "vault_id": marker["vault_id"],
                "vault_location": vault_location_key(folder),
                "schema_version": schema_version,
                "projects": projects,
            }
    except sqlite3.DatabaseError as error:
        raise VaultError(f"无法只读打开 Veda 数据库：{database}。") from error


def _record_brief(record):
    return {
        "id": record["id"],
        "title": record["title"],
        "revision": record["revision"],
        "kind": record["kind"],
        "confirmation": record["confirmation"],
    }


def _asset_brief(asset):
    return {
        "id": asset["id"],
        "name": asset["name"],
        "sha256": asset["sha256"],
        "size": asset["size"],
        "created_version": asset["created_version"],
    }


def diff_vaults(left_vault, right_vault, *, project_id=None) -> dict:
    """Compare two Veda vaults read-only to assist manual reconciliation after divergence."""
    if project_id is not None:
        project_id = Store._project_id(project_id)
    left = _read_vault_projects(left_vault, project_id=project_id)
    right = _read_vault_projects(right_vault, project_id=project_id)
    if project_id is not None and project_id not in left["projects"] and project_id not in right["projects"]:
        raise StoreError("两个库中均未找到指定项目", 404)

    left_ids = set(left["projects"])
    right_ids = set(right["projects"])
    left_only = [left["projects"][pid]["project"] for pid in sorted(left_ids - right_ids)]
    right_only = [right["projects"][pid]["project"] for pid in sorted(right_ids - left_ids)]

    shared = []
    for pid in sorted(left_ids & right_ids):
        lp = left["projects"][pid]
        rp = right["projects"][pid]

        lrecs, rrecs = lp["records"], rp["records"]
        rec_left = [_record_brief(lrecs[rid]) for rid in sorted(lrecs.keys() - rrecs.keys())]
        rec_right = [_record_brief(rrecs[rid]) for rid in sorted(rrecs.keys() - lrecs.keys())]
        rec_changed = []
        for rid in sorted(lrecs.keys() & rrecs.keys()):
            changes, scope_changes = Store._decision_changes(lrecs[rid], rrecs[rid])
            if changes or scope_changes or lrecs[rid]["revision"] != rrecs[rid]["revision"]:
                rec_changed.append({
                    "id": rid,
                    "title": rrecs[rid]["title"] or lrecs[rid]["title"],
                    "left_revision": lrecs[rid]["revision"],
                    "right_revision": rrecs[rid]["revision"],
                    "changed_fields": sorted(changes),
                    "scope_changes": sorted(scope_changes),
                })

        lmeth, rmeth = lp["methods"], rp["methods"]
        meth_left = [{"record_id": rid, "title": lmeth[rid]["title"], "version": lmeth[rid]["version"]}
                     for rid in sorted(lmeth.keys() - rmeth.keys())]
        meth_right = [{"record_id": rid, "title": rmeth[rid]["title"], "version": rmeth[rid]["version"]}
                      for rid in sorted(rmeth.keys() - lmeth.keys())]
        meth_changed = [
            {
                "record_id": rid,
                "left_title": lmeth[rid]["title"],
                "right_title": rmeth[rid]["title"],
                "left_version": lmeth[rid]["version"],
                "right_version": rmeth[rid]["version"],
            }
            for rid in sorted(lmeth.keys() & rmeth.keys())
            if lmeth[rid] != rmeth[rid]
        ]

        lass, rass = lp["assets"], rp["assets"]
        ass_left = [_asset_brief(lass[aid]) for aid in sorted(lass.keys() - rass.keys())]
        ass_right = [_asset_brief(rass[aid]) for aid in sorted(rass.keys() - lass.keys())]
        ass_changed = [
            {
                "id": aid,
                "name": rass[aid]["name"],
                "left_sha256": lass[aid]["sha256"],
                "right_sha256": rass[aid]["sha256"],
                "left_needs_review": lass[aid]["needs_review"],
                "right_needs_review": rass[aid]["needs_review"],
            }
            for aid in sorted(lass.keys() & rass.keys())
            if lass[aid]["sha256"] != rass[aid]["sha256"]
            or lass[aid]["needs_review"] != rass[aid]["needs_review"]
            or lass[aid]["name"] != rass[aid]["name"]
        ]

        lcp, rcp = lp["checkpoint"], rp["checkpoint"]
        cp_same = lcp == rcp
        cp_diff = {
            "same": cp_same,
            "left_id": lcp["id"] if lcp else None,
            "right_id": rcp["id"] if rcp else None,
            "left_version": lcp["version"] if lcp else None,
            "right_version": rcp["version"] if rcp else None,
            "left_next_step": lcp["next_step"] if lcp else "",
            "right_next_step": rcp["next_step"] if rcp else "",
        }

        limp, rimp = lp["impacts"], rp["impacts"]
        imp_left = len(limp.keys() - rimp.keys())
        imp_right = len(rimp.keys() - limp.keys())
        imp_changed = [
            {
                "impact_id": iid,
                "asset_name": rimp[iid]["asset_name"],
                "location": rimp[iid]["location"],
                "left_status": limp[iid]["status"],
                "right_status": rimp[iid]["status"],
                "left_required_revision": limp[iid]["required_revision"],
                "right_required_revision": rimp[iid]["required_revision"],
            }
            for iid in sorted(limp.keys() & rimp.keys())
            if limp[iid]["status"] != rimp[iid]["status"]
            or limp[iid]["required_revision"] != rimp[iid]["required_revision"]
        ]

        meta_changed = (
            lp["project"]["name"] != rp["project"]["name"]
            or lp["project"]["goal"] != rp["project"]["goal"]
            or lp["project"]["version"] != rp["project"]["version"]
        )
        identical = not (
            meta_changed or rec_left or rec_right or rec_changed
            or meth_left or meth_right or meth_changed
            or ass_left or ass_right or ass_changed
            or not cp_same or imp_left or imp_right or imp_changed
        )
        shared.append({
            "id": pid,
            "left_name": lp["project"]["name"],
            "right_name": rp["project"]["name"],
            "left_version": lp["project"]["version"],
            "right_version": rp["project"]["version"],
            "identical": identical,
            "records": {"left_only": rec_left, "right_only": rec_right, "changed": rec_changed},
            "methods": {"left_only": meth_left, "right_only": meth_right, "changed": meth_changed},
            "assets": {"left_only": ass_left, "right_only": ass_right, "changed": ass_changed},
            "checkpoint": cp_diff,
            "delivery_impacts": {
                "left_only_count": imp_left,
                "right_only_count": imp_right,
                "changed": imp_changed,
            },
        })

    has_differences = bool(left_only or right_only or any(not item["identical"] for item in shared))
    return {
        "left": {k: left[k] for k in ("path", "vault_id", "vault_location", "schema_version")},
        "right": {k: right[k] for k in ("path", "vault_id", "vault_location", "schema_version")},
        "same_vault_id": left["vault_id"] is not None and left["vault_id"] == right["vault_id"],
        "same_location": left["vault_location"] == right["vault_location"],
        "has_differences": has_differences,
        "left_only_projects": left_only,
        "right_only_projects": right_only,
        "shared_projects": shared,
    }


def format_vault_diff(report: dict) -> str:
    """Render a concise Chinese diff summary for human review."""
    lines = [
        "Veda 库只读对比",
        f"左侧  {report['left']['path']}  (vault_id={report['left']['vault_id'] or '未登记'})",
        f"右侧  {report['right']['path']}  (vault_id={report['right']['vault_id'] or '未登记'})",
    ]
    if report["same_vault_id"]:
        lines.append("库身份：同源副本（共享同一 vault_id）")
    else:
        lines.append("库身份：独立库（vault_id 不同）")
    if not report["has_differences"]:
        lines.append("结论：两个库在对比范围内没有差异。")
        return "\n".join(lines) + "\n"

    if report["left_only_projects"]:
        lines.append("\n仅左侧存在的项目：")
        for p in report["left_only_projects"]:
            lines.append(f"  - {p['name']} ({p['id']}, v{p['version']})")
    if report["right_only_projects"]:
        lines.append("\n仅右侧存在的项目：")
        for p in report["right_only_projects"]:
            lines.append(f"  - {p['name']} ({p['id']}, v{p['version']})")

    for item in report["shared_projects"]:
        status = "一致" if item["identical"] else "存在差异"
        lines.append(
            f"\n项目：{item['left_name']} ({item['id']}) · 左侧 v{item['left_version']} / 右侧 v{item['right_version']} · {status}"
        )
        if item["identical"]:
            continue
        recs = item["records"]
        for r in recs["left_only"]:
            lines.append(f"  [仅左·判断] {r['title']} (r{r['revision']}, {r['kind']}/{r['confirmation']})")
        for r in recs["right_only"]:
            lines.append(f"  [仅右·判断] {r['title']} (r{r['revision']}, {r['kind']}/{r['confirmation']})")
        for r in recs["changed"]:
            fields = "、".join([*r["changed_fields"], *(f"分项:{k}" for k in r["scope_changes"])]) or "修订号变化"
            lines.append(f"  [差异·判断] {r['title']} (左 r{r['left_revision']} / 右 r{r['right_revision']} · {fields})")
        meth = item["methods"]
        for m in meth["left_only"]:
            lines.append(f"  [仅左·方法] {m['title']} (v{m['version']})")
        for m in meth["right_only"]:
            lines.append(f"  [仅右·方法] {m['title']} (v{m['version']})")
        for m in meth["changed"]:
            lines.append(f"  [差异·方法] {m['left_title']} → {m['right_title']} (左 v{m['left_version']} / 右 v{m['right_version']})")
        assets = item["assets"]
        for a in assets["left_only"]:
            lines.append(f"  [仅左·原件] 《{a['name']}》 v{a['created_version']} ({a['sha256'][:12]})")
        for a in assets["right_only"]:
            lines.append(f"  [仅右·原件] 《{a['name']}》 v{a['created_version']} ({a['sha256'][:12]})")
        for a in assets["changed"]:
            lines.append(f"  [差异·原件] 《{a['name']}》 待核状态 左={a['left_needs_review']} / 右={a['right_needs_review']}")
        cp = item["checkpoint"]
        if not cp["same"]:
            lines.append(
                f"  [差异·停点] 左 v{cp['left_version']}「{cp['left_next_step'][:40]}」 / 右 v{cp['right_version']}「{cp['right_next_step'][:40]}」"
            )
        imp = item["delivery_impacts"]
        if imp["left_only_count"] or imp["right_only_count"]:
            lines.append(f"  [差异·复核位置] 仅左 {imp['left_only_count']} 处，仅右 {imp['right_only_count']} 处")
        for c in imp["changed"]:
            place = c["location"]["value"] or c["location"]["kind"]
            lines.append(f"  [差异·复核状态] 《{c['asset_name']}》{place}：左 {c['left_status']} / 右 {c['right_status']}")
    return "\n".join(lines) + "\n"
