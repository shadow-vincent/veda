"""Project-scoped host reminders and a portable Markdown handoff."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shlex
import sqlite3
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from veda_content import MAX_FILE_BYTES
from veda_store import Store, StoreError
from veda_tasks import _CONFIRMATION, _KIND, _RELATION, _SOURCE, _pending_items, build_task_context
from veda_vault import resolve_vault, vault_info


_HOST_CONFIG = {
    "codex": Path(".codex/hooks.json"),
    "claude": Path(".claude/settings.local.json"),
}
_HOOK_EVENTS = ("SessionStart", "Stop")
_HOOK_ARGS = ("--workspace", "--project-id", "--vault-id", "--vault-location")
_INCOMPLETE = {"pending", "in_progress", "conflict"}
_ROLES = {"continue": "下次续改", "reference": "参考原件", "legacy": "旧停点登记 · 用途待确认"}
_UNSELECTED = {"unselected", "unresolved"}
_REVIEW_STATES = {"unchecked": "未检查", "passed": "通过", "needs_changes": "仍需修改"}
_LOCATION_TYPES = {"page": "页码", "section": "章节", "scene": "场景", "file": "文件"}
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]#~])")


def _escape(value):
    return _MARKDOWN_SPECIAL.sub(r"\\\1", html.escape(str(value), quote=False))


def _inline(value):
    return _escape(" ".join(str(value).splitlines()))


def _field(lines, label, value):
    if value is None or value == "":
        return
    parts = str(value).splitlines() or [""]
    if len(parts) == 1:
        lines.append(f"- **{label}** {_escape(parts[0])}")
    else:
        lines.extend([f"- **{label}**", "", *(f"  > {_escape(part)}" for part in parts), ""])


def _record_details(lines, record, asset_roles):
    for field, label, values in (
        ("kind", "采用状态", _KIND), ("confirmation", "确认状态", _CONFIRMATION),
        ("source_type", "来源类型", _SOURCE),
    ):
        value = record.get(field)
        _field(lines, label, values.get(value, value))
    for field, label in (
        ("scope", "适用范围"), ("body", "登记内容"), ("reason", "判断理由"),
        ("source", "出处或位置"), ("quote", "原文摘录"), ("confirmed_by", "确认人"),
        ("alternative", "备选做法"), ("counterevidence", "反证"), ("revisit", "复看条件"),
        ("verification_check", "验证检查"), ("check_result", "检查结果"),
    ):
        _field(lines, label, record.get(field))
    asset_id = record.get("source_asset_id")
    if asset_id:
        _field(lines, "判断依据的固定原件 ID", asset_id)
        asset_roles.setdefault(asset_id, []).append("判断依据")


def _pending_details(lines, pending, asset_roles):
    if isinstance(pending, str):
        _field(lines, "事项", pending)
        return
    _field(lines, "事项", pending.get("text"))
    if pending.get("source") not in {"record", "asset_choice"}:
        _field(lines, "出处或位置", pending.get("source"))
    if pending.get("record_id"):
        _field(lines, "关联判断 ID", pending["record_id"])
        _field(lines, "关联判断修订", pending.get("revision"))
        _field(lines, "对应范围", pending.get("scope_key"))
    asset_id = pending.get("source_asset_id")
    if asset_id:
        _field(lines, "依据的固定原件 ID", asset_id)
        asset_roles.setdefault(asset_id, []).append("待确认依据")


def _review_details(lines, impact, asset_roles):
    location = impact["location"]
    label = _LOCATION_TYPES.get(location["kind"], location["kind"])
    lines.extend(("", f"### {_inline(impact['asset_name'])} · {_inline(label)} {_inline(location['value'])}", ""))
    _field(lines, "交付资产 ID", impact["asset_id"])
    _field(lines, "影响的判断 ID", impact["record_id"])
    _field(lines, "关联判断修订", impact["record_revision"])
    _field(lines, "应复核判断修订", impact["required_revision"])
    _field(lines, "对应范围", impact.get("scope_key"))
    _field(lines, "复核状态", _REVIEW_STATES[impact["status"]])
    asset_roles.setdefault(impact["asset_id"], []).append("复核交付")
    review = impact["latest_review"]
    if review:
        for field, title in (
            ("id", "复核 ID"), ("record_revision", "该次复核的判断修订"), ("reviewer", "复核人"),
            ("conclusion", "复核结论"), ("evidence_location", "证据位置"), ("evidence_asset_id", "证据资产 ID"),
        ):
            _field(lines, title, review.get(field))
        if evidence_id := review.get("evidence_asset_id"):
            asset_roles.setdefault(evidence_id, []).append("复核依据")


def export_handoff_markdown(store, project_id, task=None, *, as_of=None) -> str:
    """Render the current handoff and its exact evidence identifiers as Markdown."""

    snapshot = store.task_snapshot(project_id, as_of=as_of, portable_history=task is None)
    project = snapshot["project"]
    task_context = None
    if task is not None:
        task_context = build_task_context(store, project_id, task, snapshot=snapshot, as_of=as_of)

    lines = [f"# {_inline(project['name'])} · Veda 交接", ""]
    checkpoint = snapshot["checkpoint"]
    fallback = task is None and not (checkpoint or {}).get("record_refs")
    if fallback:
        lines.extend(("> 当前尚无正式停点，以下基于项目当前有效底账导出。" if not (checkpoint or {}).get("handoff") else
                      "> 当前停点尚未关联判断，以下基于项目当前有效底账导出。", ""))
        _field(lines, "业务日期", snapshot["business_as_of"])
    _field(lines, "项目 ID", project["id"])
    _field(lines, "项目版本", project["version"])
    _field(lines, "项目目标", project["goal"])
    if task_context:
        _field(lines, "本次任务", task_context["task"])

    handoff = (checkpoint or {}).get("handoff") or {}
    asset_roles = {}
    lines.extend(("", "## 当前交接", ""))
    if checkpoint:
        _field(lines, "停点 ID", checkpoint["id"])
        _field(lines, "交接 ID", handoff.get("id"))
        _field(lines, "请求编号", handoff.get("request_id"))
        _field(lines, "登记版本", checkpoint["version"])
        _field(lines, "已完成", checkpoint["done"])
        _field(lines, "已核查", checkpoint["checked"])
        if handoff:
            for asset in handoff["assets"]:
                asset_roles.setdefault(asset["id"], []).append(_ROLES[asset["role"]])
        for asset_id in checkpoint["asset_ids"]:
            asset_roles.setdefault(asset_id, [_ROLES["legacy"]])
    else:
        lines.append("当前项目尚未登记交接。")

    pending = list(handoff.get("pending_items", ()))
    if task_context:
        pending.extend(item for item in task_context["pending_items"]
                       if item["source"] not in {"handoff", "checkpoint"})
    elif fallback:
        pending_records = {item["record"]["id"]: item for item in snapshot["business_items"]}
        applicable = [{**pending_records[record["id"]],
                       "record": {key: value for key, value in record.items() if key != "latest_revision"}}
                      for record in snapshot["portable_records"] if record["time_status"] != "future"]
        pending.extend(_pending_items({}, None, applicable, "record", include_unconfirmed_adopted=True))
    lines.extend(("", "## 待确认", ""))
    if checkpoint:
        _field(lines, "已登记待核查", checkpoint["unchecked"])
    for item in pending:
        _pending_details(lines, item, asset_roles)
        lines.append("")
    if not pending and not (checkpoint and checkpoint["unchecked"]):
        lines.append("本次交接未登记单独的待确认事项。")

    current = {item["record"]["id"]: item["record"] for item in snapshot["items"]}
    records = {(record["id"], record["revision"]): record for record in snapshot.get("checkpoint_records", ())}
    refs = {(ref["id"], ref["revision"]): "交接登记" for ref in (checkpoint or {}).get("record_refs", ()) if not fallback}
    if fallback:
        for record in snapshot["portable_records"]:
            if record["time_status"] != "future":
                ref = (record["id"], record["revision"])
                records[ref] = record
                refs[ref] = "业务日期底账"
        for asset in snapshot["assets"]:
            asset_roles.setdefault(asset["id"], ["项目固定原件"])
    handoff_changes = {(saved["id"], saved["revision"]): change
                       for change in handoff.get("records", ()) if (saved := change.get("saved_record"))}
    if task_context:
        for item in task_context["items"]:
            record_id = item["record"]["id"]
            ref = (record_id, item["record"]["revision"])
            refs.setdefault(ref, "任务参考")
            if (record := current.get(record_id)) and record["revision"] == ref[1]:
                records.setdefault(ref, record)
            for source in item["sources"]:
                if source.get("selection") not in _UNSELECTED:
                    asset_roles.setdefault(source["id"], []).append(_RELATION[source["relation"]])
        for source in task_context["sources"]:
            if source.get("selection") not in _UNSELECTED:
                asset_roles.setdefault(source["id"], []).append("任务来源")

    lines.extend(("", "## 判断依据", ""))
    for (record_id, revision), role in refs.items():
        record = records.get((record_id, revision))
        if record is None:
            lines.append(f"- **登记判断** {_inline(record_id)} · 修订 {revision} · 原修订待查")
            continue
        lines.extend((f"### {_inline(record['title'])}", ""))
        _field(lines, "判断 ID", record_id)
        _field(lines, "固定修订", revision)
        _field(lines, "用途", role)
        current_record = current.get(record_id)
        if current_record and current_record["revision"] != revision:
            _field(lines, "当前判断另有修订", current_record["revision"])
        if change := handoff_changes.get((record_id, revision)):
            if change["mode"] == "candidate" and change["before"]:
                _field(lines, "候选对应判断 ID", change["before"]["id"])
                _field(lines, "候选对应判断修订", change["before"]["revision"])
            if change["mode"] == "save" and change["confirmed_by"] and not record.get("confirmed_by"):
                _field(lines, "交接登记的确认人", change["confirmed_by"])
        _record_details(lines, record, asset_roles)
        for key, scope in record.get("scope_decisions", {}).items():
            lines.extend(("", f"#### 范围内决定 · {_inline(key)}", ""))
            _record_details(lines, scope, asset_roles)
        lines.append("")
    if not refs:
        lines.append("本次交接未关联判断记录。")

    assigned_assets = set(asset_roles)
    unresolved = set()
    if task_context and task_context.get("asset_choices"):
        lines.extend(("", "## 同名交付待选择", ""))
        for choice in task_context["asset_choices"]:
            _field(lines, "文件名", choice["name"])
            for asset in choice["candidates"]:
                unresolved.add(asset["id"])
                asset_roles.setdefault(asset["id"], []).append("同名待选")
                _field(lines, "候选资产 ID", asset["id"])

    relevant_records = set(refs)
    impacts = [item for item in snapshot.get("delivery_impacts", ()) if item["asset_id"] not in unresolved and (
        item["asset_id"] in assigned_assets or (item["record_id"], item["record_revision"]) in relevant_records
        or (item["record_id"], item["required_revision"]) in relevant_records
    )]
    if impacts:
        lines.extend(("", "## 交付复核位置", ""))
        for impact in impacts:
            _review_details(lines, impact, asset_roles)

    lines.extend(("", "## 固定原件清单", ""))
    assets = {asset["id"]: asset for asset in snapshot["assets"]}
    for asset_id, roles in asset_roles.items():
        asset = assets.get(asset_id)
        if asset is None:
            lines.append(f"- **待核对的原件 ID** {_inline(asset_id)}")
            continue
        lines.extend((f"### {_inline(asset['name'])}", ""))
        _field(lines, "用途", " · ".join(dict.fromkeys(roles)))
        _field(lines, "固定原件 ID", asset["id"])
        _field(lines, "SHA-256", asset["sha256"])
        _field(lines, "登记版本", asset["created_version"])
        _field(lines, "登记位置", asset["location"])
        if asset["needs_review"]:
            _field(lines, "文件级复核", "待复核")
        lines.append("")
    if asset_roles:
        lines.append("在 Veda 中使用 `veda_read_asset`，按上面的项目 ID 和固定原件 ID 读取具体版本。")
    else:
        lines.append("本次交接未关联固定原件。")

    lines.extend(("", "## 下一步", ""))
    if checkpoint and checkpoint["next_step"]:
        _field(lines, "已登记下一步", checkpoint["next_step"])
    else:
        lines.append("本次交接尚未登记下一步。")
    if task_context:
        _field(lines, "任务简报覆盖范围", task_context["coverage"]["summary"])
    return "\n".join(lines).rstrip() + "\n"


def _owned_hook(handler):
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return (
        len(parts) == 6 + 2 * len(_HOOK_ARGS) and Path(parts[1]).name == "veda.py"
        and parts[2] == "--vault" and parts[4:6] == ["hooks", "notify"]
        and parts[6::2] == list(_HOOK_ARGS)
    )


def _hook_groups(groups, command):
    if not isinstance(groups, list):
        raise ValueError("钩子事件需要是数组")
    result = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise ValueError("钩子组缺少 hooks 数组")
        original = group["hooks"]
        handlers = [handler for handler in original if not _owned_hook(handler)]
        if handlers != original:
            if handlers or set(group) - {"matcher", "hooks"}:
                result.append(dict(group, hooks=handlers))
        else:
            result.append(group)
    if command:
        result.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    return result


def _json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"配置中有重复的 JSON 键 {key!r}")
        obj[key] = value
    return obj


def _rewrite_hooks(path: Path, command: str | None) -> bool:
    existing = path.exists()
    if path.is_symlink() or (existing and not path.is_file()):
        raise OSError(f"宿主配置需要是普通文件 {path}。")
    before = path.read_bytes() if existing else None
    try:
        original = json.loads(before, object_pairs_hook=_json_object) if existing else {}
        if not isinstance(original, dict) or not isinstance(original.get("hooks", {}), dict):
            raise ValueError("配置及 hooks 需要是 JSON 对象")
        entries = dict(original.get("hooks", {}))
        for event in _HOOK_EVENTS:
            groups = _hook_groups(entries.get(event, []), command)
            if groups:
                entries[event] = groups
            elif entries.get(event):
                entries.pop(event)
        if entries == original.get("hooks", {}):
            return False
        new = json.dumps(dict(original, hooks=entries), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except (ValueError, UnicodeError) as error:
        raise OSError(f"无法合并宿主配置 {path}。{error}") from error

    with NamedTemporaryFile(dir=path.parent, prefix=".veda-hooks-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(new.encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
            if existing:
                temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            # Preserve edits made by another tool while we prepared the merge.
            if path.is_symlink() or (path.read_bytes() if path.exists() else None) != before:
                raise OSError(f"宿主配置已被其它进程修改。请重试 {path}。")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def configure_project_hooks(host, workspace, *, vault=None, project_id=None, python=None, launcher=None):
    """Enable a bound project on one host, or remove this integration's hooks."""

    if os.name != "posix":
        raise OSError("项目宿主提示支持 macOS 和 Linux 上的 Codex 或 Claude Code。")
    import fcntl

    workspace = Path(workspace).expanduser().resolve(strict=True)
    home = Path.home()
    if not workspace.is_dir() or (home.exists() and workspace.samefile(home)):
        raise OSError("请选择独立的项目工作目录。")
    path = workspace / _HOST_CONFIG[host]
    if host == "codex" and (codex_home := os.environ.get("CODEX_HOME")):
        user_dir = Path(codex_home).expanduser().resolve()
        if path.parent == user_dir or (user_dir.exists() and path.parent.exists() and path.parent.samefile(user_dir)):
            raise OSError("项目配置目录与 CODEX_HOME 重合。请选择独立的项目工作目录。")
    if path.parent.is_symlink():
        raise OSError(f"项目配置目录需要是独立的普通目录 {path.parent}。")

    enabled = project_id is not None
    result = {"host": host, "workspace": str(workspace), "config": str(path), "enabled": enabled, "changed": False}
    command = None
    if enabled:
        vault = resolve_vault(vault)
        info = vault_info(vault, include_location=True)
        if not any(project["id"] == project_id for project in Store(vault, create=False).projects()):
            raise StoreError("选定 Veda 库中没有这个项目", 404)
        result.update(project_id=project_id, vault_id=info["vault_id"], vault_location=info["vault_location"])
        command = shlex.join([
            str(python or sys.executable), str(launcher or Path(__file__).resolve().with_name("veda.py")),
            "--vault", str(vault), "hooks", "notify",
            "--workspace", str(workspace), "--project-id", project_id,
            "--vault-id", info["vault_id"] or "", "--vault-location", info["vault_location"],
        ])
        path.parent.mkdir(exist_ok=True)
    elif not path.parent.exists():
        return result

    # A stable directory lock serializes installs/removals without a lock file.
    lock = os.open(path.parent, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result["changed"] = _rewrite_hooks(path, command)
    finally:
        os.close(lock)
    return result


def _workspace_delivery_changes(workspace, previous_delivery):
    """Compare only the last handoff's known names in this workspace root."""
    changes = []
    for item in (previous_delivery or {}).get("assets", ())[:8]:
        name = item["name"]
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            continue
        path = Path(workspace) / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    continue
                content = stream.read(MAX_FILE_BYTES + 1)
            if len(content) > MAX_FILE_BYTES:
                continue
        except (OSError, ValueError):
            continue
        digest = hashlib.sha256(content).hexdigest()
        if digest != item["sha256"]:
            changes.append({"name": name, "sha256": digest})
    return changes


def lifecycle_hint(payload, *, workspace, vault, project_id, vault_id, vault_location) -> dict:
    """Produce advisory JSON from documented event metadata only."""

    if not isinstance(payload, dict):
        return {}
    event = payload.get("hook_event_name")
    cwd = payload.get("cwd")
    if event not in _HOOK_EVENTS or not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return {}
    if event == "Stop" and payload.get("stop_hook_active"):
        return {}
    try:
        if Path(cwd).resolve(strict=True) != Path(workspace):
            return {}
    except (OSError, ValueError, RuntimeError):
        return {}

    unavailable = {"systemMessage": "Veda 项目提示暂停。请核对当前库和项目后，从工作目录重新启用。"}
    try:
        if not vault:
            return unavailable
        info = vault_info(vault, include_location=True)
        if (info["vault_id"], info["vault_location"]) != (vault_id or None, vault_location):
            return unavailable
        store = Store(vault, create=False)
        if event == "SessionStart":
            if all(project["id"] != project_id for project in store.projects()):
                return unavailable
            binding = f"vault_location={vault_location}"
            if vault_id:
                binding += f"，vault_id={vault_id}"
            return {"hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": (
                    f"此工作目录已启用 Veda 项目提示，项目 ID {project_id}。"
                    f"处理本项目工作时，先用 veda_vault_info 核对 {binding}，"
                    "匹配后把该项目 ID 和用户的本次任务传给 veda_task_context，按固定资产 ID 查依据。"
                    "若库信息不同，先核对连接的工作库。"
                    "有要交回的实际改动时，按当前项目版本和稳定请求编号使用 veda_save_handoff，"
                    "并用 veda_get_handoff 查回执与待处理项。"
                ),
            }}

        handoffs = store.list_handoffs(project_id, limit=20)
        checks = store.handoff_closeout(project_id)
        changes = _workspace_delivery_changes(workspace, checks["previous_delivery"])
        if changes:
            checks = store.handoff_closeout(project_id, workspace_changes=changes)
    except (OSError, StoreError, sqlite3.Error):
        return unavailable

    pending = next((item for item in handoffs if item["status"] in _INCOMPLETE), None)
    published = next((item for item in handoffs if item["status"] == "published"), None)
    messages = ["Veda 交回提示。若本轮有待保存的实际交付或判断，请按当前版本交回并核对回执。"]
    if pending:
        messages.append(f"最近待处理交接 {pending['id']}。用 veda_get_handoff 按该 ID 查询。")
    if published:
        messages.append(f"该项目最近已发布交接 {published['id']}，登记版本 {published['version']}。")
    return {"systemMessage": "\n".join([*messages, *checks["messages"]])}
