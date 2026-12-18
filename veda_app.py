"""Mac mini local sheet for Veda. The stdio tools use the same store."""

import argparse
import base64
import binascii
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import ProxyHandler, build_opener

from veda_auth import (
    AuthError, auth_policy, authenticate, create_token, list_tokens, principal, require_admin,
    require_project, require_unrestricted, require_write, require_writer_type, revoke_token, use_principal,
)
from veda_content import MAX_FILE_BYTES, read_page
from veda_core import (
    apply_proposal,
    get_policy,
    get_proposal,
    list_proposals,
    propose_memory_update,
    reject_proposal,
    revert_proposal,
    set_policy,
)
from veda_providers import ChatGPTAuth, ProviderError, list_available_models
from veda_store import Store, StoreError
from veda_tasks import build_task_context
from veda_vault import BUILD_DIGEST
from veda_vault import APP_VERSION, DATABASE_NAME, MARKER_NAME, PORTABLE_FILES, backup_database, resolve_vault, vault_location_key
from veda_workflow import export_handoff_markdown


WEB_ROOT = Path(__file__).resolve().parent / "web"
DEFAULT_PORT = 8765
# Port 8767 is the default Streamable HTTP MCP endpoint.
DEFAULT_PORTS = (DEFAULT_PORT, 8766, *range(8768, 8781))
_OTHER_SERVICE = object()


class VedaWebServer(ThreadingHTTPServer):
    # Chrome requests the stylesheet and native module graph in parallel.
    request_queue_size = 32


