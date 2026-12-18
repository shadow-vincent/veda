"""Machine-readable administration and loopback Gateway clients."""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


def add_gateway_commands(commands):
    from veda import _port

    token = commands.add_parser("token", help="通过本机库管理 Gateway 令牌")
    token_commands = token.add_subparsers(dest="token_action", required=True)
    create = token_commands.add_parser("create")
    create.add_argument("--actor-id", required=True)
    create.add_argument("--actor-type", choices=("human", "agent", "capture"), required=True)
    create.add_argument("--role", choices=("read", "write", "admin"), required=True)
    create.add_argument("--project", action="append", required=True, help="可重复；使用 * 授权全库")
    create.add_argument("--expires-at", help="带时区 ISO 8601 时间")
    token_commands.add_parser("list")
    token_commands.add_parser("revoke").add_argument("token_id")

    gateway = commands.add_parser("gateway", help="通过本机 REST Gateway 提交 JSON")
    operations = gateway.add_subparsers(dest="operation", required=True)
    for name in ("projects", "context", "capture", "handoff", "submit-result", "prepare-packet",
                 "import-preview", "import", "import-rollback"):
        action = operations.add_parser(name)
        action.add_argument("--port", type=_port, default=8765)
        action.add_argument("--token-env", help="从具名环境变量读取令牌")
        action.add_argument("--request-id", required=name in {"capture", "submit-result", "import"})
        if name != "projects":
            action.add_argument("--project-id", required=name in {"context", "handoff", "submit-result"})
        if name == "context":
            action.add_argument("--task", required=True)
            action.add_argument("--purpose", choices=("meeting", "delivery", "handoff", "pending"), default="handoff")
        elif name == "prepare-packet":
            source = action.add_mutually_exclusive_group(required=True)
            source.add_argument("--event-id", action="append", help="可重复指定采集事件")
            source.add_argument("--asset-id", help="固定原件 ID，需要 --project-id")
            action.add_argument("--offset", type=int, default=0)
            action.add_argument("--limit", type=int, default=60)
        elif name == "capture":
            action.add_argument("--source", choices=("manual", "grok", "agent", "chatgpt_capture"), default="grok")
            action.add_argument("--sensitivity", choices=("public", "internal", "confidential"), default="internal")
            action.add_argument("--source-ref", default="")
            action.add_argument("--text", help="省略时从 stdin 读取 UTF-8")
        elif name == "handoff":
            action.add_argument("--handoff-id")
            action.add_argument("--lookup-request-id")
        elif name == "submit-result":
            action.add_argument("--file", type=Path, help="成果 JSON；省略时从 stdin 读取")
        elif name in {"import-preview", "import"}:
            action.add_argument("file", type=Path, nargs="+", help="单个导出文件，或同批的多个 Markdown 文件")
            action.add_argument("--title-filter", default="")
            action.add_argument("--offset", type=int, default=0)
            action.add_argument("--limit", type=int, default=50)
            action.add_argument("--sensitivity", choices=("public", "internal", "confidential"), default="internal")
            action.add_argument("--markdown-kind", choices=("auto", "conversation", "saved_memories"), default="auto")
        elif name == "import-rollback":
            action.add_argument("batch_id")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _gateway_request(args, path, data=None):
    headers = {"Accept": "application/json"}
    if args.token_env:
        token = os.environ.get(args.token_env)
        if not token:
            raise ValueError(f"环境变量 {args.token_env} 未配置令牌")
        headers["Authorization"] = "Bearer " + token
    if args.request_id:
        headers["X-Request-ID"] = args.request_id
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data, ensure_ascii=False).encode("utf-8")
    request = Request(f"http://127.0.0.1:{args.port}{path}", data=data, headers=headers)
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=25) as response:
            return json.load(response), 0
    except HTTPError as error:
        try:
            details = json.load(error)
        except ValueError:
            details = {"error": "Gateway 请求失败"}
        return {**details, "status": error.code}, 1
    except URLError:
        return {"error": "无法连接本机 Gateway", "status": 503}, 1


