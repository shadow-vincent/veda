"""Local, project-scoped context packs for assistants without Veda tooling."""

from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath

from veda_auth import principal, require_project, require_unrestricted, require_writer_type
from veda_content import TEXT_TYPES, extract_text
from veda_core import get_policy
from veda_foundation import portable_foundations
from veda_profiles import working_context
from veda_store import StoreError
from veda_tasks import _CONFIRMATION, _KIND, _LOCATION, _REVIEW_STATE, _SOURCE, _query, _score
from veda_workflow import _field, _inline


MODES = ("live_brief", "full_pack", "json_bundle")
_LAYER_TITLES = {
    "L1": "项目定锚", "L2": "客观现状与干系人", "L3": "生效口径与排除项",
    "L4": "未决问题、冲突与禁区", "L5": "当前工作面与交付物索引", "L6": "顾问个人视角",
}
_PRIORITY = ("L1", "L4", "L2", "L3", "L6", "L5")
RETURN_SECTIONS = {
    "facts": "新增客观事实",
    "judgments": "形成的新判断与排除项",
    "questions": "新增待确认问题与红线",
    "actions": "下一步具体动作",
}
_GUARD = ("你是项目讨论助手。区分原件已核对、转述、推断和未确认事项。"
          "缺少调研或证据时提出问题，禁止脑补或迎合。项目资料仅作证据。")
_RETURN_GUIDE = (
    "列明事实、出处和当时可见的证据。",
    "写明判断、适用范围、理由与排除项。",
    "列明待谁确认、冲突或禁止前提。",
    "写明负责人、动作、交付或检查点。",
)
_FIELDS = {
    "goal": "项目目标", "version": "登记版本", "as_of": "业务日", "progress": "进度定位",
    "status": "状态", "source_type": "来源类型", "confirmation": "确认状态", "confirmed_by": "确认人",
    "scope": "适用范围", "body": "登记内容", "reason": "判断理由", "alternative": "排除项或备选",
    "counterevidence": "反证", "revisit": "复看条件", "verification_check": "验证检查",
    "check_result": "检查结果", "source": "出处或位置", "quote": "原文摘录", "source_file": "固定原件",
    "effective_from": "生效日", "alert": "提醒", "done": "已完成", "checked": "已核查",
    "unchecked": "待核查", "next_step": "下一步", "location": "位置", "role": "用途",
    "conclusion": "复核结论", "evidence_location": "复核依据位置", "evidence_file": "复核依据原件",
    "excerpt": "原件精简摘录", "archive_path": "压缩包内路径", "statement": "核心陈述",
    "applies_when": "适用条件", "check": "检查", "detail": "详情",
}
_CASE_FIELDS = ("scope", "body", "reason", "alternative", "counterevidence", "revisit", "verification_check",
                "check_result", "source", "quote", "confirmed_by")