class SheetHandler(BaseHTTPRequestHandler):
    server_version = "VedaLocal/1"
    mcp_port = None

    def _response_headers(self, status, length, mime, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        if filename is not None:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename, safe=""))
        self.end_headers()

    def _send(self, status, data, mime, *, filename=None):
        self._response_headers(status, len(data), mime, filename)
        self.wfile.write(data)

    def _download_project(self, store, project, snapshot):
        from veda_project_export import export_project

        if not isinstance(snapshot, str) or len(snapshot) != 64:
            raise StoreError("请先预览本次导出的项目范围。")
        with tempfile.TemporaryDirectory(prefix="veda-project-") as temporary:
            folder = export_project(store.vault_path, project, Path(temporary) / "Veda", WEB_ROOT.parent,
                                    expected_snapshot=snapshot)
            package = Path(temporary) / "download.zip"
            with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
                for name in (*PORTABLE_FILES, DATABASE_NAME, MARKER_NAME):
                    archive.write(folder / name, "Veda/" + name)
            with package.open("rb") as stream:
                self._response_headers(200, package.stat().st_size, "application/zip", "Veda-project-" + project + ".zip")
                shutil.copyfileobj(stream, self.wfile, length=1024 * 1024)

    def _context_pack(self, store, project, url, post):
        from veda_export import export_context_pack

        options = {key: values[-1] for key, values in parse_qs(url.query, keep_blank_values=True).items()}
        for key in ("include_profile", "include_foundations", "include_return_contract", "include_excerpts"):
            if key in options:
                if options[key] not in ("true", "false", "1", "0"):
                    raise StoreError(f"{key} 应为 true 或 false。")
                options[key] = options[key] in ("true", "1")
        if "max_chars" in options:
            try:
                options["max_chars"] = int(options["max_chars"])
            except ValueError as error:
                raise StoreError("字符上限应为整数。") from error
        if post:
            options.update(self._body())
        file_format = options.pop("format", None)
        download = options.pop("download", file_format)
        if download not in (None, "md", "zip", "json") or (file_format and file_format != download):
            raise StoreError("下载格式应为 md、zip 或 json。")
        if options.keys() - {"mode", "as_of", "topic", "include_profile", "include_foundations",
                             "include_return_contract", "max_chars", "include_excerpts"}:
            raise StoreError("包含未知的便携包参数。")
        options.setdefault("mode", {"json": "json_bundle", "zip": "full_pack"}.get(download, "live_brief"))
        if download == "zip":
            with tempfile.TemporaryFile() as package:
                with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
                    export_context_pack(store, project, archive=archive, **options)
                size = package.tell()
                package.seek(0)
                self._response_headers(200, size, "application/zip", "VEDA_CONTEXT_PACK.zip")
                return shutil.copyfileobj(package, self.wfile, length=1024 * 1024)
        result = export_context_pack(store, project, **options)
        if download == "md" and "markdown" in result:
            return self._send(200, result["markdown"].encode("utf-8"), "text/markdown; charset=utf-8", filename=result["filename"])
        if download == "json" and "schema" in result:
            data = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            return self._send(200, data, "application/json; charset=utf-8", filename="VEDA_CONTEXT_PACK.json")
        if download is not None:
            raise StoreError("下载格式与便携包模式不匹配。")
        return self._json(result)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self):
        if self.headers.get_content_type() != "application/json":
            raise StoreError("请求需要使用 JSON。", 415)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise StoreError("请求缺少有效长度。", 411) from error
        if not 0 < length <= MAX_FILE_BYTES * 4 // 3 + 131072:
            raise StoreError("请求数据超出本地首版的大小范围。", 413)
        try:
            obj = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError) as error:
            raise StoreError("无法读取提交的 JSON。") from error
        if not isinstance(obj, dict):
            raise StoreError("提交的数据应为一个 JSON 对象。")
        return obj

    def _human_action(self):
        from veda_profiles import require_profile_human

        require_profile_human()
        same_origin = self.headers.get("Sec-Fetch-Site") == "same-origin" and bool(self.headers.get("Origin"))
        if same_origin and self.headers.get("Sec-Fetch-Mode") == "navigate" and self.headers.get("Sec-Fetch-User") == "?1":
            return "form"
        if same_origin and principal().token_id and self.headers.get_content_type() == "application/json":
            return "json"
        raise AuthError("请在核查窗中亲自确认，或使用本地交互式 CLI。")

    def _form(self):
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise StoreError("需用核查窗中的表单确认。", 415)
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 <= length <= 48_000:
                raise ValueError
            return {name: values[-1] for name, values in parse_qs(
                self.rfile.read(length).decode("utf-8"), max_num_fields=16,
            ).items()}
        except (ValueError, UnicodeError) as error:
            raise StoreError("无法读取确认表单。") from error

    def _redirect(self, target):
        self.send_response(303)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _dispatch(self, post=False):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "").lower() not in hosts:
            raise StoreError("请从本机地址打开 Veda。", 403)
        if post and "Origin" in self.headers and self.headers["Origin"] not in {"http://" + h for h in hosts}:
            raise StoreError("仅接受来自 Veda 本机页面的修改。", 403)
        url = urlsplit(self.path)
        parts = [unquote(x) for x in url.path.strip("/").split("/") if x]
        store = self.server.store
        if not post and parts == ["health"]:
            return self._json({
                "service": "veda-local", "build_digest": BUILD_DIGEST, "status": "ok", "app_version": APP_VERSION,
                "vault_location": vault_location_key(store.vault_path), **store.vault_metadata,
            })
        if parts[:1] != ["api"]:
            return self._dispatch_request(parts, url, store, post)
        credentials = self.headers.get_all("Authorization") or []
        if len(credentials) > 1:
            raise AuthError("请提供单一 Bearer 令牌。", 401)
        identity = authenticate(store, credentials[0] if credentials else None,
                                loopback=self.client_address[0] in ("127.0.0.1", "::1"))
        with use_principal(identity):
            return self._dispatch_request(parts, url, store, post)

    def _dispatch_request(self, parts, url, store, post):
        if parts[:2] == ["api", "working-model"]:
            from veda_profiles import decide_profile, propose_profile, working_model

            if parts == ["api", "working-model"] and not post:
                return self._json(working_model(store))
            if parts == ["api", "working-model", "proposals"] and post:
                obj = self._body()
                return self._json(propose_profile(
                    store, obj.get("category"), obj.get("text"), obj.get("source"), obj.get("basis"),
                    obj.get("expected_version"),
                ), 201)
            if len(parts) == 5 and parts[2] == "proposals" and parts[4] in ("confirm", "discard") and post:
                channel = self._human_action()
                if channel == "form":
                    self._form()
                result = decide_profile(store, parts[3], parts[4])
                return self._redirect("/?working_model=1") if channel == "form" else self._json(result)
        if parts[:2] == ["api", "foundation"]:
            from veda_foundation import (
                read_foundation_reference, reuse_foundation, review_foundation, save_foundation, search_foundation,
            )

            if len(parts) in (2, 3) and not post:
                params = parse_qs(url.query)
                return self._json(search_foundation(
                    store, params.get("q", [""])[0], method_id=parts[2] if len(parts) == 3 else None,
                ))
            if len(parts) == 4 and parts[2] == "references" and not post:
                params = parse_qs(url.query)
                try:
                    offset = int(params.get("offset", ["0"])[0])
                except ValueError as error:
                    raise StoreError("offset 必须是非负行偏移。") from error
                return self._json(read_foundation_reference(store, parts[3], offset=offset))
            if parts == ["api", "foundation"] and post:
                obj = self._body()
                method_id = obj.pop("id", None)
                version = obj.pop("expected_version", 0)
                return self._json(save_foundation(store, obj, method_id=method_id, expected_version=version), 201)
            if len(parts) == 4 and parts[3] == "reuse" and post:
                obj = self._body()
                return self._json(reuse_foundation(
                    store, obj.get("project_id"), obj.get("expected_version"), obj.get("request_id"),
                    parts[2], obj.get("method_version"), obj.get("task"),
                ))
            if len(parts) == 4 and parts[3] == "review" and post:
                channel = self._human_action()
                obj = self._form() if channel == "form" else self._body()
                if channel == "form":
                    try:
                        for field in ("expected_version", "record_revision", "method_version"):
                            obj[field] = int(obj.get(field, ""))
                    except ValueError as error:
                        raise StoreError("请提交项目、记录和共享方法的版本。") from error
                result = review_foundation(
                    store, project_id=obj.get("project_id"), expected_version=obj.get("expected_version"),
                    request_id=obj.get("request_id"), method_id=parts[2], method_version=obj.get("method_version"),
                    record_id=obj.get("record_id"), record_revision=obj.get("record_revision"),
                    check_result=obj.get("check_result"),
                )
                return self._redirect("/?foundation=1&project=" + quote(obj["project_id"])) if channel == "form" else self._json(result)
        if parts == ["api", "inbox", "review"] and not post:
            require_writer_type()
            projects = store.projects()
            proposals, conflicts, signals = [], [], {}
            for project in projects:
                start = len(conflicts)
                for proposal in list_proposals(store, project["id"], limit=200, status="proposed"):
                    proposals.append({
                        **proposal, "project_name": project["name"], "project_version": project["version"],
                    })
                    for warning in proposal["plan"]["warnings"]:
                        conflicts.append({"title": project["name"], "detail": warning})
                context = store.context(project["id"], include_history=False, include_business=True)
                for record in context["records"]:
                    if record.get("disputed_by"):
                        conflicts.append({"title": record["title"], "detail": f"Disputed · {project['name']} · {record['disputed_by']}"})
                signals[project["id"]] = {
                    "conflict": len(conflicts) > start,
                    "delivery": bool(context.get("assets")),
                    "stale": any(r.get("evidence_stale") for r in context["business_records"] + context["records"]),
                }
            return self._json({"proposals": proposals, "conflicts": conflicts, "signals": signals})
        if parts[:2] == ["api", "profiles"]:
            from veda_profiles import list_profiles

            if not post and len(parts) in (2, 3):
                history = parse_qs(url.query).get("history", ["false"])[0] == "true"
                return self._json({"profiles": list_profiles(
                    store, profile_id=parts[2] if len(parts) == 3 else None, history=history,
                )})
            if post and len(parts) in (3, 4) and (len(parts) == 3 or parts[3] == "delete"):
                raise AuthError("个人工作模型需提交提案，并经本人确认后生效。")
        if parts == ["api", "search"] and post:
            from veda_memory import search

            obj = self._body()
            return self._json(search(store, obj.get("query"), obj.get("project_id"),
                                     limit=obj.get("limit", 20), as_of=obj.get("as_of")))
        if parts[:2] == ["api", "jobs"]:
            from veda_jobs import list_jobs, queue_status, retry_job, set_paused

            require_admin()
            require_unrestricted()
            if parts == ["api", "jobs"] and not post:
                return self._json({**queue_status(store), "jobs": list_jobs(store)})
            if parts == ["api", "jobs", "pause"] and post:
                paused = self._body().get("paused")
                if not isinstance(paused, bool):
                    raise StoreError("paused 需要是布尔值。")
                return self._json(set_paused(store, paused))
            if len(parts) == 4 and parts[3] == "retry" and post:
                return self._json(retry_job(store, parts[2]))
        if parts[:2] in (["api", "capture"], ["api", "inbox"], ["api", "import"], ["api", "prepare-packet"]):
            from veda_capture_routes import dispatch_capture

            if dispatch_capture(self, parts, url, store, post):
                return
        if parts[:2] == ["api", "tokens"]:
            require_admin()
            require_unrestricted()
            if parts == ["api", "tokens", "policy"]:
                if not post:
                    return self._json(auth_policy(store))
                obj = self._body()
                if obj.get("require_auth") is None:
                    raise AuthError("请提供 require_auth 开关。", 400)
                return self._json(auth_policy(store, obj["require_auth"]))
            if parts == ["api", "tokens"]:
                if not post:
                    return self._json({"tokens": list_tokens(store)})
                obj = self._body()
                return self._json(create_token(
                    store, name=obj.get("name"), actor_id=obj.get("actor_id"),
                    actor_type=obj.get("actor_type"), role=obj.get("role"),
                    allowed_projects=obj.get("allowed_projects"), expires_at=obj.get("expires_at"),
                ), 201)
            if post and len(parts) == 4 and parts[3] == "revoke":
                return self._json(revoke_token(store, parts[2]))
        if not post and parts == ["api", "deployment"]:
            require_admin()
            require_unrestricted()
            from veda import _config_text

            clients = ("codex", "claude", "antigravity", "json")
            local_port = self.mcp_port
            forwarded = parse_qs(url.query).get("mcpPort", [])
            if forwarded and self.mcp_port is not None:
                try:
                    local_port = int(forwarded[0])
                    if len(forwarded) != 1 or not 1 <= local_port <= 65535:
                        raise ValueError
                except ValueError:
                    raise StoreError("SSH 转发端口应为 1 至 65535 的整数。") from None
            return self._json({
                "app_version": APP_VERSION, **store.vault_metadata,
                "vault_location": vault_location_key(store.vault_path),
                "mcp_port": local_port,
                "stdio": {} if forwarded and self.mcp_port else {
                    client: _config_text(client, "stdio", 0, store.vault_path) for client in clients},
                "http": {client: _config_text(client, "streamable-http", local_port, store.vault_path)
                         for client in clients} if local_port else {},
            })
        if not post and parts == ["api", "auth", "chatgpt"]:
            require_admin()
            require_unrestricted()
            auth = ChatGPTAuth()
            info = auth.status()
            if parse_qs(url.query).get("models", ["false"])[0] == "true":
                if info.get("signed_in"):
                    try:
                        info["models"] = list_available_models(auth=auth)
                    except ProviderError as err:
                        info["models"] = []
                        info["models_error"] = str(err)
                else:
                    info["models"] = []
            return self._json(info)
        if post and parts == ["api", "auth", "chatgpt", "logout"]:
            require_admin()
            require_unrestricted()
            if self.headers.get("Content-Length", "0") not in ("", "0"):
                self._body()
            return self._json(ChatGPTAuth().logout(revoke=True))
        if parts[:2] != ["api", "projects"]:
            if post or parts[:1] == ["api"]:
                raise StoreError("未找到此入口。", 404)
            file = WEB_ROOT.joinpath(*(parts or ["index.html"])).resolve()
            if not file.is_relative_to(WEB_ROOT) or not file.is_file() or file.name.startswith("."):
                raise StoreError("未找到此文件。", 404)
            fixed_mimes = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "text/javascript; charset=utf-8",
                ".mjs": "text/javascript; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".svg": "image/svg+xml",
            }
            content_type = fixed_mimes.get(file.suffix.lower())
            if content_type is None:
                mime = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                content_type = mime + ("; charset=utf-8" if mime.startswith("text/") else "")
            return self._send(200, file.read_bytes(), content_type)
        if post and len(parts) == 4 and parts[3] == "return-capture":
            from veda_capture import capture_return

            body = self._body()
            result = capture_return(store, parts[2], text=body.get("text"), agent_name=body.get("agent_name", ""),
                                    topic=body.get("topic", ""), sensitivity=body.get("sensitivity", "internal"),
                                    idempotency_key=body.get("idempotency_key"))
            return self._json(result, 201 if result["created"] else 200)
        require_writer_type()
        if len(parts) == 2:
            if not post:
                return self._json({"projects": store.projects()})
            require_write()
            require_unrestricted()
            obj = self._body()
            return self._json(store.create_project(obj.get("name"), obj.get("goal", ""), obj.get("request_id")), 201)
        project = parts[2]
        require_project(project)
        if parts[3:] == ["context-pack"]:
            return self._context_pack(store, project, url, post)
        if post and parts[3:] not in (["task-context"], ["preview-handoff"], ["export-project"], ["check-conflict"]):
            require_write()
        if not post:
            if len(parts) == 3:
                as_of = parse_qs(url.query, keep_blank_values=True).get("as_of", [None])[0]
                return self._json(store.context(project, include_business=True, as_of=as_of))
            if len(parts) == 4 and parts[3] == "knowledge":
                return self._json(store.knowledge(project))
            if len(parts) == 4 and parts[3] == "policy":
                return self._json(get_policy(store, project))
            if len(parts) == 4 and parts[3] == "proposals":
                return self._json({"proposals": list_proposals(store, project)})
            if len(parts) == 5 and parts[3] == "proposals":
                return self._json(get_proposal(store, project, parts[4]))
            if len(parts) == 4 and parts[3] == "export-project":
                from veda_project_export import project_export_preview

                return self._json(project_export_preview(store.vault_path, project))
            if len(parts) == 4 and parts[3] == "HANDOFF.md":
                query = parse_qs(url.query)
                markdown = export_handoff_markdown(store, project, query.get("task", [None])[0],
                                                   as_of=query.get("as_of", [None])[0])
                return self._send(200, markdown.encode("utf-8"), "text/markdown; charset=utf-8", filename="HANDOFF.md")
            if len(parts) == 4 and parts[3] == "delivery-reviews":
                qs = parse_qs(url.query)
                return self._json(store.delivery_reviews(
                    project, asset_id=qs.get("asset_id", [None])[0], record_id=qs.get("record_id", [None])[0],
                    include_history=qs.get("include_history", ["false"])[0] == "true",
                ))
            if len(parts) == 6 and parts[3] == "records" and parts[5] == "revisions":
                return self._json(store.record_revisions(project, parts[4]))
            if len(parts) == 4 and parts[3] == "handoffs":
                request_id = parse_qs(url.query).get("request_id", [None])[0]
                if request_id is not None:
                    return self._json(store.get_handoff(project, request_id=request_id))
                return self._json({"handoffs": store.list_handoffs(project)})
            if len(parts) == 5 and parts[3] == "handoffs":
                return self._json(store.get_handoff(project, handoff_id=parts[4]))
            if len(parts) == 6 and parts[3] == "assets":
                meta, content = store.asset(project, parts[4])
                if parts[5] == "download":
                    return self._send(200, content, "application/octet-stream", filename=meta["name"])
                if parts[5] == "text":
                    qs = parse_qs(url.query)
                    try:
                        start = int(qs.get("start_line", ["1"])[0])
                        limit = int(qs.get("limit", ["80"])[0])
                    except ValueError as error:
                        raise StoreError("行号和返回行数需要是整数。") from error
                    query = qs.get("query", [None])[0]
                    return self._json(read_page(meta, content, start, limit, query=query))
        elif len(parts) == 4:
            action = parts[3]
            obj = self._body()
            if action == "export-project":
                return self._download_project(store, project, obj.get("snapshot"))
            if action == "task-context":
                return self._json(build_task_context(
                    store, project, obj.get("task"), obj.get("purpose", "handoff"),
                    obj.get("record_ids"), as_of=obj.get("as_of"),
                    max_tokens=obj.get("max_tokens"), include_profile=obj.get("include_profile", False),
                ))
            if action == "check-conflict":
                from veda_memory import check_conflict

                return self._json(check_conflict(
                    store, project, obj.get("candidate"), limit=obj.get("limit", 10), as_of=obj.get("as_of"),
                ))
            if action == "outcome":
                from veda_memory import submit_outcome

                return self._json(submit_outcome(
                    store, project, obj.get("expected_version"), obj.get("request_id"), obj.get("summary"),
                    obj.get("artifact_refs"), obj.get("feedback"),
                    verification_check=obj.get("verification_check"), check_result=obj.get("check_result"),
                ), 201)
            if action == "policy":
                require_admin()
                return self._json(set_policy(
                    store,
                    project,
                    allow_external_model=obj.get("allow_external_model"),
                    default_model=obj.get("default_model"),
                ))
            if action == "proposals":
                return self._json(propose_memory_update(
                    store,
                    project,
                    text=obj.get("text", ""),
                    asset_id=obj.get("asset_id") or None,
                    task=obj.get("task", ""),
                    model=obj.get("model") or None,
                    provider=obj.get("provider", "auto"),
                    request_id=obj.get("request_id") or None,
                    candidate_plan=obj.get("candidate_plan"),
                    source_event_id=obj.get("source_event_id"),
                    sensitivity=obj.get("sensitivity", "internal"),
                    source_event_ids=obj.get("source_event_ids"),
                ), 201)
            args = (project, obj.get("expected_version"), obj.get("request_id"))
            if action == "preview-handoff":
                return self._json(store.preview_handoff(project, obj.get("expected_version"), obj.get("handoff")))
            if action == "handoffs":
                return self._json(store.save_handoff(*args, obj.get("handoff")))
            if action == "delivery-impacts":
                return self._json(store.save_delivery_impact(*args, obj.get("impact")))
            if action == "delivery-reviews":
                return self._json(store.save_delivery_review(*args, obj.get("review")))
            if action == "records":
                return self._json(store.save_record(*args, obj.get("record")))
            if action == "methods":
                if "method" not in obj:
                    raise StoreError("请传入方法对象，撤回时传入 method=null。")
                return self._json(store.save_method(*args, obj.get("record_id"), obj.get("record_revision"), obj["method"]))
            if action == "reuse":
                require_project(obj.get("source_project_id"))
                return self._json(store.reuse_method(
                    *args, obj.get("source_project_id"), obj.get("source_record_id"), obj.get("source_revision"),
                    obj.get("method_version"), obj.get("task"),
                ))
            if action == "assets":
                encoded = obj.get("content_base64")
                if not isinstance(encoded, str):
                    raise StoreError("请先选择需要登记的文件。")
                try:
                    content = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error) as error:
                    raise StoreError("文件内容无效，请重新选择文件。") from error
                if len(content) > MAX_FILE_BYTES:
                    raise StoreError("本地首版单个文件上限为 16 MiB。", 413)
                return self._json(store.save_asset(
                    *args, obj.get("name"), content, obj.get("record_ids", []), obj.get("location", ""),
                    replaces_asset_id=obj.get("replaces_asset_id"),
                ))
            if action == "checkpoint":
                return self._json(store.save_checkpoint(
                    *args, obj.get("done"), obj.get("next_step"), obj.get("checked", ""),
                    obj.get("unchecked", ""), obj.get("asset_ids", []), obj.get("record_ids", []),
                ))
        elif len(parts) == 6 and parts[3] == "proposals":
            proposal_id, subaction = parts[4], parts[5]
            obj = self._body()
            if subaction == "apply":
                return self._json(apply_proposal(
                    store, project, proposal_id, obj.get("expected_version"),
                    obj.get("request_id"), selected_indices=obj.get("selected_indices"),
                    confirmation=obj.get("confirmation"),
                ))
            if subaction == "revert":
                return self._json(revert_proposal(
                    store, project, proposal_id, obj.get("expected_version"), obj.get("request_id"),
                ))
            if subaction == "reject":
                return self._json(reject_proposal(store, project, proposal_id))
        raise StoreError("未找到此入口。", 404)

    def _handle(self, post=False):
        try:
            self._dispatch(post)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (StoreError, ProviderError, AuthError) as error:
            self._json({"error": str(error)}, error.status)
        except Exception as error:
            self.log_error("本次请求失败 (%s)", type(error).__name__)
            self._json({"error": "请求处理失败，请重新读取项目状态。"}, 500)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle(post=True)


