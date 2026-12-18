"""Prepare a bounded task brief from a single Veda read snapshot."""

import json
import re
from collections import defaultdict
from pathlib import Path
from unicodedata import normalize
from urllib.parse import quote

from veda_content import TEXT_TYPES
from veda_store import StoreError, business_date


MAX_TASK_CHARS = 2000
MAX_RECORD_IDS = 100
MAX_ITEMS = 6
MAX_AUDIT_ITEMS = 200
MAX_SOURCES = 3
MAX_SCOPES = 4
MAX_EXCERPT_CHARS = 720
MAX_SEARCH_CHARS = 12000

_TASK_WORDS = re.compile(
    r"帮我|请问|请|本次|这次|现在|当前|最新|上次|接下来|下一步|到哪里|到哪了|今天|这周|本周|"
    r"该项目|这个项目|本项目|项目|的依据|和依据|找回|读取|看看|查看|怎么|如何|哪些|"
    r"接着做|继续做|继续|接续|接手|接着|交接|停点|交付|验收|复核|核对|核查|核验|检查|会前|会议|"
    r"开会|准备好|准备|梳理|确认一下|确认|讨论|修改|更新|一下|告诉我|该做什么|应该|到底|多少|"
    r"有关|相关|以及|并且|和|与|及|的"
)
_PENDING_WORDS = re.compile(
    r"列全|列出|全部|所有|汇总|清单|尚未确认|未确认|待确认|待复核|待核查|待处理|待办|开放事项|候选项|候选|位置|"
    r"\b(?:all|list|open|pending|unconfirmed|unchecked|audit)\b"
)
_LEADING_PARTICLE = re.compile(r"(?<![\u3400-\u9fff])[改跟向给把将对为](?=[\u3400-\u9fff]{2,})")
_COUNT = re.compile(r"[一二三四五六七八九十百两0-9]+(?:位|名|个|种|份|条|项|处)")
_HANDOFF_TARGET = re.compile(
    r"(?:交给|交由|移交给?|转交给?)\s*(?:另外|另一|下一|另找|另外找|新来)?\s*(?:一?[位名个])?\s*"
    r"(?:实施顾问|咨询顾问|顾问|同事|新的接手人|接手人|接班人|助手)?"
)
_FILLER_SUFFIX = re.compile(r"(?:问题|事项|情况|内容|材料|资料)$")
_STOP_WORDS = {
    "and", "brief", "check", "continue", "deliver", "delivery", "find", "for", "handoff", "help",
    "latest", "me", "meeting", "next", "prep", "prepare", "project", "resume", "review", "the", "this",
    "to", "what", "with", "东西", "什么", "事项", "任务", "依据", "内容", "同事", "大家", "情况", "文件",
    "材料", "结果", "说明", "资料", "问题", "需要",
}
_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)+|[a-z0-9]+|[\u3400-\u9fff]+")
_RECORD_FIELDS = (
    "id", "revision", "title", "kind", "confirmation", "scope", "body", "reason",
    "source_type", "source", "quote", "source_asset_id",
)
_CHECKPOINT_FIELDS = ("done", "next_step", "checked", "unchecked")
_METHOD_FIELDS = ("title", "steps", "applies_when", "recheck", "record_revision", "version")
_SCOPE_FIELDS = ("scope", "body", "kind", "confirmation", "source_type", "source", "quote", "source_asset_id",
                 "confirmed_by", "reason", "alternative", "counterevidence", "revisit")
_PURPOSE = {
    "meeting": (
        "会议准备", "讨论与待确认", "discussion", ("revisit", "alternative", "counterevidence"),
        ("open", "draft", "rejected", "trial", "adopted", "note"), ("unchecked", "next_step"),
    ),
    "delivery": (
        "交付核对", "交付与验收依据", "verification", ("revisit", "counterevidence"),
        ("adopted", "trial", "open", "draft", "note", "rejected"), ("done", "checked", "unchecked", "next_step"),
    ),
    "handoff": (
        "项目交接", "接手时需要的判断", "resumption", ("revisit", "alternative", "counterevidence"),
        ("adopted", "open", "draft", "trial", "note", "rejected"), _CHECKPOINT_FIELDS,
    ),
    "pending": (
        "待确认清单", "待确认与待复核判断", "pending", ("revisit", "alternative", "counterevidence"),
        ("open", "draft", "trial", "adopted", "note", "rejected"), ("unchecked", "next_step"),
    ),
}
_KIND = {"note": "记录", "trial": "试行", "draft": "草案", "adopted": "已采用", "rejected": "已否决", "open": "开放事项"}
_SOURCE = {"user_direct": "用户直接提供", "user_reported": "用户转述", "original": "登记原件", "inferred": "推断"}
_CONFIRMATION = {"none": "未确认", "reported": "据转述确认", "original": "底账标记为已核对原件"}
_LABEL = {
    "scope": "适用范围", "body": "登记内容", "reason": "判断理由", "alternative": "备选口径",
    "counterevidence": "反证", "revisit": "复核要求", "source": "登记出处", "quote": "登记摘录",
    "done": "已完成", "next_step": "下一步", "checked": "已核查", "unchecked": "待核查",
    "steps": "步骤", "applies_when": "使用条件", "recheck": "重新核对",
    "confirmed_by": "确认人",
    "verification_check": "验证检查", "check_result": "检查结果",
}
_RELATION = {
    "record_source": "当前记录指定原件", "linked_revision": "关联当前修订",
    "previous_revision": "关联旧修订", "checkpoint": "停点登记文件", "file_match": "按任务匹配的独立文件",
}
_DELIVERY_ROLE = {"continue": "续改", "reference": "参考", "legacy": "旧停点登记"}
_REVIEW_STATE = {"unchecked": "未检查", "passed": "通过", "needs_changes": "仍需修改"}
_LOCATION = {"page": "页码", "section": "章节", "scene": "场景", "file": "文件"}


