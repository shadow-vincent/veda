"""Build a clean Veda release and check a local installation."""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

from veda_vault import BUILD_DIGEST
from veda_vault import (
    APP_VERSION,
    DATABASE_NAME,
    MARKER_NAME,
    PORTABLE_FILES,
    RELEASE_MARKER,
    VaultError,
    _open_source,
    _present,
    _program_files,
    resolve_vault,
    vault_info,
)


RELEASE_FORMAT = "veda-mini-release-v1"
RELEASE_NAME = f"Veda-Mini-{APP_VERSION}"


def add_release_commands(commands):
    from veda import _port
    from veda_hosts import DEFAULT_MCP_PORT, DEFAULT_WEB_PORT

    release = commands.add_parser("release", help="构建空白发行 ZIP 及 SHA-256 校验文件")
    release.add_argument("zip", nargs="?")
    release.add_argument("--source", action="store_true", help="构建源码与测试 ZIP")
    launch = commands.add_parser("launch", help="启动本机核查窗和 HTTP MCP")
    launch.add_argument("--port", "--web-port", type=_port, default=DEFAULT_WEB_PORT)
    launch.add_argument("--mcp-port", type=_port, default=DEFAULT_MCP_PORT)
    launch.add_argument("--no-open", action="store_true", help="仅打印核查窗地址")
    launch.add_argument("--init-only", action="store_true", help="初始化后打印库身份，无需启动核查窗")
    doctor = commands.add_parser("doctor", help="检查程序、库身份及 MCP 接入")
    doctor.add_argument("--json", action="store_true", help="输出机器可读的检查结果")
    doctor.add_argument("--mcp", action="store_true", help="向已启动的核查窗和 HTTP MCP 核对身份与版本")
    doctor.add_argument("--port", "--web-port", type=_port, default=DEFAULT_WEB_PORT)
    doctor.add_argument("--mcp-port", type=_port, default=DEFAULT_MCP_PORT)
    doctor.add_argument("--expect-vault-id", metavar="UUID", help="核对底账的库 ID")
    doctor.add_argument("--expect-vault-location", metavar="位置标识", help="核对底账在本机的位置标识")
    doctor.add_argument("--expect-project", "--project-id", metavar="项目ID", help="检查指定项目是否存在")


