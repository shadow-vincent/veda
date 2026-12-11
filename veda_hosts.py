"""Serve a Veda vault on loopback and verify access through an SSH tunnel."""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import contextmanager, suppress
from http.server import ThreadingHTTPServer
from pathlib import Path

from veda_app import DEFAULT_PORT as DEFAULT_WEB_PORT, SheetHandler
from veda_store import Store, StoreError
from veda_vault import APP_VERSION, resolve_vault, vault_info


LOOPBACK = "127.0.0.1"
DEFAULT_MCP_PORT = 8767
PROTOCOL_VERSION = "2025-11-25"
IDENTITY_FIELDS = ("vault_id", "vault_location", "format_version")
BEARER_TOKEN_ENV = "VEDA_MCP_BEARER_TOKEN"
PROBE_TOKEN_ENV = "VEDA_MCP_PROBE_TOKEN"
WEB_HOST = re.compile(r"(?:127\.0\.0\.1|localhost):[0-9]{1,5}", re.IGNORECASE)


def _port(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("端口须为 1 至 65535 的整数")
    return number


def add_host_commands(commands) -> None:
    serve = commands.add_parser("serve", help="在此机器前台运行同一库的核查窗和 MCP")
    connect = commands.add_parser("connect", help="通过已有的 SSH 登录访问一份远端库")
    for command in (serve, connect):
        command.add_argument("--web-port", type=_port, default=DEFAULT_WEB_PORT, help="主机核查窗端口，默认 8765")
        command.add_argument("--mcp-port", type=_port, default=DEFAULT_MCP_PORT, help="主机 MCP 端口，默认 8767")
    connect.add_argument("destination", metavar="SSH_DESTINATION", help="已有 SSH 别名或用户名@地址")
    connect.add_argument("--ssh-port", type=_port, help="覆盖 SSH 登录端口")
    connect.add_argument("--ssh-config", help="使用已有的指定 SSH 配置文件")
    connect.add_argument("--local-web-port", type=_port, help="本机核查窗转发端口，默认与主机相同")
    connect.add_argument("--local-mcp-port", type=_port, help="本机 MCP 转发端口，默认与主机相同")
    connect.add_argument("--vault-id", help="主机报告的库 ID")
    connect.add_argument("--vault-location", help="主机报告的库位置标识")


def _read_token_env(variable: str) -> str | None:
    token = os.environ.get(variable)
    if token is not None and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) is None:
        raise OSError(f"{variable} 需为有效的非空 Bearer 凭据。")
    return token


def _bearer_token() -> str | None:
    return _read_token_env(BEARER_TOKEN_ENV)


def _probe_token() -> str | None:
    return _read_token_env(PROBE_TOKEN_ENV) or _bearer_token()


class _ManagedSheetHandler(SheetHandler):
    @property
    def mcp_port(self):
        return self.server.mcp_port

    def log_message(self, format, *args):
        pass

    def _dispatch(self, post=False):
        # SSH forwards the browser's HTTP headers without rewriting its local port.
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or WEB_HOST.fullmatch(hosts[0]) is None:
            raise StoreError("请从本机回环地址打开 Veda。", 403)
        origins = self.headers.get_all("Origin") or []
        if post and origins and origins != ["http://" + hosts[0]]:
            raise StoreError("仅接受来自当前 Veda 页面地址的修改。", 403)
        canonical_host = f"{LOOPBACK}:{self.server.server_port}"
        self.headers.replace_header("Host", canonical_host)
        if post and origins:
            self.headers.replace_header("Origin", "http://" + canonical_host)
        return super()._dispatch(post)


class _ManagedWebServer(ThreadingHTTPServer):
    allow_reuse_port = False


class _BearerRequired(OSError):
    pass


