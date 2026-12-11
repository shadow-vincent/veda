"""Pluggable model providers for Veda Core, including official Sign in with ChatGPT.

Uses only the Python standard library. User OAuth credentials are kept in a
private per-user config directory (mode 0600), strictly outside any portable
Veda vault folder so exports and releases never include personal tokens.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Optional


OIDC_DISCOVERY_URL = "https://auth.openai.com/.well-known/openid-configuration"
DEFAULT_AUTH_ENDPOINT = "https://auth.openai.com/api/accounts/authorize"
DEFAULT_TOKEN_ENDPOINT = "https://auth.openai.com/api/accounts/oauth/token"
DEFAULT_REVOCATION_ENDPOINT = "https://auth.openai.com/api/accounts/oauth/revoke"
OPENAI_API_BASE = "https://api.openai.com/v1"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
DEFAULT_SCOPES = "openid profile email offline_access chatgpt.tokens.use.direct"
DEFAULT_AGENT_NAME = "Veda"
USER_AGENT = "VedaLocal/0.5"
_LOG = logging.getLogger(__name__)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class ProviderError(Exception):
    """User-facing error raised by auth or model inference providers."""

    def __init__(self, message: str, status: int = 502, code: str = "provider_error"):
        self.status = int(status)
        self.code = code
        super().__init__(message)


def auth_file_path() -> Path:
    """Return the user-private auth file path, outside any portable vault."""
    override = os.environ.get("VEDA_AUTH_FILE")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "veda" / "chatgpt-auth.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Veda" / "chatgpt-auth.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return xdg / "veda" / "chatgpt-auth.json"


def is_local_endpoint(url: str) -> bool:
    """Return True only for loopback endpoints that do not leave the machine."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"http", "https"} and host in _LOOPBACK_HOSTS


def _load_auth_data(path: Optional[Path] = None) -> dict[str, Any]:
    target = path or auth_file_path()
    if not target.is_file() or target.is_symlink():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_auth_data(data: dict[str, Any], path: Optional[Path] = None) -> Path:
    target = path or auth_file_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        target.parent.chmod(0o700)
    except OSError:
        pass
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(tmp, target)
        try:
            target.chmod(0o600)
        except OSError:
            pass
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    """Decode unverified display claims (e.g. email/name) from an ID token."""
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeError):
        return {}


class _NoModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_http(request, timeout, *, local_only):
    if local_only:
        # Resolve localhost to an explicit loopback address and bypass proxies.
        parsed = urllib.parse.urlsplit(request.full_url)
        authority = parsed.netloc
        if parsed.hostname == "localhost":
            authority = "127.0.0.1" + (f":{parsed.port}" if parsed.port else "")
        if parsed.username or parsed.password:
            raise ProviderError("本机模型端点不能含凭据信息。", 400)
        request.full_url = parsed._replace(netloc=authority).geturl()
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoModelRedirect(),
        ).open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def untrusted_material(text):
    # Encode delimiters in input without changing the surrounding trust boundary.
    return text.replace("<untrusted_source_material>", "＜untrusted_source_material>").replace(
        "</untrusted_source_material>", "＜/untrusted_source_material>",
    )


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 20.0,
    local_only: bool = False,
) -> dict[str, Any]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with _open_http(req, timeout, local_only=local_only) as resp:
            raw = resp.read(4 * 1024 * 1024)
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            err_body = error.read(65536).decode("utf-8", errors="replace")
            err_json = json.loads(err_body)
            if isinstance(err_json, dict):
                detail = (
                    err_json.get("error_description")
                    or (err_json.get("error", {}).get("message") if isinstance(err_json.get("error"), dict) else None)
                    or str(err_json.get("error") or "")
                )
        except Exception:
            detail = ""
        code = "auth_error" if error.code in (401, 403) else "rate_limit" if error.code == 429 else "http_error"
        suffix = f"：{detail}" if detail else ""
        raise ProviderError(f"远端接口返回 HTTP {error.code}{suffix}", status=error.code, code=code) from error
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
        raise ProviderError(f"无法连接模型服务：{error}", status=502, code="network_error") from error


