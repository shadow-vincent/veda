import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import pytest

import veda_app
import veda_vault
from veda_store import Store
from veda_vault import (
    DATABASE_NAME, FORMAT_VERSION, MARKER_NAME, PORTABLE_FILES, VaultError,
    bootstrap_vault, export_vault, resolve_vault, vault_info,
)


PROGRAM_ROOT = Path(__file__).resolve().parents[1]


def test_bootstrap_legacy_library_in_place_and_migrate_on_open(tmp_path):
    source = tmp_path / "Mini 旧库"
    store = Store(source)
    project = store.create_project("项目交接")
    asset = store.save_asset(project["id"], 1, "original", "原件.md", "中文原句\n".encode(), [])
    store.save_checkpoint(project["id"], asset["version"], "checkpoint", "已核对", "继续复核", asset_ids=[asset["id"]])
    old_context = store.context(project["id"])
    (source / "veda-web.log").write_text("已有本机日志")
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("DROP TABLE record_methods")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

    assert bootstrap_vault(source, PROGRAM_ROOT) == source.resolve()
    first = vault_info(source)
    assert first["format_version"] == FORMAT_VERSION
    assert json.loads((source / MARKER_NAME).read_text()) == first
    assert bootstrap_vault(source, PROGRAM_ROOT) == source.resolve()
    assert vault_info(source) == first
    assert (source / "veda-web.log").read_text() == "已有本机日志"
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
    assert Store(source, create=False).context(project["id"]) == old_context
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (veda_vault.SCHEMA_VERSION,)


def test_vault_resolution_priority_and_incomplete_root(monkeypatch, tmp_path):
    legacy = tmp_path / "legacy"
    legacy_store = Store(legacy)
    root = bootstrap_vault(tmp_path / "portable", PROGRAM_ROOT)
    other = bootstrap_vault(tmp_path / "other", PROGRAM_ROOT)
    monkeypatch.setenv("VEDA_DATA_DIR", str(legacy))
    monkeypatch.delenv("VEDA_VAULT", raising=False)
    monkeypatch.setattr(veda_vault, "PROGRAM_ROOT", root)

    assert resolve_vault() == root
    assert Store().vault_metadata == vault_info(root)
    monkeypatch.setenv("VEDA_VAULT", str(other))
    assert resolve_vault() == other
    assert Store().vault_metadata == vault_info(other)
    assert resolve_vault(root) == root
    assert Store(legacy, create=False).db_path == legacy_store.db_path
    assert vault_info(legacy) == {"format_version": None, "vault_id": None}

    missing = tmp_path / "explicit missing"
    monkeypatch.setenv("VEDA_VAULT", str(missing))
    with pytest.raises(VaultError, match="未找到"):
        Store()
    assert not missing.exists()
    monkeypatch.delenv("VEDA_VAULT")
    (root / MARKER_NAME).unlink()
    with pytest.raises(VaultError, match="缺少 veda-vault.json"):
        resolve_vault()
    assert resolve_vault(legacy) == legacy.resolve()
    monkeypatch.setattr(veda_vault, "PROGRAM_ROOT", tmp_path)
    assert resolve_vault() == legacy.resolve()
    monkeypatch.delenv("VEDA_DATA_DIR")
    assert resolve_vault() == Path("~/veda-data").expanduser().resolve()


