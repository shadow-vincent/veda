from scripts.backup_veda import create_backup, verify_backup
from veda_store import Store
from veda_vault import backup_database


def test_wal_reader_and_online_backup_keep_committed_snapshot(tmp_path):
    store = Store(tmp_path / "live")
    store.create_project("First")
    with store._read_transaction() as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert reader.execute("SELECT count(*) FROM projects").fetchone()[0] == 1
        store.create_project("Second")
        assert reader.execute("SELECT count(*) FROM projects").fetchone()[0] == 1
        receipt = create_backup(store.db_path, tmp_path / "backup", verify=True)
    from pathlib import Path

    backup = Path(receipt["backup"])
    assert backup.stat().st_mode & 0o222 == 0
    assert verify_backup(backup) == receipt["sha256"]
    restored = tmp_path / "restored"
    restored.mkdir()
    backup_database(backup, restored / store.db_path.name)
    assert {project["name"] for project in Store(restored).projects()} == {"First", "Second"}
