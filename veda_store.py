"""Small, local-first SQLite store for Veda.

The store deliberately keeps the durable model boring: one SQLite database,
one transaction per public operation, and no network or background process.
The database contains both the project ledger and immutable snapshot bytes;
use SQLite's ``Connection.backup`` API for a consistent live full backup rather
than copying the database file while it is open.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional
from unicodedata import normalize

from veda_auth import ensure_auth_schema, principal
from veda_evidence import asset_replacements, check_fields, expose_record_evidence, validate_recheck, valid_check_result
from veda_handoff import HandoffMixin
from veda_reviews import ReviewMixin
from veda_vault import DATABASE_NAME, SCHEMA_VERSION, VaultError, _resolve_vault


class StoreError(Exception):
    """A user-facing store error with an HTTP-like status code."""

    def __init__(self, message: str, status: int = 400):
        self.status = int(status)
        super().__init__(message)


def business_date(as_of: str | None = None) -> str:
    """Resolve an explicit business day, or use the service's local calendar."""
    if as_of is None:
        return date.today().isoformat()
    if not isinstance(as_of, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of.strip()):
        raise StoreError("as_of 需为 YYYY-MM-DD 业务日期格式。")
    try:
        return date.fromisoformat(as_of.strip()).isoformat()
    except ValueError as error:
        raise StoreError("as_of 不是有效的日历日期。") from error