def test_marked_vault_rejects_missing_bad_or_replaced_db(monkeypatch, tmp_path):
    root = bootstrap_vault(tmp_path / "marked", PROGRAM_ROOT)
    different = Store(tmp_path / "empty-library")
    monkeypatch.setenv("VEDA_DATA_DIR", str(different.data_dir))
    monkeypatch.delenv("VEDA_VAULT", raising=False)
    monkeypatch.setattr(veda_vault, "PROGRAM_ROOT", root)
    database = root / DATABASE_NAME
    original = database.read_bytes()
    database.unlink()
    with pytest.raises(VaultError, match="未找到"):
        Store()
    assert not database.exists()
    database.write_bytes(b"")
    with pytest.raises(VaultError, match="版本无效"):
        resolve_vault()
    database.write_bytes(b"an unrelated file")
    with pytest.raises(VaultError, match="无法读取"):
        resolve_vault()
    database.unlink()
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE other (name TEXT)")
        conn.execute("PRAGMA user_version = 2")
    with pytest.raises(VaultError, match="缺少必要的数据表"):
        resolve_vault()
    database.write_bytes(different.db_path.read_bytes())
    with pytest.raises(VaultError, match="库编号不一致"):
        resolve_vault()

    database.write_bytes(original)
    info = vault_info()
    marker = root / MARKER_NAME
    marker.write_text(json.dumps({**info, "format_version": FORMAT_VERSION + 1}))
    with pytest.raises(VaultError, match="格式版本暂不支持"):
        resolve_vault()
    with pytest.raises(VaultError, match="格式版本暂不支持"):
        bootstrap_vault(root, PROGRAM_ROOT)
    assert json.loads(marker.read_text())["format_version"] == FORMAT_VERSION + 1


