"""Prepare and publish a handoff using the existing ledger write receipts."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import uuid


_CHECKPOINT_FIELDS = ("done", "next_step", "checked", "unchecked")
_CLOSEOUT_DISPLAY_LIMIT = 8


def _error(message, status=400):
    from veda_store import StoreError

    return StoreError(message, status)


def _object(value, fields, field):
    if not isinstance(value, dict) or any(key not in fields for key in value):
        raise _error(f"{field} 必须是对象，并使用支持的字段")
    return value


def _array(value, field):
    if not isinstance(value, list):
        raise _error(f"{field} 必须是数组")
    if len(value) > 10_000:
        raise _error(f"{field} 过多")
    return value


class HandoffMixin:
    _HANDOFF_SCHEMA = """
    CREATE TABLE IF NOT EXISTS handoff_runs (
        project_id TEXT NOT NULL,
        id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        expected_version INTEGER NOT NULL,
        payload_hash TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        checkpoint_request_id TEXT NOT NULL,
        failure_json TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, id),
        UNIQUE (project_id, request_id),
        UNIQUE (project_id, checkpoint_request_id),
        FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    """

    def preview_handoff(self, project_id, expected_version, handoff):
        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        with self._read_transaction() as conn:
            project = self._handoff_project(conn, project_id)
            plan, _ = self._prepare_handoff(conn, project_id, handoff, stale=project["version"] != expected_version)
            return self._handoff_projection(plan, expected_version, project["version"])

    def save_handoff(self, project_id, expected_version, request_id, handoff=None):
        """Stage a plan once, then publish it or resume it by its request ID."""

        from veda_store import StoreError

        project_id = self._project_id(project_id)
        expected_version = self._version(expected_version)
        request_id = self._request_id(request_id)
        signature = None if handoff is None else self._payload_hash(handoff)
        with self._transaction(write=True) as conn:
            project = self._handoff_project(conn, project_id)
            row = self._handoff_row(conn, project_id, "request_id", request_id)
            if row is not None:
                if expected_version != row["expected_version"] or (
                    signature is not None and signature != row["payload_hash"]
                ):
                    raise _error("request_id 已用于另一份交接请求", 409)
                handoff_id = row["id"]
            else:
                if handoff is None:
                    raise _error("没有该请求编号的交接，请先提交交接内容", 404)
                stale = project["version"] != expected_version
                plan, blobs = self._prepare_handoff(conn, project_id, handoff, stale=stale)
                if stale:
                    plan["issues"].append(self._handoff_version_issue(project["version"], expected_version))
                handoff_id = uuid.uuid4().hex
                checkpoint_request_id = self._handoff_operation_id()
                for sha256, content in blobs.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO blobs(sha256, size, content) VALUES (?, ?, ?)",
                        (sha256, len(content), sqlite3.Binary(content)),
                    )
                conn.execute(
                    "INSERT INTO handoff_runs(project_id, id, request_id, expected_version, payload_hash, "
                    "plan_json, checkpoint_request_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (project_id, handoff_id, request_id, expected_version, signature,
                     self._json(plan), checkpoint_request_id, self._now()),
                )

        with self._read_transaction() as conn:
            project = self._handoff_project(conn, project_id)
            row = self._handoff_row(conn, project_id, "id", handoff_id)
            plan = json.loads(row["plan_json"])
            receipts = self._handoff_receipts(conn, row, plan)
            result = self._handoff_result(conn, row, plan, receipts, project["version"])
        if result["status"] in {"published", "conflict"} or plan["issues"]:
            return result

        # Every ordinary write commits its own idempotency receipt. If a
        # process disappears here, another process can resume just the missing
        # operations, using the version reached by the last recorded write.
        version = expected_version
        linked_assets = []
        step_id = None
        step = "record"
        try:
            for record in plan["records"]:
                step_id = record["step_id"]
                saved = receipts.get(step_id)
                if saved is None:
                    saved = self.save_record(project_id, version, step_id, record.get("write", record["after"]))
                version = saved["version"]
            step = "asset"
            for asset in plan["assets"]:
                step_id = asset["step_id"]
                if step_id is None:
                    linked_assets.append(asset["id"])
                    continue
                saved = receipts.get(step_id)
                if saved is None:
                    with self._read_transaction() as conn:
                        content = conn.execute("SELECT content FROM blobs WHERE sha256 = ?", (asset["sha256"],)).fetchone()
                    if content is None or hashlib.sha256(content["content"]).hexdigest() != asset["sha256"]:
                        raise _error(f"《{asset['name']}》的交接原件校验失败")
                    saved = self.save_asset(project_id, version, step_id, asset["name"], content["content"],
                                            asset["record_ids"], asset["location"])
                linked_assets.append(saved["id"])
                version = saved["version"]
            step = "checkpoint"
            step_id = row["checkpoint_request_id"]
            self.save_checkpoint(project_id, version, step_id, **plan["checkpoint"],
                                 record_ids=plan["record_ids"], asset_ids=linked_assets)
        except StoreError as error:
            with self._transaction(write=True) as conn:
                conn.execute(
                    "UPDATE handoff_runs SET failure_json = ? WHERE project_id = ? AND id = ?",
                    (self._json({"step_id": step_id, "step": step, "message": str(error), "status": error.status}),
                     project_id, handoff_id),
                )
        return self.get_handoff(project_id, handoff_id)

    def get_handoff(self, project_id, handoff_id=None, request_id=None):
        project_id = self._project_id(project_id)
        if (handoff_id is None) == (request_id is None):
            raise _error("需提供 handoff_id 或 request_id 其中一项")
        field, key = ("request_id", self._request_id(request_id)) if handoff_id is None else (
            "id", self._entity_id(handoff_id, "handoff_id"),
        )
        with self._read_transaction() as conn:
            project = self._handoff_project(conn, project_id)
            row = self._handoff_row(conn, project_id, field, key)
            if row is None:
                raise _error("交接不存在", 404)
            plan = json.loads(row["plan_json"])
            receipts = self._handoff_receipts(conn, row, plan)
            return self._handoff_result(conn, row, plan, receipts, project["version"])

    def list_handoffs(self, project_id, *, limit=None):
        project_id = self._project_id(project_id)
        if limit is not None:
            self._positive_version(limit, "limit")
        with self._read_transaction() as conn:
            return self._list_handoffs(conn, project_id, limit=limit)

    def _list_handoffs(self, conn, project_id, *, limit=None):
        project = self._handoff_project(conn, project_id)
        results = []
        for row in conn.execute(
            "SELECT * FROM handoff_runs WHERE project_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (project_id, -1 if limit is None else limit),
        ):
            plan = json.loads(row["plan_json"])
            receipts = self._handoff_receipts(conn, row, plan)
            status, issues = self._handoff_status(row, plan, receipts, project["version"])
            checkpoint = receipts.get(row["checkpoint_request_id"]) or {}
            done = plan["checkpoint"]["done"]
            results.append({
                **{field: row[field] for field in ("id", "request_id", "project_id", "expected_version", "created_at")},
                "status": status, "issues": issues, "project_version": project["version"],
                "version": checkpoint.get("version"), "checkpoint_id": checkpoint.get("id"),
                "done": done[:240] + "…" if len(done) > 240 else done,
            })
        return results

    def _enrich_handoff_checkpoint(self, conn, project_id, checkpoint):
        # The checkpoint history and its request receipt are committed by the
        # same transaction. No second write is needed to link the handoff.
        row = conn.execute(
            "SELECT h.* FROM history e JOIN handoff_runs h "
            "ON e.project_id = h.project_id AND e.request_id = h.checkpoint_request_id "
            "WHERE e.project_id = ? AND e.entity_id = ? AND e.event_type = 'checkpoint_saved'",
            (project_id, checkpoint["id"]),
        ).fetchone()
        if row is None:
            return checkpoint
        project = self._handoff_project(conn, project_id)
        plan = json.loads(row["plan_json"])
        receipts = self._handoff_receipts(conn, row, plan)
        result = self._handoff_result(conn, row, plan, receipts, project["version"])
        return {**checkpoint, "handoff": result["checkpoint"]["handoff"]}

    @staticmethod
    def _handoff_operation_id():
        return "handa-" + uuid.uuid4().hex

    def _handoff_project(self, conn, project_id):
        project = self._project_row(conn, project_id)
        if project is None:
            raise _error("项目不存在", 404)
        return project

    @staticmethod
    def _handoff_row(conn, project_id, field, key):
        return conn.execute(
            f"SELECT * FROM handoff_runs WHERE project_id = ? AND {field} = ?", (project_id, key),
        ).fetchone()

    def handoff_closeout(self, project_id, *, workspace_changes=()):
        """Read the project checks for a host reminder without modifying the ledger."""
        project_id = self._project_id(project_id)
        with self._read_transaction() as conn:
            return self._closeout_checks(conn, project_id, workspace_changes)

    def _closeout_checks(self, conn, project_id, workspace_changes, proposed_assets=()):
        from veda_tasks import _pending_items

        material = self._project_material(conn, project_id)
        latest = self._latest_checkpoint(conn, project_id)
        previous = self._latest_checkpoint(conn, project_id, formal=True)
        previous_handoff = (previous or {}).get("handoff") or {}
        current_items = [{"record": record, "method": None} for record in material["records"]]
        pending = _pending_items(previous_handoff, latest, current_items, "record", include_unconfirmed_adopted=True)
        if latest and previous and latest["id"] != previous["id"] and previous["unchecked"] != latest["unchecked"]:
            if previous["unchecked"]:
                pending.insert(0, {"text": previous["unchecked"], "source": "checkpoint"})
        reviews = [item for item in self._delivery_impacts(conn, project_id) if item["status"] != "passed"]
        selected = []
        for item in previous_handoff.get("assets", ()):
            if item["role"] == "continue":
                selected.append({key: item[key] for key in ("id", "name", "sha256", "created_version")})

        registered = {(item["name"], item["sha256"]) for item in material["assets"]}
        attached = {(item["name"], item.get("sha256")) for item in proposed_assets if item.get("sha256")}
        known_names = {name for name, _ in registered | attached}
        changes = []
        for change in workspace_changes:
            pair = (change["name"], change.get("sha256"))
            if pair in attached:
                status = "attached"
            elif pair in registered:
                status = "registered"
            elif pair[1] is None and pair[0] in known_names:
                status = "unverified"
            else:
                status = "possibly_unregistered"
            changes.append({**change, "status": status})

        messages = []
        if pending:
            messages.append(f"待确认或上次未结共 {len(pending)} 项。交接时核对是否继续保留，确认状态变化须有依据。")
            messages.extend(item["text"] for item in pending[:_CLOSEOUT_DISPLAY_LIMIT])
        if reviews:
            messages.append(f"待复核交付位置共 {len(reviews)} 处。")
            messages.extend(f"《{item['asset_name']}》 · {item['location']['value']}"
                            for item in reviews[:_CLOSEOUT_DISPLAY_LIMIT])
        if previous:
            messages.append(f"最近正式交接登记版本 v{previous['version']}。")
        if selected:
            messages.extend(f"上次选定续改《{item['name']}》 · 文件登记版本 v{item['created_version']}"
                            for item in selected[:_CLOSEOUT_DISPLAY_LIMIT])
        labels = {
            "possibly_unregistered": "工作区可能有未登记的交付",
            "registered": "工作区文件已登记，请核对本次是否要选入交接",
            "unverified": "工作区文件的固定版本待核对",
            "attached": "本次交接已选入或计划登记",
        }
        messages.extend(f"{labels[item['status']]}《{item['name']}》" for item in changes[:_CLOSEOUT_DISPLAY_LIMIT])
        for label, items in (("待确认或上次未结事项", pending), ("复核位置", reviews),
                             ("上次选定续改文件", selected), ("工作区交付提示", changes)):
            if len(items) > _CLOSEOUT_DISPLAY_LIMIT:
                messages.append(f"另有 {len(items) - _CLOSEOUT_DISPLAY_LIMIT} 项{label}，可在项目底账或结构化核对结果中查看。")
        messages.append("请对照本轮实际新增或修改的交付，核对固定新版、待确认事项和待复核位置，再提交交接。")
        return {
            "pending_items": pending,
            "delivery_reviews": reviews,
            "previous_delivery": {
                "handoff_id": previous_handoff.get("id"), "version": previous["version"], "assets": selected,
            } if previous else None,
            "workspace_changes": changes,
            "messages": messages,
        }

    def _prepare_handoff(self, conn, project_id, handoff, *, stale):
        _object(handoff, {*_CHECKPOINT_FIELDS, "records", "assets", "pending_items", "record_ids", "workspace_changes"}, "handoff")
        checkpoint = {field: self._text(handoff.get(field, ""), field, self._TEXT_LIMIT)
                      for field in _CHECKPOINT_FIELDS}
        if not any(value.strip() for value in checkpoint.values()):
            raise _error("交接需要填写已完成、待核查或下一步")
        pending_items = [self._text(item, "pending_items", self._TEXT_LIMIT, allow_empty=False)
                         for item in _array(handoff.get("pending_items", []), "pending_items")]
        record_ids = self._id_list(handoff.get("record_ids", []), "record_ids")
        records, issues = [], []
        for supplied in _array(handoff.get("records", []), "records"):
            record, issue = self._prepare_handoff_record(conn, project_id, supplied, stale=stale)
            records.append(record)
            if issue is not None:
                issues.append(issue)
        changed_ids = {record["after"]["id"] for record in records}
        if len(changed_ids) != len(records):
            raise _error("一条记录在一次交接中只能修改一次")
        saved_ids = [record.get("write", record["after"])["id"] for record in records]
        prior_ids = [record["before"]["id"] for record in records if record["mode"] == "candidate"
                     and record["before"] is not None]
        for record_id in record_ids:
            if record_id not in saved_ids:
                self._record_refs(conn, project_id, [record_id])

        assets, blobs = [], {}
        for supplied in _array(handoff.get("assets", []), "assets"):
            asset, content, issue = self._prepare_handoff_asset(conn, project_id, supplied, saved_ids)
            assets.append(asset)
            if content is not None:
                blobs[asset["sha256"]] = content
            if issue is not None:
                issues.append(issue)
        asset_ids = [asset["id"] for asset in assets if asset["id"] is not None]
        if len(set(asset_ids)) != len(asset_ids):
            raise _error("同一固定文件在一次交接中只能指定一个用途")
        workspace_changes = []
        for supplied in _array(handoff.get("workspace_changes", []), "workspace_changes"):
            _object(supplied, {"name", "sha256"}, "workspace_changes[]")
            name = self._text(supplied.get("name"), "workspace_changes[].name", self._NAME_LIMIT, allow_empty=False)
            if name in {".", ".."} or "/" in name or "\\" in name:
                raise _error("workspace_changes[].name 仅填写文件名，不填写路径")
            change = {"name": name}
            if "sha256" in supplied:
                digest = supplied["sha256"]
                if (not isinstance(digest, str) or len(digest) != 64
                        or any(char not in "0123456789abcdefABCDEF" for char in digest)):
                    raise _error("workspace_changes[].sha256 需要是由 64 个十六进制字符组成的摘要")
                change["sha256"] = digest.lower()
            workspace_changes.append(change)
        return {
            "checkpoint": checkpoint, "records": records, "assets": assets, "issues": issues,
            "record_ids": list(dict.fromkeys([*record_ids, *prior_ids, *saved_ids])),
            "pending_items": list(dict.fromkeys(pending_items)),
            "closeout": self._closeout_checks(conn, project_id, workspace_changes, assets),
        }, blobs

    def _prepare_handoff_record(self, conn, project_id, supplied, *, stale):
        from veda_store import StoreError

        _object(supplied, {"record", "mode", "confirmed_by"}, "records[]")
        patch = supplied.get("record")
        if not isinstance(patch, dict):
            raise _error("records[].record 必须是对象")
        self._validate_record_keys(patch)
        record_id = patch.get("id")
        before_row = None
        if record_id is not None:
            before_row = self._current_record_row(conn, project_id, self._entity_id(record_id, "record.id"))
        before = self._record_from_row(before_row) if before_row is not None else None
        prior_kind = before["kind"] if before is not None else "note"
        mode = supplied.get("mode", "candidate" if patch.get("kind", prior_kind) == "draft" else "save")
        if mode not in ("save", "candidate"):
            raise _error("records[].mode 仅支持 save 或 candidate")
        confirmed_by = self._text(supplied.get("confirmed_by", ""), "confirmed_by", self._NAME_LIMIT)
        try:
            return self._plan_handoff_record(conn, project_id, patch, before, mode, confirmed_by)
        except StoreError as error:
            if not stale:
                raise
            # A concurrent decision can make a valid earlier patch fail the
            # current confirmation guard. Keep the submitted changes for review.
            record_id = record_id or uuid.uuid4().hex
            proposal = {**(before or {}), "confirmation": "none", **patch, "id": record_id}
            return {
                "mode": mode, "before": before, "after": proposal, "confirmed_by": confirmed_by,
                "submitted_patch": patch, "step_id": None,
            }, {"code": "record_requires_rebase", "record_id": record_id, "message": str(error)}

    def _plan_handoff_record(self, conn, project_id, patch, before, mode, confirmed_by):
        patch = self._separate_inference(patch, before or {}, mode == "candidate")
        after = self._normalize_record(conn, project_id, patch)
        if after["source_type"] == "inferred":
            if confirmed_by.strip():
                raise _error("助手推断不能填写客户确认")
            after["kind"] = "draft"
            mode = "candidate"
        before_scopes = {} if before is None else before.get("scope_decisions", {})
        if any(scope["source_type"] == "inferred" and scope != before_scopes.get(key)
               for key, scope in after.get("scope_decisions", {}).items()):
            mode = "candidate"
        if mode == "candidate" and "confirmation" not in patch:
            after["confirmation"] = "none"
        if after["confirmation"] != "none":
            evidence = {"confirmed_by": confirmed_by, **{key: after[key] for key in ("scope", "source", "quote")}}
            for field, value in evidence.items():
                self._text(value, field, self._TEXT_LIMIT, allow_empty=False)
        elif confirmed_by.strip():
            raise _error("未确认的判断不能填写确认人")
        self._validate_record_evidence(conn, project_id, after, before)
        current_revision = before["revision"] if before is not None else None
        issue = None
        if "revision" in patch and patch["revision"] != current_revision:
            issue = {"code": "record_revision_changed", "record_id": after["id"],
                     "message": f"记录《{after['title']}》修订已变更，请按现行判断重新预览。",
                     "expected_revision": patch["revision"], "current_revision": current_revision}
        after["revision"] = (current_revision or 0) + 1
        record = {"mode": mode, "before": before, "after": after, "confirmed_by": confirmed_by,
                  "step_id": self._handoff_operation_id()}
        if mode == "candidate":
            write = {**after, "kind": "draft", "confirmation": "none"}
            prior_is_draft = before is not None and before["kind"] == "draft" and before["confirmation"] == "none"
            scoped_draft = all(scope["kind"] == "draft" and scope["confirmation"] == "none" for scope in before_scopes.values())
            if before is not None and not (prior_is_draft and scoped_draft):
                write.update(id=uuid.uuid4().hex, revision=1)
            if "scope_decisions" in after:
                write["scope_decisions"] = {
                    key: {**scope, "kind": "draft", "confirmation": "none", "confirmed_by": ""}
                    for key, scope in after["scope_decisions"].items()
                }
            record["write"] = write
        return record, issue

    @staticmethod
    def _separate_inference(patch, before, candidate):
        if patch.get("source_type", before.get("source_type")) == "inferred":
            if patch.get("confirmation", "none") != "none":
                raise _error("助手推断不能填写客户确认")
            patch = {**patch, "confirmation": "none"}
        elif candidate:
            patch = {"confirmation": "none", **patch}
        scopes = patch.get("scope_decisions")
        if isinstance(scopes, dict):
            old = before.get("scope_decisions", {})
            scopes = dict(scopes)
            for key, scope in scopes.items():
                if not isinstance(key, str) or not isinstance(scope, dict) or not scope:
                    continue
                if scope.get("source_type", old.get(key.strip(), {}).get("source_type")) == "inferred":
                    if scope.get("confirmation", "none") != "none" or scope.get("confirmed_by", ""):
                        raise _error("助手推断的适用范围不能填写客户确认")
                    scopes[key] = {**scope, "confirmation": "none"}
                elif candidate:
                    scopes[key] = {"confirmation": "none", **scope}
            patch = {**patch, "scope_decisions": scopes}
        return patch

    def _prepare_handoff_asset(self, conn, project_id, supplied, saved_ids):
        _object(supplied, {"role", "asset_id", "request_id", "name", "sha256", "content_base64", "record_ids", "location"},
                "assets[]")
        role = supplied.get("role")
        if role not in ("continue", "reference"):
            raise _error("assets[].role 仅支持 continue 或 reference")
        match_keys = [key for key in ("asset_id", "request_id", "content_base64") if key in supplied]
        if len(match_keys) > 1:
            raise _error("交接文件只能指定 asset_id、request_id 或 content_base64 其中一项")
        name = self._text(supplied.get("name", ""), "name", self._NAME_LIMIT, allow_empty="name" not in supplied)
        expected_digest = supplied.get("sha256")
        if "sha256" in supplied and (
            not isinstance(expected_digest, str) or len(expected_digest) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in expected_digest)
        ):
            raise _error("sha256 需要是由 64 个十六进制字符组成的摘要")
        if expected_digest is not None:
            expected_digest = expected_digest.lower()
        if "content_base64" in supplied:
            name = self._text(name, "name", self._NAME_LIMIT, allow_empty=False)
            try:
                content = self._content(base64.b64decode(supplied["content_base64"], validate=True))
            except (TypeError, ValueError) as error:
                raise _error("content_base64 需要是有效的 Base64 内容") from error
            digest = hashlib.sha256(content).hexdigest()
            if expected_digest is not None and digest != expected_digest:
                raise _error(f"《{name}》的交接原件校验值不一致")
            record_ids = self._id_list(supplied.get("record_ids", []), "record_ids")
            self._record_refs(conn, project_id, [record_id for record_id in record_ids if record_id not in saved_ids])
            return {
                "id": None, "name": name, "sha256": digest, "size": len(content), "role": role,
                "location": self._text(supplied.get("location", ""), "location", self._LOCATION_LIMIT),
                "record_ids": record_ids, "step_id": self._handoff_operation_id(),
            }, content, None

        if "record_ids" in supplied or "location" in supplied:
            raise _error("已登记文件沿用其固定关联和位置")
        if not match_keys:
            name = self._text(name, "name", self._NAME_LIMIT, allow_empty=False)
            candidates = [self._asset_from_row(row) for row in conn.execute(
                "SELECT * FROM assets WHERE project_id = ? AND name = ? ORDER BY created_version DESC, id",
                (project_id, name),
            )]
            reason = "有多份同名固定文件" if len(candidates) > 1 else "需要指定固定文件版本"
            return {"id": None, "name": name, "role": role, "step_id": None}, None, {
                "code": "asset_choice_required", "name": name, "role": role, "candidates": candidates,
                "message": f"《{name}》{reason}，请按资产 ID 选定。",
            }

        if "asset_id" in supplied:
            asset_id = self._entity_id(supplied["asset_id"], "asset_id")
        else:
            receipt_id = self._request_id(supplied["request_id"])
            receipt = conn.execute(
                "SELECT entity_id FROM history WHERE project_id = ? AND request_id = ? AND event_type = 'asset_saved'",
                (project_id, receipt_id),
            ).fetchone()
            if receipt is None:
                return {"id": None, "name": name, "role": role, "step_id": None}, None, {
                    "code": "asset_receipt_missing", "request_id": receipt_id,
                    "message": f"当前项目没有编号为 {receipt_id} 的原件保存回执。",
                }
            asset_id = receipt["entity_id"]
        asset = self._asset_from_row(self._asset_row(conn, project_id, asset_id))
        if (expected_digest is not None and asset["sha256"] != expected_digest) or (name and asset["name"] != name):
            raise _error(f"固定资产 {asset_id} 与提交的名称或 SHA-256 不一致", 409)
        return {**asset, "role": role, "step_id": None}, None, None

    @staticmethod
    def _handoff_receipts(conn, row, plan):
        step_ids = [entry["step_id"] for entry in (*plan["records"], *plan["assets"]) if entry["step_id"]]
        step_ids.append(row["checkpoint_request_id"])
        receipts = {}
        for step_id in step_ids:
            result = conn.execute(
                "SELECT status, response_json FROM request_log WHERE project_id = ? AND request_id = ?",
                (row["project_id"], step_id),
            ).fetchone()
            if result is not None and result["status"] == 200:
                receipts[step_id] = json.loads(result["response_json"])
        return receipts

    def _handoff_status(self, row, plan, receipts, current_version):
        if row is not None and row["checkpoint_request_id"] in receipts:
            return "published", []
        status = "ready" if row is None else "in_progress"
        issues = list(plan["issues"])
        preflight_conflict = {"record_revision_changed", "project_version_changed"}
        if any(issue["code"] in preflight_conflict for issue in issues):
            status = "conflict"
        elif issues:
            status = "pending"
        expected_version = row["expected_version"] if row is not None else current_version
        next_version = max((receipt["version"] for receipt in receipts.values()), default=expected_version)
        if current_version != next_version:
            status = "conflict"
            version_issue = self._handoff_version_issue(current_version, next_version)
            if version_issue not in issues:
                issues.append(version_issue)
        if row is not None and row["failure_json"]:
            failure = json.loads(row["failure_json"])
            if failure["step_id"] not in receipts:
                if status != "conflict":
                    status = "conflict" if failure["status"] == 409 else "pending"
                issues.append({"code": "step_failed", "step": failure["step"], "message": failure["message"]})
        return status, issues

    def _handoff_version_issue(self, current_version, expected_version):
        return {
            "code": "project_version_changed", "message": self._stale_message(current_version, expected_version),
            "expected_version": expected_version, "current_version": current_version,
        }

    def _handoff_projection(self, plan, expected_version, current_version, *, row=None, receipts=None, conn=None):
        receipts = {} if receipts is None else receipts
        if row is None and expected_version != current_version:
            version_issue = self._handoff_version_issue(current_version, expected_version)
            plan = {**plan, "issues": [*plan["issues"], version_issue]}
        status, issues = self._handoff_status(row, plan, receipts, current_version)
        records = []
        for record in plan["records"]:
            projected = {key: record[key] for key in ("mode", "before", "after", "confirmed_by")}
            if "submitted_patch" in record:
                projected["submitted_patch"] = record["submitted_patch"]
            projected["saved_record"] = receipts.get(record["step_id"])
            projected["status"] = "candidate" if record["mode"] == "candidate" else (
                "saved" if record["step_id"] in receipts else "planned"
            )
            records.append(projected)
        assets = []
        for asset in plan["assets"]:
            projected = {"sha256": None, "created_version": None, "location": "", "needs_review": False}
            projected.update({key: value for key, value in asset.items() if key != "step_id"})
            if asset["step_id"] in receipts:
                projected.update(receipts[asset["step_id"]])
            if projected["id"] is not None:
                projected["status"] = "registered"
                if row is not None:
                    projected["needs_review"] = bool(self._asset_row(conn, row["project_id"], projected["id"])["needs_review"])
            else:
                projected["status"] = "planned" if asset["step_id"] else "unresolved"
            assets.append(projected)
        result = {
            **plan["checkpoint"], "assets": assets, "records": records, "record_ids": plan["record_ids"],
            "pending_items": plan["pending_items"], "status": status, "issues": issues, "checkpoint": None,
            "expected_version": expected_version, "project_version": current_version, "version": None,
        }
        if "closeout" in plan:
            result["closeout"] = plan["closeout"]
        return result

    def _handoff_result(self, conn, row, plan, receipts, project_version):
        result = self._handoff_projection(plan, row["expected_version"], project_version,
                                          row=row, receipts=receipts, conn=conn)
        result.update({field: row[field] for field in ("id", "request_id", "project_id", "created_at")})
        checkpoint = receipts.get(row["checkpoint_request_id"])
        if checkpoint is not None:
            result["checkpoint"] = {**checkpoint, "handoff": {
                field: result[field] for field in ("id", "request_id", "assets", "records", "pending_items")
            }}
            result["version"] = checkpoint["version"]
        return result