def _run_gateway(args):
    operation = args.operation
    if operation == "projects":
        return _gateway_request(args, "/api/projects")
    project = "/api/projects/" + quote(args.project_id or "", safe="")
    if operation == "context":
        return _gateway_request(args, project + "/task-context", {"task": args.task, "purpose": args.purpose})
    if operation == "prepare-packet":
        return _gateway_request(args, "/api/prepare-packet", {
            "project_id": args.project_id, "event_ids": args.event_id, "asset_id": args.asset_id,
            "offset": args.offset, "limit": args.limit,
        })
    if operation == "handoff":
        suffix = "/" + quote(args.handoff_id, safe="") if args.handoff_id else ""
        if args.lookup_request_id:
            suffix += "?" + urlencode({"request_id": args.lookup_request_id})
        return _gateway_request(args, project + "/handoffs" + suffix)
    if operation == "capture":
        return _gateway_request(args, "/api/capture", {
            "source": args.source, "text": args.text if args.text is not None else sys.stdin.read(),
            "project_id": args.project_id, "sensitivity": args.sensitivity,
            "idempotency_key": args.request_id, "source_ref": args.source_ref,
        })
    if operation == "submit-result":
        data = json.loads(args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read())
        if not isinstance(data, dict):
            raise ValueError("任务成果需要 JSON 对象")
        return _gateway_request(args, project + "/outcome", {**data, "request_id": args.request_id})
    if operation == "import-rollback":
        return _gateway_request(args, "/api/import/rollback", {"batch_id": args.batch_id})
    if len(args.file) > 100 or sum(path.stat().st_size for path in args.file) > 16 * 1024 * 1024:
        raise ValueError("同一导入批次上限为 100 个文件及合计 16 MiB。")
    files = [{"filename": path.name, "content_base64": base64.b64encode(path.read_bytes()).decode("ascii")}
             for path in args.file]
    return _gateway_request(args, "/api/import/" + ("preview" if operation == "import-preview" else "commit"), {
        **(files[0] if len(files) == 1 else {"files": files}),
        "project_id": args.project_id, "title_filter": args.title_filter, "offset": args.offset,
        "limit": args.limit, "batch_id": args.request_id, "sensitivity": args.sensitivity, "markdown_kind": args.markdown_kind,
    })


def run_gateway_command(args):
    if args.action == "gateway":
        try:
            result, status = _run_gateway(args)
        except (ValueError, OSError) as error:
            result, status = {"error": str(error), "status": 400}, 1
    else:
        from veda_auth import AuthError, create_token, list_tokens, revoke_token
        from veda_store import Store
        from veda_vault import resolve_vault

        try:
            store = Store(resolve_vault(args.vault), create=False)
            if args.token_action == "create":
                result = create_token(store, actor_id=args.actor_id, actor_type=args.actor_type, role=args.role,
                                      allowed_projects=args.project, expires_at=args.expires_at)
            elif args.token_action == "revoke":
                result = revoke_token(store, args.token_id)
            else:
                result = {"tokens": list_tokens(store)}
            status = 0
        except AuthError as error:
            result, status = {"error": str(error), "status": error.status}, 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return status