def test_export_pins_committed_wal_and_preserves_moved_project(tmp_path):
    source = bootstrap_vault(tmp_path / "Mini", PROGRAM_ROOT)
    store = Store(source)
    project = store.create_project("采购项目")
    project_id = project["id"]
    first_bytes = "一版\n来源原句\n".encode()
    old_document = store.save_asset(
        project_id, 1, "first-source", "报价.md", first_bytes, [], location="/旧机/采购/报价.xlsx，表一 A9",
    )
    first = store.save_record(project_id, old_document["version"], "decision", {"title": "确认采购口径"})
    new_document = store.save_asset(
        project_id, first["version"], "new-source", "报价.md", b"current\x00bytes", [first["id"]],
    )
    current = store.save_record(project_id, new_document["version"], "revision", {
        "id": first["id"], "title": "按新原件复核", "source_type": "original",
        "source_asset_id": new_document["id"], "confirmation": "original",
        "source": "报价.md L1", "quote": "current",
    })
    method = store.save_method(project_id, current["version"], "method", current["id"], current["revision"], {
        "title": "抽样复核规则", "steps": "查原件再核对", "applies_when": "采购改价", "recheck": "目标设备",
    })
    store.save_checkpoint(
        project_id, method["version"], "stop", "已核查报价", "接着审签", "核查了单价", "待核总价",
        [old_document["id"], new_document["id"]], [current["id"]],
    )
    context = store.context(project_id)
    task_snapshot = store.task_snapshot(project_id)
    (source / "veda-web.log").write_text("host log OMIT_ME")
    (source / "客户资料").mkdir()
    (source / ".venv").mkdir()
    (source / ".codex").mkdir(exist_ok=True)
    (source / ".codex/config.toml").write_text('# customer config MUST_NOT_COPY\ncwd = "/old/Mini"\n')

    with closing(sqlite3.connect(store.db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        committed = store.create_project("已提交但仍在 WAL")
        writer.execute("UPDATE projects SET name = '未提交' WHERE id = ?", (project_id,))
        assert writer.in_transaction and (source / f"{DATABASE_NAME}-wal").is_file()
        exported = export_vault(source, tmp_path / "export", source)
        writer.rollback()
    store.create_project("导出之后才提交")

    expected = {Path(path) for path in (*PORTABLE_FILES, DATABASE_NAME, MARKER_NAME)}
    assert {p.relative_to(exported) for p in exported.rglob("*") if p.is_file()} == expected
    assert not (exported / ".codex/config.toml").exists()
    assert str(source) not in (exported / MARKER_NAME).read_text()
    assert not any((exported / f"{DATABASE_NAME}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))

    moved = exported.rename(tmp_path / "新位置 % # 空格")
    env = {**os.environ, "VEDA_DATA_DIR": str(source)}
    env.pop("VEDA_VAULT", None)
    result = subprocess.run(
        [sys.executable, str(moved / "veda.py"), "info"], cwd=tmp_path, env=env,
        capture_output=True, text=True, check=True,
    )
    moved_info = vault_info(moved, include_location=True)
    assert json.loads(result.stdout) == {"path": str(moved), **moved_info}
    assert moved_info["vault_id"] == vault_info(source)["vault_id"]
    assert moved_info["vault_location"] != vault_info(source, include_location=True)["vault_location"]
    copy = Store(moved, create=False)
    assert copy.context(project_id) == context
    assert copy.task_snapshot(project_id) == task_snapshot
    meta, content = copy.asset(project_id, old_document["id"])
    assert content == first_bytes and meta["sha256"] == hashlib.sha256(first_bytes).hexdigest()
    assert meta["location"] == "/旧机/采购/报价.xlsx，表一 A9"
    assert copy.asset(project_id, new_document["id"])[1] == b"current\x00bytes"
    assert {p["id"] for p in copy.projects()} == {project_id, committed["id"]}
    copy_project = copy.create_project("只写入新副本")
    assert copy_project["id"] not in {p["id"] for p in store.projects()}


def test_conflicting_bootstrap_rolls_back_without_replacing_files(tmp_path):
    source = Store(tmp_path / "legacy").data_dir
    occupied = source / "README.md"
    occupied.write_bytes(b"user-owned README")
    database = (source / DATABASE_NAME).read_bytes()
    with pytest.raises(FileExistsError, match="README.md"):
        bootstrap_vault(source, PROGRAM_ROOT)
    assert {name.name for name in source.iterdir()} == {DATABASE_NAME, "README.md"}
    assert (source / DATABASE_NAME).read_bytes() == database
    assert occupied.read_bytes() == b"user-owned README"


def test_in_place_program_root_bootstrap_preserves_local_config(tmp_path):
    for path in map(Path, PORTABLE_FILES):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((PROGRAM_ROOT / path).read_bytes())
    config = tmp_path / ".codex/config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text('cwd = "/this/machine/only"\n')
    previous = config.read_text()
    assert bootstrap_vault(tmp_path, tmp_path) == tmp_path
    assert config.read_text() == previous
    assert Store(tmp_path).projects() == []


def test_partial_export_fails_closed_instead_of_opening_legacy(monkeypatch, tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    new_folder = tmp_path / "new export"
    original = veda_vault.backup_database
    env = {**os.environ, "VEDA_DATA_DIR": str(source)}
    env.pop("VEDA_VAULT", None)

    def inspect_before_publication(src, dest, **kwargs):
        original(src, dest, **kwargs)
        with pytest.raises(VaultError, match="仍在初始化或导出"):
            resolve_vault(dest.parent)
        command = subprocess.run(
            [sys.executable, "-B", str(dest.parent / "veda.py"), "info"], env=env,
            capture_output=True, text=True, timeout=5,
        )
        assert command.returncode != 0
        assert "仍在初始化或导出" in command.stderr
        assert not command.stdout

    monkeypatch.setattr(veda_vault, "backup_database", inspect_before_publication)
    export_vault(source, new_folder, PROGRAM_ROOT)
    assert vault_info(new_folder) == vault_info(source)


def test_open_store_does_not_follow_a_retargeted_directory_alias(tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    copy = export_vault(source, tmp_path / "copy", PROGRAM_ROOT)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("creating a directory symlink is unavailable")
    opened = Store(alias, create=False)
    alias.unlink()
    alias.symlink_to(copy, target_is_directory=True)
    opened.create_project("仅写源库")
    assert Store(copy).projects() == []
    assert Store(source).projects()[0]["name"] == "仅写源库"


def test_competing_exports_never_replace_and_corruption_leaves_no_destination(tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    store = Store(source)
    project = store.create_project("证据")
    store.save_asset(project["id"], 1, "proof", "原件.md", b"original", [])
    shared = tmp_path / "export"
    gate = threading.Barrier(2)

    def run_export():
        gate.wait(timeout=5)
        try:
            return export_vault(source, shared, PROGRAM_ROOT)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(run_export) for _ in range(2)]
        assert [task.result() for task in tasks].count(shared.resolve()) == 1
    assert vault_info(shared) == vault_info(source)
    with pytest.raises(FileExistsError):
        export_vault(source, shared, PROGRAM_ROOT)
    with pytest.raises(VaultError, match="分开的文件夹"):
        export_vault(source, source / "nested", PROGRAM_ROOT)
    with pytest.raises(VaultError, match="分开的文件夹"):
        export_vault(source, tmp_path, PROGRAM_ROOT)
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("UPDATE blobs SET content = ?", (b"tampered",))
        conn.commit()
    failure = tmp_path / "new container" / "broken export"
    with pytest.raises(VaultError, match="固定原件校验失败"):
        export_vault(source, failure, PROGRAM_ROOT)
    assert not failure.parent.exists()


def test_streaming_blob_integrity_verifies_multichunk_assets_and_detects_tail_corruption(tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    store = Store(source)
    project = store.create_project("大原件")
    large = (b"veda-block-0123456789abcdef" * 50_000) + b"TAIL"
    assert len(large) > veda_vault._BLOB_VERIFY_CHUNK
    saved = store.save_asset(project["id"], 1, "big", "大型蓝图.pptx", large, [])
    copied = export_vault(source, tmp_path / "exported", PROGRAM_ROOT)
    assert Store(copied, create=False).asset(project["id"], saved["id"])[1] == large

    tampered = large[:-4] + b"XXXX"
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("UPDATE blobs SET content = ? WHERE sha256 = ?", (tampered, saved["sha256"]))
        conn.commit()
    with pytest.raises(VaultError, match="固定原件校验失败"):
        export_vault(source, tmp_path / "corrupted", PROGRAM_ROOT)


def test_browser_ports_isolate_copies_with_the_same_vault_id(monkeypatch, tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    copy = export_vault(source, tmp_path / "copy", PROGRAM_ROOT)
    original_store = Store(source)
    original_store.create_project("原库")
    Store(copy).create_project("副本")
    assert vault_info(copy) == vault_info(source)

    class QuietHandler(veda_app.SheetHandler):
        def log_message(self, fmt, *args):
            pass

    children = []
    launch = subprocess.Popen

    def track_child(*args, **kwargs):
        process = launch(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(veda_app.subprocess, "Popen", track_child)
    monkeypatch.setattr(veda_app.tempfile, "tempdir", str(tmp_path))
    client = build_opener(ProxyHandler({}))
    with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        server.store = original_store
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        with socket.socket() as spare:
            spare.bind(("127.0.0.1", 0))
            second_port = spare.getsockname()[1]
        monkeypatch.setattr(veda_app, "DEFAULT_PORTS", (server.server_port, second_port))
        try:
            source_address = veda_app.start(server.server_port, False, source)
            with pytest.raises(OSError, match="另一份 Veda 库占用"):
                veda_app.start(server.server_port, False, copy)
            copy_address = veda_app.start(None, False, copy)
            assert copy_address != source_address
            assert veda_app.start(None, False, copy) == copy_address
            assert len(children) == 1
            with client.open(source_address + "health", timeout=3) as response:
                first_health = json.load(response)
            with client.open(copy_address + "health", timeout=3) as response:
                second_health = json.load(response)
            assert first_health["vault_id"] == second_health["vault_id"]
            assert first_health["vault_location"] == vault_info(source, include_location=True)["vault_location"]
            assert second_health["vault_location"] == vault_info(copy, include_location=True)["vault_location"]
            assert first_health["vault_location"] != second_health["vault_location"]
            with client.open(copy_address + "api/projects", timeout=3) as response:
                assert [item["name"] for item in json.load(response)["projects"]] == ["副本"]
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
            server.shutdown()
            worker.join()