def backup(destination, vault=None):
    source = resolve_vault(vault) / DATABASE_NAME
    target = Path(destination).expanduser()
    if not source.is_file():
        raise FileNotFoundError("尚无可备份的本地底账。")
    if target.is_symlink():
        raise FileExistsError(f"备份目标已经存在：{target}。")
    target = target.resolve()
    backup_database(source, target)
    print(target)


def _address(port):
    return f"http://127.0.0.1:{port}/"


def _probe_port(local_http, port):
    """Return the running vault's location key, an occupied port, or a free port."""
    try:
        with local_http.open(_address(port) + "health", timeout=0.6) as response:
            health = json.load(response)
        if isinstance(health, dict) and health.get("service") == "veda-local" and health.get("status") == "ok":
            return health.get("vault_location") or _OTHER_SERVICE
    except HTTPError as error:
        error.close()
    except URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return None
    except (OSError, ValueError):
        pass
    return _OTHER_SERVICE


def _start_child(local_http, port, folder, location):
    with tempfile.NamedTemporaryFile(prefix="veda-web-", suffix=".log", delete=False) as log:
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "serve", "--port", str(port), "--vault", str(folder)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        occupant = _probe_port(local_http, port)
        if occupant == location:
            return True
        if child.poll() is not None:
            if occupant is not None:
                Path(log.name).unlink(missing_ok=True)
                return False
            raise OSError(f"Veda 本机服务启动失败，请查看 {log.name}。")
        time.sleep(0.1)
    if child.poll() is None:
        child.terminate()
    raise OSError(f"Veda 本机服务未就绪，请查看 {log.name}。")