def _fingerprint(name, content):
    return {"path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _compatible_output(path, content):
    if not _present(path):
        return False
    if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
        raise FileExistsError(f"发行文件已存在且内容不同（{path}）。请使用新的输出路径。")
    return True


def _write_new(path, content):
    # Exclusive creation preserves the preflight guarantee if a second build starts.
    stream = path.open("xb")
    try:
        with stream:
            stream.write(content)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def build_release(program_root: Path, destination: Path, *, source=False) -> dict:
    """Build a deterministic ZIP from the explicit portable program list."""
    destination = destination.expanduser().absolute()
    if destination.suffix.lower() != ".zip" or any(char in destination.name for char in "\n\r\\"):
        raise VaultError("发行文件须使用可供校验工具识别的 .zip 文件名。")
    checksum = destination.with_name(destination.name + ".sha256")
    files = {path.as_posix(): content for path, content in _program_files(program_root).items()}
    basename = RELEASE_NAME
    if source:
        basename += "-源码与测试"
        tests = sorted((program_root / "tests").glob("test_*.py"))
        if not tests or any(file.is_symlink() or not file.is_file() for file in tests):
            raise VaultError("源码包要求工作区包含实际测试文件。")
        files.update({file.relative_to(program_root).as_posix(): file.read_bytes() for file in tests})
    else:
        manifest = {
            "format": RELEASE_FORMAT,
            "app_version": APP_VERSION,
            "files": [_fingerprint(name, files[name]) for name in sorted(files)],
        }
        files[RELEASE_MARKER] = _json(manifest).encode("utf-8")
    archive = io.BytesIO()
    # Fixed metadata and uncompressed members keep bytes stable across OS/zlib builds.
    with zipfile.ZipFile(archive, "w") as zip_file:
        for name, content in sorted(files.items()):
            entry = zipfile.ZipInfo(f"{basename}/{name}")
            entry.create_system = 3
            executable = Path(name).suffix in {".command", ".sh"}
            entry.external_attr = (0o100755 if executable else 0o100644) << 16
            zip_file.writestr(entry, content)
    archive_bytes = archive.getvalue()
    fingerprint = hashlib.sha256(archive_bytes).hexdigest()
    checksum_bytes = f"{fingerprint}  {destination.name}\n".encode("utf-8")
    archive_exists = _compatible_output(destination, archive_bytes)
    checksum_exists = _compatible_output(checksum, checksum_bytes)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not archive_exists:
        _write_new(destination, archive_bytes)
    if not checksum_exists:
        _write_new(checksum, checksum_bytes)
    return {"zip": str(destination), "checksum": str(checksum), "sha256": fingerprint}


def _verify_release(program_root):
    marker = program_root / RELEASE_MARKER
    if not _present(marker):
        return None
    if marker.is_symlink() or not marker.is_file():
        raise VaultError(f"发行清单须为普通文件（{marker}）。")
    try:
        manifest = json.loads(marker.read_text(encoding="utf-8"))
        entries = manifest["files"]
        by_path = {entry["path"]: entry for entry in entries}
        if (
            manifest["format"] != RELEASE_FORMAT or manifest["app_version"] != APP_VERSION
            or set(by_path) != set(PORTABLE_FILES) or len(by_path) != len(entries)
        ):
            raise ValueError("invalid file list")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise VaultError(f"发行清单无效或与当前版本不匹配（{marker}）。") from error

    for name, entry in by_path.items():
        source = program_root / name
        actual = None
        if source.is_file() and not source.is_symlink() and source.resolve() == source:
            actual = _fingerprint(name, source.read_bytes())
        if actual == entry:
            continue
        raise VaultError(f"发行文件与清单不符（{name}）。请校验原始 ZIP 并重新解压。")
    return {"file_count": len(by_path)}


def _local_vault(args):
    vault = resolve_vault(args.vault)
    identity = vault_info(vault, include_location=True)
    with closing(_open_source(vault / DATABASE_NAME)) as database:
        project_count = database.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        project_exists = args.expect_project is None or database.execute(
            "SELECT 1 FROM projects WHERE id = ?", (args.expect_project,)
        ).fetchone() is not None
    details = {"path": str(vault), **identity, "project_count": project_count}
    if args.expect_project is not None:
        details["expected_project_found"] = project_exists
    for key, expected in (
        ("vault_id", args.expect_vault_id),
        ("vault_location", args.expect_vault_location),
    ):
        if expected is not None and identity[key] != expected:
            return dict(details, status="error", message=f"选中库的 {key} 与预期不同。")
    if not project_exists:
        return dict(details, status="error", message="选中的库中没有指定项目。")
    return dict(details, status="ok")


def _mcp_dependency_check():
    from veda import MCP_VERSION, PROGRAM_ROOT, _find_uv, _mcp_ready, _ready_python, _runtime_directory, _venv_python

    check = {"required_version": MCP_VERSION}
    if _mcp_ready():
        return dict(check, status="ok", python=sys.executable)

    for candidate in (_venv_python(PROGRAM_ROOT / ".venv"), _venv_python(_runtime_directory())):
        if _ready_python(candidate):
            return dict(check, status="ok", python=str(candidate))
    try:
        uv = _find_uv()
    except OSError as error:
        return dict(check, status="missing", message=str(error))
    return dict(check, status="unprepared", uv=uv, message="运行 launch 可准备锁定依赖并启动 HTTP MCP。")


def _codex_transport(path: Path) -> str | None:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except (UnicodeError, ValueError) as error:
        raise VaultError(f"无法解析 Codex TOML（{path}）。请先检查该配置。") from error
    servers = config.get("mcp_servers")
    entry = servers.get("veda") if isinstance(servers, dict) else None
    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise VaultError(f"{path} 中的 [mcp_servers.veda] 应为配置表。")
    has_command, has_url = "command" in entry, "url" in entry
    if has_command and has_url:
        raise VaultError(f"{path} 的 [mcp_servers.veda] 同时设置了 command 和 url。请只保留全局 HTTP 条目。")
    if has_command:
        return "stdio"
    return "streamable-http" if has_url else None


def _codex_check(program_root):
    from veda import _locked_runtime

    global_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    paths = {"global": global_home / "config.toml", "local": Path.cwd() / ".codex" / "config.toml"}
    values = {}
    for scope, path in paths.items():
        if not _present(path):
            continue
        try:
            try:
                values[scope] = _codex_transport(path)
            except ModuleNotFoundError:
                # Python 3.10 has no tomllib. Read with tomli from the locked runtime.
                probe = (
                    "import json, sys; from pathlib import Path; from veda_release import _codex_transport; "
                    "print(json.dumps(_codex_transport(Path(sys.argv[1]))))"
                )
                result = subprocess.run(
                    [str(_locked_runtime()), "-c", probe, str(path)], cwd=program_root,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, check=True, timeout=15,
                )
                values[scope] = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return {
                "status": "error", "message": f"无法检查 {path}。{error}", "path": str(path),
            }
    global_transport, local_transport = (values.get(scope) for scope in paths)
    details = {f"{scope}_path": str(path) for scope, path in paths.items() if scope in values}
    details.update(global_transport=global_transport, local_transport=local_transport)
    if global_transport and local_transport and global_transport != local_transport:
        return dict(details, status="error", message=(
            "全局和当前目录的 [mcp_servers.veda] 使用不同传输方式。"
            "请移除当前目录中的同名 Veda 条目，并在全局配置中保留或设置 "
            'url = "http://127.0.0.1:8767/mcp"，再重启 Codex。'
        ))
    return dict(details, status="ok")


def _mcp_check(args, local):
    from veda_hosts import _http, _pair_info, _probe_token

    expected = {key: local[key] for key in ("vault_id", "vault_location", "format_version")}
    try:
        web, _ = _http(args.port, "/health", "GET", 200)
        if web.get("app_version") == APP_VERSION and web.get("build_digest") != BUILD_DIGEST:
            raise OSError("运行代码指纹与本地程序不一致")
        identity, version, projects = _pair_info(
            args.port, args.mcp_port, _probe_token(), expected, expected_version=APP_VERSION, list_projects=True,
        )
    except OSError as error:
        return {"status": "error", "message": f"{error} 请先运行 launch，再用相同端口重试。"}
    result = {**identity, "status": "ok", "server_name": "veda", "server_version": version,
              "transport": "streamable-http", "url": f"http://127.0.0.1:{args.mcp_port}/mcp",
              "project_count": len(projects)}
    if args.expect_project is not None:
        result["expected_project_found"] = any(p["id"] == args.expect_project for p in projects)
        if not result["expected_project_found"]:
            result.update(status="error", message="HTTP MCP 返回的项目列表中没有指定项目。")
    return result


def _doctor(args, program_root):
    from veda import MCP_VERSION, _write_text

    checks = {"python": {
        "status": "ok" if sys.version_info >= (3, 10) else "error",
        "version": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "platform": sys.platform, "architecture": platform.machine(),
    }}
    try:
        release = _verify_release(program_root)
        checks["release"] = dict(release, status="ok") if release is not None else {"status": "skipped"}
    except (OSError, RuntimeError) as error:
        checks["release"] = {"status": "error", "message": str(error)}
    try:
        checks["vault"] = _local_vault(args)
    except (OSError, sqlite3.Error) as error:
        checks["vault"] = {"status": "error", "message": str(error)}
        if args.vault is None and _present(program_root / RELEASE_MARKER) and not _present(program_root / MARKER_NAME):
            checks["vault"]["next_step"] = "空白发行包请先执行 launch --init-only。"
    checks["codex_config"] = _codex_check(program_root)
    try:
        checks["mcp_dependencies"] = _mcp_dependency_check()
    except (OSError, ImportError, RuntimeError) as error:
        checks["mcp_dependencies"] = {"status": "error", "message": str(error)}
    checks["mcp"] = {"status": "skipped", "message": "加 --mcp 可执行真实握手。"}
    if args.mcp:
        if checks["vault"]["status"] == "ok" and checks["release"]["status"] in {"ok", "skipped"}:
            checks["mcp"] = _mcp_check(args, checks["vault"])
            if checks["mcp"]["status"] == "ok" and checks["mcp_dependencies"]["status"] != "ok":
                checks["mcp_dependencies"] = {
                    "status": "ok", "required_version": MCP_VERSION, "message": "HTTP MCP 服务运行时已确认。",
                }
        else:
            checks["mcp"] = {"status": "error", "message": "请先修复发行文件或库检查，再验证 MCP。"}
    ok = all(check["status"] in {"ok", "skipped"} for check in checks.values())
    if args.json:
        _write_text(_json({"build_digest": BUILD_DIGEST, "app_version": APP_VERSION, "ok": ok, "checks": checks}))
    else:
        labels = {"python": "Python", "release": "发行文件", "vault": "本机库",
                  "codex_config": "Codex 同名配置", "mcp_dependencies": "MCP 依赖", "mcp": "MCP 握手"}
        statuses = {"ok": "通过", "skipped": "跳过", "error": "失败", "missing": "缺少", "unprepared": "待准备"}
        lines = [f"Veda Mini {APP_VERSION} 部署检查"]
        for name, check in checks.items():
            lines.append(f"[{statuses[check['status']]}] {labels[name]}")
            lines.extend(f"  {key} = {value}" for key, value in check.items() if key != "status")
        _write_text("\n".join(lines) + "\n")
    return 0 if ok else 1


def run_release(args, program_root: Path) -> int:
    from veda import _write_text

    if args.action == "release":
        if args.vault is not None:
            raise VaultError("请直接运行 release 并指定 ZIP 输出路径。发行包始终从程序文件生成。")
        default = f"{RELEASE_NAME}-源码与测试.zip" if args.source else f"{RELEASE_NAME}.zip"
        _write_text(_json(build_release(program_root, Path(args.zip or default), source=args.source)))
        return 0
    if args.action == "doctor":
        return _doctor(args, program_root)
    if args.vault is not None:
        vault = resolve_vault(args.vault)
    elif _present(program_root / MARKER_NAME):
        vault = resolve_vault(program_root)
    elif _present(program_root / RELEASE_MARKER):
        from veda_vault import initialize_release_vault

        _verify_release(program_root)
        vault = initialize_release_vault(program_root)
    else:
        vault = resolve_vault()
    if args.init_only:
        _write_text(_json({"path": str(vault), **vault_info(vault, include_location=True)}))
    else:
        from veda_hosts import start_pair

        start_pair(vault, program_root, args.port, args.mcp_port, open_browser=not args.no_open)
    return 0
