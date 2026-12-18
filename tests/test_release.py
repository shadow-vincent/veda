import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from veda_release import RELEASE_MARKER, RELEASE_NAME, build_release
from veda_store import Store
from veda_vault import DATABASE_NAME, MARKER_NAME, PORTABLE_FILES, _program_files


ROOT = Path(__file__).resolve().parents[1]


def _read_json(result):
    return json.loads(result.stdout)


def _run(launcher, environment, *arguments, check=True, no_site=False):
    interpreter = [sys.executable, "-S"] if no_site else [sys.executable]
    return subprocess.run(
        [*interpreter, str(launcher), *map(str, arguments)],
        cwd=launcher.parent.parent, env=environment, capture_output=True, encoding="utf-8",
        check=check, timeout=55,
    )


@pytest.fixture
def release_install(tmp_path):
    home = tmp_path / "测试用户 Home"
    home.mkdir()
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                       XDG_CACHE_HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    for name in ("VEDA_VAULT", "VEDA_DATA_DIR", "VEDA_MCP_BEARER_TOKEN", "VIRTUAL_ENV", "UV_ACTIVE", "CODEX_HOME"):
        environment.pop(name, None)
    archive = tmp_path / "安装验证.zip"
    _run(ROOT / "veda.py", environment, "release", archive)

    def extract(name):
        directory = tmp_path / name
        with zipfile.ZipFile(archive) as zip_file:
            zip_file.extractall(directory)
        return directory / RELEASE_NAME

    return extract, environment


def test_release_contains_only_the_deterministic_public_files(tmp_path):
    source = (tmp_path / "dirty workspace").resolve()
    for relative, data in _program_files(ROOT).items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for relative in (".codex/config.toml", ".codex/hooks.json", DATABASE_NAME,
                     MARKER_NAME, "project.py", "交付.zip"):
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("PRIVATE_FIXTURE_2398", encoding="utf-8")

    first = tmp_path / "第一个 发布.zip"
    second = tmp_path / "another.zip"
    receipt = build_release(source, first)
    build_release(source, second)
    assert first.read_bytes() == second.read_bytes()
    assert build_release(source, first) == receipt
    fingerprint = hashlib.sha256(first.read_bytes()).hexdigest()
    assert receipt["sha256"] == fingerprint
    assert Path(receipt["checksum"]).read_text(encoding="utf-8") == f"{fingerprint}  {first.name}\n"

    with zipfile.ZipFile(first) as files:
        prefix = f"{RELEASE_NAME}/"
        assert set(files.namelist()) == {prefix + name for name in (*PORTABLE_FILES, RELEASE_MARKER)}
        assert all("/.codex/" not in name for name in files.namelist())
        manifest = json.loads(files.read(prefix + RELEASE_MARKER))
        assert {entry["path"] for entry in manifest["files"]} == set(PORTABLE_FILES)
        for entry in manifest["files"]:
            member = files.getinfo(prefix + entry["path"])
            data = files.read(member)
            assert b"PRIVATE_FIXTURE_2398" not in data
            assert len(data) == entry["size"]
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
            if entry["path"].endswith((".command", ".sh")):
                assert (member.external_attr >> 16) & 0o111 == 0o111

    existing = tmp_path / "existing.zip"
    existing.write_bytes(b"keep existing archive")
    with pytest.raises(FileExistsError):
        build_release(source, existing)
    assert existing.read_bytes() == b"keep existing archive"
    assert not (tmp_path / "existing.zip.sha256").exists()


def test_unpack_first_launch_never_opens_an_inherited_library(release_install):
    extract, environment = release_install
    first = extract("第一份 安装")
    second = extract("第二份 安装")
    assert not (first / DATABASE_NAME).exists()
    initial = _read_json(_run(first / "veda.py", environment, "launch", "--init-only"))
    Store(first, create=False).create_project("匿名测试项目")
    environment.update(VEDA_VAULT=str(first), VEDA_DATA_DIR=str(first))

    not_yet = _run(second / "veda.py", environment, "info", check=False)
    assert not_yet.returncode != 0
    assert not (second / DATABASE_NAME).exists()
    same = _read_json(_run(first / "veda.py", environment, "launch", "--init-only"))
    later = _read_json(_run(second / "veda.py", environment, "launch", "--init-only"))
    assert same == initial
    assert Path(later["path"]) == second.resolve()
    assert later["vault_id"] != same["vault_id"]
    assert later["vault_location"] != same["vault_location"]
    assert Store(second, create=False).projects() == []
    assert len(Store(first, create=False).projects()) == 1
    assert _read_json(_run(second / "veda.py", environment, "info")) == later
    assert not (Path(environment["HOME"]) / "veda-data").exists()