def _open_address(port, open_browser):
    address = _address(port)
    print(address)
    if open_browser:
        webbrowser.open(address)
    return address


def start(port, open_browser, vault=None):
    store = Store(vault, create=vault is None)
    location = vault_location_key(store.vault_path)
    ports = DEFAULT_PORTS if port is None else (port,)
    local_http = build_opener(ProxyHandler({}))
    available = []
    for candidate in ports:
        if os.name == "nt":
            # Winsock can time out a loopback connect before reporting a closed port.
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                try:
                    probe.bind(("127.0.0.1", candidate))
                except OSError:
                    pass
                else:
                    available.append(candidate)
                    continue
        occupant = _probe_port(local_http, candidate)
        if occupant == location:
            return _open_address(candidate, open_browser)
        if occupant is None:
            available.append(candidate)
    for candidate in available:
        if _start_child(local_http, candidate, store.vault_path, location):
            return _open_address(candidate, open_browser)
    if port is None:
        raise OSError("Veda 默认端口均已占用，请使用 --port 另选端口。")
    raise OSError(f"端口 {port} 已被其他本机服务或另一份 Veda 库占用，请使用 --port 另选端口。")


def serve(port, vault=None):
    store = Store(vault, create=vault is None)
    with VedaWebServer(("127.0.0.1", port), SheetHandler) as server:
        server.store = store
        print(f"Veda 本机底账  {_address(server.server_port)}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description="Veda 本机项目记忆")
    sub = parser.add_subparsers(dest="action", required=True)
    foreground = sub.add_parser("serve", help="启动本机底账窗")
    foreground.add_argument("--port", type=int, default=DEFAULT_PORT)
    foreground.add_argument("--vault")
    launch = sub.add_parser("start", help="在后台启动本机底账窗")
    launch.add_argument("--port", type=int)
    launch.add_argument("--open", action="store_true", help="打开浏览器")
    launch.add_argument("--vault")
    copy = sub.add_parser("backup", help="创建包含原件与固定交付版本的 SQLite 快照")
    copy.add_argument("destination")
    copy.add_argument("--vault")
    args = parser.parse_args()
    if args.action == "backup":
        backup(args.destination, vault=args.vault)
        return
    if args.action == "start":
        start(args.port, args.open, vault=args.vault)
        return
    serve(args.port, vault=args.vault)


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        sys.exit(str(exc))
