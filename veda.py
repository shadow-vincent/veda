"""Portable entry point for a local Veda vault."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from veda_store import StoreError
from veda_vault import bootstrap_vault, export_vault, resolve_vault, vault_info


PROGRAM_ROOT = Path(__file__).resolve().parent
DEFAULT_MCP_PORT = 8767
MCP_VERSION = "2.3.0"  # Also pinned in pyproject.toml and uv.lock.
CLIENTS = ("json", "codex", "codex-project", "antigravity", "claude", "claude-project")


def _mcp_ready() -> bool:
    if sys.version_info < (3, 10):
        return False
    try:
        if version("mcp") != MCP_VERSION:
            return False
        import_module("mcp.server.mcpserver")
        import_module("uvicorn")
    except (ImportError, OSError, PackageNotFoundError):
        return False
    return True


def _venv_python(folder: Path) -> Path:
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _ready_python(python: Path) -> bool:
    if not python.is_file() or python == Path(sys.executable):
        return False
    try:
        probe = subprocess.run(
            [str(python), "-c", "from veda import _mcp_ready; raise SystemExit(not _mcp_ready())"],
            cwd=PROGRAM_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _runtime_directory() -> Path:
    if os.name == "nt":
        cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        cache = Path.home() / "Library" / "Caches"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME", ""))
        if not cache.is_absolute():
            cache = Path.home() / ".cache"
    locked = hashlib.sha256((PROGRAM_ROOT / "uv.lock").read_bytes()).hexdigest()[:16]
    return cache / "veda" / "mcp" / f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}-{locked}"


def _base_python() -> str:
    return getattr(sys, "_base_executable", None) or sys.executable


def _find_uv() -> str:
    if uv := shutil.which("uv"):
        return uv
    name = "uv.exe" if os.name == "nt" else "uv"
    folders = [Path.home() / ".local" / "bin", Path.home() / ".cargo" / "bin"]
    if sys.platform == "darwin":
        folders.extend((Path("/opt/homebrew/bin"), Path("/usr/local/bin")))
    for folder in folders:
        if uv := shutil.which(str(folder / name)):
            return uv
    raise OSError(f"需要 MCP {MCP_VERSION}。请在本机安装 uv 后重试，或用已有 Veda Python 环境运行。")


def _locked_runtime() -> Path:
    # Keep using a working development environment on this machine.
    local_python = _venv_python(PROGRAM_ROOT / ".venv")
    if _ready_python(local_python):
        return local_python
    runtime = _runtime_directory()
    cached_python = _venv_python(runtime)
    if _ready_python(cached_python):
        return cached_python

    uv = _find_uv()
    python_request = _base_python() if sys.version_info >= (3, 10) else ">=3.10"
    environment = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(runtime))
    environment.pop("VIRTUAL_ENV", None)
    environment.pop("UV_ACTIVE", None)
    runtime.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            uv, "--no-config", "sync", "--project", str(PROGRAM_ROOT),
            "--frozen", "--no-dev", "--no-build", "--no-python-downloads",
            "--no-progress", "--python", python_request,
        ],
        cwd=PROGRAM_ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=sys.stderr,
    )
    if result.returncode or not _ready_python(cached_python):
        raise OSError("MCP 依赖准备失败。请检查 Python 3.10+、uv 和网络，或使用已准备好的本机环境。")
    return cached_python


def _serve_mcp(vault: Path, transport: str, port: int) -> int:
    os.environ["VEDA_VAULT"] = str(vault)
    transport_args = ["--transport", transport, "--vault", str(vault)]
    if transport == "streamable-http":
        transport_args.extend(("--port", str(port)))
    if _mcp_ready():
        from veda_mcp import main as mcp_main

        mcp_main(transport_args)
        return 0

    python = _locked_runtime()
    command = [str(python), str(PROGRAM_ROOT / "veda_mcp.py"), *transport_args]
    if os.name == "nt":
        return subprocess.call(command)
    os.execv(command[0], command)
    return 0


def _config_text(client: str, transport: str, port: int, vault: Path) -> str:
    codex = client in {"codex", "codex-project"}
    claude = client in {"claude", "claude-project"}
    if transport == "streamable-http":
        url = f"http://127.0.0.1:{port}/mcp"
        if codex:
            return f'[mcp_servers.veda]\nurl = "{url}"\n'
        if client == "antigravity":
            entry = {"serverUrl": url}
        elif claude:
            entry = {"type": "http", "url": url}
        else:
            entry = {"url": url}
        return json.dumps({"mcpServers": {"veda": entry}}, ensure_ascii=False, indent=2) + "\n"

    if client in {"codex-project", "claude-project"}:
        command = "py" if os.name == "nt" else "python3"
        script = "${VEDA_PROJECT_DIR:-.}/veda.py" if claude else "veda.py"
        arguments = ["-3", script, "mcp"] if os.name == "nt" else [script, "mcp"]
    else:
        command = _base_python()
        arguments = [str(PROGRAM_ROOT / "veda.py"), "--vault", str(vault), "mcp"]
    if codex:
        quoted = json.dumps(command, ensure_ascii=False)
        argv = json.dumps(arguments, ensure_ascii=False)
        return f"[mcp_servers.veda]\ncommand = {quoted}\nargs = {argv}\nstartup_timeout_sec = 90\n"

    entry = {"command": command, "args": arguments}
    if claude:
        entry["type"] = "stdio"
    return json.dumps({"mcpServers": {"veda": entry}}, ensure_ascii=False, indent=2) + "\n"


def _write_text(content: str, destination: str | None = None) -> None:
    if destination is not None:
        with Path(destination).expanduser().open("x", encoding="utf-8") as output:
            output.write(content)
        return
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(content)


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口须为 1 至 65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口须为 1 至 65535 的整数")
    return port


def _transport_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=_port, help="Streamable HTTP 端口，默认 8767")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打开、复制或接入本机 Veda 底账")
    parser.add_argument("--vault", metavar="资料夹", help="选择要使用的底账资料夹")
    commands = parser.add_subparsers(dest="action", required=True)
    stdio = commands.add_parser("mcp", help="启动 MCP 服务，默认使用标准输入输出")
    _transport_arguments(stdio)
    web = commands.add_parser("web", help="启动本机核查窗")
    web.add_argument("--port", type=_port)
    web.add_argument("--open", action="store_true", help="在浏览器中打开")
    config = commands.add_parser("config", help="生成 MCP 客户端配置片段")
    config.add_argument("--client", "--format", choices=CLIENTS, default="json")
    config.add_argument("--output", metavar="新文件", help="输出到新文件；默认输出到终端")
    _transport_arguments(config)
    config.set_defaults(transport="streamable-http")
    init = commands.add_parser("init", help="建立空的 Veda 资料夹")
    init.add_argument("folder")
    export = commands.add_parser("export", help="导出当前底账及程序到新资料夹")
    export.add_argument("folder")
    project_export = commands.add_parser("export-project", help="预览或复制一个项目及其固定原件")
    project_export.add_argument("--project-id", required=True)
    project_export.add_argument("--preview", action="store_true", help="显示导出范围与快照标识")
    project_export.add_argument("--expect-snapshot", help="要求导出与指定预览完全相同")
    project_export.add_argument("folder", nargs="?", help="新资料夹")
    markdown = commands.add_parser("handoff-markdown", help="导出带固定原件标识的项目交接 Markdown")
    markdown.add_argument("--project-id", required=True)
    markdown.add_argument("--task", help="附上与本次任务匹配的依据")
    markdown.add_argument("--as-of", help="业务日期 YYYY-MM-DD")
    markdown.add_argument("--output", metavar="新文件", help="输出到新文件，默认输出到终端")
    pack = commands.add_parser("export-pack", help="导出六层项目上下文便携包")
    pack.add_argument("project_id")
    pack.add_argument("--mode", choices=("live_brief", "full_pack", "json_bundle"), default="live_brief")
    pack.add_argument("--as-of", help="业务日期 YYYY-MM-DD")
    pack.add_argument("--topic", default="", help="本次想聊的议题")
    pack.add_argument("--out", metavar="新文件", help="默认输出到终端")
    pack.add_argument("--include-profile", action="store_true")
    pack.add_argument("--include-foundations", action="store_true")
    pack.add_argument("--no-return-contract", action="store_true")
    pack.add_argument("--max-chars", type=int, default=3200)
    hooks = commands.add_parser("hooks", help="管理按工作目录启用的宿主项目提示")
    hook_commands = hooks.add_subparsers(dest="hook_action", required=True)
    install = hook_commands.add_parser("install", help="为选定的库和项目启用提示")
    remove = hook_commands.add_parser("remove", help="移除此工作目录中的 Veda 提示")
    for operation in (install, remove):
        operation.add_argument("--host", choices=("codex", "claude"), required=True)
        operation.add_argument("--workspace", metavar="项目工作目录", required=True)
    install.add_argument("--project-id", required=True)
    notify = hook_commands.add_parser("notify", help="接收宿主事件并返回项目信息")
    for option in ("--workspace", "--project-id", "--vault-id", "--vault-location"):
        notify.add_argument(option, required=True)
    commands.add_parser("info", help="查看选中的底账路径与资料夹 ID")
    diff = commands.add_parser("diff", help="只读对比当前库与另一份 Veda 资料夹的差异")
    diff.add_argument("other", metavar="另一份资料夹", help="要对比的另一份 Veda 库目录")
    diff.add_argument("--project-id", metavar="项目ID", help="仅对比指定项目")
    diff.add_argument("--json", action="store_true", help="输出机器可读的 JSON 差异")

    auth = commands.add_parser("auth", help="连接或管理本机 ChatGPT 订阅授权")
    auth_commands = auth.add_subparsers(dest="auth_action", required=True)
    auth_login = auth_commands.add_parser("login", help="通过浏览器官方 Sign in with ChatGPT 完成授权")
    auth_login.add_argument("--no-open", action="store_true", help="仅打印授权网址，不自动打开浏览器")
    auth_login.add_argument("--scope", help="覆盖默认 OAuth scope")
    auth_login.add_argument("--timeout", type=int, default=180, help="等待授权回调超时秒数，默认 180")
    auth_commands.add_parser("status", help="查看当前 ChatGPT 订阅授权状态")
    auth_models = auth_commands.add_parser("models", help="查看当前账户或端点可用模型目录")
    auth_models.add_argument("--provider", choices=("auto", "chatgpt", "openai-compat"), default="auto")
    auth_logout = auth_commands.add_parser("logout", help="退出登录并清除本机凭据")
    auth_logout.add_argument("--no-revoke", action="store_true", help="仅删除本机凭据，不向远端发起撤销")

    core = commands.add_parser("core", help="用 Veda Core 分析新材料、管理外发策略与变更提议")
    core_commands = core.add_subparsers(dest="core_action", required=True)
    core_policy = core_commands.add_parser("policy", help="查看或修改项目的模型外发策略与默认模型")
    core_policy.add_argument("--project-id", required=True)
    egress_group = core_policy.add_mutually_exclusive_group()
    egress_group.add_argument("--allow-external", action="store_true", help="允许该项目使用云端模型（如 ChatGPT 订阅）")
    egress_group.add_argument("--local-only", action="store_true", help="禁止该项目向云端模型外发数据")
    core_policy.add_argument("--model", help="设置该项目默认模型名")
    core_propose = core_commands.add_parser("propose", help="分析新材料或固定原件，生成可审阅的候选变更组")
    core_propose.add_argument("--project-id", required=True)
    core_propose.add_argument("--text", default="", help="新增文本或客户回复")
    core_propose.add_argument("--asset-id", help="要分析的已登记固定原件 ID")
    core_propose.add_argument("--task", default="", help="本次整理的关注任务")
    core_propose.add_argument("--model", help="指定本次分析使用的模型")
    core_propose.add_argument("--provider", choices=("auto", "chatgpt", "openai-compat"), default="auto")
    core_propose.add_argument("--request-id", help="幂等请求编号")
    core_propose.add_argument("--candidate-file", type=Path, help="宿主提炼的候选 JSON，无需模型配置")
    core_propose.add_argument("--event-id", action="append", help="候选所用的采集事件，可重复指定")
    core_list = core_commands.add_parser("proposals", help="列出项目的 Veda Core 候选变更组")
    core_list.add_argument("--project-id", required=True)
    for op_name, op_help in (("apply", "原子采用指定候选变更组"), ("revert", "原子撤销已采用的变更组"), ("reject", "驳回未采用的候选变更组")):
        op_parser = core_commands.add_parser(op_name, help=op_help)
        op_parser.add_argument("--project-id", required=True)
        op_parser.add_argument("--proposal-id", required=True)
        if op_name in ("apply", "revert"):
            op_parser.add_argument("--expected-version", type=int)
            op_parser.add_argument("--request-id")
    from veda_hosts import add_host_commands, run_host
    from veda_release import add_release_commands, run_release

    from veda_cli import add_gateway_commands, add_working_model_commands, run_gateway_command, run_working_model_command

    add_gateway_commands(commands)
    add_working_model_commands(commands)
    add_host_commands(commands)
    add_release_commands(commands)
    args = parser.parse_args(argv)
    if args.action in {"gateway", "token"}:
        return run_gateway_command(args)
    if args.action in {"working-model", "foundation"}:
        return run_working_model_command(args)
    if args.action in {"release", "launch", "doctor"}:
        return run_release(args, PROGRAM_ROOT)
    if args.action in {"serve", "connect"}:
        return run_host(args, PROGRAM_ROOT)

    if args.action == "init":
        if args.vault is not None:
            parser.error("init 请直接指定要创建的资料夹。")
        folder = bootstrap_vault(args.folder, PROGRAM_ROOT)
        _write_text(f"{folder}\n")
        return 0

    if args.action == "auth":
        from veda_providers import ChatGPTAuth, DEFAULT_SCOPES, list_available_models

        client = ChatGPTAuth()
        if args.auth_action == "status":
            _write_text(json.dumps(client.status(), ensure_ascii=False, indent=2) + "\n")
        elif args.auth_action == "models":
            models = list_available_models(provider=args.provider, auth=client)
            _write_text(json.dumps({"models": models}, ensure_ascii=False, indent=2) + "\n")
        elif args.auth_action == "logout":
            _write_text(json.dumps(client.logout(revoke=not args.no_revoke), ensure_ascii=False, indent=2) + "\n")
        else:
            def show_url(url: str) -> None:
                sys.stderr.write(f"请在浏览器打开以下网址完成 ChatGPT 授权：\n{url}\n")
                sys.stderr.flush()

            status = client.login_interactive(
                timeout=max(10, args.timeout),
                open_browser=not args.no_open,
                scope=args.scope or DEFAULT_SCOPES,
                on_url=show_url,
            )
            _write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.action == "hooks":
        from veda_workflow import configure_project_hooks, lifecycle_hint

        if args.hook_action == "notify":
            try:
                payload = json.load(sys.stdin.buffer)
            except (ValueError, UnicodeError):
                payload = None
            result = lifecycle_hint(
                payload, workspace=args.workspace, vault=args.vault, project_id=args.project_id,
                vault_id=args.vault_id, vault_location=args.vault_location,
            )
        else:
            result = configure_project_hooks(
                args.host, args.workspace, vault=args.vault, project_id=getattr(args, "project_id", None),
                python=_base_python(), launcher=PROGRAM_ROOT / "veda.py",
            )
        _write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0

    vault = resolve_vault(args.vault)
    if args.vault is None:
        # Legacy callers can create implicitly. The portable CLI requires init.
        vault = resolve_vault(vault)
    if args.action in {"mcp", "config"} and args.port is not None and args.transport == "stdio":
        parser.error("--port 需要 --transport streamable-http。")
    if args.action == "mcp":
        return _serve_mcp(vault, args.transport, args.port or DEFAULT_MCP_PORT)
    if args.action == "web":
        from veda_app import start

        start(args.port, args.open, vault=vault)
    elif args.action == "config":
        if (
            args.client.endswith("-project")
            and args.transport == "stdio"
            and vault != PROGRAM_ROOT
            and (args.vault is not None or os.environ.get("VEDA_VAULT") or os.environ.get("VEDA_DATA_DIR"))
        ):
            parser.error("项目级片段由项目根目录启动。要指定其它底账，请生成绝对路径配置。")
        content = _config_text(args.client, args.transport, args.port or DEFAULT_MCP_PORT, vault)
        _write_text(content, args.output)
    elif args.action == "export":
        folder = export_vault(vault, args.folder, PROGRAM_ROOT)
        _write_text(f"{folder}\n")
    elif args.action == "export-project":
        from veda_project_export import export_project, project_export_preview

        if args.preview:
            if args.folder or args.expect_snapshot:
                parser.error("预览只需提供 --project-id。")
            _write_text(json.dumps(project_export_preview(vault, args.project_id), ensure_ascii=False, indent=2) + "\n")
        elif args.folder:
            folder = export_project(vault, args.project_id, args.folder, PROGRAM_ROOT, expected_snapshot=args.expect_snapshot)
            _write_text(f"{folder}\n")
        else:
            parser.error("请指定导出目的资料夹，或用 --preview 查看范围。")
    elif args.action == "handoff-markdown":
        from veda_store import Store
        from veda_workflow import export_handoff_markdown

        content = export_handoff_markdown(Store(vault, create=False), args.project_id, args.task, as_of=args.as_of)
        _write_text(content, args.output)
    elif args.action == "export-pack":
        from veda_export import export_context_pack
        from veda_store import Store

        result = export_context_pack(Store(vault, create=False), args.project_id, mode=args.mode, as_of=args.as_of,
                                     topic=args.topic, include_profile=args.include_profile,
                                     include_foundations=args.include_foundations,
                                     include_return_contract=not args.no_return_contract, max_chars=args.max_chars)
        _write_text(result["markdown"] if "markdown" in result else json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                    args.out)
    elif args.action == "diff":
        from veda_project_export import diff_vaults, format_vault_diff

        report = diff_vaults(vault, args.other, project_id=args.project_id)
        if args.json:
            _write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        else:
            _write_text(format_vault_diff(report))
    elif args.action == "core":
        import uuid as _uuid
        from veda_core import (
            apply_proposal, get_policy, list_proposals, propose_memory_update,
            reject_proposal, revert_proposal, set_policy,
        )
        from veda_store import Store

        store = Store(vault, create=False)
        if args.core_action == "policy":
            allow = True if args.allow_external else False if args.local_only else None
            if allow is None and args.model is None:
                output = get_policy(store, args.project_id)
            else:
                output = set_policy(store, args.project_id, allow_external_model=allow, default_model=args.model)
        elif args.core_action == "propose":
            output = propose_memory_update(
                store, args.project_id, text=args.text, asset_id=args.asset_id,
                task=args.task, model=args.model, provider=args.provider, request_id=args.request_id,
                candidate_plan=json.loads(args.candidate_file.read_text(encoding="utf-8")) if args.candidate_file else None,
                source_event_ids=args.event_id,
            )
        elif args.core_action == "proposals":
            output = {"proposals": list_proposals(store, args.project_id)}
        elif args.core_action == "reject":
            output = reject_proposal(store, args.project_id, args.proposal_id)
        else:
            version = args.expected_version
            if version is None:
                version = store.context(args.project_id, include_history=False)["project"]["version"]
            req_id = args.request_id or f"cli-{args.core_action}-{_uuid.uuid4().hex}"
            if args.core_action == "apply":
                output = apply_proposal(store, args.project_id, args.proposal_id, version, req_id)
            else:
                output = revert_proposal(store, args.project_id, args.proposal_id, version, req_id)
        _write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    else:
        info = {"path": str(vault), **vault_info(vault, include_location=True)}
        _write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    from veda_providers import ProviderError

    try:
        raise SystemExit(main())
    except (OSError, sqlite3.Error, StoreError, ProviderError) as error:
        sys.exit(f"Veda：{error}")
    except KeyboardInterrupt:
        sys.exit(130)