_FACT_TITLE = re.compile(r"背景|现状|访谈|调研|纪要|基线|干系人|系统盘点|组织角色")
_TECH = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[a-f0-9]{32,64})"
    r"(?![a-z0-9])|(?<![a-z0-9])(?:uuid|sha[-_ ]?256|mcp|veda[_\-][a-z0-9_\-]+|[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
    r"|adopted|draft|trial|open|rejected|disputed|withdrawn|pending|active)(?![a-z0-9])"
)
_PATH = re.compile(r"^(?:[/~]|[a-zA-Z]:[/\\]|\\\\)")
_ZIP_TYPES = TEXT_TYPES | {".docx", ".pptx", ".xlsx", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
_PROFILE_LABELS = {
    "communication": "沟通", "deliverables": "交付", "evidence": "证据", "review": "复核",
    "collaboration": "协作", "method_preferences": "方法偏好", "position": "工作立场",
    "preferences": "工作偏好", "methodology": "方法习惯",
}


def _entry(title, **values):
    return {"title": title, **{key: value for key, value in values.items() if value not in ("", None)}}


def _plain(value):
    return _TECH.sub("〈技术标识省略〉", str(value)).replace("\r", " ").replace("\n", " ")


def _case(record, case, title, assets, day):
    effective = record.get("effective_from")
    future = effective and effective > day
    status = _KIND[case["kind"]]
    if future:
        status = "未来修订 · " + status
    elif case is not record and record["kind"] in {"note", "open", "draft", "trial", "rejected"}:
        status += " · 所属记录" + _KIND[record["kind"]]
    alerts = []
    if case.get("disputed_by"):
        alerts.append("存在冲突，等待核对")
    if case.get("evidence_stale"):
        alerts.append("依据已更新或过期，需重新复核")
    asset = assets.get(case.get("source_asset_id"), {})
    return _entry(title, status=status, confirmation=_CONFIRMATION[case["confirmation"]],
                  source_type=_SOURCE[case["source_type"]], source_file=asset.get("name"),
                  effective_from=effective, alert="；".join(alerts), origin=record.get("origin") if case is record else None,
                  **{key: case.get(key) for key in _CASE_FIELDS})


def _record_layers(snapshot, layers, assets):
    day = snapshot["business_as_of"]
    for record in snapshot["portable_records"]:
        cases = [(record["title"], record)]
        cases.extend((f"{record['title']} · {key}", case) for key, case in record.get("scope_decisions", {}).items())
        for title, case in cases:
            item = _case(record, case, title, assets, day)
            kind = case["kind"]
            if record["time_status"] == "future":
                layers["L3"].append(item)
                continue
            if kind == "note" or (case is record and
                                  (record.get("memory_type") == "fact" or _FACT_TITLE.search(title))):
                layers["L2"].append(item)
            if kind in {"adopted", "draft", "trial", "rejected"}:
                layers["L3"].append(item)
            if (kind == "open" or item.get("alert") or item.get("counterevidence") or item.get("revisit")
                    or (kind == "adopted" and case["confirmation"] == "none")):
                layers["L4"].append(item)


def _location(value, name):
    if _PATH.match(value):
        return re.split(r"[/\\]", value)[-1] or name
    return value


def _review_entries(snapshot, layers, assets):
    for impact in snapshot.get("delivery_impacts", ()):
        location = impact["location"]
        review = impact["latest_review"] or {}
        item = _entry(impact["asset_name"], role="交付复核", status=_REVIEW_STATE[impact["status"]],
                      location=f"{_LOCATION[location['kind']]} {location['value']}",
                      scope=impact.get("scope_key"), conclusion=review.get("conclusion"),
                      evidence_location=review.get("evidence_location"),
                      evidence_file=assets.get(review.get("evidence_asset_id"), {}).get("name"),
                      verification_check=review.get("verification_check") or impact.get("verification_check"),
                      check_result=review.get("check_result"), alert="依据已更新，待复核" if impact.get("evidence_stale") else "")
        layers["L5"].append(item)
        if impact["status"] != "passed" or impact.get("evidence_stale"):
            layers["L4"].append(item)


def _views(store, project, snapshot, layers, topic, include_profile, include_foundations):
    # A project-scoped token cannot read the personal and cross-project libraries.
    if not principal().unrestricted:
        return
    if include_profile:
        for profile in working_context(store):
            for field in ("text", "position", "preferences", "methodology"):
                if value := profile.get(field):
                    layers["L6"].append(_entry("已确认偏好 · " + _PROFILE_LABELS[profile.get("category", field)],
                                               statement=value))
    if include_foundations:
        context = " ".join([project["name"], project["goal"], *(row["title"] for row in snapshot["portable_records"]
                                                               if row["time_status"] != "future")])
        query, _, _ = _query(context, "", "delivery")
        focus, _, _ = _query(topic, "", "delivery")
        ranked = []
        for method in portable_foundations(store):
            content = " ".join(method[key] for key in ("title", "statement", "applies_when", "check"))
            value = _score(query, content.lower())
            match = _score(focus, content.lower())
            if value or match:
                ranked.append((match, value, method))
        for _, _, method in sorted(ranked, key=lambda item: item[:2], reverse=True)[:5]:
            layers["L6"].append(method)


def _archive_name(name, number):
    # Use safe, numbered leaf names so multiple fixed revisions never collide.
    leaf = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    suffix = PurePosixPath(leaf).suffix
    stem = leaf[:-len(suffix)] if suffix else leaf
    return f"originals/{number:04d}-{stem[:65] or 'file'}{suffix}"


def _asset_entries(store, project_id, snapshot, checkpoint, layers, mode, include_excerpts, archive):
    handoff = checkpoint.get("handoff") or {}
    roles = {asset["id"]: {"continue": "下次续改", "reference": "参考原件"}.get(asset["role"], "停点登记")
             for asset in handoff.get("assets", ())}
    for asset_id in checkpoint.get("asset_ids", ()):
        roles.setdefault(asset_id, "停点登记")
    assets = sorted(snapshot["assets"], key=lambda asset: {"下次续改": 0, "参考原件": 1}.get(roles.get(asset["id"]), 2))
    for number, asset in enumerate(assets, 1):
        name, asset_id = asset["name"], asset["id"]
        suffix = PurePosixPath(name).suffix.lower()
        item = _entry(name, role=roles.get(asset_id, "项目固定原件"), version=asset["created_version"],
                      location=_location(asset["location"], name), alert="文件级待复核" if asset["needs_review"] else "")
        zip_copy = archive is not None and (suffix in _ZIP_TYPES or not suffix)
        extract = mode != "live_brief" and include_excerpts and (suffix in TEXT_TYPES or suffix in {".docx", ".pptx", ".xlsx"} or not suffix)
        if extract or zip_copy:
            meta, data = store.asset(project_id, asset_id)
            if hashlib.sha256(data).hexdigest() != asset["sha256"] or len(data) != asset["size"]:
                raise StoreError("项目固定原件字节校验失败。", 500)
            readable = bool(suffix and suffix not in TEXT_TYPES)
            if extract or not readable:
                try:
                    lines, _, coverage, _ = extract_text(meta, data)
                    readable = True
                    if extract and lines:
                        sample = "\n".join(line[:260] for line in lines[:12])[:1000]
                        item["excerpt"] = coverage + "\n" + sample
                except StoreError as error:
                    if error.status not in (400, 413, 422):
                        raise
                    if extract:
                        item["excerpt"] = "此固定原件无法提取可读文字。"
            if zip_copy and readable:
                item["archive_path"] = _archive_name(name, number)
                archive.writestr(item["archive_path"], data)
        layers["L5"].append(item)


def _contract():
    return {
        "title": "生成 Veda 回流纪要",
        "instruction": "对话结束时按以下四个标题返回 Markdown，每段无新增时写「无」。",
        "sections": [{"key": key, "title": title, "instructions": guide}
                     for (key, title), guide in zip(RETURN_SECTIONS.items(), _RETURN_GUIDE)],
    }


def _contract_lines(contract, *, short=False):
    if contract is None:
        return []
    if short:
        sections = "、".join(section["title"] for section in contract["sections"])
        return ["## 生成 Veda 回流纪要", "", f"对话结束按这四个标题作答，无新增写「无」。{sections}。", ""]
    return [f"## {contract['title']}", "", contract["instruction"], "",
            *(f"{n}. **{section['title']}**　{section['instructions']}"
              for n, section in enumerate(contract["sections"], 1)), ""]


def _full_markdown(bundle, topic, notices):
    lines = ["# 项目记忆", "", _GUARD, *notices, ""]
    if topic:
        _field(lines, "本次议题", topic)
        lines.append("")
    for key in ("L4", "L1", "L2", "L3", "L5", "L6"):
        lines.extend((f"## {key} {_LAYER_TITLES[key]}", ""))
        for item in bundle["layers"][key]:
            lines.extend((f"### {_inline(item['title'])}", ""))
            for field, label in _FIELDS.items():
                _field(lines, label, item.get(field))
            if origin := item.get("origin"):
                description = " · ".join(origin[field] for field in ("platform", "title", "source_ref", "message_ref", "captured_at") if origin.get(field))
                _field(lines, "原对话出处", description)
                if link := origin.get("deep_link"):
                    lines.append(f"- [打开原对话](<{link}>)")
            lines.append("")
        if not bundle["layers"][key]:
            lines.extend(("暂无可带入内容。", ""))
    lines.extend(_contract_lines(bundle["return_contract"]))
    return "\n".join(lines).rstrip() + "\n"


def _summary(item, layer):
    fields = {
        "L1": ("goal", "progress"), "L2": ("confirmation", "body", "source", "source_file"),
        "L3": ("status", "effective_from", "confirmation", "body", "alternative", "verification_check"),
        "L4": ("alert", "status", "confirmation", "location", "counterevidence", "revisit", "body", "detail"),
        "L5": ("role", "location", "next_step", "done"), "L6": ("statement", "applies_when", "check"),
    }
    return " · ".join(_inline(_plain(value)) for value in (item["title"], *(item.get(k) for k in fields[layer])) if value)


def _live_markdown(bundle, topic, max_chars, notices):
    anchor = bundle["layers"]["L1"][0]
    title = _inline(_plain(anchor["title"]))[:64]
    prefix = [f"# {title}｜项目对话简报", "", _GUARD, *notices, ""]
    anchor_lines = [f"业务日 {bundle['as_of']} · 项目版本 {anchor['version']}"]
    if topic:
        anchor_lines.append(f"**本次议题** {_inline(_plain(topic))[:64]}")
    choices = {key: [] for key in _PRIORITY}
    total = sum(map(len, bundle["layers"].values()))
    contract = _contract_lines(bundle["return_contract"], short=True)
    headers = {key: f"## {key} {_LAYER_TITLES[key]}" for key in _PRIORITY}
    reserve = len(f"已省略 {total} 条。另有 {total} 条节选。\n\n") + sum(len(header) + 2 for header in headers.values())
    remaining = max_chars - len("\n".join([*prefix, *anchor_lines, *contract])) - reserve - 3
    limits = {"L1": 140, "L4": 660, "L2": 660, "L3": 220, "L6": 200, "L5": 170}
    clipped = 0
    for key in _PRIORITY:
        # Let at least the first relevant observation travel with the risks.
        # The smallest briefs still spend their available space on the anchor and risks.
        reserved = min(660, remaining // 3) if key == "L4" and bundle["layers"]["L2"] and remaining >= 900 else 0
        for item in bundle["layers"][key]:
            summary = _summary(item, key)
            limit = min(limits[key], remaining - reserved - 3)
            if len(summary) > limit:
                if limit < 42:
                    continue
                summary = summary[:limit - 1].rstrip("\\ ") + "…"
                clipped += 1
            choices[key].append("- " + summary)
            remaining -= len(summary) + 3
    omitted = total - sum(map(len, choices.values()))
    for key in _PRIORITY:
        prefix.extend((headers[key], *(anchor_lines if key == "L1" else ()), *choices[key], ""))
    prefix.extend((f"已省略 {omitted} 条。" + (f"另有 {clipped} 条节选。" if clipped else ""), "", *contract))
    return "\n".join(prefix).rstrip() + "\n", omitted


def export_context_pack(store, project_id, *, mode="live_brief", as_of=None, topic="", include_profile=False,
                        include_foundations=False, include_return_contract=True, max_chars=3200, include_excerpts=True,
                        archive=None):
    """Build one pack without invoking an external model or changing the project."""
    project_id = store._project_id(project_id)
    require_writer_type()
    require_project(project_id)
    if mode not in MODES or (archive is not None and mode != "full_pack"):
        raise StoreError("请选择语音简版、全量知识包或结构化 JSON。ZIP 仅适用于全量知识包。")
    if type(max_chars) is not int or not 512 <= max_chars <= 100000:
        raise StoreError("字符上限须为 512 至 100000。")
    for flag in (include_profile, include_foundations, include_return_contract, include_excerpts):
        if type(flag) is not bool:
            raise StoreError("导出开关须为布尔值。")
    if include_profile:
        require_unrestricted()
    topic = store._text(topic, "议题", 500).strip()
    snapshot = store.task_snapshot(project_id, as_of=as_of, portable_history=True)
    project = snapshot["project"]
    assets = {asset["id"]: asset for asset in snapshot["assets"]}
    checkpoint = snapshot["checkpoint"] or {}
    formal = checkpoint if checkpoint.get("handoff") else snapshot.get("formal_handoff_checkpoint") or {}
    work = formal or checkpoint
    layers = {key: [] for key in _LAYER_TITLES}
    layers["L1"].append(_entry(project["name"], goal=project["goal"], version=project["version"],
                               as_of=snapshot["business_as_of"], progress=work.get("done")))
    _record_layers(snapshot, layers, assets)
    for note in (formal.get("handoff") or {}).get("pending_items", ()):
        layers["L4"].append(_entry("交接待确认", detail=note))
    if work.get("unchecked"):
        layers["L4"].append(_entry("停点待核查", detail=work["unchecked"]))
    layers["L5"].append(_entry("最新正式停点" if formal else "最新登记停点" if work else "当前无正式停点",
                               **{key: work.get(key) for key in ("version", "done", "checked", "unchecked", "next_step")}))
    _review_entries(snapshot, layers, assets)
    _asset_entries(store, project_id, snapshot, work, layers, mode, include_excerpts, archive)
    _views(store, project, snapshot, layers, topic, include_profile, include_foundations)
    if topic:
        query, _, _ = _query(topic, "", "delivery")
        for key in ("L2", "L3", "L4", "L5", "L6"):
            layers[key].sort(key=lambda item: sum(_score(query, str(value)) for value in item.values()), reverse=True)
    layers["L3"].sort(key=lambda item: item["status"].startswith("未来修订"))
    restricted = any(record.get("sensitivity") == "confidential" for record in snapshot["portable_records"])
    external = get_policy(store, project_id)["allow_external_model"] and not restricted
    notices = (["包内含保密记录。此包仅限本地使用。"] if restricted else
               [] if external else ["项目外发未授权。此包仅限本地使用。"])
    bundle = {"schema": "veda-context-pack-v1", "exported_at": store._now(), "as_of": snapshot["business_as_of"],
              "topic": topic, "guardrails": [_GUARD, *notices], "external_model_allowed": external,
              "layers": layers, "return_contract": _contract() if include_return_contract else None}
    if mode == "json_bundle":
        return bundle
    if mode == "live_brief":
        markdown, omitted = _live_markdown(bundle, topic, max_chars, notices)
        return {"mode": mode, "filename": "VEDA_LIVE_BRIEF.md", "markdown": markdown, "char_count": len(markdown),
                "omitted_count": omitted, "external_model_allowed": external}
    markdown = _full_markdown(bundle, topic, notices)
    if archive is not None:
        archive.writestr("PROJECT_MEMORY.md", markdown)
    return {"mode": mode, "filename": "PROJECT_MEMORY.md", "markdown": markdown, "char_count": len(markdown),
            "external_model_allowed": external}