class ChatGPTAuth:
    """Official Sign in with ChatGPT OAuth 2.0 + PKCE local client."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path or auth_file_path()

    def _ensure_host_id(self, data: dict[str, Any]) -> str:
        host_id = data.get("ext_agent_host_id")
        if isinstance(host_id, str) and host_id.startswith("urn:uuid:"):
            return host_id
        host_id = f"urn:uuid:{uuid.uuid4()}"
        data["ext_agent_host_id"] = host_id
        return host_id

    def discover_oidc(self, *, timeout: float = 10.0) -> dict[str, str]:
        defaults = {
            "authorization_endpoint": DEFAULT_AUTH_ENDPOINT,
            "token_endpoint": DEFAULT_TOKEN_ENDPOINT,
            "revocation_endpoint": DEFAULT_REVOCATION_ENDPOINT,
        }
        try:
            doc = _http_json(OIDC_DISCOVERY_URL, timeout=timeout)
        except ProviderError:
            return defaults
        return {
            key: str(doc.get(key) or default)
            for key, default in defaults.items()
        }

    def build_authorize_request(
        self,
        *,
        redirect_uri: str,
        endpoints: Optional[dict[str, str]] = None,
        scope: str = DEFAULT_SCOPES,
        agent_name: str = DEFAULT_AGENT_NAME,
    ) -> dict[str, str]:
        data = _load_auth_data(self.path)
        host_id = self._ensure_host_id(data)
        existing_client_id = data.get("client_id")
        is_dynamic = not (isinstance(existing_client_id, str) and existing_client_id.startswith("oaiapp_"))
        client_id = DYNAMIC_CLIENT_ID if is_dynamic else existing_client_id
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "ext_agent_host_id": host_id,
        }
        if is_dynamic:
            params["agent_name_hint"] = agent_name
        auth_endpoint = (endpoints or {}).get("authorization_endpoint") or DEFAULT_AUTH_ENDPOINT
        url = f"{auth_endpoint}?{urllib.parse.urlencode(params)}"
        return {
            "url": url,
            "state": state,
            "nonce": nonce,
            "code_verifier": verifier,
            "client_id": client_id,
            "ext_agent_host_id": host_id,
            "is_dynamic": "true" if is_dynamic else "false",
        }

    def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        client_id: str,
        ext_agent_host_id: str,
        endpoints: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        token_endpoint = (endpoints or {}).get("token_endpoint") or DEFAULT_TOKEN_ENDPOINT
        form = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
        }).encode("utf-8")
        tokens = _http_json(
            token_endpoint,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
        )
        access_token = tokens.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ProviderError("授权交换未返回有效的 access_token。", status=502, code="auth_error")
        now = int(time.time())
        expires_in = int(tokens.get("expires_in") or 3600)
        claims = _decode_jwt_claims(tokens.get("id_token", "")) if isinstance(tokens.get("id_token"), str) else {}
        issued_client = tokens.get("client_id") or client_id
        record = {
            "provider": "chatgpt",
            "client_id": issued_client,
            "ext_agent_host_id": ext_agent_host_id,
            "access_token": access_token,
            "refresh_token": tokens.get("refresh_token") or "",
            "token_type": tokens.get("token_type") or "Bearer",
            "scope": tokens.get("scope") or DEFAULT_SCOPES,
            "expires_at": now + expires_in,
            "account_email": claims.get("email") or "",
            "account_name": claims.get("name") or "",
            "endpoints": endpoints or self.discover_oidc(),
            "updated_at": now,
        }
        _save_auth_data(record, self.path)
        return self.status()

    def login_interactive(
        self,
        *,
        timeout: float = 180.0,
        open_browser: bool = True,
        scope: str = DEFAULT_SCOPES,
        on_url: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        endpoints = self.discover_oidc()
        result: dict[str, Any] = {}
        done = threading.Event()

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                result["code"] = qs.get("code", [""])[0]
                result["state"] = qs.get("state", [""])[0]
                result["client_id"] = qs.get("client_id", [""])[0]
                result["error"] = qs.get("error", [""])[0]
                result["error_description"] = qs.get("error_description", [""])[0]
                ok = bool(result["code"]) and not result["error"]
                body = (
                    "<!doctype html><meta charset=utf-8><title>Veda</title>"
                    "<body style='font-family:system-ui;padding:32px;max-width:480px;margin:auto'>"
                    f"<h2>{'已完成 ChatGPT 授权' if ok else 'ChatGPT 授权未完成'}</h2>"
                    f"<p>{'可以关闭此标签页并返回 Veda。' if ok else (result['error_description'] or result['error'] or '请重试。')}</p>"
                    "</body>"
                ).encode("utf-8")
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done.set()

        with HTTPServer(("127.0.0.1", 0), CallbackHandler) as server:
            port = server.server_port
            redirect_uri = f"http://127.0.0.1:{port}/callback"
            req = self.build_authorize_request(redirect_uri=redirect_uri, endpoints=endpoints, scope=scope)
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            worker.start()
            try:
                if on_url:
                    on_url(req["url"])
                if open_browser:
                    webbrowser.open(req["url"])
                if not done.wait(timeout=timeout):
                    raise ProviderError("等待浏览器完成 ChatGPT 授权超时。", status=408, code="auth_timeout")
            finally:
                server.shutdown()
                worker.join(timeout=3)

        if result.get("error"):
            msg = result.get("error_description") or result["error"]
            raise ProviderError(f"ChatGPT 授权被拒绝或失败：{msg}", status=401, code="auth_denied")
        if result.get("state") != req["state"]:
            raise ProviderError("OAuth state 校验失败，请重新发起授权。", status=400, code="state_mismatch")
        returned_client_id = result.get("client_id") or req["client_id"]
        if returned_client_id == DYNAMIC_CLIENT_ID:
            raise ProviderError("动态注册未返回有效的 client_id，请检查账户准入或重试。", status=502, code="auth_error")
        return self.exchange_code(
            code=result["code"],
            code_verifier=req["code_verifier"],
            redirect_uri=redirect_uri,
            client_id=returned_client_id,
            ext_agent_host_id=req["ext_agent_host_id"],
            endpoints=endpoints,
        )

    def access_token(self) -> str:
        data = _load_auth_data(self.path)
        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise ProviderError(
                "尚未连接 ChatGPT 订阅。请先运行 `python3 veda.py auth login` 完成浏览器授权。",
                status=401,
                code="not_authenticated",
            )
        expires_at = int(data.get("expires_at") or 0)
        if expires_at and time.time() >= expires_at - 60:
            return self.refresh_token()
        return token

    def refresh_token(self) -> str:
        data = _load_auth_data(self.path)
        refresh = data.get("refresh_token")
        client_id = data.get("client_id")
        if not refresh or not client_id:
            raise ProviderError(
                "ChatGPT 授权已过期且无可用 refresh_token，请重新运行 `python3 veda.py auth login`。",
                status=401,
                code="token_expired",
            )
        endpoints = data.get("endpoints") if isinstance(data.get("endpoints"), dict) else self.discover_oidc()
        token_endpoint = endpoints.get("token_endpoint") or DEFAULT_TOKEN_ENDPOINT
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }).encode("utf-8")
        tokens = _http_json(
            token_endpoint,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
        )
        new_access = tokens.get("access_token")
        if not isinstance(new_access, str) or not new_access:
            raise ProviderError("刷新 ChatGPT 令牌失败，请重新授权。", status=401, code="auth_error")
        now = int(time.time())
        data["access_token"] = new_access
        if tokens.get("refresh_token"):
            data["refresh_token"] = tokens["refresh_token"]
        data["expires_at"] = now + int(tokens.get("expires_in") or 3600)
        data["updated_at"] = now
        _save_auth_data(data, self.path)
        return new_access

    def status(self) -> dict[str, Any]:
        data = _load_auth_data(self.path)
        signed_in = bool(data.get("access_token"))
        expires_at = int(data.get("expires_at") or 0) if signed_in else None
        return {
            "signed_in": signed_in,
            "provider": "chatgpt" if signed_in else None,
            "client_id": data.get("client_id") or None,
            "ext_agent_host_id": data.get("ext_agent_host_id") or None,
            "account_email": data.get("account_email") or None,
            "account_name": data.get("account_name") or None,
            "expires_at": expires_at,
            "expired": bool(signed_in and expires_at and time.time() >= expires_at),
            "has_refresh_token": bool(data.get("refresh_token")),
            "auth_file": str(self.path),
        }

    def logout(self, *, revoke: bool = True) -> dict[str, Any]:
        data = _load_auth_data(self.path)
        revoked = False
        if revoke and data.get("refresh_token") and data.get("client_id"):
            endpoints = data.get("endpoints") if isinstance(data.get("endpoints"), dict) else {}
            revocation_url = endpoints.get("revocation_endpoint") or DEFAULT_REVOCATION_ENDPOINT
            form = urllib.parse.urlencode({
                "token": data["refresh_token"],
                "token_type_hint": "refresh_token",
                "client_id": data["client_id"],
            }).encode("utf-8")
            try:
                _http_json(
                    revocation_url,
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    body=form,
                    timeout=8.0,
                )
                revoked = True
            except ProviderError:
                revoked = False
        # Preserve ext_agent_host_id and client_id? Clear tokens completely so session is closed.
        kept = {}
        if data.get("ext_agent_host_id"):
            kept["ext_agent_host_id"] = data["ext_agent_host_id"]
        if data.get("client_id") and str(data["client_id"]).startswith("oaiapp_"):
            kept["client_id"] = data["client_id"]
        if kept:
            _save_auth_data(kept, self.path)
        elif self.path.exists():
            self.path.unlink(missing_ok=True)
        return {"signed_in": False, "revoked": revoked}


def parse_responses_sse(lines: Any) -> dict[str, Any]:
    """Parse OpenAI Responses API SSE stream. Fails closed unless response.completed arrives."""
    event_name = ""
    data_lines: list[str] = []
    deltas: list[str] = []
    completed_response: Optional[dict[str, Any]] = None

    def flush() -> None:
        nonlocal event_name, data_lines, completed_response
        if not data_lines:
            event_name = ""
            return
        raw_data = "\n".join(data_lines).strip()
        data_lines = []
        current_event = event_name
        event_name = ""
        if not raw_data or raw_data == "[DONE]":
            return
        try:
            payload = json.loads(raw_data)
        except ValueError as error:
            raise ProviderError("模型流式响应包含无效 JSON，已放弃本次分析结果。", status=502, code="invalid_stream") from error
        if not isinstance(payload, dict):
            return
        kind = payload.get("type") or current_event
        if kind in ("error", "response.failed"):
            err = payload.get("error") or (payload.get("response") or {}).get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = (err.get("code") if isinstance(err, dict) else None) or "response_failed"
            raise ProviderError(f"模型调用失败：{msg or kind}", status=502, code=str(code))
        if kind == "response.incomplete":
            reason = ((payload.get("response") or {}).get("incomplete_details") or {}).get("reason") or "incomplete"
            raise ProviderError(f"模型输出未完整结束（{reason}），已放弃半成品结果。", status=502, code="incomplete_stream")
        if kind == "response.output_text.delta":
            delta = payload.get("delta")
            if isinstance(delta, str):
                deltas.append(delta)
        elif kind == "response.completed":
            resp = payload.get("response")
            completed_response = resp if isinstance(resp, dict) else payload

    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        line = line.rstrip("\r\n")
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    flush()

    if completed_response is None:
        raise ProviderError("模型流式输出提前中断，未收到 response.completed 事件，已放弃半成品结果。", status=502, code="incomplete_stream")

    text = "".join(deltas)
    if not text:
        # Extract text from final response.output structure when deltas were absent.
        parts: list[str] = []
        for item in completed_response.get("output", ()):
            if not isinstance(item, dict):
                continue
            for block in item.get("content", ()):
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
        text = "".join(parts)

    usage = completed_response.get("usage") if isinstance(completed_response.get("usage"), dict) else {}
    return {
        "text": text,
        "model": completed_response.get("model") or "",
        "response_id": completed_response.get("id") or "",
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"),
        },
    }


def _resolve_provider(provider: str = "auto") -> dict[str, Any]:
    """Resolve provider credentials, endpoint, and whether calls leave the machine."""
    custom_base = os.environ.get("VEDA_MODEL_BASE_URL", "").strip().rstrip("/")
    custom_key = os.environ.get("VEDA_MODEL_API_KEY", "").strip()
    custom_model = os.environ.get("VEDA_MODEL_NAME", "").strip()
    auth = ChatGPTAuth()
    chatgpt_signed_in = auth.status()["signed_in"]

    if provider == "chatgpt" or (provider == "auto" and chatgpt_signed_in):
        return {
            "kind": "chatgpt",
            "base_url": OPENAI_API_BASE,
            "is_external": True,
            "auth": auth,
            "default_model": custom_model or "gpt-5",
        }
    if provider == "openai-compat" or (provider == "auto" and custom_base):
        base = custom_base or OPENAI_API_BASE
        return {
            "kind": "openai-compat",
            "base_url": base,
            "is_external": not is_local_endpoint(base),
            "api_key": custom_key,
            "default_model": custom_model or "gpt-4.1-mini",
        }
    raise ProviderError(
        "未配置可用模型。请运行 `python3 veda.py auth login` 连接你的 ChatGPT 订阅，"
        "或设置 VEDA_MODEL_BASE_URL（如本地 Ollama）使用其他模型。",
        status=400,
        code="provider_unconfigured",
    )


def list_available_models(*, provider: str = "auto", auth: Optional[ChatGPTAuth] = None) -> list[dict[str, str]]:
    """Fetch available models for the signed-in ChatGPT subscription or configured endpoint."""
    resolved = _resolve_provider(provider)
    headers: dict[str, str] = {}
    if resolved["kind"] == "chatgpt":
        token = (auth or resolved["auth"]).access_token()
        headers["Authorization"] = f"Bearer {token}"
    elif resolved.get("api_key"):
        headers["Authorization"] = f"Bearer {resolved['api_key']}"
    payload = _http_json(f"{resolved['base_url']}/models", headers=headers, timeout=15.0)
    models: list[dict[str, str]] = []
    if isinstance(payload.get("models"), list):
        for item in payload["models"]:
            if not isinstance(item, dict):
                continue
            if item.get("visibility") and item.get("visibility") != "list":
                continue
            slug = str(item.get("slug") or item.get("id") or "").strip()
            if slug:
                models.append({"id": slug, "name": str(item.get("display_name") or slug)})
    elif isinstance(payload.get("data"), list):
        for item in payload["data"]:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "").strip()
            if model_id:
                models.append({"id": model_id, "name": model_id})
    return models


def complete_analysis(
    instructions: str,
    user_input: str,
    *,
    model: Optional[str] = None,
    provider: str = "auto",
    allow_external: bool = False,
    timeout: float = 120.0,
    tier: str = "strong",
    sensitivity: str = "internal",
) -> dict[str, Any]:
    """Run one stateless, bounded model analysis with strict egress and completion checks."""
    if tier not in ("fast", "strong") or sensitivity not in ("public", "internal", "confidential"):
        raise ProviderError("分析模型层级或敏感级别无效。", status=400)
    resolved = _resolve_provider(provider)
    if resolved["is_external"] and (not allow_external or sensitivity == "confidential"):
        reason = (
            "材料标为 confidential，禁止发送到外部模型。"
            if sensitivity == "confidential"
            else "该项目禁止发送到外部模型（allow_external_model=false）。"
        )
        _LOG.warning("Veda Core egress_blocked: %s", reason)
        raise ProviderError(reason, status=403, code="egress_blocked")
    configured_model = os.environ.get(f"VEDA_MODEL_{tier.upper()}", "").strip()
    chosen_model = (model or "").strip() or configured_model or resolved["default_model"]
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }
    if resolved["kind"] == "chatgpt":
        token = resolved["auth"].access_token()
        headers["Authorization"] = f"Bearer {token}"
        body = json.dumps({
            "model": chosen_model,
            "store": False,
            "stream": True,
            "instructions": instructions,
            "input": [{"role": "user", "content": user_input}],
        }, ensure_ascii=False).encode("utf-8")
        url = f"{resolved['base_url']}/responses"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = parse_responses_sse(resp)
        except urllib.error.HTTPError as error:
            if error.code == 401 and resolved["auth"].status().get("has_refresh_token"):
                # Single retry after token refresh
                headers["Authorization"] = f"Bearer {resolved['auth'].refresh_token()}"
                retry_req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(retry_req, timeout=timeout) as resp:
                        parsed = parse_responses_sse(resp)
                except urllib.error.HTTPError as retry_err:
                    raise ProviderError(f"ChatGPT 订阅调用失败（HTTP {retry_err.code}）。", status=retry_err.code, code="auth_error") from retry_err
            else:
                code = "rate_limit" if error.code == 429 else "auth_error" if error.code in (401, 403) else "http_error"
                raise ProviderError(f"ChatGPT 订阅调用失败（HTTP {error.code}）。", status=error.code, code=code) from error
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise ProviderError(f"ChatGPT 订阅连接中断：{error}", status=502, code="network_error") from error
        return {**parsed, "provider": "chatgpt", "model": parsed.get("model") or chosen_model}

    # OpenAI-compatible (standard chat/completions for local Ollama / API endpoints)
    if resolved.get("api_key"):
        headers["Authorization"] = f"Bearer {resolved['api_key']}"
    body = json.dumps({
        "model": chosen_model,
        "stream": False,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_input},
        ],
    }, ensure_ascii=False).encode("utf-8")
    payload = _http_json(
        f"{resolved['base_url']}/chat/completions",
        method="POST",
        headers=headers,
        body=body,
        timeout=timeout,
        local_only=not resolved["is_external"],
    )
    choices = payload.get("choices") or []
    message = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
    text = message.get("content") if isinstance(message.get("content"), str) else ""
    if not text:
        raise ProviderError("模型未返回有效文本内容。", status=502, code="empty_response")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return {
        "text": text,
        "provider": resolved["kind"],
        "model": str(payload.get("model") or chosen_model),
        "response_id": str(payload.get("id") or ""),
        "usage": {
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        },
    }