def _http(port: int, path: str, method: str, status: int, *, headers=None, message=None, read_json=True):
    label = "MCP" if path == "/mcp" else "核查窗"
    failure = f"无法核查 Veda {label}（回环端口 {port}）"
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=3)
    try:
        body = None if message is None else json.dumps(message).encode("utf-8")
        connection.request(method, path, body=body, headers=headers or {})
        with connection.getresponse() as response:
            if path == "/mcp" and response.status == 401 and response.getheader("WWW-Authenticate") == "Bearer":
                raise _BearerRequired(f"MCP 授权失败。请核对客户端的 {PROBE_TOKEN_ENV} 或主机预配置的 {BEARER_TOKEN_ENV}。")
            if response.status != status:
                raise OSError(f"{failure}，HTTP {response.status}。")
            if not read_json:
                return None, None
            if response.headers.get_content_type() != "application/json":
                raise OSError(f"{failure}，服务返回了其它格式。")
            content = response.read(65537)
            if len(content) > 65536:
                raise OSError(f"{failure}，身份响应过大。")
            identity = json.loads(content)
            if not isinstance(identity, dict):
                raise OSError(f"{failure}，身份响应无效。")
            return identity, response.getheader("Mcp-Session-Id")
    except (http.client.HTTPException, ConnectionError, TimeoutError, ValueError):
        raise OSError(f"{failure}。") from None
    finally:
        connection.close()


def _rpc_result(document: dict, request_id: int) -> dict:
    result = document.get("result")
    if document.get("jsonrpc") != "2.0" or document.get("id") != request_id or not isinstance(result, dict):
        raise OSError("MCP 未返回有效的 Veda 身份响应。")
    return result


def _mcp_info(port: int, token: str | None, *, list_projects: bool = False) -> tuple[dict, str, list[dict]]:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
        "clientInfo": {"name": "veda-host", "version": "1"},
    }}
    try:
        response, session_id = _http(port, "/mcp", "POST", 200, headers=headers, message=init)
    except _BearerRequired:
        if token is None:
            raise
        headers["Authorization"] = f"Bearer {token}"
        response, session_id = _http(port, "/mcp", "POST", 200, headers=headers, message=init)
    if session_id is not None:
        if re.fullmatch(r"[\x21-\x7e]{1,512}", session_id) is None:
            raise OSError("MCP 会话标识无效。")
        headers["Mcp-Session-Id"] = session_id
    headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
    try:
        initialized = _rpc_result(response, 1)
        server = initialized.get("serverInfo")
        if (not isinstance(server, dict) or server.get("name") != "veda"
                or not isinstance(server.get("version"), str)
                or initialized.get("protocolVersion") != PROTOCOL_VERSION):
            raise OSError("端口上的 MCP 服务无法确认为 Veda。")
        _http(port, "/mcp", "POST", 202, headers=headers, read_json=False, message={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        response, _ = _http(port, "/mcp", "POST", 200, headers=headers, message={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "veda_vault_info", "arguments": {}},
        })
        result = _rpc_result(response, 2)
        info = result.get("structuredContent")
        if result.get("isError") or not isinstance(info, dict) or info.get("transport") != "streamable-http":
            raise OSError("MCP 未返回有效的 Veda HTTP 库信息。")
        projects = []
        if list_projects:
            response, _ = _http(port, "/mcp", "POST", 200, headers=headers, message={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "veda_list_projects", "arguments": {}},
            })
            listing = _rpc_result(response, 3)
            structured = listing.get("structuredContent")
            projects = structured.get("result") if isinstance(structured, dict) else None
            if listing.get("isError") or not isinstance(projects, list) or any(
                not isinstance(project, dict) or not isinstance(project.get("id"), str) for project in projects
            ):
                raise OSError("MCP 未返回有效的项目列表。")
        return info, server["version"], projects
    finally:
        if session_id is not None:
            with suppress(OSError):
                _http(port, "/mcp", "DELETE", 200, headers=headers, read_json=False)


