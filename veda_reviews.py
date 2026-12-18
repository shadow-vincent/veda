"""Project-scoped delivery dependencies and append-only review results."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid

from veda_evidence import (
    asset_replacements, check_fields, expose_record_evidence, latest_replacement, mark_stale, valid_check_result,
)


class ReviewMixin:
    _REVIEW_SCHEMA = """
    CREATE TABLE IF NOT EXISTS record_scope_decisions (
        project_id TEXT NOT NULL,
        record_id TEXT NOT NULL,
        record_revision INTEGER NOT NULL,
        decisions_json TEXT NOT NULL,
        PRIMARY KEY (project_id, record_id, record_revision),
        FOREIGN KEY (project_id, record_id, record_revision)
            REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS delivery_impacts (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        record_id TEXT NOT NULL,
        record_revision INTEGER NOT NULL,
        required_revision INTEGER NOT NULL CHECK (required_revision >= record_revision),
        location_kind TEXT NOT NULL CHECK (location_kind IN ('file', 'page', 'section', 'scene')),
        location_value TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        is_legacy INTEGER NOT NULL CHECK (is_legacy IN (0, 1)),
        created_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, id),
        UNIQUE (project_id, asset_id, record_id, location_kind, location_value, scope_key),
        FOREIGN KEY (project_id, asset_id) REFERENCES assets(project_id, id) ON DELETE CASCADE,
        FOREIGN KEY (project_id, record_id, record_revision)
            REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE,
        FOREIGN KEY (project_id, record_id, required_revision)
            REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS delivery_impacts_record
        ON delivery_impacts(project_id, record_id);

    CREATE TABLE IF NOT EXISTS delivery_review_results (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        impact_id TEXT NOT NULL,
        record_revision INTEGER NOT NULL CHECK (record_revision >= 1),
        result TEXT NOT NULL CHECK (result IN ('passed', 'needs_changes')),
        evidence_asset_id TEXT NOT NULL,
        evidence_location TEXT NOT NULL,
        conclusion TEXT NOT NULL,
        reviewer TEXT NOT NULL,
        created_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, id),
        FOREIGN KEY (project_id, impact_id) REFERENCES delivery_impacts(project_id, id) ON DELETE CASCADE,
        FOREIGN KEY (project_id, evidence_asset_id) REFERENCES assets(project_id, id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS delivery_review_results_impact
        ON delivery_review_results(project_id, impact_id, record_revision, created_version DESC);

    CREATE TABLE IF NOT EXISTS record_effective_dates (
        project_id TEXT NOT NULL,
        record_id TEXT NOT NULL,
        record_revision INTEGER NOT NULL,
        effective_from TEXT NOT NULL,
        PRIMARY KEY (project_id, record_id, record_revision),
        FOREIGN KEY (project_id, record_id, record_revision)
            REFERENCES record_versions(project_id, id, revision) ON DELETE CASCADE
    );
    """

    _RECORD_SELECT = """
    SELECT r.*, s.decisions_json AS scope_decisions_json, e.effective_from AS effective_from
    FROM record_versions AS r
    LEFT JOIN record_scope_decisions AS s
        ON (s.project_id, s.record_id, s.record_revision) = (r.project_id, r.id, r.revision)
    LEFT JOIN record_effective_dates AS e
        ON (e.project_id, e.record_id, e.record_revision) = (r.project_id, r.id, r.revision)
    """

    _SUPERSEDED = """
    i.is_legacy = 1 AND EXISTS (
        SELECT 1 FROM delivery_impacts AS located
        WHERE located.project_id = i.project_id AND located.asset_id = i.asset_id
          AND located.record_id = i.record_id AND located.location_kind != 'file'
    )
    """

    def delivery_reviews(self, project_id, *, asset_id=None, record_id=None, include_history=False):
        """Read current pending checks, with optional results for previous revisions."""
        from veda_store import StoreError

        project_id = self._project_id(project_id)
        if asset_id is not None:
            asset_id = self._entity_id(asset_id, "asset_id")
        if record_id is not None:
            record_id = self._entity_id(record_id, "record_id")
        if not isinstance(include_history, bool):
            raise StoreError("include_history 必须是布尔值")
        with self._read_transaction() as conn:
            project = self._project_row(conn, project_id)
            if project is None:
                raise StoreError("项目不存在", 404)
            if asset_id is not None:
                self._asset_refs(conn, project_id, [asset_id])
            if record_id is not None and self._current_record_row(conn, project_id, record_id) is None:
                raise StoreError(f"记录不存在：{record_id}", 404)
            impacts = self._delivery_impacts(conn, project_id, asset_id, record_id, include_history)
            return {"project_id": project_id, "version": project["version"], "impacts": impacts}

    def record_revisions(self, project_id, record_id):
        """Read each immutable judgment and its field-level changes in order."""
        from veda_store import StoreError

        project_id = self._project_id(project_id)
        record_id = self._entity_id(record_id, "record_id")
        with self._read_transaction() as conn:
            project = self._project_row(conn, project_id)
            if project is None:
                raise StoreError("项目不存在", 404)
            rows = self._revision_rows(conn, project_id, record_id)
            if not rows:
                raise StoreError(f"记录不存在：{record_id}", 404)
            before = {}
            revisions = []
            for row in rows:
                record = self._record_from_row(row)
                changes, scope_changes = self._decision_changes(before, record)
                if event_id := record.get("source_event_id"):
                    from veda_conversation import source_event_origin

                    if origin := source_event_origin(conn, project_id, event_id):
                        record["origin"] = origin
                revisions.append({
                    "record": record,
                    "changes": changes,
                    "scope_changes": scope_changes,
                    "is_current": bool(row["is_current"]),
                    "version": row["created_version"],
                    "created_at": row["created_at"],
                })
                before = record
            return {"project_id": project_id, "version": project["version"],
                    "record_id": record_id, "revisions": revisions}

    def save_delivery_impact(self, project_id, expected_version, request_id, impact):
        """Register one pin from a judgment revision to an immutable delivery location."""
        from veda_store import StoreError

        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        impact = self._normalize_impact(impact)
        fingerprint = self._payload_hash({
            "op": "save_delivery_impact", "expected_version": expected_version, "impact": impact,
        })
        with self._transaction(write=True) as conn:
            action, project = self._change_setup(conn, project_id, expected_version, request_id, fingerprint)
            if action == "replay":
                return project
            asset = self._asset_row(conn, project_id, impact["asset_id"])
            revisions = self._revision_rows(conn, project_id, impact["record_id"], impact["record_revision"])
            if not revisions or revisions[0]["revision"] != impact["record_revision"]:
                raise StoreError("指定的判断修订不存在", 404)
            record = self._record_from_row(revisions[0])
            scope_key = impact["scope_key"]
            if scope_key and scope_key not in record.get("scope_decisions", {}):
                raise StoreError("指定的判断修订没有这个范围")
            location = impact["location"]
            existing = conn.execute(
                "SELECT id FROM delivery_impacts WHERE project_id = ? AND asset_id = ? AND record_id = ? "
                "AND location_kind = ? AND location_value = ? AND scope_key = ?",
                (project_id, asset["id"], record["id"], location["kind"], location["value"], scope_key or ""),
            ).fetchone()
            if action == "stale":
                self._review_conflict(conn, project, request_id, fingerprint, expected_version, "delivery_impact",
                                      existing["id"] if existing is not None else asset["id"], impact)
            if existing is not None:
                raise StoreError(f"该交付位置已关联此判断和范围：{existing['id']}", 409)

            required_revision = record["revision"]
            for row in revisions[1:]:
                after = self._record_from_row(row)
                changes, scope_changes = self._decision_changes(record, after)
                if self._affects_scope(changes, scope_changes, scope_key):
                    required_revision = after["revision"]
                record = after

            impact_id = uuid.uuid4().hex
            version = self._bump_project(conn, project_id, project["version"])
            conn.execute(
                "INSERT INTO delivery_impacts(project_id, id, asset_id, record_id, record_revision, "
                "required_revision, location_kind, location_value, scope_key, is_legacy, created_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (project_id, impact_id, asset["id"], impact["record_id"], impact["record_revision"],
                 required_revision, location["kind"], location["value"], scope_key or "", version, self._now()),
            )
            row = self._impact_row(conn, project_id, impact_id)
            response = self._impact_from_row(row, latest_review=None)
            self._refresh_asset_review_flag(conn, project_id, asset["id"])
            self._fts_sync_record(conn, project_id, impact["record_id"])
            return self._save_review_receipt(
                conn, project_id, version, request_id, fingerprint, "delivery_impact_saved", impact_id,
                "关联判断修订和交付位置", None, response,
            )

    def save_delivery_review(self, project_id, expected_version, request_id, review):
        """Append an observed result for the exact asset, position and applicable revision."""
        from veda_store import StoreError

        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        review = self._normalize_review(review)
        fingerprint = self._payload_hash({
            "op": "save_delivery_review", "expected_version": expected_version, "review": review,
        })
        with self._transaction(write=True) as conn:
            action, project = self._change_setup(conn, project_id, expected_version, request_id, fingerprint)
            if action == "replay":
                return project
            impact = self._impact_row(conn, project_id, review["impact_id"])
            self._asset_refs(conn, project_id, [review["evidence_asset_id"]])
            if action == "stale":
                self._review_conflict(conn, project, request_id, fingerprint, expected_version, "delivery_review",
                                      impact["id"], review)
            if impact["superseded"]:
                raise StoreError("该交付已有更精确的定位，请核查具体位置", 409)
            if review["record_revision"] != impact["required_revision"]:
                raise StoreError(f"复核应基于判断修订 {impact['required_revision']}", 409)

            previous = self._latest_review(conn, impact)
            replacements = asset_replacements(conn, project_id)
            if review["result"] == "passed" and (
                self._impact_evidence(conn, project_id, impact, replacements)
                or review["evidence_asset_id"] in replacements
            ):
                raise StoreError("请先复核判断依据，并用未被替代的固定原件登记通过结果。", 409)
            version = self._bump_project(conn, project_id, project["version"])
            review_id = uuid.uuid4().hex
            now = self._now()
            conn.execute(
                "INSERT INTO delivery_review_results(project_id, id, impact_id, record_revision, result, "
                "evidence_asset_id, evidence_location, conclusion, reviewer, created_version, created_at, "
                "verification_check, check_result) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project_id, review_id, impact["id"], review["record_revision"], review["result"],
                 review["evidence_asset_id"], review["evidence_location"], review["conclusion"],
                 review["reviewer"], version, now, review.get("verification_check"), review.get("check_result")),
            )
            result = self._review_from_row({**review, "id": review_id, "created_version": version,
                                            "created_at": now}, impact)
            self._refresh_asset_review_flag(conn, project_id, impact["asset_id"])
            return self._save_review_receipt(
                conn, project_id, version, request_id, fingerprint, "delivery_review_saved", review_id,
                "登记固定交付位置的复核结果", previous, result,
            )

    def _normalize_impact(self, impact):
        from veda_store import StoreError

        required = {"asset_id", "record_id", "record_revision", "location"}
        if not isinstance(impact, dict) or not required <= impact.keys() <= required | {"scope_key"}:
            raise StoreError("impact 需提供 asset_id、record_id、record_revision、location，可选 scope_key")
        location = impact["location"]
        if not isinstance(location, dict) or location.keys() != {"kind", "value"}:
            raise StoreError("location 需提供 kind 和 value")
        kind = location["kind"]
        if kind not in ("file", "page", "section", "scene"):
            raise StoreError("location.kind 无效")
        value = self._text(location["value"], "location.value", self._LOCATION_LIMIT).strip()
        if (kind == "file") != (not value):
            raise StoreError("文件级定位的 value 应为空，页、章节和场景须填写位置")
        scope_key = impact.get("scope_key")
        if scope_key is not None:
            scope_key = self._scope_key(scope_key)
        return {
            "asset_id": self._entity_id(impact["asset_id"], "asset_id"),
            "record_id": self._entity_id(impact["record_id"], "record_id"),
            "record_revision": self._positive_version(impact["record_revision"], "record_revision"),
            "location": {"kind": kind, "value": value},
            "scope_key": scope_key,
        }

    def _normalize_review(self, review):
        from veda_store import StoreError

        required = {"impact_id", "record_revision", "result", "evidence_asset_id",
                    "evidence_location", "conclusion", "reviewer"}
        if not isinstance(review, dict) or not required <= review.keys() <= required | {"verification_check", "check_result"}:
            raise StoreError("review 需提供 impact_id、record_revision、result、evidence_asset_id、"
                             "evidence_location、conclusion、reviewer")
        if review["result"] not in ("passed", "needs_changes"):
            raise StoreError("result 必须是 passed 或 needs_changes")
        return {
            "impact_id": self._entity_id(review["impact_id"], "impact_id"),
            "record_revision": self._positive_version(review["record_revision"], "record_revision"),
            "result": review["result"],
            "evidence_asset_id": self._entity_id(review["evidence_asset_id"], "evidence_asset_id"),
            "evidence_location": self._text(review["evidence_location"], "evidence_location",
                                            self._LOCATION_LIMIT, allow_empty=False),
            "conclusion": self._text(review["conclusion"], "conclusion", self._TEXT_LIMIT, allow_empty=False),
            "reviewer": self._text(review["reviewer"], "reviewer", self._NAME_LIMIT, allow_empty=False),
            **check_fields(self, review),
        }

    @classmethod
    def _scope_key(cls, value):
        return cls._text(value, "scope_key", cls._ID_LIMIT, allow_empty=False).strip()

    @classmethod
    def _normalize_scope_decisions(cls, previous, supplied):
        from veda_store import StoreError

        if not isinstance(supplied, dict):
            raise StoreError("scope_decisions 必须是按范围键索引的对象")
        extras = {"verification_check", "check_result"}
        readonly = {"evidence_stale", "stale_evidence"}
        fields = (set(cls._RECORD_FIELDS) - {
            "id", "revision", "title", "scope_decisions", *extras,
        }) | {"confirmed_by"}
        defaults = {field: "" for field in fields}
        defaults.update(kind="draft", confirmation="none", source_type="user_direct", source_asset_id=None)
        decisions = dict(previous)
        supplied_keys = set()
        for raw_key, patch in supplied.items():
            key = cls._scope_key(raw_key)
            if key in supplied_keys:
                raise StoreError("scope_decisions 包含重复的范围键")
            supplied_keys.add(key)
            if not isinstance(patch, dict) or not patch or not patch.keys() <= fields | extras | readonly:
                raise StoreError(f"范围 {key} 的 scope_decisions 字段无效")
            patch = {field: value for field, value in patch.items() if field not in readonly}
            old = decisions.get(key)
            decision = (old or defaults) | {field: value for field, value in patch.items() if field not in extras}
            for field in extras.intersection(patch):
                decision.pop(field, None)
            decision.update(check_fields(cls, patch))
            if patch.get("confirmation") == "none" and "confirmed_by" not in patch:
                decision["confirmed_by"] = ""
            for field in fields - {"kind", "confirmation", "source_type", "source_asset_id"}:
                decision[field] = cls._text(
                    decision.get(field, defaults[field]), f"scope_decisions.{field}",
                    cls._NAME_LIMIT if field == "confirmed_by" else cls._TEXT_LIMIT,
                    allow_empty=field not in ("scope", "body"),
                )
            for field, options in (("kind", cls._KINDS), ("confirmation", cls._CONFIRMATIONS),
                                   ("source_type", cls._SOURCE_TYPES)):
                if not isinstance(decision[field], str) or decision[field] not in options:
                    raise StoreError(f"scope_decisions.{field} 无效")
            if decision["source_asset_id"] is not None:
                decision["source_asset_id"] = cls._entity_id(decision["source_asset_id"], "source_asset_id")
            if decision["confirmation"] == "none" and decision["confirmed_by"].strip():
                raise StoreError("未确认的范围不能填写确认人")
            if decision["confirmation"] != "none" and any(
                not decision[field].strip() for field in ("source", "quote", "confirmed_by")
            ):
                raise StoreError("范围确认需填写确认人、证据出处和原话")
            cls._validate_confirmation_change(old, decision, patch)
            if not valid_check_result(old, decision, patch):
                decision.pop("check_result", None)
            decisions[key] = decision
        return decisions

    @staticmethod
    def _validate_confirmation_change(before, after, supplied):
        from veda_store import StoreError

        if after["confirmation"] == "none":
            return
        if before is not None and before["confirmation"] != "none":
            claim_changed = any(before[field] != after[field] for field in ("scope", "body"))
            location_changed = any(before[field] != after[field] for field in ("source", "quote", "source_asset_id"))
            evidence_changed = location_changed or any(
                before.get(field) != after.get(field) for field in ("source_type", "confirmed_by")
            )
            if claim_changed or evidence_changed:
                if "confirmation" not in supplied:
                    raise StoreError("修改已确认的结论、范围或依据时，请明确本次 confirmation")
                if claim_changed and not location_changed:
                    raise StoreError("修订确认范围或结论时，请提供针对新内容的证据出处、摘录或固定原件")
            elif before["confirmation"] == after["confirmation"]:
                # Some older records may contain unverified confirmation.
                # An unrelated edit of one of those records retains its history.
                return
        if after["source_type"] == "inferred":
            raise StoreError("推断不能登记为客户确认")

    @classmethod
    def _decision_changes(cls, before, after):
        def differences(old, new, fields):
            return {key: {"before": old.get(key), "after": new.get(key)}
                    for key in fields if old.get(key) != new.get(key)}

        changes = differences(before, after, (key for key in cls._RECORD_FIELDS
                                               if key not in ("id", "revision", "scope_decisions")))
        old_scopes = before.get("scope_decisions", {})
        new_scopes = after.get("scope_decisions", {})
        scope_changes = {}
        for key in sorted(old_scopes.keys() | new_scopes.keys()):
            old = old_scopes.get(key, {})
            new = new_scopes.get(key, {})
            fields = differences(old, new, sorted(old.keys() | new.keys()))
            if fields:
                scope_changes[key] = fields
        return changes, scope_changes

    @staticmethod
    def _affects_scope(changes, scope_changes, scope_key):
        if changes.keys() - {"check_result"}:
            return True
        relevant_scopes = [scope_changes.get(scope_key, {})] if scope_key else scope_changes.values()
        return any(fields.keys() - {"check_result"} for fields in relevant_scopes)

    def _revision_rows(self, conn, project_id, record_id, at_least=1):
        return conn.execute(
            self._RECORD_SELECT + " WHERE r.project_id = ? AND r.id = ? AND r.revision >= ? ORDER BY r.revision",
            (project_id, record_id, at_least),
        ).fetchall()

    def _impact_rows(self, conn, project_id, *, asset_id=None, record_id=None, impact_id=None):
        conditions = ["i.project_id = ?"]
        params = [project_id]
        for column, value in (("asset_id", asset_id), ("record_id", record_id), ("id", impact_id)):
            if value is not None:
                conditions.append(f"i.{column} = ?")
                params.append(value)
        return conn.execute(
            f"SELECT i.*, a.name AS asset_name, a.sha256 AS asset_sha256, ({self._SUPERSEDED}) AS superseded "
            "FROM delivery_impacts AS i "
            "JOIN assets AS a ON (a.project_id, a.id) = (i.project_id, i.asset_id) "
            f"WHERE {' AND '.join(conditions)} ORDER BY i.created_version, i.id", params,
        )

    def _impact_row(self, conn, project_id, impact_id):
        from veda_store import StoreError

        row = self._impact_rows(conn, project_id, impact_id=impact_id).fetchone()
        if row is None:
            raise StoreError("交付影响关系不存在", 404)
        return row

    def _delivery_impacts(self, conn, project_id, asset_id=None, record_id=None, include_history=False):
        impacts = []
        replacements = asset_replacements(conn, project_id)
        for row in self._impact_rows(conn, project_id, asset_id=asset_id, record_id=record_id):
            if row["superseded"] and not include_history:
                continue
            view = self._impact_from_row(row, self._latest_review(conn, row))
            record = self._record_revision_row(conn, project_id, row["record_id"], row["required_revision"])
            evidence = self._record_from_row(record) if record is not None else None
            if evidence is not None:
                scope = evidence.get("scope_decisions", {}).get(row["scope_key"], {})
                check = scope.get("verification_check") or evidence.get("verification_check")
                if check:
                    view["verification_check"] = check
            current_review = view["latest_review"]
            stale = self._impact_evidence(conn, project_id, row, replacements, record=evidence)
            if current_review and current_review["evidence_asset_id"] in replacements:
                review_source = current_review["evidence_asset_id"]
                stale.append({
                    "asset_id": review_source, "replacement_asset_id": latest_replacement(review_source, replacements),
                    "source": "review",
                })
            if stale:
                mark_stale(view, stale)
                if view["status"] == "passed":
                    view["status"] = "unchecked"
            if include_history:
                history = conn.execute(
                    "SELECT * FROM delivery_review_results WHERE project_id = ? AND impact_id = ? "
                    "ORDER BY created_version", (project_id, row["id"]),
                )
                view["review_history"] = [self._review_from_row(result, row) for result in history]
            impacts.append(view)
        return impacts

    def _impact_evidence(self, conn, project_id, impact, replacements, *, record=None):
        if record is None:
            row = self._record_revision_row(conn, project_id, impact["record_id"], impact["required_revision"])
            if row is None:
                return []
            record = self._record_from_row(row)
        record = expose_record_evidence(conn, project_id, record, replacements)
        scope_key = impact["scope_key"]
        return [reason for reason in record.get("stale_evidence", ())
                if not scope_key or reason.get("scope_key") in (None, scope_key)]

    def _latest_review(self, conn, impact):
        row = conn.execute(
            "SELECT * FROM delivery_review_results WHERE project_id = ? AND impact_id = ? "
            "AND record_revision = ? ORDER BY created_version DESC LIMIT 1",
            (impact["project_id"], impact["id"], impact["required_revision"]),
        ).fetchone()
        return self._review_from_row(row, impact) if row is not None else None

    @staticmethod
    def _impact_from_row(row, latest_review):
        return {
            **{field: row[field] for field in (
                "id", "project_id", "asset_id", "asset_name", "asset_sha256", "record_id", "record_revision",
                "required_revision", "created_version", "created_at",
            )},
            "location": {"kind": row["location_kind"], "value": row["location_value"]},
            "scope_key": row["scope_key"] or None,
            "legacy": bool(row["is_legacy"]),
            "superseded": bool(row["superseded"]),
            "status": "unchecked" if latest_review is None else latest_review["result"],
            "latest_review": latest_review,
        }

    @staticmethod
    def _review_from_row(row, impact):
        return {
            **{field: row[field] for field in (
                "id", "impact_id", "record_revision", "result", "evidence_asset_id", "evidence_location",
                "conclusion", "reviewer", "created_version", "created_at",
            )},
            "asset_id": impact["asset_id"],
            "record_id": impact["record_id"],
            "location": {"kind": impact["location_kind"], "value": impact["location_value"]},
            **{field: row[field] for field in ("verification_check", "check_result")
               if field in row.keys() and row[field]},
        }

    def _refresh_asset_review_flag(self, conn, project_id, asset_id):
        active = self._delivery_impacts(conn, project_id, asset_id=asset_id)
        conn.execute(
            "UPDATE assets SET needs_review = ? WHERE project_id = ? AND id = ?",
            (int(any(impact["status"] != "passed" for impact in active)), project_id, asset_id),
        )

    def _invalidate_affected_deliveries(self, conn, project_id, before, after):
        changes, scope_changes = self._decision_changes(before, after)
        if not (changes or scope_changes):
            return []
        affected = []
        for impact in self._impact_rows(conn, project_id, record_id=after["id"]):
            if impact["superseded"] or not self._affects_scope(changes, scope_changes, impact["scope_key"]):
                continue
            conn.execute(
                "UPDATE delivery_impacts SET required_revision = ? WHERE project_id = ? AND id = ?",
                (after["revision"], project_id, impact["id"]),
            )
            conn.execute(
                "UPDATE assets SET needs_review = 1 WHERE project_id = ? AND id = ?",
                (project_id, impact["asset_id"]),
            )
            affected.append({
                "id": impact["id"], "asset_id": impact["asset_id"], "scope_key": impact["scope_key"] or None,
                "location": {"kind": impact["location_kind"], "value": impact["location_value"]},
                "previous_required_revision": impact["required_revision"], "required_revision": after["revision"],
            })
        return affected

    @classmethod
    def _migrate_legacy_impacts(cls, conn):
        rows = conn.execute("SELECT project_id, id, record_refs_json, created_version, created_at FROM assets")
        for project_id, asset_id, refs_json, version, created_at in rows:
            refs = json.loads(refs_json)
            current_revisions = {
                ref["id"]: conn.execute(
                    "SELECT revision FROM record_versions WHERE project_id = ? AND id = ? AND is_current = 1",
                    (project_id, ref["id"]),
                ).fetchone()[0]
                for ref in refs
            }
            cls._add_file_impacts(conn, project_id, asset_id, refs, version, created_at, current_revisions)

    @classmethod
    def _add_file_impacts(cls, conn, project_id, asset_id, refs, version, created_at, current_revisions=None):
        for ref in refs:
            record_id, revision = ref["id"], ref["revision"]
            identity = cls._json([project_id, asset_id, record_id, revision]).encode()
            impact_id = "file-" + hashlib.sha256(identity).hexdigest()
            required = current_revisions[record_id] if current_revisions is not None else revision
            conn.execute(
                "INSERT INTO delivery_impacts(project_id, id, asset_id, record_id, record_revision, "
                "required_revision, location_kind, location_value, scope_key, is_legacy, created_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'file', '', '', 1, ?, ?) ON CONFLICT(project_id, id) DO NOTHING",
                (project_id, impact_id, asset_id, record_id, revision, required, version, created_at),
            )

    def _review_conflict(self, conn, project, request_id, fingerprint, expected_version, operation, entity_id, proposal):
        from veda_store import StoreError

        version = project["version"]
        message = self._stale_message(version, expected_version)
        self._store_conflict(
            conn, project["id"], request_id, fingerprint, version, f"{operation}_conflict_proposal",
            entity_id, "保留过期版本的交付复核提议", None, proposal,
            {"expected_version": expected_version, "current_version": version}, message,
        )
        conn.commit()
        raise StoreError(message, 409)

    def _save_review_receipt(self, conn, project_id, version, request_id, fingerprint, event_type,
                             entity_id, summary, before, result):
        self._insert_history(conn, project_id, version, event_type, entity_id, summary,
                             before, result, request_id, {})
        response = {**result, "version": version}
        self._store_request(conn, project_id, request_id, fingerprint, 200, response, None)
        return response
