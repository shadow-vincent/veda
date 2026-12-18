"""Loopback REST routes for capture, Inbox and data imports."""
import base64
import binascii
from urllib.parse import parse_qs

from veda_capture import (
    archive_event,
    assign_event,
    capture,
    get_event,
    import_commit,
    import_preview,
    import_rollback,
    list_inbox,
)
from veda_store import StoreError


def _body_content(body):
    if not isinstance(body.get("content_base64"), str):
        raise StoreError("导入需要 content_base64。")
    try:
        return base64.b64decode(body["content_base64"], validate=True)
    except (ValueError, binascii.Error) as error:
        raise StoreError("导入文件的 Base64 无效。") from error


def dispatch_capture(handler, parts, url, store, post):
    if parts == ["api", "prepare-packet"] and post:
        from veda_packets import prepare_packet

        body = handler._body()
        handler._json(prepare_packet(
            store, project_id=body.get("project_id"), event_ids=body.get("event_ids"), asset_id=body.get("asset_id"),
            offset=body.get("offset", 0), limit=body.get("limit", 60),
        ))
        return True
    if parts[:2] == ["api", "capture"]:
        if not post or len(parts) != 2:
            return False
        body = handler._body()
        result = capture(store, source=body.get("source", "manual"), text=body.get("text"),
                         project_id=body.get("project_id"), idempotency_key=body.get("idempotency_key"),
                         source_ref=body.get("source_ref", ""), sensitivity=body.get("sensitivity", "internal"),
                         metadata=body.get("metadata"))
        handler._json(result, 201 if result["created"] else 200)
        return True
    if parts[:2] == ["api", "inbox"]:
        if not post and len(parts) == 2:
            query = parse_qs(url.query)
            try:
                limit = int(query.get("limit", ["100"])[0])
            except ValueError as error:
                raise StoreError("limit 应为整数。") from error
            handler._json(list_inbox(store, status=query.get("status", [None])[0], limit=limit))
            return True
        if not post and len(parts) == 3:
            handler._json(get_event(store, parts[2]))
            return True
        if post and len(parts) == 4:
            if parts[3] == "assign":
                body = handler._body()
                handler._json(assign_event(store, parts[2], body.get("project_id"), prepare=body.get("prepare") is True))
                return True
            if parts[3] == "triage":
                from veda_capture import triage_event
                handler._json(triage_event(store, parts[2], handler._body().get("triage")))
                return True
            if parts[3] == "archive":
                handler._json(archive_event(store, parts[2]))
                return True
        return False
    if parts[:2] == ["api", "import"] and len(parts) == 3 and post:
        operation = parts[2]
        if operation == "rollback":
            handler._json(import_rollback(store, handler._body().get("batch_id")))
            return True
        if operation in {"preview", "commit"}:
            body = handler._body()
            args = {"project_id": body.get("project_id"), "title_filter": body.get("title_filter", ""),
                    "offset": body.get("offset", 0), "limit": body.get("limit", 50),
                    "sensitivity": body.get("sensitivity", "internal"), "markdown_kind": body.get("markdown_kind", "auto")}
            filename = body.get("filename")
            if "files" in body:
                files = body["files"]
                if ("content_base64" in body or not isinstance(files, list) or not 1 <= len(files) <= 100
                        or any(not isinstance(file, dict) for file in files)):
                    raise StoreError("请选择单个文件或 1 至 100 个 Markdown 文件。")
                content = [(file.get("filename"), _body_content(file)) for file in files]
                filename = "Markdown 批次"
            else:
                content = _body_content(body)
            if operation == "preview":
                handler._json(import_preview(store, content, filename, **args))
            else:
                handler._json(import_commit(store, content, filename, batch_id=body.get("batch_id"), **args))
            return True
    return False