def test_launch_selects_an_export_beside_the_program_before_inherited_paths(release_install):
    extract, environment = release_install
    original = extract("原始 库")
    source = _read_json(_run(original / "veda.py", environment, "launch", "--init-only"))
    copy = original.parent / "导出 副本"
    _run(original / "veda.py", environment, "export", copy)
    assert not (copy / RELEASE_MARKER).exists()
    expected = _read_json(_run(copy / "veda.py", environment, "info"))
    environment.update(VEDA_VAULT=str(original), VEDA_DATA_DIR=str(original))

    result = _read_json(_run(copy / "veda.py", environment, "launch", "--init-only"))
    assert result == expected
    assert result["vault_location"] != source["vault_location"]
    assert _read_json(_run(copy / "veda.py", environment, "--vault", original, "launch", "--init-only")) == source


def test_concurrent_first_launch_shares_one_identity(release_install):
    extract, environment = release_install
    folder = extract("同时启动")
    args = [sys.executable, str(folder / "veda.py"), "launch", "--init-only"]
    with subprocess.Popen(args, env=environment, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8") as first:
        with subprocess.Popen(args, env=environment, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8") as second:
            result1, error1 = first.communicate(timeout=20)
            result2, error2 = second.communicate(timeout=20)
    assert first.returncode == 0, error1
    assert second.returncode == 0, error2
    assert json.loads(result1) == json.loads(result2)
    assert _read_json(_run(folder / "veda.py", environment, "info")) == json.loads(result1)


def test_first_launch_recovers_after_interruption_between_database_and_marker(release_install):
    extract, environment = release_install
    folder = extract("中断与重试")
    program = """
import os
from pathlib import Path
import veda_vault

publish = veda_vault._publish_first_run_file

def interrupt(source, destination):
    if destination == Path.cwd() / veda_vault.MARKER_NAME:
        os._exit(42)
    publish(source, destination)

veda_vault._publish_first_run_file = interrupt
veda_vault.initialize_release_vault(Path.cwd())
"""
    stopped = subprocess.run([sys.executable, "-c", program], cwd=folder, env=environment,
                             capture_output=True, encoding="utf-8", timeout=20)
    assert stopped.returncode == 42, stopped.stderr
    database = folder / DATABASE_NAME
    prepared = database.read_bytes()
    assert not (folder / MARKER_NAME).exists()
    recovered = _read_json(_run(folder / "veda.py", environment, "launch", "--init-only"))
    assert recovered["vault_id"]
    assert database.read_bytes() == prepared
    assert _read_json(_run(folder / "veda.py", environment, "info")) == recovered


@pytest.mark.parametrize("existing_name", [DATABASE_NAME, DATABASE_NAME + "-wal", MARKER_NAME])
def test_first_launch_preserves_conflicting_files(release_install, existing_name):
    extract, environment = release_install
    folder = extract("含既有文件")
    existing = folder / existing_name
    existing.write_bytes(b"unrelated existing file")

    failed = _run(folder / "veda.py", environment, "launch", "--init-only", check=False)
    assert failed.returncode != 0
    assert existing.read_bytes() == b"unrelated existing file"
    for name in (DATABASE_NAME, MARKER_NAME):
        assert (folder / name).exists() == (name == existing_name)


def test_doctor_checks_before_and_after_launch_and_reads_projects_through_mcp(release_install):
    extract, environment = release_install
    folder = extract("部署核查")
    launcher = folder / "veda.py"
    before = _run(launcher, environment, "doctor", "--json", check=False)
    before_checks = _read_json(before)["checks"]
    assert before.returncode == 1
    assert before_checks["release"]["status"] == "ok"
    assert before_checks["vault"]["status"] == "error"
    assert "launch --init-only" in before_checks["vault"]["next_step"]
    assert before_checks["mcp"]["status"] == "skipped"
    assert not (folder / DATABASE_NAME).exists()

    identity = _read_json(_run(launcher, environment, "launch", "--init-only"))
    project = Store(folder, create=False).create_project("匿名 项目")
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        web_port, mcp_port = first.getsockname()[1], second.getsockname()[1]
    log = folder.parent / "service.log"
    with log.open("wb") as output:
        server = subprocess.Popen(
            [sys.executable, str(launcher), "serve", "--web-port", str(web_port), "--mcp-port", str(mcp_port)],
            env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
        )
        try:
            for _ in range(120):
                if server.poll() is not None or "核查窗  " in log.read_text(encoding="utf-8"):
                    break
                time.sleep(.1)
            assert "核查窗  " in log.read_text(encoding="utf-8")
            result = _read_json(_run(launcher, environment, "doctor", "--json", "--mcp",
                                     "--port", web_port, "--mcp-port", mcp_port,
                                     "--expect-project", project["id"], "--expect-vault-id", identity["vault_id"],
                                     "--expect-vault-location", identity["vault_location"]))
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
    assert result["ok"]
    from veda_vault import BUILD_DIGEST
    assert result["build_digest"] == BUILD_DIGEST and len(BUILD_DIGEST) == 64
    checks = result["checks"]
    assert checks["vault"]["project_count"] == 1
    assert checks["mcp_dependencies"]["status"] == "ok"
    assert checks["mcp"]["status"] == "ok"
    assert checks["mcp"]["transport"] == "streamable-http"
    assert checks["mcp"]["vault_id"] == identity["vault_id"]
    assert checks["mcp"]["vault_location"] == identity["vault_location"]
    assert checks["mcp"]["project_count"] == 1
    assert checks["mcp"]["expected_project_found"]

    failed = _run(launcher, environment, "doctor", "--json", "--expect-project", "different", check=False)
    assert failed.returncode == 1
    assert _read_json(failed)["checks"]["vault"]["expected_project_found"] is False

    missing = _run(launcher, environment, "doctor", "--json", check=False, no_site=True)
    missing_result = _read_json(missing)
    assert missing.returncode == 1
    assert missing_result["checks"]["vault"]["status"] == "ok"
    assert missing_result["checks"]["mcp_dependencies"]["status"] in {"unprepared", "missing"}
    assert missing_result["checks"]["mcp"]["status"] == "skipped"


def test_doctor_reports_cross_scope_codex_transport_conflicts(release_install):
    extract, environment = release_install
    folder = extract("冲突检查")
    launcher = folder / "veda.py"
    _run(launcher, environment, "launch", "--init-only")
    global_config = Path(environment["HOME"]) / ".codex" / "config.toml"
    local_config = folder.parent / ".codex" / "config.toml"
    for config in (global_config, local_config):
        config.parent.mkdir()
    global_config.write_text('[mcp_servers."veda"]\nurl = "http://127.0.0.1:8767/mcp"\n', encoding="utf-8")
    local_config.write_text('[mcp_servers.veda]\ncommand = "python3"\n', encoding="utf-8")

    report = _run(launcher, environment, "doctor", "--json", check=False)
    check = _read_json(report)["checks"]["codex_config"]
    assert report.returncode == 1
    assert check["status"] == "error"
    assert check["global_transport"] == "streamable-http" and check["local_transport"] == "stdio"
    assert "移除当前目录中的同名 Veda 条目" in check["message"]

    local_config.write_text('[mcp_servers.other]\ncommand = "python3"\n', encoding="utf-8")
    compatible = _run(launcher, environment, "doctor", "--json")
    assert _read_json(compatible)["checks"]["codex_config"]["status"] == "ok"


def test_tampered_release_is_detected_without_creating_a_library(release_install):
    extract, environment = release_install
    folder = extract("发行完整性检查")
    (folder / "web" / "index.html").write_text("changed content", encoding="utf-8")
    launcher = folder / "veda.py"
    doctor = _run(launcher, environment, "doctor", "--json", check=False)
    assert doctor.returncode == 1
    assert _read_json(doctor)["checks"]["release"]["status"] == "error"
    assert _run(launcher, environment, "launch", "--init-only", check=False).returncode == 1
    assert not (folder / DATABASE_NAME).exists()


def test_platform_launcher_handles_a_non_ascii_path(release_install):
    extract, environment = release_install
    folder = extract("含 中文 空格的路径")
    environment["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), environment.get("PATH", "")))
    if os.name == "nt":
        launcher = folder / "打开 Veda.cmd"
        command = f'"{environment["COMSPEC"]}" /d /s /c ""{launcher}" --init-only"'
    else:
        launcher = folder / ("打开 Veda.command" if sys.platform == "darwin" else "打开 Veda.sh")
        command = ["/bin/sh", str(launcher), "--init-only"]
    result = subprocess.run(command, cwd=folder.parent, env=environment, capture_output=True,
                            encoding="utf-8", check=True, timeout=20)
    assert Path(_read_json(result)["path"]) == folder.resolve()
