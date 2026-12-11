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
    for name in ("projects", "context", "capture", "handoff", "submit-result",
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
            action.add_argument("file", type=Path)
            action.add_argument("--title-filter", default="")
            action.add_argument("--offset", type=int, default=0)
            action.add_argument("--limit", type=int, default=50)
            action.add_argument("--sensitivity", choices=("public", "internal", "confidential"), default="internal")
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
    content = args.file.read_bytes()
    if len(content) > 16 * 1024 * 1024:
        raise ValueError("单个导入文件上限为 16 MiB；请先提取并分割 conversations.json")
    return _gateway_request(args, "/api/import/" + ("preview" if operation == "import-preview" else "commit"), {
        "filename": args.file.name, "content_base64": base64.b64encode(content).decode("ascii"),
        "project_id": args.project_id, "title_filter": args.title_filter, "offset": args.offset,
        "limit": args.limit, "batch_id": args.request_id, "sensitivity": args.sensitivity,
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