def _identity(data: dict) -> dict:
    if not all(field in data for field in IDENTITY_FIELDS):
        raise OSError("Veda 库身份缺少必要字段。")
    identifier, location, version = (data[field] for field in IDENTITY_FIELDS)
    if not isinstance(location, str) or re.fullmatch(r"[0-9a-f]{64}", location) is None:
        raise OSError("Veda 库位置标识无效。")
    if identifier is not None or version is not None:
        valid_uuid = isinstance(identifier, str) and re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", identifier,
        )
        if not valid_uuid or type(version) is not int or version < 1:
            raise OSError("Veda 库 ID 或格式版本无效。")
    return {field: data[field] for field in IDENTITY_FIELDS}


def _pair_info(web_port: int, mcp_port: int, token: str | None, expected: dict, *,
               expected_version: str | None = None, list_projects: bool = False) -> tuple[dict, str, list[dict]]:
    web, _ = _http(web_port, "/health", "GET", 200)
    if web.get("service") != "veda-local" or web.get("status") != "ok":
        raise OSError("端口上的核查窗无法确认为 Veda。")
    identity = _identity(web)
    for field, value in expected.items():
        if identity[field] != value:
            raise OSError(f"主机的 {field} 与预期不一致。")
    mcp, app_version, projects = _mcp_info(mcp_port, token, list_projects=list_projects)
    if _identity(mcp) != identity or web.get("app_version") != app_version:
        raise OSError("核查窗与 MCP 的库 ID、库位置或版本不一致。")
    if expected_version is not None and app_version != expected_version:
        raise OSError(f"当前监听程序为 Veda {app_version}，请先退出旧服务，再用 Veda {expected_version} 启动。")
    return identity, app_version, projects


def _verify_pair(web_port: int, mcp_port: int, token: str | None, expected: dict) -> dict:
    return _pair_info(web_port, mcp_port, token, expected)[0]


def _is_listening(port):
    with socket.socket() as probe:
        probe.settimeout(.2)
        return probe.connect_ex((LOOPBACK, port)) == 0


def start_pair(vault: Path, program_root: Path, web_port: int, mcp_port: int, *, open_browser: bool) -> None:
    """Start paired loopback listeners, or reuse only a matching running pair."""
    from veda import _locked_runtime, _mcp_ready

    if web_port == mcp_port:
        raise OSError("核查窗与 MCP 需要不同的主机端口。")
    expected = vault_info(vault, include_location=True)
    token = _probe_token()
    web_present, mcp_present = _is_listening(web_port), _is_listening(mcp_port)
    if web_present and mcp_present:
        identity, _, _ = _pair_info(web_port, mcp_port, token, expected, expected_version=APP_VERSION)
    elif web_present or mcp_present:
        occupied = web_port if web_present else mcp_port
        raise OSError(f"端口 {occupied} 已有服务，且没有配对的 Veda HTTP 服务。请先退出旧服务或指定另一对端口。")
    else:
        python = sys.executable if _mcp_ready() else str(_locked_runtime())
        command = [python, str(program_root / "veda.py"), "--vault", str(vault), "serve",
                   "--web-port", str(web_port), "--mcp-port", str(mcp_port)]
        detached = (
            {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt" else {"start_new_session": True}
        )
        with tempfile.NamedTemporaryFile(prefix="veda-serve-", suffix=".log", delete=False) as log:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **detached)
        deadline = time.monotonic() + 12
        try:
            while child.poll() is None and time.monotonic() < deadline:
                if _is_listening(web_port) and _is_listening(mcp_port):
                    try:
                        identity, _, _ = _pair_info(web_port, mcp_port, token, expected, expected_version=APP_VERSION)
                    except OSError:
                        pass
                    else:
                        break
                time.sleep(.1)
            else:
                raise OSError(f"Veda 核查窗或 HTTP MCP 未能启动，请查看 {log.name}。")
        except BaseException:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            raise
    _print_access(identity, web_port, mcp_port)
    if open_browser:
        webbrowser.open(f"http://{LOOPBACK}:{web_port}/")