def add_working_model_commands(commands):
    from veda_profiles import CATEGORIES, SOURCES

    working = commands.add_parser("working-model", help="管理本人的工作偏好和待确认提案")
    operations = working.add_subparsers(dest="operation", required=True)
    operations.add_parser("list")
    propose = operations.add_parser("propose")
    propose.add_argument("--category", choices=CATEGORIES, required=True)
    propose.add_argument("--text", required=True)
    propose.add_argument("--source", choices=SOURCES, required=True)
    propose.add_argument("--basis", required=True)
    propose.add_argument("--expected-version", type=int)
    for name in ("confirm", "discard"):
        operations.add_parser(name).add_argument("proposal_id")

    foundation = commands.add_parser("foundation", help="检索、登记和引用个人共享方法")
    operations = foundation.add_subparsers(dest="operation", required=True)
    search = operations.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--method-id")
    search.add_argument("--limit", type=int, default=25)
    read = operations.add_parser("read")
    read.add_argument("reference_id")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--limit", type=int, default=40)
    save = operations.add_parser("save")
    save.add_argument("--file", type=Path, help="方法 JSON，省略时从 stdin 读取")
    save.add_argument("--method-id")
    save.add_argument("--expected-version", type=int, default=0)
    for name in ("reuse", "review"):
        action = operations.add_parser(name)
        action.add_argument("method_id")
        action.add_argument("--method-version", type=int, required=True)
        action.add_argument("--project-id", required=True)
        action.add_argument("--expected-version", type=int, required=True)
        action.add_argument("--request-id", required=True)
        if name == "reuse":
            action.add_argument("--task", required=True)
        else:
            action.add_argument("--record-id", required=True)
            action.add_argument("--record-revision", type=int, required=True)
            action.add_argument("--check-result", required=True)


def _terminal_confirmation(action, item_id, text):
    from veda_store import StoreError

    if not sys.stdin.isatty():
        raise StoreError("此操作需要真人在本地终端确认。", 403)
    proof = f"{action} {item_id[:8]}"
    print(text, file=sys.stderr)
    print(f"输入 {proof} 以确认：", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != proof:
        raise StoreError("未执行确认。", 409)


def _run_working_model(store, args):
    from veda_profiles import decide_profile, propose_profile, working_model
    from veda_store import StoreError

    if args.operation == "list":
        return working_model(store)
    if args.operation == "propose":
        return propose_profile(store, args.category, args.text, args.source, args.basis, args.expected_version)
    with store._read_transaction() as conn:
        row = conn.execute("SELECT * FROM profile_proposals WHERE id=?", (args.proposal_id,)).fetchone()
    if row is None:
        raise StoreError("工作模型提案不存在。", 404)
    _terminal_confirmation(args.operation, row["id"], f"{row['category']} · {row['text']}\n依据 · {row['basis']}")
    return decide_profile(store, row["id"], args.operation)


def _run_foundation(store, args):
    from veda_foundation import (
        read_foundation_reference, reuse_foundation, review_foundation, save_foundation, search_foundation,
    )

    operation = args.operation
    if operation == "search":
        return search_foundation(store, args.query, method_id=args.method_id, limit=args.limit)
    if operation == "read":
        return read_foundation_reference(store, args.reference_id, offset=args.offset, limit=args.limit)
    if operation == "save":
        data = json.loads(args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read())
        return save_foundation(store, data, method_id=args.method_id, expected_version=args.expected_version)
    if operation == "reuse":
        return reuse_foundation(store, args.project_id, args.expected_version, args.request_id, args.method_id,
                                args.method_version, args.task)
    method = search_foundation(store, method_id=args.method_id)["methods"][0]
    _terminal_confirmation(
        "review", args.record_id, f"复核共享方法 v{method['version']} · {method['title']}\n"
        f"固定依据 · {method['reference']['name']} {method['reference']['location']}\n"
        f"默认检查 · {method['check']}\n目标项目检查结果 · {args.check_result}",
    )
    return review_foundation(
        store, project_id=args.project_id, expected_version=args.expected_version, request_id=args.request_id,
        method_id=args.method_id, method_version=args.method_version, record_id=args.record_id,
        record_revision=args.record_revision, check_result=args.check_result,
    )


def run_working_model_command(args):
    from veda import _write_text
    from veda_auth import AuthError
    from veda_store import Store, StoreError
    from veda_vault import VaultError, resolve_vault

    try:
        store = Store(resolve_vault(args.vault), create=False)
        handler = _run_working_model if args.action == "working-model" else _run_foundation
        result, status = handler(store, args), 0
    except (AuthError, StoreError, VaultError, OSError, ValueError) as error:
        result, status = {"error": str(error), "status": getattr(error, "status", 400)}, 1
    _write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return status
