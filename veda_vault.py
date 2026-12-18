"""Locate, initialize and copy a portable Veda folder."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path


PROGRAM_ROOT = Path(__file__).resolve().parent
DATABASE_NAME = "veda.sqlite3"
MARKER_NAME = "veda-vault.json"
RELEASE_MARKER = "veda-release.json"
FORMAT_VERSION = 1
SCHEMA_VERSION = 6
APP_VERSION = "0.7.1"
PORTABLE_FILES = (
    "veda.py",
    "veda_app.py",
    "veda_auth.py",
    "veda_cli.py",
    "veda_capture.py",
    "veda_capture_routes.py",
    "veda_conversation.py",
    "veda_jobs.py",
    "veda_embeddings.py",
    "veda_memory.py",
    "veda_profiles.py",
    "veda_evidence.py",
    "veda_export.py",
    "veda_packets.py",
    "veda_foundation.py",
    "scripts/com.veda.backup.plist",
    "integrations/macos-capture/README.md",
    "integrations/macos-capture/capture.sh",
    "scripts/__init__.py",
    "scripts/backup_veda.py",
    "integrations/grok-bot/veda-skill.md",
    "web/modules/gateway.js",
    "web/modules/context-pack.js",
    "veda_content.py",
    "veda_core.py",
    "veda_handoff.py",
    "veda_hosts.py",
    "veda_mcp.py",
    "veda_project_export.py",
    "veda_providers.py",
    "veda_release.py",
    "veda_reviews.py",
    "veda_store.py",
    "veda_tasks.py",
    "veda_vault.py",
    "veda_workflow.py",
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "LICENSE",
    "ARCHITECTURE.md",
    "使用手册.md",
    "AGENTS.md",
    "开始使用.md",
    "打开 Veda.command",
    "打开 Veda.sh",
    "打开 Veda.cmd",
    "web/index.html",
    "web/styles.css",
    "web/app.js",
    "web/modules/state.js",
    "web/modules/dom.js",
    "web/modules/records.js",
    "web/modules/assets.js",
    "web/modules/workflows.js",
)
def _build_digest():
    digest = hashlib.sha256()
    for name in PORTABLE_FILES:
        if name.endswith((".py", ".js", ".html", ".css")):
            path = PROGRAM_ROOT / name
            digest.update(name.encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes() if path.is_file() else b"").digest())
    return digest.hexdigest()


# Capture once, before serving requests, so disk edits cannot mask a stale process.
BUILD_DIGEST = _build_digest()
_LEGACY_TABLES = {
    "projects", "blobs", "record_versions", "assets", "checkpoints", "history", "request_log",
}
_IDENTITY_TABLE = "veda_vault_identity"
_INIT_LOCK = ".veda-vault-init"
_SIDECARS = ("-journal", "-wal", "-shm")
_bound_vault = None


class VaultError(OSError):
    """An error that can be shown to a user selecting or copying a library."""


def _expand(value):
    if not os.fspath(value):
        raise VaultError("请指定 Veda 库文件夹。")
    return Path(value).expanduser()


def _absolute(value):
    try:
        return _expand(value).resolve()
    except (RuntimeError, ValueError) as error:
        raise VaultError(f"无法解析 Veda 路径：{value}。") from error


def _present(path):
    return path.exists() or path.is_symlink()


def _sidecars(database):
    return [database.with_name(database.name + suffix) for suffix in _SIDECARS]


def _read_marker(folder):
    marker = folder / MARKER_NAME
    if not _present(marker):
        return None
    if marker.is_symlink() or not marker.is_file():
        raise VaultError(f"Veda 库标记需要是文件夹内的普通文件：{marker}。")
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
        version = info["format_version"]
        identifier = info["vault_id"]
        if type(version) is not int or version != FORMAT_VERSION:
            raise ValueError("unsupported format")
        if str(uuid.UUID(identifier)) != identifier:
            raise ValueError("invalid vault ID")
    except (TypeError, ValueError, AttributeError, KeyError) as error:
        raise VaultError(f"Veda 库标记无效或格式版本暂不支持：{marker}。") from error
    return {"format_version": version, "vault_id": identifier}


def _check_schema(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 1 <= version <= SCHEMA_VERSION:
        raise VaultError("Veda 数据库版本无效或暂不支持。")
    required = _LEGACY_TABLES | {"record_methods"} if version >= 2 else _LEGACY_TABLES
    if version >= 3:
        required |= {"record_scope_decisions", "delivery_impacts", "delivery_review_results", "handoff_runs"}
    if version >= 4:
        required |= {"actors", "api_tokens", "gateway_policy"}
    if version >= 5:
        required |= {"profile_proposals", "foundation_methods", "foundation_references", "foundation_record_refs"}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not required <= tables:
        raise VaultError("Veda 数据库缺少必要的数据表。")


_BLOB_VERIFY_CHUNK = 1024 * 1024


def _blob_sha256(conn, rowid, size):
    if size == 0:
        return hashlib.sha256(b"").hexdigest()
    hasher = hashlib.sha256()
    if hasattr(conn, "blobopen"):
        total = 0
        with conn.blobopen("blobs", "content", rowid, readonly=True) as stream:
            while chunk := stream.read(_BLOB_VERIFY_CHUNK):
                hasher.update(chunk)
                total += len(chunk)
        return hasher.hexdigest() if total == size else None
    row = conn.execute("SELECT content FROM blobs WHERE rowid = ?", (rowid,)).fetchone()
    if row is None or not isinstance(row[0], bytes) or len(row[0]) != size:
        return None
    hasher.update(row[0])
    return hasher.hexdigest()


def _check_integrity(conn):
    _check_schema(conn)
    if conn.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        raise VaultError("Veda 数据库完整性检查失败。")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise VaultError("Veda 数据库包含失效的项目或原件引用。")
    rows = conn.execute(
        "SELECT rowid, sha256, size, typeof(content), length(content) FROM blobs"
    ).fetchall()
    for rowid, fingerprint, size, storage_type, content_size in rows:
        if storage_type != "blob" or content_size != size or _blob_sha256(conn, rowid, size) != fingerprint:
            raise VaultError(f"Veda 数据库中的固定原件校验失败：{fingerprint}。")

    if conn.execute("PRAGMA user_version").fetchone()[0] >= 5:
        for digest, content in conn.execute("SELECT sha256, content FROM foundation_references"):
            if not isinstance(content, bytes) or hashlib.sha256(content).hexdigest() != digest:
                raise VaultError("个人方法库固定原文摘要校验失败。")


def _database_id(conn):
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_IDENTITY_TABLE,),
    ).fetchone()
    if table is None:
        return None
    rows = conn.execute(f"SELECT singleton, vault_id FROM {_IDENTITY_TABLE} LIMIT 2").fetchall()
    try:
        [(singleton, identifier)] = rows
        if singleton == 1 and str(uuid.UUID(identifier)) == identifier:
            return identifier
    except (TypeError, ValueError, AttributeError):
        pass
    raise VaultError("Veda 数据库中的库编号无效。")


def _check_identity(conn, expected):
    if expected is not None and _database_id(conn) != expected:
        raise VaultError("Veda 库标记和数据库的库编号不一致，请用同一副本的标记和数据库恢复。")


def _establish_identity(database):
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            identifier = _database_id(conn)
            if identifier is None:
                identifier = str(uuid.uuid4())
                conn.execute(f"""
                    CREATE TABLE {_IDENTITY_TABLE} (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        vault_id TEXT NOT NULL
                    )
                """)
                conn.execute(f"INSERT INTO {_IDENTITY_TABLE} VALUES (1, ?)", (identifier,))
    except sqlite3.DatabaseError as error:
        raise VaultError(f"无法保存 Veda 数据库的库编号：{database}。") from error
    return {"format_version": FORMAT_VERSION, "vault_id": identifier}


def _open_source(database):
    if database.is_symlink() or not database.is_file():
        raise VaultError(f"未找到可用的 Veda 数据库：{database}。")
    return sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)


def _check_database(database, *, full=False, expected_id=None):
    try:
        with closing(_open_source(database)) as conn:
            conn.execute("BEGIN")
            check = _check_integrity if full else _check_schema
            check(conn)
            _check_identity(conn, expected_id)
    except sqlite3.DatabaseError as error:
        raise VaultError(f"无法读取 Veda 数据库：{database}。") from error


def _resolve_vault(explicit=None, *, allow_explicit_creation=False):
    selected = explicit if explicit is not None else _bound_vault
    if selected is None and _present(PROGRAM_ROOT / RELEASE_MARKER):
        if _read_marker(PROGRAM_ROOT) is None:
            raise VaultError("这是尚未初始化的 Veda 发行目录。请运行启动器或 veda.py launch --init-only。")
        selected = PROGRAM_ROOT
    if selected is None:
        selected = os.environ.get("VEDA_VAULT")
    required = True
    if selected is not None:
        supplied = _expand(selected)
        required = explicit is None or not allow_explicit_creation
    elif _present(PROGRAM_ROOT / MARKER_NAME) or _present(PROGRAM_ROOT / _INIT_LOCK):
        supplied = PROGRAM_ROOT
    elif any(_present(file) for file in (PROGRAM_ROOT / DATABASE_NAME, *_sidecars(PROGRAM_ROOT / DATABASE_NAME))):
        raise VaultError(f"程序旁的 Veda 数据库缺少 {MARKER_NAME}。请恢复原库标记，或用 init 初始化这个目录。")
    else:
        supplied = _expand(os.environ.get("VEDA_DATA_DIR") or "~/veda-data")
        required = False

    folder = _absolute(supplied)
    info = _read_marker(folder)
    if info is None and _present(folder / RELEASE_MARKER):
        raise VaultError("请先在这个发行资料夹运行启动器或 veda.py launch --init-only。")
    if info is None and _present(folder / _INIT_LOCK):
        raise VaultError(f"Veda 库仍在初始化或导出：{folder}。请等待完成。")
    required = required or info is not None
    if required:
        _check_database(folder / DATABASE_NAME, expected_id=info["vault_id"] if info else None)
    return folder, supplied.absolute(), required, info or {"format_version": None, "vault_id": None}


def resolve_vault(explicit=None) -> Path:
    """Select an explicit, local portable, or legacy library in that order."""
    return _resolve_vault(explicit)[0]


def bind_process_vault(explicit):
    """Pin the library selected by a launcher for all MCP requests in this process."""
    global _bound_vault
    _bound_vault = resolve_vault(explicit)


def vault_location_key(folder: Path) -> str:
    """Identify the selected canonical path on this machine."""
    return hashlib.sha256(os.fsencode(os.path.normcase(folder))).hexdigest()


def vault_info(folder=None, *, include_location=False) -> dict:
    """Return lineage, with the location key only when requested by a client."""
    selected, _, _, info = _resolve_vault(folder)
    if include_location:
        info["vault_location"] = vault_location_key(selected)
    return info


def _copy_snapshot(source, destination, expected_id):
    with closing(sqlite3.connect(destination)) as snapshot:
        with closing(_open_source(source)) as live:
            # Pin a committed state, including commits still in the live WAL.
            live.execute("BEGIN")
            _check_schema(live)
            _check_identity(live, expected_id)
            last_progress = time.monotonic()

            def progress(status, _remaining, _total):
                nonlocal last_progress
                if status in (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6)):
                    if time.monotonic() - last_progress > 5:
                        raise VaultError("Veda 数据库暂时繁忙，请稍后重新导出。")
                else:
                    last_progress = time.monotonic()

            live.backup(snapshot, pages=256, progress=progress, sleep=0.05)
        # A portable copy is a single SQLite file even if the source uses WAL.
        if snapshot.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
            raise VaultError("无法把快照保存为单文件 SQLite 数据库。")
        _check_integrity(snapshot)


def backup_database(source: Path, destination: Path, *, expected_id=None) -> None:
    """Create a verified SQLite snapshot at a new filename."""
    sidecars = _sidecars(destination)
    for file in sidecars:
        if _present(file):
            raise FileExistsError(f"目标旁已有 SQLite 临时文件：{file}。")
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.close(fd)
        _copy_snapshot(source, destination, expected_id)
    except BaseException as error:
        for file in [*sidecars, destination]:
            file.unlink(missing_ok=True)
        if isinstance(error, sqlite3.DatabaseError):
            raise VaultError(f"Veda 数据库在线备份失败：{source}。") from error
        raise


def _program_files(program_root):
    files = {}
    for name in PORTABLE_FILES:
        relative = Path(name)
        file = program_root / relative
        if file.is_symlink() or not file.is_file() or file.resolve() != file:
            raise VaultError(f"缺少可搬迁的 Veda 运行文件：{file}。")
        files[relative] = file.read_bytes()
    return files


def _install_program(folder, files, created):
    for relative, content in files.items():
        target = folder / relative
        if target.parent != folder:
            ancestors = []
            current = target.parent
            while current != folder:
                ancestors.append(current)
                current = current.parent
            for directory in reversed(ancestors):
                if not _present(directory):
                    directory.mkdir()
                    created.append(directory)
                if directory.is_symlink() or not directory.is_dir():
                    raise FileExistsError(f"该路径无法安装 Veda 运行文件：{directory}。")
        if _present(target):
            if target.is_symlink() or not target.is_file() or target.read_bytes() != content:
                raise FileExistsError(f"已有内容不同的文件：{target}。")
            continue
        with target.open("xb") as installed:
            created.append(target)
            installed.write(content)
        if relative.suffix in {".command", ".sh"}:
            target.chmod(0o755)


def _write_marker(folder, info, created):
    marker = folder / MARKER_NAME
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    created.append(marker)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(info, output, ensure_ascii=False, indent=2)
        output.write("\n")


def _remove_created(created):
    for path in reversed(created):
        if path.is_dir() and not path.is_symlink():
            try:
                path.rmdir()
            except OSError as error:
                # A concurrent operation may already have used a common parent.
                if error.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT}:
                    raise
        else:
            path.unlink(missing_ok=True)


def _create_folder(folder, *, existing_allowed=False):
    parents = []
    for parent in folder.parents:
        if _present(parent):
            break
        parents.append(parent)
    created = []
    try:
        for directory in [*reversed(parents), folder]:
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                if not directory.is_dir() or (directory == folder and not existing_allowed):
                    raise
            else:
                created.append(directory)
    except BaseException:
        _remove_created(created)
        raise
    return created


def bootstrap_vault(folder, program_root) -> Path:
    """Install the runtime beside a new or existing local Veda database."""
    folder = _absolute(folder)
    program_root = _absolute(program_root)
    if folder == program_root and _present(folder / RELEASE_MARKER):
        return initialize_release_vault(folder)
    files = _program_files(program_root)
    created = _create_folder(folder, existing_allowed=True)
    lock = folder / _INIT_LOCK
    try:
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError as error:
            raise VaultError(f"Veda 库正在初始化，或者初始化占用项仍然存在：{lock}。") from error
        try:
            marker = _read_marker(folder)
            database = folder / DATABASE_NAME
            has_database = _present(database)
            if not has_database and marker is None:
                if any(_present(file) for file in _sidecars(database)):
                    raise VaultError(f"目录仅有 SQLite 临时文件，请先恢复原 Veda 数据库：{folder}。")
                if folder != program_root and any(entry != lock for entry in folder.iterdir()):
                    raise VaultError(f"初始化需要空文件夹或有效的旧 Veda 数据库：{folder}。")

            _install_program(folder, files, created)
            if has_database or marker is not None:
                _check_database(database, full=True, expected_id=marker["vault_id"] if marker else None)
            if not has_database:
                from veda_store import Store

                fd = os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created.extend([database, *_sidecars(database)])
                os.close(fd)
                with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as conn:
                    Store._ensure_schema(conn, database)
                _check_database(database, full=True)
            if marker is None:
                _write_marker(folder, _establish_identity(database), created)
        finally:
            lock.rmdir()
    except BaseException:
        _remove_created(created)
        raise
    return folder


def _publish_first_run_file(source, destination):
    """Publish exclusively. Native Windows rename refuses an existing destination."""
    if os.name == "nt":
        source.rename(destination)
        return
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}:
            raise
        raise VaultError("请将发行包完整解压到支持硬链接的本机磁盘后首次启动。") from error
    source.unlink()


def initialize_release_vault(program_root) -> Path:
    """Publish a fresh, identified database beside the extracted program. Resume an interrupted first run."""
    root = _absolute(program_root)
    release = root / RELEASE_MARKER
    if release.is_symlink() or not release.is_file():
        raise VaultError("未找到 Veda 发行清单。")
    if _read_marker(root):
        return resolve_vault(root)

    stage = root / ".veda-first-run"
    stage.mkdir(exist_ok=True, mode=0o700)
    gate = stage / "lock.sqlite3"
    if stage.is_symlink() or gate.is_symlink():
        raise VaultError("首次启动目录需要位于本资料夹内。")
    database = root / DATABASE_NAME
    with closing(sqlite3.connect(gate, timeout=30)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        if _read_marker(root):
            return resolve_vault(root)
        pending = stage / "ready"
        if _present(pending) and (pending.is_symlink() or not _read_marker(pending)):
            raise VaultError("首次启动的待发布数据不完整，请检查 .veda-first-run/ready。")
        if not _present(pending):
            if any(_present(path) for path in (database, *_sidecars(database))):
                raise VaultError(f"发现已有数据库但缺少 {MARKER_NAME}。请把空白发行包解压到新资料夹，或恢复原库标记。")
            # Only publish a fully checked pair. The ready marker also proves which
            # database belongs here if the process exits between the two renames.
            with tempfile.TemporaryDirectory(dir=stage) as temporary:
                from veda_store import Store

                draft = Path(temporary) / "ready"
                draft_db = draft / DATABASE_NAME
                Store(draft)
                # Publish a single file. Its first operational Store connection
                # enables WAL after the database and marker have been installed.
                with closing(sqlite3.connect(draft_db)) as connection:
                    if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                        raise VaultError("首次启动数据库无法保存为单文件。")
                ready = _establish_identity(draft_db)
                _check_database(draft_db, full=True, expected_id=ready["vault_id"])
                _write_marker(draft, ready, [])
                draft.rename(pending)
        ready = _read_marker(pending)
        if not _present(database):
            prepared = pending / DATABASE_NAME
            _check_database(prepared, expected_id=ready["vault_id"])
            _publish_first_run_file(prepared, database)
        _check_database(database, expected_id=ready["vault_id"])
        _publish_first_run_file(pending / MARKER_NAME, root / MARKER_NAME)
        # A terminated process may have left the second link to the same DB.
        if (pending / DATABASE_NAME).is_file() and (pending / DATABASE_NAME).samefile(database):
            (pending / DATABASE_NAME).unlink()
        pending.rmdir()
    return root


def _is_within(path, folder):
    if path.is_relative_to(folder):
        return True
    # Path comparisons alone miss a different spelling on case-insensitive disks.
    return folder.is_dir() and any(
        parent.is_dir() and parent.samefile(folder) for parent in (path, *path.parents)
    )


def export_vault(source, destination, program_root) -> Path:
    """Write a portable snapshot to a new folder, preserving a marked lineage."""
    source = resolve_vault(source)
    marker = _read_marker(source)

    def write_database(database):
        backup_database(source / DATABASE_NAME, database, expected_id=marker["vault_id"] if marker else None)

    return _export_vault_folder(source, destination, program_root, write_database, marker=marker)


def _export_vault_folder(source, destination, program_root, write_database, *, marker=None) -> Path:
    """Install a portable runtime and publish its marker after the database is ready."""
    input_path = Path(destination).expanduser()
    target = _absolute(destination)
    if _is_within(target, source) or _is_within(source, target):
        raise VaultError("导出需要与源库分开的文件夹。")
    if _present(input_path):
        raise FileExistsError(f"导出目标已经存在：{input_path}。")
    program_root = _absolute(program_root)
    files = _program_files(program_root)

    created = _create_folder(target)
    try:
        lock = target / _INIT_LOCK
        lock.mkdir(mode=0o700)
        created.append(lock)
        _install_program(target, files, created)
        database = target / DATABASE_NAME
        write_database(database)
        created.append(database)
        _write_marker(target, marker or _establish_identity(database), created)
        lock.rmdir()
    except BaseException:
        _remove_created(created)
        raise
    return target