class Store(HandoffMixin, ReviewMixin):
    """Persist project records, evidence snapshots, methods and hand-off checkpoints.

    The default selection is shared with the browser and MCP launcher.
    Direct Python callers can still pass an unmarked directory to create a
    store. Set ``create=False`` to require an existing database.
    """

    _TEXT_LIMIT = 2_000_000
    _NAME_LIMIT = 512
    _LOCATION_LIMIT = 4_096
    _ID_LIMIT = 256
    # A local snapshot should remain practical to back up and restore.  The
    # original bytes are still kept in SQLite, but one asset cannot consume an
    # unbounded amount of the user's disk.
    _MAX_BLOB = 16 * 1024 * 1024
    _SCHEMA_VERSION = SCHEMA_VERSION

    _RECORD_FIELDS = (
        "id",
        "revision",
        "title",
        "body",
        "kind",
        "scope",
        "source_type",
        "source",
        "quote",
        "reason",
        "alternative",
        "counterevidence",
        "revisit",
        "confirmation",
        "source_asset_id",
        "scope_decisions",
        "effective_from",
        "verification_check",
        "check_result",
    )
    # ``revision`` is accepted on input so callers can pass a record returned
    # by ``context`` back to ``save_record``.  The store ignores its value and
    # assigns the next revision inside the write transaction.
    _RECORD_INPUT_FIELDS = set(_RECORD_FIELDS) | {
        "memory_type", "source_event_id", "sensitivity", "disputed_by", "outcome_refs",
        "evidence_stale", "stale_evidence", "foundation_ref",
    }
    _KINDS = {"note", "trial", "draft", "adopted", "rejected", "open"}
    _SOURCE_TYPES = {"user_direct", "user_reported", "original", "inferred"}
    _CONFIRMATIONS = {"none", "reported", "original"}
    _METHOD_FIELDS = ("title", "steps", "applies_when", "recheck")
    _FTS_TABLE = "record_fts"
    _FTS_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)+|[a-z0-9]+|[\u3400-\u9fff]+")
    _FTS_FIELD_LIMIT = 12_000
    _FTS_SCHEMA = """
    CREATE VIRTUAL TABLE IF NOT EXISTS record_fts USING fts5(
        project_id UNINDEXED,
        record_id UNINDEXED,
        title,
        scope,
        body,
        details,
        method,
        assets,
        tokenize = "unicode61 tokenchars '.'"
    );
    """

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        goal TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS blobs (
        sha256 TEXT PRIMARY KEY,
        size INTEGER NOT NULL CHECK (size >= 0),
        content BLOB NOT NULL
    );

    CREATE TABLE IF NOT EXISTS record_versions (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        source_type TEXT NOT NULL,
        source TEXT NOT NULL,
        quote TEXT NOT NULL,
        reason TEXT NOT NULL,
        alternative TEXT NOT NULL,
        counterevidence TEXT NOT NULL,
        revisit TEXT NOT NULL,
        confirmation TEXT NOT NULL,
        source_asset_id TEXT,
        created_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
        PRIMARY KEY (project_id, id, revision),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE UNIQUE INDEX IF NOT EXISTS one_current_record
        ON record_versions(project_id, id) WHERE is_current = 1;
    CREATE INDEX IF NOT EXISTS record_current_by_project
        ON record_versions(project_id, is_current, created_at);

    CREATE TABLE IF NOT EXISTS record_methods (
        project_id TEXT NOT NULL,
        record_id TEXT NOT NULL,
        record_revision INTEGER NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        title TEXT NOT NULL,
        steps TEXT NOT NULL,
        applies_when TEXT NOT NULL,
        recheck TEXT NOT NULL,
        PRIMARY KEY (project_id, record_id),
        FOREIGN KEY (project_id, record_id, record_revision)
            REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS assets (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        name TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size INTEGER NOT NULL CHECK (size > 0),
        location TEXT NOT NULL,
        record_refs_json TEXT NOT NULL,
        needs_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0, 1)),
        created_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, id),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
        FOREIGN KEY (sha256) REFERENCES blobs(sha256)
    );
    CREATE INDEX IF NOT EXISTS assets_by_project
        ON assets(project_id, created_at);

    CREATE TABLE IF NOT EXISTS checkpoints (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        done TEXT NOT NULL,
        next_step TEXT NOT NULL,
        checked TEXT NOT NULL,
        unchecked TEXT NOT NULL,
        asset_ids_json TEXT NOT NULL,
        record_refs_json TEXT NOT NULL,
        created_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, id),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS checkpoints_latest
        ON checkpoints(project_id, created_version DESC, created_at DESC);

    CREATE TABLE IF NOT EXISTS history (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        entity_id TEXT,
        summary TEXT NOT NULL,
        before_json TEXT,
        after_json TEXT,
        request_id TEXT,
        details_json TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS history_by_project
        ON history(project_id, event_id);

    CREATE TABLE IF NOT EXISTS request_log (
        project_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        status INTEGER NOT NULL,
        response_json TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, request_id),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    """

    def __init__(self, data_dir: Optional[os.PathLike[str] | str] = None, *, create: bool = True):
        self.vault_path, self.data_dir, require_database, self.vault_metadata = _resolve_vault(
            data_dir, allow_explicit_creation=create,
        )
        require_database = require_database or not create
        self.db_path = self.data_dir / DATABASE_NAME
        database = self.vault_path / DATABASE_NAME
        if not require_database:
            self.vault_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not database.exists():
            # Do not leave a newly prepared data directory world-readable when
            # first initialized, without touching permissions on every read.
            try:
                self.vault_path.chmod(0o700)
            except OSError:
                pass
        if database.is_symlink():
            raise VaultError(f"Veda 数据库需要是库文件夹内的普通文件：{self.db_path}。")
        uri = database.as_uri()
        create_database = not require_database and not database.exists()
        self._db_uri = uri + ("?mode=rwc" if create_database else "?mode=rw")
        try:
            with closing(self._connect()) as conn:
                self._ensure_schema(conn, self.db_path)
                self._ensure_aux_tables(conn)
                from veda_capture import upgrade_capture_sources

                upgrade_capture_sources(conn)
                self._ensure_fts_index(conn)
        except sqlite3.DatabaseError as error:
            raise VaultError(f"无法打开 Veda 数据库：{self.db_path}。") from error
        self._db_uri = uri + "?mode=rw"
        try:
            database.chmod(0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Public project and read methods
    # ------------------------------------------------------------------

    def projects(self) -> list[dict[str, Any]]:
        """Return the small project picker view."""

        with self._read_transaction() as conn:
            scope = principal().allowed_projects
            query = "SELECT id, name, version FROM projects"
            if not principal().unrestricted:
                query += " WHERE id IN (SELECT value FROM json_each(?))"
            params = () if principal().unrestricted else (self._json(sorted(scope)),)
            rows = conn.execute(query + " ORDER BY created_at, id", params).fetchall()
            return [
                {"id": row["id"], "name": row["name"], "version": row["version"]}
                for row in rows
            ]

    def create_project(
        self, name: str, goal: str = "", request_id: Optional[str] = None
    ) -> dict[str, Any]:
        name = self._text(name, "name", self._NAME_LIMIT, allow_empty=False)
        goal = self._text(goal, "goal", self._TEXT_LIMIT)
        if request_id is not None:
            request_id = self._request_id(request_id)
        project_id = uuid.uuid4().hex
        now = self._now()
        project = {
            "id": project_id,
            "name": name,
            "goal": goal,
            "version": 1,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if request_id is not None:
                earlier = conn.execute(
                    "SELECT after_json FROM history WHERE event_type = 'project_created' AND request_id = ?",
                    (request_id,),
                ).fetchone()
                if earlier is not None:
                    receipt = json.loads(earlier["after_json"])
                    if receipt["name"] != name or receipt["goal"] != goal:
                        raise StoreError("同一建项请求编号已用于不同的项目内容。", 409)
                    conn.rollback()
                    return receipt
            conn.execute(
                "INSERT INTO projects(id, name, goal, version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, name, goal, 1, now, now),
            )
            self._insert_history(
                conn,
                project_id,
                1,
                "project_created",
                project_id,
                "创建项目",
                None,
                project,
                request_id,
                {},
            )
            conn.commit()
            return dict(project)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def context(self, project_id: str, include_history: bool = True, *,
                include_business: bool = False, as_of: str | None = None) -> dict[str, Any]:
        project_id = self._project_id(project_id)
        if not isinstance(include_history, bool):
            raise StoreError("include_history 必须是布尔值")
        with self._read_transaction() as conn:
            context = self._project_material(conn, project_id)
            if include_business or as_of is not None:
                day = business_date(as_of)
                context["as_of"] = day
                context["business_records"] = self._business_records(conn, project_id, day, context["records"])
            history_rows = []
            if include_history:
                history_rows = conn.execute(
                    "SELECT * FROM history WHERE project_id = ? ORDER BY event_id",
                    (project_id,),
                ).fetchall()
            context["checkpoint"] = self._latest_checkpoint(conn, project_id)
            context["handoffs"] = self._list_handoffs(conn, project_id)
            context["history"] = [self._history_from_row(row) for row in history_rows]
            return context

    def knowledge(self, project_id: str) -> dict[str, Any]:
        """Return current records, associated assets and explicitly saved methods."""

        return self._knowledge_snapshot(project_id, include_checkpoint=False)

    def task_snapshot(self, project_id: str, *, as_of: str | None = None,
                      portable_history: bool = False) -> dict[str, Any]:
        """Read knowledge and the latest checkpoint in the same transaction."""

        return self._knowledge_snapshot(project_id, include_checkpoint=True, as_of=as_of,
                                        portable_history=portable_history)

    def _knowledge_snapshot(self, project_id: str, *, include_checkpoint: bool,
                            as_of: str | None = None, portable_history: bool = False) -> dict[str, Any]:
        project_id = self._project_id(project_id)
        with self._read_transaction() as conn:
            material = self._project_material(conn, project_id)
            day = business_date(as_of) if include_checkpoint else None
            business_records = self._business_records(conn, project_id, day, material["records"]) if day else []
            methods = {
                row["record_id"]: self._method_from_row(row)
                for row in conn.execute(
                    "SELECT * FROM record_methods WHERE project_id = ?", (project_id,)
                )
            }
            replacements = asset_replacements(conn, project_id)
            for record_id, method in methods.items():
                row = self._record_revision_row(conn, project_id, record_id, method["record_revision"])
                if row is not None:
                    evidence = expose_record_evidence(conn, project_id, self._record_from_row(row), replacements)
                    if evidence.get("evidence_stale"):
                        method.update(evidence_stale=True, stale_evidence=evidence["stale_evidence"])
            related_record_ids = defaultdict(set)
            for record in (*material["records"], *business_records):
                if record["source_asset_id"] is not None:
                    related_record_ids[record["source_asset_id"]].add(record["id"])
                for decision in record.get("scope_decisions", {}).values():
                    if decision["source_asset_id"] is not None:
                        related_record_ids[decision["source_asset_id"]].add(record["id"])
            for impact in self._impact_rows(conn, project_id):
                related_record_ids[impact["asset_id"]].add(impact["record_id"])
            assets_by_record = defaultdict(list)
            for asset in material["assets"]:
                record_ids = {ref["id"] for ref in asset["record_refs"]}
                record_ids.update(related_record_ids.get(asset["id"], ()))
                for record_id in record_ids:
                    assets_by_record[record_id].append(asset)

            def item_for(record):
                method = methods.get(record["id"])
                return {
                    "record": record,
                    "assets": assets_by_record[record["id"]],
                    "method": method,
                    "method_current": method is not None and method["record_revision"] == record["revision"]
                    and "latest_revision" not in record and not method.get("evidence_stale"),
                }

            items = [item_for(record) for record in material["records"]]
            snapshot = {"project": material["project"], "items": items}
            if include_checkpoint:
                snapshot["business_as_of"] = day
                snapshot["business_items"] = [item_for(record) for record in business_records]
                if portable_history:
                    snapshot["portable_records"] = self._portable_records(conn, project_id, day, business_records, replacements)
                checkpoint = self._latest_checkpoint(conn, project_id)
                asset_ids = checkpoint["asset_ids"] if checkpoint is not None else []
                assets = {asset["id"]: asset for asset in material["assets"]}
                snapshot["assets"] = material["assets"]
                snapshot["checkpoint"] = checkpoint
                snapshot["checkpoint_assets"] = [
                    assets[asset_id] for asset_id in asset_ids if asset_id in assets
                ]
                if checkpoint is not None:
                    if "handoff" not in checkpoint:
                        formal = self._latest_checkpoint(conn, project_id, formal=True)
                        if formal is not None:
                            snapshot["formal_handoff_checkpoint"] = formal
                    snapshot["checkpoint_records"] = [
                        self._record_from_row(row)
                        for ref in checkpoint["record_refs"]
                        if (row := self._record_revision_row(conn, project_id, ref["id"], ref["revision"])) is not None
                    ]
                impacts = self._delivery_impacts(conn, project_id)
                if impacts:
                    snapshot["delivery_impacts"] = impacts
            return snapshot

    def asset(self, project_id: str, asset_id: str) -> tuple[dict[str, Any], bytes]:
        project_id = self._project_id(project_id)
        asset_id = self._entity_id(asset_id, "asset_id")
        with self._read_transaction() as conn:
            row = self._asset_row(conn, project_id, asset_id)
            blob = conn.execute(
                "SELECT content FROM blobs WHERE sha256 = ?", (row["sha256"],)
            ).fetchone()
            if blob is None:
                # A missing blob indicates a damaged local database rather than
                # a user-level not-found condition.
                raise StoreError("快照字节缺失，数据库可能已损坏", 500)
            return self._asset_from_row(row), bytes(blob["content"])

    def asset_slice(
        self, project_id: str, asset_id: str, offset: int, limit: int,
    ) -> tuple[dict[str, Any], bytes]:
        """Read one byte range and its immutable asset metadata in the same transaction."""

        project_id = self._project_id(project_id)
        asset_id = self._entity_id(asset_id, "asset_id")
        if type(offset) is not int or offset < 0:
            raise StoreError("offset 必须是非负整数")
        if type(limit) is not int or not 1 <= limit <= self._MAX_BLOB:
            raise StoreError(f"limit 必须是 1 到 {self._MAX_BLOB} 的整数")

        with self._read_transaction() as conn:
            row = self._asset_row(conn, project_id, asset_id)
            size = row["size"]
            if offset > size:
                raise StoreError("offset 超出了固定原件的字节范围", 416)
            blob = conn.execute(
                "SELECT rowid, length(content) AS size, typeof(content) AS storage_type "
                "FROM blobs WHERE sha256 = ?",
                (row["sha256"],),
            ).fetchone()
            if blob is None:
                raise StoreError("快照字节缺失，数据库可能已损坏", 500)
            if blob["size"] != size or blob["storage_type"] != "blob":
                raise StoreError("快照字节与登记不符", 500)

            length = min(limit, size - offset)
            if not length:
                content = b""
            elif hasattr(conn, "blobopen"):
                with conn.blobopen("blobs", "content", blob["rowid"], readonly=True) as stream:
                    stream.seek(offset)
                    content = stream.read(length)
            else:
                # SQLite returns only the slice to Python on versions without blobopen.
                content = conn.execute(
                    "SELECT substr(content, ?, ?) FROM blobs WHERE rowid = ?",
                    (offset + 1, length, blob["rowid"]),
                ).fetchone()[0]
            return self._asset_from_row(row), content

    def _asset_row(self, conn: sqlite3.Connection, project_id: str, asset_id: str) -> sqlite3.Row:
        if self._project_row(conn, project_id) is None:
            raise StoreError("项目不存在", 404)
        row = conn.execute(
            "SELECT * FROM assets WHERE project_id = ? AND id = ?",
            (project_id, asset_id),
        ).fetchone()
        if row is None:
            raise StoreError("快照不存在", 404)
        return row

    # ------------------------------------------------------------------
    # Public writes
    # ------------------------------------------------------------------

    def save_record(
        self,
        project_id: str,
        expected_version: int,
        request_id: str,
        record: dict[str, Any],
    ) -> dict[str, Any]:
        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        if not isinstance(record, dict):
            raise StoreError("record 必须是对象")
        self._validate_record_keys(record)
        self._reject_agent_confirmation(record)
        payload_hash = self._payload_hash(
            {
                "op": "save_record",
                "project_id": project_id,
                "expected_version": expected_version,
                "record": record,
            }
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            action, value = self._change_setup(
                conn, project_id, expected_version, request_id, payload_hash
            )
            if action == "replay":
                conn.rollback()
                return value
            if action == "stale":
                project = value
                normalized = self._normalize_record(conn, project_id, record)
                current = self._current_record_row(conn, project_id, normalized["id"])
                self._validate_record_evidence(conn, project_id, normalized, self._record_from_row(current) if current else None)
                normalized["revision"] = (
                    int(current["revision"]) + 1 if current is not None else 1
                )
                message = self._stale_message(project["version"], expected_version)
                self._store_conflict(
                    conn,
                    project_id,
                    request_id,
                    payload_hash,
                    project["version"],
                    "record_conflict_proposal",
                    normalized["id"],
                    "保留过期版本的记录提议，现行记录未改变",
                    self._record_from_row(current) if current is not None else None,
                    normalized,
                    {"expected_version": expected_version, "current_version": project["version"]},
                    message,
                )
                conn.commit()
                raise StoreError(message, 409)

            project = value
            normalized = self._normalize_record(conn, project_id, record)
            current = self._current_record_row(conn, project_id, normalized["id"])
            before = self._record_from_row(current) if current is not None else None
            self._validate_record_evidence(conn, project_id, normalized, before)
            if current is None:
                revision = 1
                normalized["revision"] = revision
                before = None
                summary = f"新增记录：{normalized['title'] or normalized['id']}"
            else:
                revision = int(current["revision"]) + 1
                normalized["revision"] = revision
                conn.execute(
                    "UPDATE record_versions SET is_current = 0 "
                    "WHERE project_id = ? AND id = ? AND is_current = 1",
                    (project_id, normalized["id"]),
                )
                summary = f"修订记录：{normalized['title'] or normalized['id']}（第 {revision} 版）"

            new_version = self._bump_project(conn, project_id, project["version"])
            self._insert_record(conn, project_id, normalized, new_version)
            affected = self._invalidate_affected_deliveries(conn, project_id, before, normalized) if before else []
            self._fts_sync_record(conn, project_id, normalized["id"])
            response = dict(normalized)
            if "scope_decisions" in normalized:
                response["scope_decisions"] = {key: dict(scope) for key, scope in normalized["scope_decisions"].items()}
            expose_record_evidence(conn, project_id, response, asset_replacements(conn, project_id))
            response["version"] = new_version
            details = {"revision": revision}
            if affected:
                details["affected_impacts"] = affected
                response["affected_impacts"] = affected
            self._insert_history(
                conn,
                project_id,
                new_version,
                "record_saved",
                normalized["id"],
                summary,
                before,
                normalized,
                request_id,
                details,
            )
            self._store_request(
                conn,
                project_id,
                request_id,
                payload_hash,
                200,
                response,
                None,
            )
            conn.commit()
            return response
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def save_method(
        self,
        project_id: str,
        expected_version: int,
        request_id: str,
        record_id: str,
        record_revision: int,
        method: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        """Save a method based on one current record revision, or withdraw it with None."""

        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        record_id = self._entity_id(record_id, "record_id")
        record_revision = self._positive_version(record_revision, "record_revision")
        fields = self._normalize_method(method) if method is not None else None
        payload_hash = self._payload_hash({
            "op": "save_method",
            "project_id": project_id,
            "expected_version": expected_version,
            "record_id": record_id,
            "record_revision": record_revision,
            "method": fields,
        })

        with self._transaction(write=True) as conn:
            action, value = self._change_setup(
                conn, project_id, expected_version, request_id, payload_hash
            )
            if action == "replay":
                return value

            project = value
            record = self._current_record_row(conn, project_id, record_id)
            if record is None:
                raise StoreError("记录不存在", 404)
            previous = self._method_row(conn, project_id, record_id)
            before = self._method_from_row(previous) if previous is not None else None
            details = {"record_revision": record_revision, "withdraw": fields is None}
            if action == "stale" or record["revision"] != record_revision:
                message = (
                    self._stale_message(project["version"], expected_version)
                    if action == "stale"
                    else "业务记录已修订，请重新核对方法。"
                )
                self._store_conflict(
                    conn, project_id, request_id, payload_hash, project["version"],
                    "method_conflict_proposal", record_id, "保留待复核的方法变更提议",
                    before,
                    {"record_revision": record_revision, **fields} if fields is not None else None,
                    {
                        **details,
                        "expected_version": expected_version,
                        "current_version": project["version"],
                        "current_record_revision": record["revision"],
                    },
                    message,
                )
                conn.commit()
                raise StoreError(message, 409)

            if fields is None and previous is None:
                raise StoreError("没有可撤回的方法", 404)
            new_version = self._bump_project(conn, project_id, project["version"])
            if fields is None:
                conn.execute(
                    "DELETE FROM record_methods WHERE project_id = ? AND record_id = ?", (project_id, record_id)
                )
                event_type = "method_withdrawn"
                summary = "撤回提炼方法"
                after = None
            else:
                conn.execute(
                    "INSERT INTO record_methods(project_id, record_id, record_revision, version, "
                    "title, steps, applies_when, recheck) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(project_id, record_id) DO UPDATE SET "
                    "record_revision = excluded.record_revision, version = excluded.version, "
                    "title = excluded.title, steps = excluded.steps, "
                    "applies_when = excluded.applies_when, recheck = excluded.recheck",
                    (project_id, record_id, record_revision, new_version,
                     fields["title"], fields["steps"], fields["applies_when"], fields["recheck"]),
                )
                event_type = "method_saved"
                summary = "保存提炼方法"
                after = {**fields, "record_revision": record_revision, "version": new_version}

            response = {"id": record_id, "version": new_version, "record_revision": record_revision}
            self._fts_sync_record(conn, project_id, record_id)
            self._insert_history(
                conn, project_id, new_version, event_type, record_id, summary, before, after, request_id, details
            )
            self._store_request(conn, project_id, request_id, payload_hash, 200, response, None)
            return response

    def reuse_method(
        self,
        project_id: str,
        expected_version: int,
        request_id: str,
        source_project_id: str,
        source_record_id: str,
        source_revision: int,
        method_version: int,
        task: str,
    ) -> dict[str, Any]:
        """Apply the selected method to a target task as an unconfirmed candidate."""

        project_id = self._project_id(project_id)
        source_project_id = self._entity_id(source_project_id, "source_project_id")
        if source_project_id == project_id:
            raise StoreError("请选择另一个目标项目。")
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        source_record_id = self._entity_id(source_record_id, "source_record_id")
        source_revision = self._positive_version(source_revision, "source_revision")
        method_version = self._positive_version(method_version, "method_version")
        task = self._text(task, "task", self._TEXT_LIMIT, allow_empty=False)
        provenance = {
            "source_project_id": source_project_id,
            "source_record_id": source_record_id,
            "source_revision": source_revision,
            "method_version": method_version,
        }
        payload_hash = self._payload_hash({
            "op": "reuse_method",
            "project_id": project_id,
            "expected_version": expected_version,
            "task": task,
            **provenance,
        })

        with self._transaction(write=True) as conn:
            action, value = self._change_setup(
                conn, project_id, expected_version, request_id, payload_hash
            )
            if action == "replay":
                return value

            project = value
            # Verify the source under the same write lock as the target insert.
            record = self._current_record_row(conn, source_project_id, source_record_id)
            method = self._method_row(conn, source_project_id, source_record_id)
            message = None
            if action == "stale":
                message = self._stale_message(project["version"], expected_version)
            elif record is None:
                raise StoreError("来源记录不存在", 404)
            elif source_revision != record["revision"]:
                message = "来源业务记录已修订，请重新核对方法。"
            elif (
                method is None
                or method["version"] != method_version
                or method["record_revision"] != source_revision
            ):
                message = "来源提炼方法已变更或撤回，请重新读取。"
            elif expose_record_evidence(
                    conn, source_project_id, self._record_from_row(record), asset_replacements(conn, source_project_id),
            ).get("evidence_stale"):
                message = "来源方法的依据原件已更新，请先复核并更新方法。"

            if message is not None:
                self._store_conflict(
                    conn, project_id, request_id, payload_hash, project["version"],
                    "method_reuse_conflict_proposal", "method-reuse-proposal-" + uuid.uuid4().hex,
                    "保留待复核的方法复用提议", None, {"task": task},
                    {**provenance, "expected_version": expected_version, "current_version": project["version"]},
                    message,
                )
                conn.commit()
                raise StoreError(message, 409)

            candidate = self._normalize_record(conn, project_id, {
                "title": method["title"],
                "body": method["steps"],
                "scope": method["applies_when"],
                "revisit": method["recheck"],
                "reason": task,
                "kind": "draft",
                "source_type": "inferred",
                "confirmation": "none",
            })
            candidate["revision"] = 1
            new_version = self._bump_project(conn, project_id, project["version"])
            self._insert_record(conn, project_id, candidate, new_version)
            self._fts_sync_record(conn, project_id, candidate["id"])
            self._insert_history(
                conn, project_id, new_version, "method_reused", candidate["id"], "写入待复核的候选方法",
                None, candidate, request_id, provenance,
            )
            response = {"id": candidate["id"], "version": new_version}
            self._store_request(conn, project_id, request_id, payload_hash, 200, response, None)
            return response

    def save_asset(
        self,
        project_id: str,
        expected_version: int,
        request_id: str,
        name: str,
        content: bytes,
        record_ids: list[str],
        location: str = "",
        *,
        replaces_asset_id: str | None = None,
    ) -> dict[str, Any]:
        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        name = self._text(name, "name", self._NAME_LIMIT, allow_empty=False)
        content = self._content(content)
        location = self._text(location, "location", self._LOCATION_LIMIT)
        record_ids = self._id_list(record_ids, "record_ids")
        replacement = {}
        if replaces_asset_id is not None:
            replaces_asset_id = self._entity_id(replaces_asset_id, "replaces_asset_id")
            replacement["replaces_asset_id"] = replaces_asset_id
        digest = hashlib.sha256(content).hexdigest()
        payload_hash = self._payload_hash(
            {
                "op": "save_asset",
                "project_id": project_id,
                "expected_version": expected_version,
                "request_id": request_id,
                "name": name,
                "sha256": digest,
                "size": len(content),
                "record_ids": record_ids,
                "location": location,
                **replacement,
            }
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            action, value = self._change_setup(
                conn, project_id, expected_version, request_id, payload_hash
            )
            if action == "replay":
                conn.rollback()
                return value

            if replaces_asset_id is not None:
                previous_asset = self._asset_row(conn, project_id, replaces_asset_id)
                if replaces_asset_id in asset_replacements(conn, project_id):
                    raise StoreError("该原件已有替代版本，请选择最新版本继续修订。", 409)
                if previous_asset["sha256"] == digest:
                    raise StoreError("替代原件应包含与旧版不同的固定内容。", 409)
            refs = self._record_refs(conn, project_id, record_ids)
            if action == "stale":
                project = value
                proposal = {
                    "name": name,
                    "sha256": digest,
                    "size": len(content),
                    "location": location,
                    "record_refs": refs,
                    **replacement,
                }
                message = self._stale_message(project["version"], expected_version)
                conflict_id = "asset-proposal-" + uuid.uuid4().hex
                self._store_conflict(
                    conn,
                    project_id,
                    request_id,
                    payload_hash,
                    project["version"],
                    "asset_conflict_proposal",
                    conflict_id,
                    "保留过期版本的快照提议，现行资产未改变",
                    None,
                    proposal,
                    {"expected_version": expected_version, "current_version": project["version"]},
                    message,
                )
                conn.commit()
                raise StoreError(message, 409)

            project = value
            asset_id = uuid.uuid4().hex
            now = self._now()
            new_version = project["version"] + 1
            conn.execute(
                "INSERT OR IGNORE INTO blobs(sha256, size, content) VALUES (?, ?, ?)",
                (digest, len(content), sqlite3.Binary(content)),
            )
            existing_blob = conn.execute(
                "SELECT size, content FROM blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
            if existing_blob is None or int(existing_blob["size"]) != len(content):
                raise StoreError("快照内容校验失败", 400)
            conn.execute(
                "INSERT INTO assets("
                "project_id, id, name, sha256, size, location, record_refs_json, "
                "needs_review, created_version, created_at, replaces_asset_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (
                    project_id,
                    asset_id,
                    name,
                    digest,
                    len(content),
                    location,
                    self._json(refs),
                    new_version,
                    now,
                    replaces_asset_id,
                ),
            )
            self._add_file_impacts(conn, project_id, asset_id, refs, new_version, now)
            for ref in refs:
                self._fts_sync_record(conn, project_id, ref["id"])
            new_version = self._bump_project(conn, project_id, project["version"])
            meta = {
                "id": asset_id,
                "name": name,
                "sha256": digest,
                "size": len(content),
                "location": location,
                "record_refs": refs,
                "needs_review": False,
                "created_version": new_version,
                "created_at": now,
                **replacement,
            }
            response = dict(meta)
            response["version"] = new_version
            self._insert_history(
                conn,
                project_id,
                new_version,
                "asset_saved",
                asset_id,
                f"保存快照：{name}",
                None,
                meta,
                request_id,
                {"sha256": digest, "size": len(content)},
            )
            self._store_request(
                conn, project_id, request_id, payload_hash, 200, response, None
            )
            conn.commit()
            return response
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def save_checkpoint(
        self,
        project_id: str,
        expected_version: int,
        request_id: str,
        done: str,
        next_step: str,
        checked: str = "",
        unchecked: str = "",
        asset_ids: Optional[list[str]] = None,
        record_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        done = self._text(done, "done", self._TEXT_LIMIT)
        next_step = self._text(next_step, "next_step", self._TEXT_LIMIT)
        checked = self._text(checked, "checked", self._TEXT_LIMIT)
        unchecked = self._text(unchecked, "unchecked", self._TEXT_LIMIT)
        asset_ids = self._id_list([] if asset_ids is None else asset_ids, "asset_ids")
        record_ids = self._id_list([] if record_ids is None else record_ids, "record_ids")
        payload_hash = self._payload_hash(
            {
                "op": "save_checkpoint",
                "project_id": project_id,
                "expected_version": expected_version,
                "done": done,
                "next_step": next_step,
                "checked": checked,
                "unchecked": unchecked,
                "asset_ids": asset_ids,
                "record_ids": record_ids,
            }
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            action, value = self._change_setup(
                conn, project_id, expected_version, request_id, payload_hash
            )
            if action == "replay":
                conn.rollback()
                return value
            project = value
            # Resolve references before writing either a proposal or a real
            # checkpoint; references never cross project boundaries.
            refs = self._record_refs(conn, project_id, record_ids)
            self._asset_refs(conn, project_id, asset_ids)
            if action == "stale":
                proposal = {
                    "done": done,
                    "next_step": next_step,
                    "checked": checked,
                    "unchecked": unchecked,
                    "asset_ids": asset_ids,
                    "record_ids": record_ids,
                    "record_refs": refs,
                }
                message = self._stale_message(project["version"], expected_version)
                conflict_id = "checkpoint-proposal-" + uuid.uuid4().hex
                self._store_conflict(
                    conn,
                    project_id,
                    request_id,
                    payload_hash,
                    project["version"],
                    "checkpoint_conflict_proposal",
                    conflict_id,
                    "保留过期版本的停点提议，现行停点未改变",
                    None,
                    proposal,
                    {"expected_version": expected_version, "current_version": project["version"]},
                    message,
                )
                conn.commit()
                raise StoreError(message, 409)

            previous_checkpoint_row = conn.execute(
                "SELECT * FROM checkpoints WHERE project_id = ? "
                "ORDER BY created_version DESC, created_at DESC, id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
            previous_checkpoint = (
                self._checkpoint_from_row(previous_checkpoint_row)
                if previous_checkpoint_row is not None
                else None
            )
            checkpoint_id = uuid.uuid4().hex
            new_version = project["version"] + 1
            now = self._now()
            conn.execute(
                "INSERT INTO checkpoints("
                "project_id, id, done, next_step, checked, unchecked, "
                "asset_ids_json, record_refs_json, created_version, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id,
                    checkpoint_id,
                    done,
                    next_step,
                    checked,
                    unchecked,
                    self._json(asset_ids),
                    self._json(refs),
                    new_version,
                    now,
                ),
            )
            new_version = self._bump_project(conn, project_id, project["version"])
            checkpoint = {
                "id": checkpoint_id,
                "done": done,
                "next_step": next_step,
                "checked": checked,
                "unchecked": unchecked,
                "asset_ids": asset_ids,
                "record_ids": record_ids,
                "record_refs": refs,
            }
            response = dict(checkpoint)
            response["version"] = new_version
            self._insert_history(
                conn,
                project_id,
                new_version,
                "checkpoint_saved",
                checkpoint_id,
                "保存工作停点",
                previous_checkpoint,
                checkpoint,
                request_id,
                {},
            )
            self._store_request(
                conn, project_id, request_id, payload_hash, 200, response, None
            )
            conn.commit()
            return response
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Connection/schema helpers
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @classmethod
    def _ensure_schema(cls, conn: sqlite3.Connection, db_path: os.PathLike[str]) -> None:
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > cls._SCHEMA_VERSION:
                raise VaultError(f"Veda 数据库版本暂不支持：{version}。")
            if version == cls._SCHEMA_VERSION:
                return
            # The fast path above means normal MCP calls do not repeatedly
            # acquire a write lock.  The second read handles two processes
            # opening a brand-new data directory at the same time.
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > cls._SCHEMA_VERSION:
                raise VaultError(f"Veda 数据库版本暂不支持：{version}。")
            if version == cls._SCHEMA_VERSION:
                conn.rollback()
                return
            if version == 0 and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1"
            ).fetchone() is not None:
                raise VaultError(f"该文件已包含其他 SQLite 数据：{db_path}。")
            # executescript() commits an active transaction before running;
            # execute each fixed schema statement instead so first creation is
            # atomic as well.
            for schema in (cls._SCHEMA, cls._HANDOFF_SCHEMA, cls._REVIEW_SCHEMA):
                for statement in schema.split(";"):
                    statement = statement.strip()
                    if statement:
                        conn.execute(statement)
            cls._migrate_legacy_impacts(conn)
            ensure_auth_schema(conn)
            from veda_capture import ensure_capture_schema, migrate_return_source
            from veda_core import ensure_core_schema
            from veda_evidence import ensure_evidence_schema
            from veda_embeddings import ensure_embedding_schema
            from veda_jobs import ensure_jobs_schema
            from veda_memory import ensure_memory_schema
            from veda_profiles import ensure_profile_schema

            ensure_memory_schema(conn)
            ensure_evidence_schema(conn)
            ensure_profile_schema(conn)
            from veda_foundation import ensure_foundation_schema
            ensure_foundation_schema(conn)
            if cls._SCHEMA_VERSION >= 6:
                migrate_return_source(conn)
            ensure_capture_schema(conn)
            ensure_core_schema(conn)
            ensure_embedding_schema(conn)
            ensure_jobs_schema(conn)
            try:
                missing_index = not cls._fts_table_exists(conn)
                conn.execute(cls._FTS_SCHEMA)
                if version < 4 or missing_index:
                    cls._fts_rebuild(conn)
            except sqlite3.OperationalError:
                pass
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise VaultError(f"Veda 库迁移发现失效的外键：{db_path}。")
            conn.execute(f"PRAGMA user_version = {cls._SCHEMA_VERSION}")
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.execute(f"PRAGMA foreign_keys = {foreign_keys}")

    # ------------------------------------------------------------------
    # Reconstructible SQLite FTS5 search index
    # ------------------------------------------------------------------

    @classmethod
    def _fts_tokenize(cls, *values: str) -> str:
        tokens: list[str] = []
        for value in values:
            if not value:
                continue
            folded = normalize("NFKC", value[: cls._FTS_FIELD_LIMIT]).casefold()
            for word in cls._FTS_WORD.findall(folded):
                if len(word) < 2:
                    continue
                if word.isascii() or len(word) == 2:
                    tokens.append(word)
                else:
                    for index in range(len(word) - 1):
                        tokens.append(word[index : index + 2])
                    for index in range(len(word) - 2):
                        tokens.append(word[index : index + 3])
        return " ".join(tokens)

    @classmethod
    def _ensure_aux_tables(cls, conn: sqlite3.Connection) -> None:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'record_effective_dates'"
        ).fetchone()
        if exists is not None:
            return
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS record_effective_dates (
                    project_id TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    record_revision INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    PRIMARY KEY (project_id, record_id, record_revision),
                    FOREIGN KEY (project_id, record_id, record_revision)
                        REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
                )
                """
            )
            conn.commit()
        except sqlite3.OperationalError:
            if conn.in_transaction:
                conn.rollback()

    @classmethod
    def _fts_table_exists(cls, conn: sqlite3.Connection) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (cls._FTS_TABLE,),
            ).fetchone()
            is not None
        )

    @classmethod
    def _ensure_fts_index(cls, conn: sqlite3.Connection) -> bool:
        if cls._fts_table_exists(conn):
            return True
        try:
            conn.execute("BEGIN IMMEDIATE")
            if cls._fts_table_exists(conn):
                conn.rollback()
                return True
            conn.execute(cls._FTS_SCHEMA)
            cls._fts_rebuild(conn)
            conn.commit()
            return True
        except sqlite3.OperationalError:
            if conn.in_transaction:
                conn.rollback()
            return False

    @classmethod
    def _fts_asset_label(cls, name: str, location: str) -> str:
        loc = location.strip()
        if loc.startswith("/") or re.match(r"[a-zA-Z]:[\\/]", loc):
            loc = re.split(r"[\\/]", loc)[-1]
        return f"{name} {loc}" if loc and loc != name else name

    @classmethod
    def _fts_sync_record(cls, conn: sqlite3.Connection, project_id: str, record_id: str) -> None:
        if not cls._fts_table_exists(conn):
            return
        conn.execute(
            f"DELETE FROM {cls._FTS_TABLE} WHERE project_id = ? AND record_id = ?",
            (project_id, record_id),
        )
        row = cls._current_record_row(conn, project_id, record_id)
        if row is None:
            return
        record = cls._record_from_row(row)
        scopes = record.get("scope_decisions", {})
        scope_text = [record["scope"]]
        body_text = [record["body"]]
        detail_text = [
            record["source"], record["quote"], record["reason"],
            record["alternative"], record["counterevidence"], record["revisit"],
        ]
        source_asset_ids = set()
        if record["source_asset_id"]:
            source_asset_ids.add(record["source_asset_id"])
        for key, scope in scopes.items():
            scope_text.extend((key, scope["scope"]))
            body_text.append(scope["body"])
            detail_text.extend((
                scope["source"], scope["quote"], scope["reason"],
                scope["alternative"], scope["counterevidence"], scope["revisit"],
            ))
            if scope["source_asset_id"]:
                source_asset_ids.add(scope["source_asset_id"])

        method_row = cls._method_row(conn, project_id, record_id)
        method_text = []
        if method_row is not None and method_row["record_revision"] == record["revision"]:
            method_text = [
                method_row["title"], method_row["steps"],
                method_row["applies_when"], method_row["recheck"],
            ]

        impact_asset_ids = {
            r["asset_id"]
            for r in conn.execute(
                "SELECT asset_id FROM delivery_impacts WHERE project_id = ? AND record_id = ? AND record_revision = ?",
                (project_id, record_id, record["revision"]),
            )
        }
        asset_text = []
        for arow in conn.execute(
            "SELECT id, name, location, record_refs_json FROM assets WHERE project_id = ?",
            (project_id,),
        ):
            refs = json.loads(arow["record_refs_json"])
            linked_current = (
                arow["id"] in source_asset_ids
                or arow["id"] in impact_asset_ids
                or any(ref["id"] == record_id and ref["revision"] == record["revision"] for ref in refs)
            )
            if linked_current:
                asset_text.append(cls._fts_asset_label(arow["name"], arow["location"]))

        conn.execute(
            f"INSERT INTO {cls._FTS_TABLE}(project_id, record_id, title, scope, body, details, method, assets) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                record_id,
                cls._fts_tokenize(record["title"]),
                cls._fts_tokenize(*scope_text),
                cls._fts_tokenize(*body_text),
                cls._fts_tokenize(*detail_text),
                cls._fts_tokenize(*method_text),
                cls._fts_tokenize(*asset_text),
            ),
        )

    @classmethod
    def _fts_rebuild(cls, conn: sqlite3.Connection, project_id: Optional[str] = None) -> None:
        if not cls._fts_table_exists(conn):
            return
        previous_factory = conn.row_factory
        conn.row_factory = sqlite3.Row
        try:
            if project_id is None:
                conn.execute(f"DELETE FROM {cls._FTS_TABLE}")
                rows = conn.execute(
                    "SELECT project_id, id FROM record_versions WHERE is_current = 1"
                ).fetchall()
            else:
                conn.execute(f"DELETE FROM {cls._FTS_TABLE} WHERE project_id = ?", (project_id,))
                rows = conn.execute(
                    "SELECT project_id, id FROM record_versions WHERE project_id = ? AND is_current = 1",
                    (project_id,),
                ).fetchall()
            for row in rows:
                cls._fts_sync_record(conn, row["project_id"], row["id"])
        finally:
            conn.row_factory = previous_factory

    def rebuild_search_index(self, project_id: Optional[str] = None) -> bool:
        """Rebuild the auxiliary FTS5 search index from authoritative ledger rows."""
        if project_id is not None:
            project_id = self._project_id(project_id)
        with self._transaction(write=True) as conn:
            if not self._fts_table_exists(conn):
                try:
                    conn.execute(self._FTS_SCHEMA)
                except sqlite3.OperationalError:
                    return False
            self._fts_rebuild(conn, project_id)
            return True

    def search_records_fts(
        self,
        project_id: str,
        terms: Iterable[str],
        *,
        expected_version: Optional[int] = None,
    ) -> Optional[dict[str, float]]:
        """Query the SQLite FTS5 index with weighted BM25 scoring. Returns None if unavailable."""
        project_id = self._project_id(project_id)
        cleaned: list[str] = []
        for raw in terms:
            if not isinstance(raw, str):
                continue
            term = normalize("NFKC", raw).casefold().strip()
            if len(term) < 2:
                continue
            if term.isascii() or len(term) <= 3:
                cleaned.append(term)
            else:
                for word in self._FTS_WORD.findall(term):
                    if len(word) < 2:
                        continue
                    if word.isascii() or len(word) <= 3:
                        cleaned.append(word)
                    else:
                        for index in range(len(word) - 2):
                            cleaned.append(word[index : index + 3])
        if not cleaned:
            return {}
        expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in dict.fromkeys(cleaned))
        try:
            with self._read_transaction() as conn:
                if not self._fts_table_exists(conn):
                    return None
                if expected_version is not None:
                    project = self._project_row(conn, project_id)
                    if project is None or project["version"] != expected_version:
                        return None
                rows = conn.execute(
                    f"SELECT record_id, bm25({self._FTS_TABLE}, 0.0, 0.0, 5.0, 3.5, 2.5, 1.5, 3.5, 2.0) AS rank "
                    f"FROM {self._FTS_TABLE} WHERE project_id = ? AND {self._FTS_TABLE} MATCH ?",
                    (project_id, expression),
                ).fetchall()
                return {row["record_id"]: max(0.0001, -float(row["rank"])) for row in rows}
        except sqlite3.OperationalError:
            return None

    def _read_transaction(self):
        return self._transaction()

    @contextmanager
    def _transaction(self, *, write: bool = False):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    # Kept as a small compatibility alias for local callers that used the
    # earlier private helper name.  It is a context manager (and therefore
    # closes its connection) rather than a borrowed open connection.
    @contextmanager
    def _read_connection(self):
        with self._read_transaction() as conn:
            yield conn

    # ------------------------------------------------------------------
    # Validation and transaction helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def _payload_hash(cls, value: Any) -> str:
        try:
            encoded = cls._json(value).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise StoreError("请求内容必须是可序列化的数据") from exc
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def _text(
        cls, value: Any, field: str, limit: int, allow_empty: bool = True
    ) -> str:
        if not isinstance(value, str):
            raise StoreError(f"{field} 必须是文本")
        if "\x00" in value or any("\ud800" <= char <= "\udfff" for char in value):
            raise StoreError(f"{field} 不能包含空字符或无效文本")
        if len(value) > limit:
            raise StoreError(f"{field} 过长")
        if not allow_empty and not value.strip():
            raise StoreError(f"{field} 不能为空")
        return value

    @classmethod
    def _project_id(cls, value: Any) -> str:
        return cls._entity_id(value, "project_id")

    @classmethod
    def _entity_id(cls, value: Any, field: str) -> str:
        if (
            not isinstance(value, str)
            or not value
            or "\x00" in value
            or len(value) > cls._ID_LIMIT
        ):
            raise StoreError(f"{field} 无效")
        return value

    @classmethod
    def _request_id(cls, value: Any) -> str:
        return cls._text(value, "request_id", cls._ID_LIMIT, allow_empty=False)

    @staticmethod
    def _version(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise StoreError("expected_version 必须是非负整数")
        return value

    @staticmethod
    def _positive_version(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise StoreError(f"{field} 必须是正整数")
        return value

    @classmethod
    def _normalize_method(cls, method: Any) -> dict[str, str]:
        if not isinstance(method, dict) or method.keys() != set(cls._METHOD_FIELDS):
            raise StoreError("方法需提供 title、steps、applies_when、recheck 四项。")
        return {
            field: cls._text(
                method[field], field, cls._NAME_LIMIT if field == "title" else cls._TEXT_LIMIT, allow_empty=False
            )
            for field in cls._METHOD_FIELDS
        }

    @classmethod
    def _content(cls, value: Any) -> bytes:
        if isinstance(value, bytes):
            content = value
        elif isinstance(value, (bytearray, memoryview)):
            content = bytes(value)
        else:
            raise StoreError("content 必须是 bytes")
        if not content:
            raise StoreError("快照内容不能为空")
        if len(content) > cls._MAX_BLOB:
            raise StoreError("快照内容过大")
        return content

    @classmethod
    def _id_list(cls, values: Any, field: str) -> list[str]:
        if not isinstance(values, list):
            raise StoreError(f"{field} 必须是字符串数组")
        if len(values) > 10_000:
            raise StoreError(f"{field} 过多")
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            item = cls._entity_id(value, field[:-1] + "_id" if field.endswith("s") else field)
            if item not in seen:
                result.append(item)
                seen.add(item)
        return result

    @classmethod
    def _validate_record_keys(cls, record: dict[str, Any]) -> None:
        if any(not isinstance(key, str) for key in record):
            raise StoreError("record 字段名必须是文本")
        unknown = set(record) - cls._RECORD_INPUT_FIELDS
        if unknown:
            raise StoreError("record 包含不支持的字段：" + ", ".join(sorted(unknown)))

    @classmethod
    def _normalize_record(
        cls, conn: sqlite3.Connection, project_id: str, supplied: dict[str, Any]
    ) -> dict[str, Any]:
        cls._reject_agent_confirmation(supplied)
        if "revision" in supplied and (
            isinstance(supplied["revision"], bool)
            or not isinstance(supplied["revision"], int)
            or supplied["revision"] < 1
        ):
            raise StoreError("record.revision 无效")
        supplied_id = supplied.get("id")
        record_id = uuid.uuid4().hex if supplied_id is None else cls._entity_id(supplied_id, "record.id")
        current = cls._current_record_row(conn, project_id, record_id) if supplied_id is not None else None
        previous = cls._record_from_row(current) if current is not None else None
        if previous is None:
            base = {
                "id": record_id,
                "title": "",
                "body": "",
                "kind": "note",
                "scope": "",
                "source_type": "user_direct",
                "source": "",
                "quote": "",
                "reason": "",
                "alternative": "",
                "counterevidence": "",
                "revisit": "",
                "confirmation": "none",
                "source_asset_id": None,
            }
        else:
            base = dict(previous)
        for key, value in supplied.items():
            if key in ("id", "scope_decisions", "effective_from", "disputed_by", "outcome_refs",
                       "evidence_stale", "stale_evidence", "foundation_ref", "verification_check", "check_result"):
                continue
            base[key] = value
        for field in ("verification_check", "check_result"):
            if field in supplied:
                base.pop(field, None)
        base.update(check_fields(cls, supplied))
        if "effective_from" in supplied:
            raw_date = supplied["effective_from"]
            if raw_date is None or raw_date == "":
                base.pop("effective_from", None)
            else:
                text_date = cls._text(raw_date, "effective_from", 32, allow_empty=False).strip()
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text_date):
                    raise StoreError("effective_from 需为 YYYY-MM-DD 日期格式")
                try:
                    datetime.strptime(text_date, "%Y-%m-%d")
                except ValueError as error:
                    raise StoreError("effective_from 不是有效的日历日期") from error
                base["effective_from"] = text_date
        if "scope_decisions" in supplied:
            decisions = cls._normalize_scope_decisions(base.get("scope_decisions", {}), supplied["scope_decisions"])
            if decisions:
                base["scope_decisions"] = decisions

        for field in (
            "title",
            "body",
            "scope",
            "source",
            "quote",
            "reason",
            "alternative",
            "counterevidence",
            "revisit",
        ):
            base[field] = cls._text(base.get(field, ""), field, cls._TEXT_LIMIT)
        kind = base.get("kind")
        if not isinstance(kind, str) or kind not in cls._KINDS:
            raise StoreError("record.kind 无效")
        source_type = base.get("source_type")
        if not isinstance(source_type, str) or source_type not in cls._SOURCE_TYPES:
            raise StoreError("record.source_type 无效")
        confirmation = base.get("confirmation")
        if not isinstance(confirmation, str) or confirmation not in cls._CONFIRMATIONS:
            raise StoreError("record.confirmation 无效")
        source_asset_id = base.get("source_asset_id")
        if source_asset_id is not None:
            source_asset_id = cls._entity_id(source_asset_id, "source_asset_id")
        base["source_asset_id"] = source_asset_id
        if base.get("memory_type", "judgment") not in ("fact", "decision", "judgment"):
            raise StoreError("record.memory_type 无效")
        if base.get("sensitivity", "internal") not in ("public", "internal", "confidential"):
            raise StoreError("record.sensitivity 无效")
        if previous and previous.get("sensitivity") == "confidential":
            base["sensitivity"] = "confidential"
        if base.get("source_event_id") is not None:
            event_id = cls._entity_id(base["source_event_id"], "source_event_id")
            event = conn.execute(
                "SELECT sensitivity FROM capture_events WHERE id=? AND project_id=?", (event_id, project_id),
            ).fetchone()
            if event is None:
                raise StoreError("采集原件不属于当前项目。", 404)
            base["source_event_id"] = event_id
            if event["sensitivity"] == "confidential":
                base["sensitivity"] = "confidential"
        # A supplied revision is never trusted by callers; revision belongs to
        # the store and is assigned when the transaction writes the row.
        base.pop("revision", None)
        if not (base["title"].strip() or base["body"].strip()):
            raise StoreError("空记录不会保存")
        if not valid_check_result(previous, base, supplied):
            base.pop("check_result", None)
        cls._validate_confirmation_change(previous, base, supplied)
        validate_recheck(conn, project_id, previous, base, supplied)
        return base

    @staticmethod
    def _record_columns() -> tuple[str, ...]:
        return (
            "project_id",
            "id",
            "revision",
            "title",
            "body",
            "kind",
            "scope",
            "source_type",
            "source",
            "quote",
            "reason",
            "alternative",
            "counterevidence",
            "revisit",
            "confirmation",
            "source_asset_id",
            "created_version",
            "created_at",
            "is_current",
            "memory_type",
            "source_event_id",
            "disputed_by",
            "sensitivity",
            "outcome_refs_json",
            "verification_check",
            "check_result",
        )

    def _record_values(
        self, project_id: str, record: dict[str, Any], created_version: int
    ) -> tuple[Any, ...]:
        return (
            project_id,
            record["id"],
            record["revision"],
            record["title"],
            record["body"],
            record["kind"],
            record["scope"],
            record["source_type"],
            record["source"],
            record["quote"],
            record["reason"],
            record["alternative"],
            record["counterevidence"],
            record["revisit"],
            record["confirmation"],
            record["source_asset_id"],
            created_version,
            self._now(),
            1,
            record.get("memory_type", "judgment"),
            record.get("source_event_id"),
            record.get("disputed_by"),
            record.get("sensitivity", "internal"),
            self._json(record.get("outcome_refs", [])),
            record.get("verification_check"),
            record.get("check_result"),
        )

    def _insert_record(
        self, conn: sqlite3.Connection, project_id: str, record: dict[str, Any], version: int
    ) -> None:
        from veda_embeddings import queue_index

        columns = self._record_columns()
        conn.execute(
            "INSERT INTO record_versions(" + ",".join(columns) + ") "
            "VALUES (" + ",".join("?" for _ in columns) + ")",
            self._record_values(project_id, record, version),
        )
        queue_index(conn, project_id, record["id"], record["revision"])
        if record.get("scope_decisions"):
            conn.execute(
                "INSERT INTO record_scope_decisions(project_id, record_id, record_revision, decisions_json) "
                "VALUES (?, ?, ?, ?)",
                (project_id, record["id"], record["revision"], self._json(record["scope_decisions"])),
            )
        if record.get("effective_from"):
            conn.execute(
                "INSERT INTO record_effective_dates(project_id, record_id, record_revision, effective_from) "
                "VALUES (?, ?, ?, ?)",
                (project_id, record["id"], record["revision"], record["effective_from"]),
            )

    @staticmethod
    def _reject_agent_confirmation(record):
        if principal().actor_type != "agent":
            return
        scopes = record.get("scope_decisions")
        cases = (record, *(scopes.values() if isinstance(scopes, dict) else ()))
        if any(isinstance(case, dict) and case.get("confirmation") in ("reported", "original") for case in cases):
            raise StoreError("助手不能直接写入人工确认。请用 veda_propose_update 提交候选，交由人工复核确认。", 403)

    def _validate_record_evidence(self, conn, project_id, record, previous=None):
        self._validate_evidence_source(conn, project_id, record, previous)
        prior_scopes = (previous or {}).get("scope_decisions", {})
        for key, decision in record.get("scope_decisions", {}).items():
            self._validate_evidence_source(conn, project_id, decision, prior_scopes.get(key))

    @staticmethod
    def _validate_evidence_source(
        conn: sqlite3.Connection, project_id: str, record: dict[str, Any], previous=None,
    ) -> None:
        source_asset_id = record.get("source_asset_id")
        if source_asset_id is not None:
            row = conn.execute(
                "SELECT id FROM assets WHERE project_id = ? AND id = ?",
                (project_id, source_asset_id),
            ).fetchone()
            if row is None:
                raise StoreError("source_asset_id 不属于当前项目", 404)
        if record["source_type"] != "original":
            if record["confirmation"] == "original":
                raise StoreError("转述或推断不能伪造 original 确认")
            return
        if source_asset_id is None or not record["source"].strip() or not record["quote"].strip():
            raise StoreError("original 证据必须关联项目快照并填写出处")
        fields = ("source_type", "source_asset_id", "source", "quote", "confirmation", "body", "scope", "kind", "effective_from")
        if previous is not None and all(previous.get(field) == record.get(field) for field in fields):
            return
        from veda_content import extract_citation_text, verify_asset_quote

        asset = conn.execute("""
            SELECT a.id, a.name, a.sha256, b.content FROM assets AS a JOIN blobs AS b USING (sha256)
            WHERE a.project_id = ? AND a.id = ?
            """, (project_id, source_asset_id)).fetchone()
        if asset is None:
            raise StoreError("固定原件字节缺失。", 500)
        extracted = extract_citation_text(asset, asset["content"])
        if extracted is not None and verify_asset_quote(asset, extracted, record["source"], record["quote"])["status"] != "matched":
            raise StoreError("引文未在可读原件的指定位置匹配，请核对逐字引文和位置。", 422)

    # ------------------------------------------------------------------
    # DB row conversion and history
    # ------------------------------------------------------------------

    @staticmethod
    def _project_row(conn: sqlite3.Connection, project_id: str) -> Optional[sqlite3.Row]:
        return conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()

    def _project_material(self, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
        project = self._project_row(conn, project_id)
        if project is None:
            raise StoreError("项目不存在", 404)
        replacements = asset_replacements(conn, project_id)
        records = [expose_record_evidence(conn, project_id, self._record_from_row(row), replacements)
                   for row in conn.execute(
            self._RECORD_SELECT + " WHERE r.project_id = ? AND r.is_current = 1 ORDER BY r.created_at, r.id",
            (project_id,),
        )]
        stale_delivery_ids = (
            {impact["asset_id"] for impact in self._delivery_impacts(conn, project_id) if impact.get("evidence_stale")}
            if replacements or any(record.get("evidence_stale") for record in records) else set()
        )
        assets = [self._asset_from_row(row) for row in conn.execute(
            "SELECT * FROM assets WHERE project_id = ? ORDER BY created_at, id", (project_id,),
        )]
        for asset in assets:
            if asset["id"] in replacements:
                asset["replaced_by_asset_id"] = replacements[asset["id"]]
            if asset["id"] in stale_delivery_ids:
                asset["needs_review"] = True
        return {
            "project": {field: project[field] for field in ("id", "name", "goal", "version")},
            "records": records,
            "assets": assets,
        }

    @staticmethod
    def _business_record(record: dict[str, Any], day: str) -> dict[str, Any]:
        start = record.get("effective_from")
        if start and start > day:
            status = "future"
        elif record["kind"] == "adopted":
            status = "active"
        elif record["kind"] == "rejected":
            status = "withdrawn"
        elif record["kind"] in ("draft", "open", "trial"):
            status = "pending"
        else:
            status = "recorded"
        return {**record, "time_status": status}

    def _business_records(
        self, conn: sqlite3.Connection, project_id: str, day: str,
        latest_records: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the operative revision and, when different, the latest edit.

        Read revision history only when the head is scheduled or has no operative
        decision. The latest applicable rejection stops fallback to older rules.
        """
        replacements = asset_replacements(conn, project_id)
        if latest_records is None:
            latest_records = [expose_record_evidence(conn, project_id, self._record_from_row(row), replacements)
                              for row in conn.execute(
                self._RECORD_SELECT + " WHERE r.project_id = ? AND r.is_current = 1 ORDER BY r.created_at, r.id",
                (project_id,),
            )]
        result = []
        for latest in latest_records:
            head = self._business_record(latest, day)
            if head["time_status"] not in ("active", "withdrawn") and latest["revision"] > 1:
                row = conn.execute(
                    self._RECORD_SELECT
                    + " WHERE r.project_id = ? AND r.id = ? AND r.revision < ?"
                    + " AND r.kind IN ('adopted', 'rejected')"
                    + " AND (e.effective_from IS NULL OR e.effective_from <= ?)"
                    + " ORDER BY r.revision DESC LIMIT 1",
                    (project_id, latest["id"], latest["revision"], day),
                ).fetchone()
                if row is not None:
                    operative = expose_record_evidence(conn, project_id, self._record_from_row(row), replacements)
                    head = {**self._business_record(operative, day), "latest_revision": head}
            result.append(head)
        return result

    @classmethod
    def _portable_records(cls, conn, project_id, day, business_records, replacements):
        """Retain the operative decision, eligible working notes and scheduled edits."""
        result = {}
        future_heads = {}
        for business in business_records:
            for record in (business, business.get("latest_revision")):
                if record is None:
                    continue
                key = record["id"], record["revision"]
                result[key] = record
                if record["time_status"] == "future":
                    future_heads[record["id"]] = record["revision"]
        for record_id, head_revision in future_heads.items():
            rows = conn.execute(cls._RECORD_SELECT + " WHERE r.project_id=? AND r.id=?"
                                " AND r.revision<? ORDER BY r.revision DESC", (project_id, record_id, head_revision))
            for row in rows:
                revision = cls._business_record(cls._record_from_row(row), day)
                key = record_id, revision["revision"]
                if key not in result:
                    result[key] = expose_record_evidence(conn, project_id, revision, replacements)
                if revision["time_status"] != "future":
                    break
        return list(result.values())

    @classmethod
    def _business_text_score(cls, record: dict[str, Any], terms: Iterable[str]) -> float:
        """Match exact normalized lexical tokens against the selected revision."""
        tokens = set(cls._fts_tokenize(*terms).split())
        scoped = record.get("scope_decisions", {})
        return sum(weight * len(tokens.intersection(cls._fts_tokenize(*fields).split())) for weight, fields in (
            (5, (record["title"],)),
            (3, (record["scope"], *scoped, *(scope["scope"] for scope in scoped.values()))),
            (2, (record["body"], record["quote"], *(scope["body"] for scope in scoped.values()))),
            (1, (record["source"], record["reason"], record["revisit"])),
        ))

    def _latest_checkpoint(
        self, conn: sqlite3.Connection, project_id: str, *, formal: bool = False,
    ) -> Optional[dict[str, Any]]:
        formal_only = """
            AND EXISTS (
                SELECT 1 FROM history e JOIN handoff_runs h
                  ON h.project_id = e.project_id AND h.checkpoint_request_id = e.request_id
                WHERE e.project_id = c.project_id AND e.entity_id = c.id
                  AND e.event_type = 'checkpoint_saved'
            )
        """ if formal else ""
        row = conn.execute(
            "SELECT c.* FROM checkpoints c WHERE c.project_id = ? " + formal_only +
            "ORDER BY created_version DESC, created_at DESC, id DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        if row is None:
            return None
        checkpoint = self._checkpoint_from_row(row)
        return self._enrich_handoff_checkpoint(conn, project_id, checkpoint)

    @classmethod
    def _current_record_row(
        cls, conn: sqlite3.Connection, project_id: str, record_id: str
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            cls._RECORD_SELECT + " WHERE r.project_id = ? AND r.id = ? AND r.is_current = 1",
            (project_id, record_id),
        ).fetchone()

    @classmethod
    def _record_revision_row(
        cls, conn: sqlite3.Connection, project_id: str, record_id: str, revision: int
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            cls._RECORD_SELECT + " WHERE r.project_id = ? AND r.id = ? AND r.revision = ?",
            (project_id, record_id, revision),
        ).fetchone()

    @staticmethod
    def _method_row(conn: sqlite3.Connection, project_id: str, record_id: str) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM record_methods WHERE project_id = ? AND record_id = ?", (project_id, record_id)
        ).fetchone()

    @classmethod
    def _method_from_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        return {field: row[field] for field in (*cls._METHOD_FIELDS, "record_revision", "version")}

    @classmethod
    def _record_from_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        record = {
            "id": row["id"],
            "revision": row["revision"],
            "title": row["title"],
            "body": row["body"],
            "kind": row["kind"],
            "scope": row["scope"],
            "source_type": row["source_type"],
            "source": row["source"],
            "quote": row["quote"],
            "reason": row["reason"],
            "alternative": row["alternative"],
            "counterevidence": row["counterevidence"],
            "revisit": row["revisit"],
            "confirmation": row["confirmation"],
            "source_asset_id": row["source_asset_id"],
        }
        if row["scope_decisions_json"]:
            record["scope_decisions"] = json.loads(row["scope_decisions_json"])
        columns = set(row.keys())
        if "effective_from" in columns and row["effective_from"]:
            record["effective_from"] = row["effective_from"]
        for field, default in (
            ("memory_type", "judgment"), ("source_event_id", None), ("disputed_by", None),
            ("sensitivity", "internal"),
        ):
            if field in columns and row[field] != default:
                record[field] = row[field]
        if "outcome_refs_json" in columns and row["outcome_refs_json"] != "[]":
            record["outcome_refs"] = json.loads(row["outcome_refs_json"])
        for field in ("verification_check", "check_result"):
            if field in columns and row[field]:
                record[field] = row[field]
        return record

    @classmethod
    def _asset_from_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "sha256": row["sha256"],
            "size": row["size"],
            "location": row["location"],
            "record_refs": json.loads(row["record_refs_json"]),
            "needs_review": bool(row["needs_review"]),
            "created_version": row["created_version"],
            "created_at": row["created_at"],
            **({"replaces_asset_id": row["replaces_asset_id"]}
               if "replaces_asset_id" in row.keys() and row["replaces_asset_id"] is not None else {}),
        }

    @classmethod
    def _checkpoint_from_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        refs = json.loads(row["record_refs_json"])
        return {
            "id": row["id"],
            "done": row["done"],
            "next_step": row["next_step"],
            "checked": row["checked"],
            "unchecked": row["unchecked"],
            "asset_ids": json.loads(row["asset_ids_json"]),
            "record_ids": [ref["id"] for ref in refs],
            "record_refs": refs,
            "version": row["created_version"],
        }

    @classmethod
    def _history_from_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        before = json.loads(row["before_json"]) if row["before_json"] else None
        after = json.loads(row["after_json"]) if row["after_json"] else None
        details = json.loads(row["details_json"]) if row["details_json"] else {}
        return {
            "id": row["event_id"],
            "actor_id": row["actor_id"] if "actor_id" in row.keys() else "local_owner",
            "type": row["event_type"],
            "version": row["version"],
            "entity_id": row["entity_id"],
            "summary": row["summary"],
            "before": before,
            "after": after,
            # ``previous`` makes the predecessor relationship easy for a
            # client to consume without knowing the storage vocabulary.
            "previous": before,
            "request_id": row["request_id"],
            "details": details,
            "created_at": row["created_at"],
        }

    @staticmethod
    def _insert_history(
        conn: sqlite3.Connection,
        project_id: str,
        version: int,
        event_type: str,
        entity_id: Optional[str],
        summary: str,
        before: Any,
        after: Any,
        request_id: Optional[str],
        details: dict[str, Any],
    ) -> None:
        conn.execute(
            "INSERT INTO history(project_id, version, event_type, entity_id, summary, "
            "before_json, after_json, request_id, details_json, created_at, actor_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                version,
                event_type,
                entity_id,
                summary,
                Store._json(before) if before is not None else None,
                Store._json(after) if after is not None else None,
                request_id,
                Store._json(details),
                Store._now(),
                principal().actor_id,
            ),
        )

    @staticmethod
    def _bump_project(
        conn: sqlite3.Connection, project_id: str, current_version: int
    ) -> int:
        new_version = current_version + 1
        conn.execute(
            "UPDATE projects SET version = ?, updated_at = ? WHERE id = ?",
            (new_version, Store._now(), project_id),
        )
        return new_version

    # ------------------------------------------------------------------
    # Request idempotency, conflicts and references
    # ------------------------------------------------------------------

    def _change_setup(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        expected_version: int,
        request_id: str,
        payload_hash: str,
    ) -> tuple[str, Any]:
        project = self._project_row(conn, project_id)
        if project is None:
            raise StoreError("项目不存在", 404)
        request = conn.execute(
            "SELECT * FROM request_log WHERE project_id = ? AND request_id = ?",
            (project_id, request_id),
        ).fetchone()
        if request is not None:
            if request["payload_hash"] != payload_hash:
                raise StoreError("request_id 已用于另一份请求", 409)
            if request["status"] == 200:
                return "replay", json.loads(request["response_json"])
            raise StoreError(request["error_message"] or "请求此前已冲突", request["status"])
        if expected_version != project["version"]:
            return "stale", project
        return "new", project

    def _store_request(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        request_id: str,
        payload_hash: str,
        status: int,
        response: Optional[dict[str, Any]],
        error_message: Optional[str],
    ) -> None:
        conn.execute(
            "INSERT INTO request_log(project_id, request_id, payload_hash, status, "
            "response_json, error_message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                request_id,
                payload_hash,
                status,
                self._json(response) if response is not None else None,
                error_message,
                self._now(),
            ),
        )

    def _store_conflict(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        request_id: str,
        payload_hash: str,
        version: int,
        event_type: str,
        entity_id: str,
        summary: str,
        before: Any,
        proposal: Any,
        details: dict[str, Any],
        message: str,
    ) -> None:
        self._insert_history(
            conn,
            project_id,
            version,
            event_type,
            entity_id,
            summary,
            before,
            proposal,
            request_id,
            details,
        )
        self._store_request(
            conn,
            project_id,
            request_id,
            payload_hash,
            409,
            None,
            message,
        )

    @staticmethod
    def _stale_message(current_version: int, expected_version: int) -> str:
        return f"项目版本已变更：expected_version={expected_version}, current_version={current_version}"

    def _record_refs(
        self, conn: sqlite3.Connection, project_id: str, record_ids: Iterable[str]
    ) -> list[dict[str, Any]]:
        refs: list[dict[str, Any]] = []
        for record_id in record_ids:
            row = self._current_record_row(conn, project_id, record_id)
            if row is None:
                raise StoreError(f"记录不存在：{record_id}", 404)
            refs.append({"id": row["id"], "revision": row["revision"]})
        return refs

    def _asset_refs(
        self, conn: sqlite3.Connection, project_id: str, asset_ids: Iterable[str]
    ) -> None:
        for asset_id in asset_ids:
            row = conn.execute(
                "SELECT id FROM assets WHERE project_id = ? AND id = ?",
                (project_id, asset_id),
            ).fetchone()
            if row is None:
                raise StoreError(f"快照不存在：{asset_id}", 404)


__all__ = ["Store", "StoreError"]