def _print_access(identity: dict, web_port: int, mcp_port: int, *, forwarded=False) -> None:
    suffix = f"?mcpPort={mcp_port}" if forwarded else ""
    identifier = identity["vault_id"] or "未登记（旧库）"
    print(f"库 ID  {identifier}\n库位置  {identity['vault_location']}\n"
          f"核查窗  http://{LOOPBACK}:{web_port}/{suffix}\nMCP  http://{LOOPBACK}:{mcp_port}/mcp", flush=True)


@contextmanager
def _stop_on_signal():
    def stop(signum, frame):
        raise SystemExit(128 + signum)

    signals = [signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    previous = {signum: signal.signal(signum, stop) for signum in signals}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _serve(args, program_root: Path) -> int:
    from veda import _locked_runtime, _mcp_ready
    from veda_vault import bind_process_vault

    folder = resolve_vault(args.vault)
    expected = vault_info(folder, include_location=True)
    token = _bearer_token()
    bind_process_vault(folder)
    if not _mcp_ready():
        python = _locked_runtime()
        command = [str(python), str(program_root / "veda.py"), "--vault", str(folder), "serve",
                   "--web-port", str(args.web_port), "--mcp-port", str(args.mcp_port)]
        if os.name == "nt":
            return subprocess.call(command)
        os.execv(command[0], command)

    import uvicorn
    from veda_jobs import Worker
    from veda_mcp import http_app

    # Both sockets belong to this invocation before either accepts requests.
    with _ManagedWebServer((LOOPBACK, args.web_port), _ManagedSheetHandler) as web, socket.socket() as mcp_socket:
        if os.name == "nt":
            mcp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            mcp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        mcp_socket.bind((LOOPBACK, args.mcp_port))
        web.store = Store(folder, create=False)
        jobs_worker = Worker(web.store)
        web.mcp_port = args.mcp_port
        # MCP SDK error logs may include parts of tool arguments or responses.
        mcp_log = logging.getLogger("mcp")
        mcp_log.addHandler(logging.NullHandler())
        mcp_log.propagate = False
        config = uvicorn.Config(http_app(token), host=LOOPBACK, port=args.mcp_port,
                                access_log=False, proxy_headers=False, timeout_graceful_shutdown=3)
        mcp = uvicorn.Server(config)
        web_worker = threading.Thread(name="veda-web", target=web.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        mcp_worker = threading.Thread(name="veda-mcp", target=mcp.run, kwargs={"sockets": [mcp_socket]}, daemon=True)
        try:
            mcp_worker.start()
            web_worker.start()
            deadline = time.monotonic() + 10
            while not mcp.started:
                if not mcp_worker.is_alive() or time.monotonic() >= deadline:
                    raise OSError("Veda MCP 服务启动失败。")
                mcp_worker.join(.1)
            try:
                identity = _verify_pair(args.web_port, args.mcp_port, token, expected)
            except _BearerRequired:
                if token is not None:
                    raise
                # These sockets belong to this process. A strict Gateway can
                # boot with no provisioned client token or local-owner bypass.
                identity = expected
            if not web_worker.is_alive() or not mcp_worker.is_alive():
                raise OSError("Veda 核查窗或 MCP 未能保持运行。")
            jobs_worker.start()
            _print_access(identity, args.web_port, args.mcp_port)
            while web_worker.is_alive() and mcp_worker.is_alive():
                mcp_worker.join(.2)
            raise OSError("Veda 核查窗或 MCP 已意外停止。")
        finally:
            jobs_worker.stop()
            mcp.should_exit = True
            if web_worker.is_alive():
                web.shutdown()
                web_worker.join()
            if mcp_worker.ident is not None:
                mcp_worker.join(5)


def _ssh_command(ssh: str, control: Path, args) -> list[str]:
    # Clear alias-defined forwarding, and open only our two loopback listeners
    # in a separate control request after this authenticated master is running.
    command = [ssh, "-N", "-T", "-M", "-S", str(control), "-x",
               "-o", "ControlPersist=no", "-o", "ForkAfterAuthentication=no",
               "-o", "ExitOnForwardFailure=yes", "-o", "ClearAllForwardings=yes",
               "-o", "GatewayPorts=no", "-o", "ForwardAgent=no",
               "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none", "-o", "Tunnel=no",
               "-o", "StrictHostKeyChecking=yes", "-o", "NoHostAuthenticationForLocalhost=no",
               "-o", "UpdateHostKeys=no", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    if args.ssh_config is not None:
        command.extend(("-F", args.ssh_config))
    if args.ssh_port is not None:
        command.extend(("-p", str(args.ssh_port)))
    return [*command, "--", args.destination]


def _connect(args) -> int:
    if args.vault is not None:
        raise OSError("connect 访问主机上的库，请用 --vault-id 或 --vault-location 核对。")
    if args.destination.startswith("-") or re.fullmatch(r"[A-Za-z0-9_.+%:@\[\]-]+", args.destination) is None:
        raise OSError("请给出已有的 SSH 别名或用户名@地址。")
    web_port = args.local_web_port if args.local_web_port is not None else args.web_port
    mcp_port = args.local_mcp_port if args.local_mcp_port is not None else args.mcp_port
    if web_port == mcp_port:
        raise OSError("核查窗与 MCP 需要不同的本机转发端口。")
    ssh = shutil.which("ssh")
    if ssh is None:
        raise OSError("需要本机已有的 OpenSSH 客户端（ssh）。")
    token = _probe_token()
    expected = {field: getattr(args, field) for field in ("vault_id", "vault_location") if getattr(args, field) is not None}
    environment = os.environ.copy()
    environment.pop(BEARER_TOKEN_ENV, None)
    temporary_root = "/tmp" if os.name == "posix" else None  # Keep the Unix socket path short.
    with tempfile.TemporaryDirectory(prefix="veda-ssh-", dir=temporary_root) as directory:
        control = Path(directory) / "control"
        child = subprocess.Popen(_ssh_command(ssh, control, args), env=environment)
        try:
            deadline = time.monotonic() + 60
            while not control.exists():
                if child.poll() is not None:
                    raise OSError(f"SSH 登录或控制连接失败（退出码 {child.returncode}）。")
                if time.monotonic() >= deadline:
                    raise OSError("等待 SSH 登录超时。")
                time.sleep(.1)
            try:
                forwarded = subprocess.run(
                    [ssh, "-F", os.devnull, "-S", str(control), "-O", "forward",
                     "-L", f"{LOOPBACK}:{web_port}:{LOOPBACK}:{args.web_port}",
                     "-L", f"{LOOPBACK}:{mcp_port}:{LOOPBACK}:{args.mcp_port}", "--", args.destination],
                    env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=8,
                )
            except subprocess.TimeoutExpired:
                raise OSError("SSH 设置转发超时。") from None
            if forwarded.returncode or child.poll() is not None:
                raise OSError("SSH 转发失败。请核对本机端口是否占用，以及 SSH 是否允许转发。")
            identity = _verify_pair(web_port, mcp_port, token, expected)
            if child.poll() is not None:
                raise OSError("核查期间 SSH 转发已结束。")
            _print_access(identity, web_port, mcp_port, forwarded=True)
            raise OSError(f"SSH 转发已结束（退出码 {child.wait()}）。")
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def run_host(args, program_root: Path) -> int:
    if args.web_port == args.mcp_port:
        raise OSError("核查窗与 MCP 需要不同的主机端口。")
    with _stop_on_signal():
        if args.action == "serve":
            return _serve(args, program_root)
        return _connect(args)