def _valid_text(value, limit, *, allow_blank=False):
    return (
        isinstance(value, str) and 0 < len(value) <= limit and (allow_blank or bool(value.strip()))
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def _normalized(value):
    return normalize("NFKC", value).casefold()


def _trigrams(word):
    return (word[index:index + 3] for index in range(len(word) - 2))


def _query(task, project_name, purpose):
    text = _normalized(task)
    name = _normalized(project_name).strip()
    if len(name) > 1:
        if name.isascii():
            text = re.sub(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", " ", text)
        else:
            text = text.replace(name, " ")
    if purpose == "handoff":
        text = _HANDOFF_TARGET.sub(" ", text)
    elif purpose == "pending":
        text = _PENDING_WORDS.sub(" ", text)
    text = _LEADING_PARTICLE.sub(" ", _COUNT.sub(" ", _TASK_WORDS.sub(" ", text)))
    words, short, grams, weak, phrases = set(), set(), set(), set(), set()
    for token in _WORD.findall(text):
        if len(token) < 2 or token in _STOP_WORDS:
            continue
        phrases.add(token)
        if token.isascii():
            words.add(token)
        else:
            token = _FILLER_SUFFIX.sub("", token) if len(token) >= 4 else token
            if len(token) == 2:
                short.add(token)
            else:
                grams.update(_trigrams(token))
                weak.update(token[index:index + 2] for index in range(len(token) - 1))
    return (words, short, grams), (set(), weak - short - _STOP_WORDS, set()), phrases


def _score(query, field):
    if not field:
        return 0
    words, short, grams = query
    candidates = _WORD.findall(_normalized(field[:MAX_SEARCH_CHARS]))
    matches = {term for term in short if any(term in word for word in candidates if not word.isascii())}
    matches_grams = {
        gram for word in candidates if not word.isascii() for gram in _trigrams(word) if gram in grams
    }
    return 3 * len(words.intersection(candidates)) + 2 * len(matches) + len(matches_grams)


def _file_location(location):
    if location.startswith("/") or re.match(r"[a-zA-Z]:[\\/]", location):
        return re.split(r"[\\/]", location)[-1]
    return location


def _asset_score(asset, query):
    return max(2 * _score(query, asset["name"]), _score(query, _file_location(asset["location"])))


def _exact_file_match(asset, phrases):
    metadata = _normalized(" ".join((asset["name"], _file_location(asset["location"]))))
    words = set(_WORD.findall(metadata))
    return any(term in words if term.isascii() else term in metadata for term in phrases)


def _relation(asset, record, linked_asset_ids=()):
    if asset["id"] == record["source_asset_id"] or any(
        scope["source_asset_id"] == asset["id"] for scope in record.get("scope_decisions", {}).values()
    ):
        return "record_source"
    if asset["id"] in linked_asset_ids or any(
        ref["id"] == record["id"] and ref["revision"] == record["revision"] for ref in asset["record_refs"]
    ):
        return "linked_revision"
    return "previous_revision"


def _rank(item, query, extra_fields):
    record = item["record"]
    score = 5 * _score(query, record["title"]) + 3 * _score(query, record["scope"])
    score += 2 * _score(query, record["body"])
    score += max(_score(query, record[field]) for field in ("source", "quote", "reason", *extra_fields))
    score += max((_asset_score(asset, query) for asset in item["assets"]
                  if _relation(asset, record, item["linked_asset_ids"]) != "previous_revision"), default=0)
    if item["method_current"]:
        method = item["method"]
        score += 4 * _score(query, method["title"])
        score += max(_score(query, method[field]) for field in ("steps", "applies_when", "recheck"))
    score += max(
        (_scope_score(key, scope, query) for key, scope in record.get("scope_decisions", {}).items()), default=0,
    )
    return score


def _scope_score(key, scope, query):
    return 3 * _score(query, key) + 3 * _score(query, scope["scope"]) + max(
        _score(query, scope[field]) for field in ("body", "source", "quote", "reason", "revisit")
    )


def _purpose_priority(item, purpose, kind_priority):
    record = item["record"]
    rank = kind_priority[record["kind"]]
    if purpose == "meeting":
        return rank, bool(record["revisit"] or record["alternative"] or record["counterevidence"])
    if purpose == "delivery":
        linked_file = any(asset["id"] != record["source_asset_id"] for asset in item["assets"])
        return linked_file, bool(record["revisit"]), rank, bool(item["assets"])
    return rank, bool(record["revisit"])


def _ranked_ids(items, query, detail_fields, purpose, priorities, *, store=None, project_id=None, expected_version=None):
    if not any(query):
        return []
    words, short, grams = query
    fts_scores = None
    if store is not None and project_id is not None and hasattr(store, "search_records_fts"):
        fts_scores = store.search_records_fts(
            project_id, (*words, *short, *grams), expected_version=expected_version,
        )
    scored = []
    if fts_scores is not None:
        candidates = []
        for position, item in enumerate(items):
            record = item["record"]
            if record.get("latest_revision") or record["id"] in fts_scores:
                candidates.append((position, item, fts_scores.get(record["id"], 0)))
        if not candidates:
            return []
        top_bm25 = max(rank for _, _, rank in candidates)
        for position, item, bm25 in candidates:
            lexical = _rank(item, query, detail_fields)
            if item["record"].get("latest_revision"):
                # The persistent index describes the latest edit. An older
                # operative revision must also be discoverable by its own text.
                bm25 = 0
                if not lexical and item["record"]["id"] not in fts_scores:
                    continue
            # FTS5 indexes all detail fields; if a purpose excludes a field or
            # only FTS matched via cross-field tokens, keep a positive floor.
            primary = lexical if lexical else 1
            bm25_tier = 1 if top_bm25 > 0 and bm25 >= 0.5 * top_bm25 else 0
            scored.append((
                primary, bm25_tier, _purpose_priority(item, purpose, priorities),
                round(bm25, 4), position, item["record"]["id"],
            ))
        scored.sort(reverse=True)
        return [record_id for _, _, _, _, _, record_id in scored]

    for position, item in enumerate(items):
        score = _rank(item, query, detail_fields)
        if score:
            scored.append((score, _purpose_priority(item, purpose, priorities), position, item["record"]["id"]))
    scored.sort(reverse=True)
    return [record_id for _, _, _, record_id in scored]


def _excerpt(data, fields):
    result, clipped = {}, []
    for field in fields:
        if field not in data:
            continue
        value = data[field]
        if isinstance(value, str) and field != "id" and len(value) > MAX_EXCERPT_CHARS:
            value = value[:MAX_EXCERPT_CHARS] + "…"
            clipped.append(field)
        result[field] = value
    return result, clipped


def _source(asset, project_id, relation):
    route = f"/api/projects/{quote(project_id, safe='')}/assets/{quote(asset['id'], safe='')}"
    suffix = Path(asset["name"]).suffix.lower()
    mode = "download"
    if suffix == ".docx":
        mode = "paragraphs"
    elif suffix == ".pptx":
        mode = "slides"
    elif suffix == ".xlsx":
        mode = "sheets"
    elif suffix in TEXT_TYPES or not suffix:
        mode = "lines"
    return {
        **{key: asset[key] for key in ("id", "name", "sha256", "location", "needs_review", "created_version")},
        **{key: asset[key] for key in ("replaces_asset_id", "replaced_by_asset_id") if key in asset},
        "relation": relation,
        "read_mode": mode,
        "text_url": f"{route}/text" if mode != "download" else None,
        "download_url": f"{route}/download",
    }


def _task_item(item, project_id, detail_key, detail_fields, source_query):
    record = item["record"]
    linked = [(asset, _relation(asset, record, item["linked_asset_ids"])) for asset in item["assets"]]
    linked.sort(key=lambda pair: (
        -tuple(_RELATION).index(pair[1]),
        _asset_score(pair[0], source_query) if source_query else 0,
        pair[0]["created_version"],
    ), reverse=True)
    summary, clipped = _excerpt(record, _RECORD_FIELDS)
    if record.get("effective_from"):
        summary["effective_from"] = record["effective_from"]
    _copy_evidence_state(summary, record)
    checks, clipped_checks = _excerpt(record, ("verification_check", "check_result"))
    summary.update(checks)
    clipped.extend(clipped_checks)
    for field in ("memory_type", "sensitivity", "source_event_id", "disputed_by", "time_status"):
        if record.get(field):
            summary[field] = record[field]
    if origin := record.get("origin"):
        summary["origin"] = origin
    if latest := record.get("latest_revision"):
        latest_excerpt, latest_clipped = _excerpt(latest, _RECORD_FIELDS)
        latest_excerpt["time_status"] = latest["time_status"]
        if latest.get("effective_from"):
            latest_excerpt["effective_from"] = latest["effective_from"]
        _copy_evidence_state(latest_excerpt, latest)
        if origin := latest.get("origin"):
            latest_excerpt["origin"] = origin
        summary["latest_revision"] = latest_excerpt
        clipped.extend(f"latest_revision.{field}" for field in latest_clipped)
    details, clipped_details = _excerpt(record, detail_fields)
    scopes = list(record.get("scope_decisions", {}).items())
    if source_query:
        scopes.sort(key=lambda pair: _scope_score(*pair, source_query), reverse=True)
    if scopes:
        summary["scope_decisions"] = {}
        for key, scope in scopes[:MAX_SCOPES]:
            summary["scope_decisions"][key], scope_clipped = _excerpt(
                scope, (*_SCOPE_FIELDS, "verification_check", "check_result"),
            )
            _copy_evidence_state(summary["scope_decisions"][key], scope)
            clipped_details.extend(f"scope_decisions.{key}.{field}" for field in scope_clipped)
    method = None
    if item["method"] is not None:
        method_fields = _METHOD_FIELDS if item["method_current"] else ("title", "record_revision", "version")
        method, clipped_method = _excerpt(item["method"], method_fields)
        _copy_evidence_state(method, item["method"])
        clipped_details.extend(f"method.{field}" for field in clipped_method)
    return {
        "record": summary,
        detail_key: details,
        "method": method,
        "method_current": item["method_current"],
        "sources": [_source(asset, project_id, relation) for asset, relation in linked[:MAX_SOURCES]],
        "omitted_source_count": max(0, len(linked) - MAX_SOURCES),
        "clipped_fields": clipped + clipped_details,
        "omitted_scope_count": max(0, len(scopes) - MAX_SCOPES),
    }


def _copy_evidence_state(output, source):
    for field in ("evidence_stale", "stale_evidence", "foundation_ref"):
        if field in source:
            output[field] = source[field]


def _selection_summary(context, item_limit, topic_no_match):
    coverage = context["coverage"]
    selection = coverage["selection"]
    item_count = coverage["selected_record_count"]
    available = coverage["available_record_count"]
    missing = coverage["missing_record_count"]
    trimmed = context.get("token_budget", {}).get("trimmed", {})
    capped_matches = coverage["omitted_match_count"] - trimmed.get("items", 0)
    checkpoint = coverage["checkpoint_status"]
    files = coverage["selected_independent_file_count"]
    text = {
        "explicit": f"按选定记录纳入 {item_count} 条。",
        "keywords": f"按任务关键词纳入 {item_count} 条。",
        "short_keywords": f"按任务中的短关键词纳入 {item_count} 条，请按出处核对相关性。",
        "files": "按文件名和登记位置查找。",
        "checkpoint": f"任务未匹配到记录或独立文件，回退到项目最近停点，纳入 {item_count} 条关联的当前记录。",
        "project_overview": "任务未匹配到记录或独立文件，返回项目总览。",
        "pending_all": f"按待确认清单纳入 {item_count} 条待处理记录。",
        "pending_filtered": f"按任务范围筛选待确认清单，纳入 {item_count} 条待处理记录。",
        "none": "任务未命中当前记录。" if available else "项目暂无记录。",
    }[selection]
    notes = [text, f"项目共有 {available} 条当前记录，本次未纳入 {coverage['omitted_record_count']} 条。"]
    if files:
        listed = sum("selection" not in source for source in context["sources"])
        if listed == files:
            notes.append(f"列出 {files} 份与任务关键词匹配的独立文件。")
        else:
            notes.append(f"保留 {files} 份匹配的独立文件，其中 {files - listed} 份需参照固定交付或待选版本。")
    if missing:
        notes.append(f"有 {missing} 个选定 ID 无法在当前项目找到。")
    if capped_matches:
        notes.append(f"另有 {capped_matches} 条符合选取条件的记录，超出 {item_limit} 条上限。")
    capped_files = coverage["matching_independent_file_count"] - files - trimmed.get("sources", 0)
    if capped_files:
        notes.append(f"另有 {capped_files} 份匹配的独立文件超出显示上限。")
    omitted_links = sum(item["omitted_source_count"] for item in context["items"])
    if omitted_links:
        notes.append(f"另有 {omitted_links} 处判断关联文件超出显示上限。")
    if coverage["clipped_field_count"]:
        notes.append(f"有 {coverage['clipped_field_count']} 处文字已节选，可打开对应底账记录查看完整内容。")
    if checkpoint == "outside_selection":
        notes.append("最近停点未能限定到本次选取的记录及文件。")
    elif checkpoint == "previous_revision":
        notes.append("最近停点涉及旧修订，已跳过这些旧判断的记录正文。")
    elif checkpoint == "missing":
        notes.append("项目暂无已登记停点。")
    if context["purpose"] == "handoff" and context["checkpoint"] and selection != "checkpoint":
        parts = ["最近交接"]
        if context["delivery_assets"]:
            parts.append("选定的固定交付")
        if context["pending_items"]:
            parts.append("待确认事项")
        notes.append("同时带出" + "、".join(parts) + "，供接手核对。")
    if topic_no_match:
        terms = "、".join(coverage["search_terms"]) or "无有效检索词"
        notes.append(f"实际检索词为 {terms}。匹配到 0 条专题记录。")
        if coverage["short_search_terms"]:
            notes.append(f"已用短关键词 {'、'.join(coverage['short_search_terms'])} 补查。")
    if context.get("record_index"):
        notes.append("可依据当前记录标题用 record_ids 精查。")
    capped_titles = coverage.get("omitted_record_index_count", 0) - trimmed.get("record_index", 0)
    if capped_titles:
        notes.append(f"另有 {capped_titles} 条标题可通过项目底账查看。")
    for key, label in (("omitted_scope_count", "判断分项"), ("omitted_delivery_count", "停点文件"),
                       ("omitted_asset_choice_count", "同名文件组"), ("omitted_candidate_count", "待选文件版本"),
                       ("omitted_pending_item_count", "待办"), ("omitted_delivery_impact_count", "复核位置")):
        if coverage[key]:
            notes.append(f"另有 {coverage[key]} 处{label}超出简报显示上限。")
    if trimmed:
        removed = [f"{trimmed[field]} {unit}" for field, unit in (
            ("items", "条记录"), ("sources", "份独立文件"), ("profile", "份个人工作资料"),
            ("record_index", "条标题"),
        ) if field in trimmed]
        notes.append("篇幅预算删减了 " + "、".join(removed) + "。可扩大预算查询，或按记录 ID 和资产 ID 精查。")
    return "".join(notes)


def _field_lines(data, fields):
    lines = []
    for field in fields:
        value = data.get(field)
        if value:
            if field == "quote":
                lines.append(f"**{_LABEL[field]}**\n\n> " + "\n> ".join(value.splitlines()))
            else:
                lines.append(f"**{_LABEL[field]}** {value}")
    return lines


def _source_lines(sources):
    lines = []
    for source in sources:
        review = " · 待复核" if source["needs_review"] else ""
        location = _file_location(source["location"].strip())
        if location == source["name"]:
            location = ""
        note = f" · {location[:MAX_EXCERPT_CHARS]}" if location else ""
        lines.append(f"- 《{source['name']}》 · {_RELATION[source['relation']]}"
                     f" · 登记版本 {source['created_version']}{review}{note}")
    return "\n".join(lines)


def _fixed_asset_line(asset, label):
    location = _file_location(asset["location"].strip())[:MAX_EXCERPT_CHARS]
    location_note = f" · {location}" if location and location != asset["name"] else ""
    review = " · 待复核" if asset["needs_review"] else ""
    return (f"- 《{asset['name']}》 · {label} · 登记版本 {asset['created_version']} · 资产 `{asset['id']}`"
            f" · SHA-256 `{asset['sha256']}`{location_note}{review}")


def _checkpoint_lines(checkpoint, fields, status, show_sources):
    note = "（涉及旧修订）" if status == "previous_revision" else ""
    lines = [f"## 最近停点{note} · 底账版本 {checkpoint['version']}", *_field_lines(checkpoint, fields)]
    if show_sources and checkpoint["sources"]:
        lines.append(_source_lines(checkpoint["sources"]))
    return lines


def _case_is_pending(case, details, *, include_unconfirmed_adopted=False):
    if case.get("evidence_stale"):
        return True
    if case["kind"] in ("open", "draft"):
        return True
    if case["kind"] == "trial" and bool(details.get("revisit")):
        return True
    return include_unconfirmed_adopted and case["kind"] == "adopted" and case["confirmation"] == "none"


def _item_is_pending(item, pending_impact_records):
    record = item["record"]
    for revision in (record, record.get("latest_revision")):
        if not revision:
            continue
        if any(_case_is_pending(scope, scope, include_unconfirmed_adopted=True)
               for scope in (revision, *revision.get("scope_decisions", {}).values())):
            return True
    if item["method"] is not None and not item["method_current"]:
        return True
    return record["id"] in pending_impact_records


def _pending_items(handoff, checkpoint, items, detail_key, *, include_unconfirmed_adopted=False):
    pending = [{"text": text[:MAX_EXCERPT_CHARS], "source": "handoff"}
               for text in handoff.get("pending_items", ())]
    if checkpoint and checkpoint.get("unchecked"):
        pending.append({"text": checkpoint["unchecked"], "source": "checkpoint"})
    for item in items:
        record = item["record"]
        cases = []
        for revision in (record, record.get("latest_revision")):
            if not revision:
                continue
            cases.append((revision, None, revision, revision["title"], item.get(detail_key, record)
                          if revision is record else revision))
            cases.extend((revision, key, scope, scope["scope"], scope)
                         for key, scope in revision.get("scope_decisions", {}).items())
        for revision, key, case, title, details in cases:
            if not _case_is_pending(case, details, include_unconfirmed_adopted=include_unconfirmed_adopted):
                continue
            action = details.get("revisit") or case["body"] or case["scope"]
            if case.get("evidence_stale"):
                action = "依据原件已更新，待复核" + (f" · {action}" if action else "")
            if case["kind"] == "adopted" and case["confirmation"] == "none":
                action = f"已采用但尚未确认：{action}" if action else "已采用但尚未确认"
            if revision.get("time_status") == "future":
                action = f"未来修订 {revision['effective_from']} · {action}"
            text = " · ".join(dict.fromkeys(part for part in (title.strip(), action.strip()) if part))
            note = {"text": text[:MAX_EXCERPT_CHARS], "source": "record", "record_id": record["id"],
                    "revision": revision["revision"]}
            if key is not None:
                note["scope_key"] = key
            _copy_evidence_state(note, case)
            if text:
                pending.append(note)
        if item["method"] is not None and (
            item["method"].get("evidence_stale") or (include_unconfirmed_adopted and not item["method_current"])
        ):
            note = {
                "text": f"方法待复核 · {item['method']['title']}（依据修订 {item['method']['record_revision']}）"[:MAX_EXCERPT_CHARS],
                "source": "method", "record_id": record["id"], "revision": record["revision"],
            }
            _copy_evidence_state(note, item["method"])
            pending.append(note)
    unique = {}
    for note in pending:
        unique.setdefault(note["text"], note)
    return list(unique.values())


def _asset_choices(assets, project_id, matched_ids, fixed_ids):
    groups = defaultdict(list)
    for asset in assets:
        if not asset.get("replaced_by_asset_id") or asset["id"] in fixed_ids:
            groups[_normalized(asset["name"])].append(asset)
    choices = []
    for group in groups.values():
        ids = {asset["id"] for asset in group}
        if len(ids) < 2 or ids.isdisjoint(matched_ids) or not ids.isdisjoint(fixed_ids):
            continue
        group.sort(key=lambda asset: asset["created_version"], reverse=True)
        choices.append({"name": group[0]["name"], "candidate_count": len(group),
                        "candidates": [_source(asset, project_id, "file_match") for asset in group[:MAX_ITEMS]]})
    return choices


def _review_line(impact):
    location = impact["location"]
    place = "文件级" if location["kind"] == "file" else f"{_LOCATION[location['kind']]} {location['value']}"
    line = f"- 《{impact['asset_name']}》 · {place} · {_REVIEW_STATE[impact['status']]} · 资产 `{impact['asset_id']}`"
    if impact.get("evidence_stale"):
        line += " · 依据原件已更新，待复核"
    review = impact["latest_review"]
    if review and impact["required_revision"] == review["record_revision"]:
        if review["evidence_asset_id"]:
            line += f" · 证据资产 `{review['evidence_asset_id']}`"
        if review["evidence_location"]:
            line += f" · 证据 {review['evidence_location'][:MAX_EXCERPT_CHARS]}"
        if review["conclusion"]:
            line += f" · {review['conclusion'][:MAX_EXCERPT_CHARS]}"
    check = (review or {}).get("verification_check") or impact.get("verification_check")
    if check:
        line += f" · 验证检查 {check[:MAX_EXCERPT_CHARS]}"
    if review and review.get("check_result"):
        line += f" · 检查结果 {review['check_result'][:MAX_EXCERPT_CHARS]}"
    return line


def _brief(context):
    project = context["project"]
    label, heading, detail_key, fields, _, checkpoint_fields = _PURPOSE[context["purpose"]]
    lines = [f"# {project['name']} · {label}", f"**任务** {context['task']}",
             f"**底账版本** {project['version']}"]
    if project["goal"]:
        lines.append(f"**项目目标** {project['goal']}")
    if context.get("profile"):
        profiles = []
        for profile in context["profile"]:
            if profile.get("category"):
                profiles.append(f"- {profile['category']} · v{profile['version']} · {profile['text']}")
            else:
                values = [profile[field] for field in ("position", "preferences", "methodology") if profile.get(field)]
                profiles.append(f"- {profile['id']} · v{profile['version']} · " + "；".join(values))
        lines.extend(("## 个人工作资料", "\n".join(profiles)))
    if context.get("conflicts"):
        lines.extend(("## 待核对冲突", "\n".join(
            f"- **Disputed** {row['title']} · 记录 `{row['record_id']}` · 反馈 `{row['disputed_by']}`"
            for row in context["conflicts"]
        )))
    if context["pending_items"]:
        lines.extend(("## 待确认与下一轮核查", "\n".join(f"- {item['text']}" for item in context["pending_items"])))
    checkpoint = context["checkpoint"]
    delivery_assets = context["delivery_assets"]
    if checkpoint and any(item["text"] == checkpoint.get("unchecked") for item in context["pending_items"]):
        checkpoint_fields = tuple(field for field in checkpoint_fields if field != "unchecked")
    if checkpoint and context["purpose"] == "handoff":
        lines.extend(_checkpoint_lines(checkpoint, checkpoint_fields, context["coverage"]["checkpoint_status"], not delivery_assets))
    if delivery_assets:
        lines.extend(("## 停点选定的固定交付", "\n".join(
            _fixed_asset_line(asset, _DELIVERY_ROLE[asset["role"]]) for asset in delivery_assets
        )))
    for choice in context["asset_choices"]:
        lines.extend((f"## 《{choice['name']}》待选版本", "\n".join(
            _fixed_asset_line(asset, "待选") for asset in choice["candidates"]
        )))
    if context["delivery_impacts"]:
        lines.extend(("## 交付位置复核", "\n".join(map(_review_line, context["delivery_impacts"]))))
    if context["items"]:
        lines.append(f"## {heading}")
    for item in context["items"]:
        record = item["record"]
        status = f"{_KIND[record['kind']]} · {_CONFIRMATION[record['confirmation']]} · {_SOURCE[record['source_type']]}"
        title = " ".join(record["title"].split()) or "未命名记录"
        lines.extend((f"### {title}", f"{status} · 修订 {record['revision']}"))
        if record.get("evidence_stale"):
            lines.append("**依据原件已更新，待复核**")
            for evidence in record["stale_evidence"]:
                if evidence.get("replacement_asset_id"):
                    label = f"{evidence['scope_key']} · " if evidence.get("scope_key") else ""
                    lines.append(f"- {label}旧原件 `{evidence['asset_id']}` → 新原件 `{evidence['replacement_asset_id']}`")
                elif evidence.get("method_id"):
                    lines.append(f"- 基础方法 `{evidence['method_id']}` 的参考版本需要重新核对。")
        if record.get("effective_from"):
            if record.get("time_status") == "future":
                status = {"adopted": "未来生效", "rejected": "未来撤回"}.get(record["kind"], "未来日期")
                lines.append(f"**{status}** {record['effective_from']}（业务日期 {context.get('as_of', '')} 尚未到达，请勿提前用于当前口径）")
            else:
                lines.append(f"**业务生效日** {record['effective_from']}")
        if record.get("time_status") == "withdrawn":
            lines.append("**已撤回或否决** 此修订没有当前适用口径。")
        if record.get("latest_revision") and record.get("time_status") == "active":
            lines.append(f"**当前适用** 此修订适用于业务日期 {context.get('as_of', '')}。")
        if record.get("confirmed_by"):
            lines.extend(_field_lines(record, ("confirmed_by",)))
        if record.get("candidate_for"):
            origin = record["candidate_for"]
            lines.append(f"**拟修订** 记录 `{origin['id']}` · 修订 {origin['revision']}")
        discussion = _field_lines(item[detail_key], fields)
        if context["purpose"] == "meeting":
            lines.extend(discussion)
        lines.extend(_field_lines(record, ("body", "scope", "reason", "source", "quote", "verification_check", "check_result")))
        if origin := record.get("origin"):
            parts = [origin[field] for field in ("platform", "title", "source_ref", "message_ref", "deep_link") if origin.get(field)]
            if parts:
                lines.append("- **原对话出处** " + " · ".join(parts))
        ordinary_item_sources = [source for source in item["sources"] if "selection" not in source]
        if ordinary_item_sources:
            lines.append(_source_lines(ordinary_item_sources))
        if context["purpose"] != "meeting":
            lines.extend(discussion)
        for key, scope in record.get("scope_decisions", {}).items():
            title = scope["scope"] or key
            lines.extend((f"#### {title}", f"{_KIND[scope['kind']]} · {_CONFIRMATION[scope['confirmation']]} · {_SOURCE[scope['source_type']]}"))
            if scope.get("evidence_stale"):
                lines.append("**依据原件已更新，待复核**")
            lines.extend(_field_lines(scope, ("body", "confirmed_by", "source", "quote", "reason",
                                              "verification_check", "check_result", *fields)))
            if scope["source_asset_id"]:
                lines.append(f"**登记原件** `{scope['source_asset_id']}`")
        method = item["method"]
        if method:
            state = "提炼方法" if item["method_current"] else "旧方法待复核"
            lines.append(f"**{state}** {method['title']} · 来源记录修订 {method['record_revision']} · 方法版本 {method['version']}")
            if item["method_current"]:
                lines.extend(_field_lines(method, ("steps", "applies_when", "recheck")))
        if latest := record.get("latest_revision"):
            suffix = f" · 日期 {latest['effective_from']}" if latest.get("effective_from") else ""
            status = _KIND[latest["kind"]]
            if latest["time_status"] == "future":
                status = {"adopted": "未来生效", "rejected": "未来撤回"}.get(latest["kind"], "未来日期")
            lines.append(f"**最新修订另列** 修订 {latest['revision']} · {status}{suffix} · "
                         f"{_CONFIRMATION[latest['confirmation']]}。请勿用它替代当前口径。")
            if latest["body"]:
                lines.append(f"最新修订内容 · {latest['body']}")
            if latest.get("source_asset_id"):
                lines.append(f"最新修订的原件 · 资产 `{latest['source_asset_id']}`")
    ordinary_sources = [source for source in context["sources"] if "selection" not in source]
    if ordinary_sources:
        lines.extend(("## 任务相关固定文件", _source_lines(ordinary_sources)))
    if checkpoint and context["purpose"] != "handoff":
        lines.extend(_checkpoint_lines(checkpoint, checkpoint_fields, context["coverage"]["checkpoint_status"], not delivery_assets))
    if context.get("record_index"):
        lines.extend(("## 当前记录标题 · 供按 record_ids 精查", "\n".join(
            f"- {' '.join(record['title'].split())} · `{record['id']}`"
            for record in context["record_index"]
        )))
    lines.extend(("## 覆盖范围", context["coverage"]["summary"]))
    return "\n\n".join(lines)


def _token_estimate(context):
    serialized = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    dense = sum(ord(character) > 127 for character in serialized)
    return dense + (len(serialized) - dense + 3) // 4


def _refresh_coverage(context, *, item_limit, topic_no_match, clipped_project_count):
    coverage = context["coverage"]
    items = context["items"]
    file_count = len(context["sources"])
    omitted_files = coverage["matching_independent_file_count"] - file_count
    coverage.update(
        selected_record_count=len(items),
        omitted_record_count=coverage["available_record_count"] - len(items),
        omitted_match_count=coverage["matched_record_count"] - len(items),
        selected_independent_file_count=file_count,
        omitted_source_count=omitted_files + sum(item["omitted_source_count"] for item in items),
        omitted_scope_count=sum(item["omitted_scope_count"] for item in items),
        clipped_field_count=(
            clipped_project_count + len((context["checkpoint"] or {}).get("clipped_fields", ()))
            + sum(len(item["clipped_fields"]) for item in items)
        ),
        omitted_candidate_count=sum(
            choice["candidate_count"] - len(choice["candidates"]) for choice in context["asset_choices"]
        ),
    )
    if "record_index" in context:
        coverage["omitted_record_index_count"] = coverage["available_record_count"] - len(context["record_index"])
    coverage["summary"] = _selection_summary(context, item_limit, topic_no_match)


def _fit_budget(context, max_tokens, *, item_limit, topic_no_match, clipped_project_count):
    budget = {"max_tokens": max_tokens, "estimate_method": "cjk_plus_ascii_chars_div_4",
              "estimated_tokens": 0, "over_budget": False, "trimmed": {}}
    context["token_budget"] = budget
    while True:
        _refresh_coverage(context, item_limit=item_limit, topic_no_match=topic_no_match,
                          clipped_project_count=clipped_project_count)
        context["brief"] = _brief(context)
        while (estimate := _token_estimate(context)) != budget["estimated_tokens"]:
            budget["estimated_tokens"] = estimate
        if budget["estimated_tokens"] <= max_tokens:
            return context
        for field in ("record_index", "sources", "profile", "items"):
            if context.get(field):
                context[field].pop()
                counts = budget["trimmed"]
                counts[field] = counts.get(field, 0) + 1
                break
        else:
            budget["over_budget"] = True
            budget["reason"] = "保留固定交付、停点、待确认与冲突提示所需的最低篇幅。"
            while (estimate := _token_estimate(context)) != budget["estimated_tokens"]:
                budget["estimated_tokens"] = estimate
            return context


def build_task_context(store, project_id, task, purpose="handoff", record_ids=None, *, snapshot=None, as_of=None,
                       max_tokens=None, include_profile=False):
    if max_tokens is not None and (type(max_tokens) is not int or not 1 <= max_tokens <= 100_000):
        raise StoreError("max_tokens 需要是 1 至 100000 的整数。")
    if not isinstance(include_profile, bool):
        raise StoreError("include_profile 需要是布尔值。")
    if not _valid_text(task, MAX_TASK_CHARS):
        raise StoreError(f"请填写本次任务，最多 {MAX_TASK_CHARS} 字符。")
    day = business_date(as_of) if as_of is not None or snapshot is None else snapshot["business_as_of"]
    if not isinstance(purpose, str) or purpose not in _PURPOSE:
        raise StoreError("purpose 仅支持 meeting、delivery、handoff 或 pending。")
    if record_ids is not None and (
        not isinstance(record_ids, list) or len(record_ids) > MAX_RECORD_IDS
        or any(not _valid_text(record_id, 256, allow_blank=True) for record_id in record_ids)
    ):
        raise StoreError(f"record_ids 需要是最多 {MAX_RECORD_IDS} 个有效记录 ID 的数组。")

    task = task.strip()
    audit = purpose == "pending"
    handoff = purpose == "handoff"
    item_limit = MAX_AUDIT_ITEMS if audit else MAX_ITEMS
    pending_limit = MAX_AUDIT_ITEMS if audit or handoff else MAX_ITEMS
    impact_limit = MAX_AUDIT_ITEMS if audit else MAX_ITEMS
    if snapshot is None:
        snapshot = store.task_snapshot(project_id, as_of=day)
    elif snapshot["project"]["id"] != project_id:
        raise StoreError("任务快照不属于当前项目。", 404)
    elif snapshot["business_as_of"] != day:
        raise StoreError("任务快照与请求的业务日期不一致。", 409)
    project, clipped_project = _excerpt(snapshot["project"], ("id", "name", "version", "goal"))
    recorded_impacts = snapshot.get("delivery_impacts", ())
    pending_impact_records = {impact["record_id"] for impact in recorded_impacts if impact["status"] != "passed"}
    latest_links = defaultdict(set)
    for impact in recorded_impacts:
        latest_links[impact["record_id"], impact["record_revision"]].add(impact["asset_id"])
    items = [{**item, "linked_asset_ids": latest_links[item["record"]["id"], item["record"]["revision"]]}
             for item in snapshot["business_items"]]
    by_id = {item["record"]["id"]: item for item in items}
    _, _, detail_key, detail_fields, priorities, checkpoint_fields = _PURPOSE[purpose]
    kind_priority = {kind: index for index, kind in enumerate(reversed(priorities))}
    all_assets = snapshot["assets"]
    checkpoint = snapshot["checkpoint"]
    checkpoint_assets = snapshot["checkpoint_assets"]
    if handoff and (formal_checkpoint := snapshot.get("formal_handoff_checkpoint")):
        checkpoint = formal_checkpoint
        assets_by_id = {asset["id"]: asset for asset in all_assets}
        checkpoint_assets = [assets_by_id[asset_id] for asset_id in checkpoint["asset_ids"] if asset_id in assets_by_id]
    checkpoint_refs = [] if checkpoint is None else checkpoint["record_refs"]
    checkpoint_asset_ids = {asset["id"] for asset in checkpoint_assets}
    recorded_handoff = (checkpoint or {}).get("handoff", {})
    checkpoint_status = "missing" if checkpoint is None else "outside_selection"
    missing = []
    selected, file_matches, matching_assets = [], [], []
    source_query = None
    query = None
    phrases = set()
    tried_short_terms = set()
    selection = "none"
    if record_ids:
        selection = "explicit"
        for record_id in dict.fromkeys(record_ids):
            (selected if record_id in by_id else missing).append(record_id)
    elif audit:
        pending_pool = [item for item in items if _item_is_pending(item, pending_impact_records)]
        query, short_query, phrases = _query(task, project["name"], purpose)
        fts_ctx = {"store": store, "project_id": project["id"], "expected_version": project["version"]}
        if phrases:
            selection = "pending_filtered"
            selected = _ranked_ids(pending_pool, query, detail_fields, purpose, kind_priority, **fts_ctx)
            if selected:
                source_query = query
            else:
                tried_short_terms = short_query[1]
                selected = _ranked_ids(pending_pool, short_query, detail_fields, purpose, kind_priority, **fts_ctx)
                if selected:
                    source_query = short_query
            matching_assets = [asset for asset in all_assets if _exact_file_match(asset, phrases)]
        else:
            selection = "pending_all"
            selected = [item["record"]["id"] for item in pending_pool]
            selected.sort(key=lambda record_id: _purpose_priority(by_id[record_id], purpose, kind_priority), reverse=True)
    else:
        query, short_query, phrases = _query(task, project["name"], purpose)
        fts_ctx = {"store": store, "project_id": project["id"], "expected_version": project["version"]}
        if phrases:
            selected = _ranked_ids(items, query, detail_fields, purpose, kind_priority, **fts_ctx)
            linked_assets = {asset["id"] for item in items for asset in item["assets"]}
            matching_assets = [asset for asset in all_assets if _exact_file_match(asset, phrases)]
            file_matches = [asset for asset in matching_assets if asset["id"] not in linked_assets]
            file_matches.sort(key=lambda asset: (_asset_score(asset, query), asset["created_version"]), reverse=True)
            if selected:
                selection = "keywords"
                source_query = query
            elif file_matches:
                selection = "files"
            else:
                tried_short_terms = short_query[1]
                selected = _ranked_ids(items, short_query, detail_fields, purpose, kind_priority, **fts_ctx)
                if selected:
                    selection = "short_keywords"
                    source_query = short_query
        if handoff and selection == "none" and checkpoint:
            selection = "checkpoint"
            selected = [ref["id"] for ref in checkpoint_refs
                        if ref["id"] in by_id and ref["revision"] in (
                            by_id[ref["id"]]["record"]["revision"],
                            by_id[ref["id"]]["record"].get("latest_revision", {}).get("revision"),
                        )]
            selected.sort(key=lambda record_id: _purpose_priority(by_id[record_id], purpose, kind_priority), reverse=True)
        elif handoff and selection == "none" and items:
            selection = "project_overview"

    topic_no_match = not handoff and selection in ("none", "pending_filtered") and not selected and not file_matches

    chosen = [by_id[record_id] for record_id in selected[:item_limit]]
    output = [_task_item(item, project["id"], detail_key, detail_fields, source_query) for item in chosen]
    extra_sources = [_source(asset, project["id"], "file_match") for asset in file_matches[:MAX_SOURCES]]
    shown_assets = {asset["id"] for asset in extra_sources}
    shown_assets.update(asset["id"] for item in output for asset in item["sources"])
    stop = None
    if checkpoint:
        revisions = {(item["record"]["id"], item["record"]["revision"]) for item in chosen}
        exact_scope = any((checkpoint_refs, checkpoint_assets)) and all(
            (ref["id"], ref["revision"]) in revisions for ref in checkpoint_refs
        )
        exact_scope = exact_scope and all(asset["id"] in shown_assets for asset in checkpoint_assets)
        matched_asset_ids = {asset["id"] for asset in matching_assets}
        related_handoff = recorded_handoff and (
            not checkpoint_asset_ids.isdisjoint(shown_assets | matched_asset_ids)
            or any(ref["id"] in selected for ref in checkpoint_refs)
            or (query and any(_score(query, checkpoint[field]) >= 2 for field in checkpoint_fields))
        )
        audit_stop = selection == "pending_all" and bool(checkpoint["unchecked"] or recorded_handoff.get("pending_items"))
        if handoff or audit_stop or (not topic_no_match and (exact_scope or related_handoff)):
            stop, stop_clipped = _excerpt(checkpoint, ("id", "version", *checkpoint_fields))
            assets_at_stop = checkpoint_assets if handoff or recorded_handoff else ()
            extra_assets = [asset for asset in assets_at_stop if asset["id"] not in shown_assets]
            stop["sources"] = [_source(asset, project["id"], "checkpoint") for asset in extra_assets[:MAX_SOURCES]]
            checkpoint_status = "included"
            if any(ref["id"] not in by_id or by_id[ref["id"]]["record"]["revision"] != ref["revision"]
                   for ref in checkpoint_refs):
                checkpoint_status = "previous_revision"
            stop["clipped_fields"] = stop_clipped

    delivery_assets, impacts = [], []
    if stop is not None:
        role_by_id = {asset["id"]: asset["role"] for asset in recorded_handoff.get("assets", ())}
        delivery_assets = [{**_source(asset, project["id"], "checkpoint"), "role": role_by_id.get(asset["id"], "legacy")}
                           for asset in checkpoint_assets]
        delivery_assets.sort(key=lambda asset: asset["role"] != "continue")
        if recorded_handoff:
            stop["handoff"] = {key: recorded_handoff[key] for key in ("id", "request_id")}
            changes = {(change["saved_record"]["id"], change["saved_record"]["revision"]): change
                       for change in recorded_handoff["records"] if change.get("saved_record")}
            for item in output:
                record = item["record"]
                change = changes.get((record["id"], record["revision"]))
                if change is None:
                    continue
                if change["mode"] == "candidate" and change["before"] and change["before"]["id"] != record["id"]:
                    record["candidate_for"] = {key: change["before"][key] for key in ("id", "revision")}
                if change["mode"] == "save" and change["confirmed_by"]:
                    record["confirmed_by"] = change["confirmed_by"]

    # Handoff carries all current unresolved items, including those outside the
    # keyword results and scopes omitted from the individual record excerpts.
    pending_records = chosen
    if handoff or max_tokens is not None:
        chosen_ids = {item["record"]["id"] for item in chosen}
        pending_records = [*chosen, *(item for item in items if item["record"]["id"] not in chosen_ids)]
    pending = _pending_items(recorded_handoff if stop is not None else {}, stop, pending_records, detail_key,
                             include_unconfirmed_adopted=audit or handoff or max_tokens is not None)
    pending_matched_ids = (
        {asset["id"] for asset in all_assets}
        if selection == "pending_all"
        else {asset["id"] for asset in matching_assets} | shown_assets
    )
    delivery_ids = {asset["id"] for asset in delivery_assets}
    choices = _asset_choices(all_assets, project["id"], pending_matched_ids, delivery_ids)
    pending.extend({"text": f"选定《{choice['name']}》的固定资产版本。", "source": "asset_choice"} for choice in choices)
    unresolved_names = {_normalized(choice["name"]) for choice in choices}
    fixed_names = {_normalized(asset["name"]) for asset in delivery_assets}
    delivery_roles = {asset["id"]: asset["role"] for asset in delivery_assets}
    listed_sources = [*extra_sources, *(source for item in output for source in item["sources"]
                                       if source["relation"] != "record_source")]
    for source in listed_sources:
        name = _normalized(source["name"])
        if name in unresolved_names:
            source["selection"] = "unresolved"
        elif name in fixed_names:
            source["selection"] = delivery_roles.get(source["id"], "unselected")

    if recorded_impacts:
        chosen_ids = {item["record"]["id"] for item in output}
        impact_asset_ids = delivery_ids | {source["id"] for source in extra_sources if "selection" not in source}
        unresolved_ids = {asset["id"] for asset in all_assets
                          if _normalized(asset["name"]) in fixed_names | unresolved_names and asset["id"] not in delivery_ids}
        if selection == "pending_all":
            impacts = [impact for impact in recorded_impacts
                       if impact["status"] != "passed" and impact["asset_id"] not in unresolved_ids]
        else:
            impacts = [impact for impact in recorded_impacts
                       if impact["asset_id"] not in unresolved_ids
                       and (not audit or impact["status"] != "passed")
                       and (impact["asset_id"] in impact_asset_ids or impact["record_id"] in chosen_ids)]
        impacts.sort(key=lambda impact: (impact["status"] == "passed", impact["legacy"], -impact["created_version"]))

    coverage = {
        "selection": selection, "available_record_count": len(items), "matched_record_count": len(selected),
        "missing_record_count": len(missing), "missing_record_ids": missing[:MAX_ITEMS],
        "matching_independent_file_count": len(file_matches), "checkpoint_status": checkpoint_status,
        "ambiguous_asset_name_count": len(choices),
        "total_pending_item_count": len(pending),
        "total_delivery_impact_count": len(impacts),
        "omitted_delivery_count": 0 if handoff else max(0, len(delivery_assets) - MAX_ITEMS),
        "omitted_asset_choice_count": max(0, len(choices) - MAX_SOURCES),
        "omitted_pending_item_count": max(0, len(pending) - pending_limit),
        "omitted_delivery_impact_count": max(0, len(impacts) - impact_limit),
    }
    if handoff:
        baseline = "checkpoint" if stop else "project_overview"
        coverage["handoff_baseline"] = baseline
        if selection == "checkpoint" and phrases:
            coverage["search_terms"] = sorted(phrases)
    record_index = []
    if topic_no_match or selection == "project_overview":
        record_index = [{key: item["record"][key] for key in ("id", "title")} for item in items[:MAX_RECORD_IDS]]
    if topic_no_match:
        coverage["search_terms"] = sorted(phrases)
        coverage["short_search_terms"] = sorted(tried_short_terms)
    result = {"project": project, "purpose": purpose, "task": task, "items": output, "sources": extra_sources,
              "checkpoint": stop, "coverage": coverage, "pending_items": pending[:pending_limit],
              "delivery_assets": delivery_assets if handoff else delivery_assets[:MAX_ITEMS], "asset_choices": choices[:MAX_SOURCES],
              "delivery_impacts": impacts[:impact_limit]}
    if max_tokens is not None:
        result.update(pending_items=pending, delivery_assets=delivery_assets, asset_choices=choices)
        coverage.update(omitted_pending_item_count=0, omitted_delivery_count=0, omitted_asset_choice_count=0)
    conflicts = [
        {"record_id": record["id"], "title": record["title"], "disputed_by": record["disputed_by"]}
        for item in items if (record := item["record"]).get("disputed_by")
    ]
    if conflicts:
        result["conflicts"] = conflicts
    if include_profile:
        from veda_profiles import working_context

        result["profile"] = working_context(store)
    if record_index:
        result["record_index"] = record_index
    if as_of is not None or any("effective_from" in item["record"] or "latest_revision" in item["record"] for item in output):
        result["as_of"] = day
    if max_tokens is not None:
        return _fit_budget(result, max_tokens, item_limit=item_limit, topic_no_match=topic_no_match,
                           clipped_project_count=len(clipped_project))
    _refresh_coverage(result, item_limit=item_limit, topic_no_match=topic_no_match,
                      clipped_project_count=len(clipped_project))
    result["brief"] = _brief(result)
    return result
