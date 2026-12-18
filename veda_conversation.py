"""Parse external Markdown transcripts and expose safe, project-local origins."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit


ORIGIN_FIELDS = ("platform", "conversation_id", "title", "message_ref", "deep_link", "captured_at")
_META = re.compile(r"^\s*(?:>\s*)?(?:[-*+]\s+)?([\w\- /]+)\s*[:：]\s*(.+?)\s*$")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_ROLE = re.compile(
    r"^(?P<role>user|human|assistant|ai|you|chatgpt|claude|gemini|deepseek|grok|qwen|kimi|copilot|用户|提问者|助手|回答|提问|我|豆包|通义)"
    r"(?:[ \t]+(?P<extra>\[.+?\]|\(.+?\)))?\s*(?:[:：]\s*(?P<inline>.*))?$", re.I
)
_LABELS = {
    "platform": "platform", "provider": "platform", "source platform": "platform", "平台": "platform", "来源平台": "platform",
    "conversation id": "conversation_id", "conversationid": "conversation_id", "chat id": "conversation_id", "会话id": "conversation_id", "对话id": "conversation_id",
    "title": "title", "conversation title": "title", "chat title": "title", "标题": "title", "会话标题": "title", "对话标题": "title",
    "message ref": "message_ref", "message id": "message_ref", "messageid": "message_ref", "消息id": "message_ref", "消息编号": "message_ref",
    "url": "deep_link", "deep link": "deep_link", "link": "deep_link", "conversation url": "deep_link", "original url": "deep_link",
    "source url": "deep_link", "source": "source", "原始链接": "deep_link", "原对话": "deep_link", "链接": "deep_link", "对话链接": "deep_link", "来源": "source",
    "created at": "captured_at", "captured at": "captured_at", "exported at": "captured_at", "export time": "captured_at",
    "date": "captured_at", "time": "captured_at", "timestamp": "captured_at", "created": "captured_at",
    "时间": "captured_at", "创建时间": "captured_at", "导出时间": "captured_at", "保存时间": "captured_at", "记录时间": "captured_at",
}
_URL_PLATFORMS = {
    "chatgpt.com": "ChatGPT", "chat.openai.com": "ChatGPT", "claude.ai": "Claude",
    "gemini.google.com": "Gemini", "chat.deepseek.com": "DeepSeek", "grok.com": "Grok",
    "www.doubao.com": "豆包", "chat.qwen.ai": "Qwen", "www.kimi.com": "Kimi",
}


def safe_conversation_link(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return ""
    if any(char.isspace() or ord(char) < 32 or char in '<>\\' for char in value):
        return ""
    try:
        url = urlsplit(value)
        if url.scheme not in ("https", "http") or not url.hostname or url.username is not None or url.password is not None:
            return ""
        return value
    except ValueError:
        return ""


def _metadata(line):
    text = re.sub(r"(?<=\S)\*\*(?=[:：])|^\s*\*\*|(?<=[:：])\*\*", "", line)
    text = re.sub(r"^(\s*(?:>\s*)?(?:[-*+]\s+)?)\*\*", r"\1", text)
    raw = _META.fullmatch(text)
    if raw is None:
        return None
    key = _LABELS.get(raw[1].strip().casefold().replace("_", " ").replace("-", " "))
    if key is None:
        return None
    value = raw[2].strip().strip("\"'`<>")
    if key in {"deep_link", "source"}:
        if link := re.fullmatch(r"\[[^\]]+\]\((.+)\)", value):
            value = link[1]
        if clean := safe_conversation_link(value):
            return "deep_link", clean
        if key == "source" and value.casefold() in {name.casefold() for name in _URL_PLATFORMS.values()}:
            return "platform", value[:120]
        return None
    return key, value[:500]


def _marker(line):
    heading = _HEADING.match(line)
    content = heading[2] if heading else line.strip()
    label = re.sub(r"^(?:[>👤🤖🧑💬✨◆•]\s*)+", "", content).replace("**", "").strip()
    role = _ROLE.fullmatch(label)
    if role and (heading or ":" in label or "：" in label or line.strip().startswith("**")):
        return "role", role["role"], role["inline"] or ""
    if heading and (len(heading[1]) == 1 or re.match(r"^(?:conversation|对话|会话)\s*[:：]", label, re.I)):
        return "title", re.sub(r"^(?:conversation|对话|会话)\s*[:：]\s*", "", label, flags=re.I), ""
    return "", "", ""


def parse_markdown_transcript(document, filename, *, force=False):
    """Return title/metadata and original message bodies, preserving fenced markup."""
    lines = document.splitlines()
    outside = []
    fence = None
    for line in lines:
        match = _FENCE.match(line)
        outside.append(fence is None and match is None)
        if match:
            delimiter, tail = match.groups()
            if fence is None:
                fence = delimiter
            elif delimiter[0] == fence[0] and len(delimiter) >= len(fence) and not tail.strip():
                fence = None

    chats = []
    fields = {}
    messages = []
    buffer = []
    message_ref = {}
    start = 1
    role = ""
    recognized = False

    def finish_message():
        content = "\n".join(buffer).strip()
        if content:
            messages.append((role, start, content, message_ref.copy()))
        buffer.clear()
        message_ref.clear()

    def finish_chat():
        finish_message()
        if messages:
            origin = {key: fields.get(key, "") for key in ORIGIN_FIELDS}
            url = origin["deep_link"]
            if url and not origin["platform"]:
                origin["platform"] = _URL_PLATFORMS.get(urlsplit(url).hostname, "")
            chats.append((origin, list(messages)))
        fields.clear()
        messages.clear()

    for index, line in enumerate(lines):
        line_no = index + 1
        marker, label, inline = _marker(line) if outside[index] else ("", "", "")
        meta = _metadata(line) if outside[index] else None
        if marker == "title":
            neighborhood = [item for item in lines[index + 1:index + 6] if item.strip()]
            new_chat = (not messages and not buffer and not role
                        or bool(neighborhood and _metadata(neighborhood[0]))
                        or bool(index and re.fullmatch(r"\s*(?:-{3,}|\*{3,})\s*", lines[index - 1])))
            if new_chat:
                if messages or buffer or role:
                    finish_chat()
                fields["title"] = label[:500]
                role, start = "", line_no + 1
                continue
        if marker == "role":
            recognized = True
            finish_message()
            role, start = label, line_no + (not inline)
            if inline:
                buffer.append(inline)
            continue
        if meta and not any(part.strip() for part in buffer):
            if not role:
                fields[meta[0]] = meta[1]
                recognized = recognized or meta[0] in {"platform", "conversation_id", "deep_link"}
                start = line_no + 1
                continue
            if meta[0] in {"message_ref", "captured_at", "deep_link"}:
                message_ref[meta[0]] = meta[1]
                start = line_no + 1
                continue
        if not role and not buffer and line.strip() in ("---", "***", "___"):
            start = line_no + 1
            continue
        if not buffer and not line.strip():
            start = line_no + 1
            continue
        buffer.append(line)
    finish_chat()
    if not recognized and not force:
        return None
    return chats


def source_event_origin(conn, project_id, event_id):
    """Resolve only stored provenance. Never load or return the conversation body."""
    row = conn.execute("""
        SELECT id, source, source_ref, metadata_json FROM capture_events WHERE id=? AND project_id=?
        """, (event_id, project_id)).fetchone()
    if row is None:
        return None
    metadata = json.loads(row["metadata_json"])
    origin = metadata.get("origin")
    source_ref = row["source_ref"]
    if not isinstance(origin, dict):
        for source in conn.execute("""
            SELECT source_ref, metadata_json FROM capture_sources WHERE event_id=? AND rolled_back_at IS NULL
            ORDER BY created_at, idempotency_key
            """, (event_id,)):
            candidate = json.loads(source["metadata_json"]).get("origin")
            if isinstance(candidate, dict):
                origin, source_ref = candidate, source["source_ref"]
                break
    if not isinstance(origin, dict):
        origin = {"title": metadata.get("title"), "conversation_id": metadata.get("conversation_id"),
                  "message_ref": metadata.get("message_id"), "captured_at": metadata.get("timestamp"),
                  "deep_link": source_ref, "platform": metadata.get("agent_name")}
        if row["source"] == "chatgpt_export" and metadata.get("conversation_id"):
            origin["platform"] = "ChatGPT"
        if source_ref.lstrip().startswith("{"):
            source_ref = ""
    result = {key: origin[key][:500] if isinstance(origin.get(key), str) else "" for key in ORIGIN_FIELDS}
    result["deep_link"] = safe_conversation_link(origin.get("deep_link"))
    result["source_ref"] = source_ref[:500] if isinstance(source_ref, str) else ""
    return result if any(result.values()) else None
