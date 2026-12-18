import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

import veda_project_export
from veda_project_export import diff_vaults, export_project, format_vault_diff, project_export_preview
from veda_store import Store, StoreError
from veda_tasks import build_task_context
from veda_vault import (
    DATABASE_NAME, MARKER_NAME, PORTABLE_FILES, PROGRAM_ROOT, VaultError, bootstrap_vault, export_vault, vault_info,
)


METHOD = {
    "title": "采购证据复核",
    "steps": "核对固定稿，再确认采用条件。",
    "applies_when": "需查证价格变更。",
    "recheck": "有新版时重看原件。",
}


def test_selected_project_portable_copy_preserves_audit_and_excludes_foreign_material(tmp_path):
    source = bootstrap_vault(tmp_path / "发送方", PROGRAM_ROOT)
    store = Store(source, create=False)
    other = store.create_project("FOREIGN-PRIVATE-PROJECT", "FOREIGN-PRIVATE-GOAL")
    other_id = other["id"]
    foreign_bytes = b"FOREIGN-PRIVATE-QUOTE\n" + b"FOREIGN-PRIVATE-BLOB" * 500
    foreign = store.save_asset(other_id, 1, "foreign-proof", "FOREIGN-PRIVATE-ASSET.md", foreign_bytes, [])
    foreign_record = store.save_record(other_id, foreign["version"], "foreign-decision", {
        "title": "FOREIGN-PRIVATE-RECORD", "body": "FOREIGN-PRIVATE-BODY",
        "source_type": "original", "source_asset_id": foreign["id"],
        "source": "FOREIGN-PRIVATE-POSITION L1", "quote": "FOREIGN-PRIVATE-QUOTE",
    })
    method = store.save_method(other_id, foreign_record["version"], "foreign-method", foreign_record["id"], 1, METHOD)
    shared_bytes = b"Same bytes, separately registered in each project."
    store.save_asset(other_id, method["version"], "foreign-shared", "FOREIGN-PRIVATE-SAME-CONTENT.md", shared_bytes, [])

    project = store.create_project("匿名采购", "核对采购交付", request_id="create-selected")
    project_id = project["id"]
    reused = store.reuse_method(
        project_id, 1, "reuse", other_id, foreign_record["id"], 1, method["version"], "复核本项目条件",
    )
    evidence = store.save_asset(project_id, reused["version"], "evidence", "会议.md", b"selected evidence", [])
    first = store.save_record(project_id, evidence["version"], "first-decision", {
        "title": "一期采用条件", "body": "按分项处理", "kind": "adopted",
        "scope_decisions": {
            "invoice": {"scope": "一期发票", "body": "人工检查", "kind": "trial"},
            "balance": {"scope": "金额核对", "body": "等主管回复", "kind": "open"},
        },
    })
    saved_method = store.save_method(
        project_id, first["version"], "selected-method", first["id"], 1, METHOD,
    )
    fixed = store.save_asset(project_id, saved_method["version"], "fixed", "蓝图.md", shared_bytes, [first["id"]])
    impact = store.save_delivery_impact(project_id, fixed["version"], "page", {
        "asset_id": fixed["id"], "record_id": first["id"], "record_revision": 1,
        "location": {"kind": "page", "value": "14"}, "scope_key": "invoice",
    })
    review = {
        "impact_id": impact["id"], "record_revision": 1, "result": "passed",
        "evidence_asset_id": evidence["id"], "evidence_location": "会议.md 第 1 行",
        "conclusion": "已核对一期", "reviewer": "采购负责人",
    }
    checked = store.save_delivery_review(project_id, impact["version"], "first-review", review)
    latest = store.save_record(project_id, checked["version"], "revise", {
        "id": first["id"], "scope_decisions": {"invoice": {
            "body": "核对新版蓝图", "kind": "adopted", "source_type": "original", "confirmation": "original",
            "source_asset_id": evidence["id"], "source": "会议.md 第 1 行",
            "quote": "selected evidence", "confirmed_by": "采购负责人",
        }},
    })
    withdrawn = store.save_method(project_id, latest["version"], "withdraw-selected", first["id"], 2, None)
    new_method = {**METHOD, "recheck": "收到新版蓝图后按第 14 页核对。"}
    saved_again = store.save_method(
        project_id, withdrawn["version"], "method-again", first["id"], 2, new_method,
    )
    stop = store.save_checkpoint(project_id, saved_again["version"], "earlier-stop", "已核对一期", "继续")
    published = store.save_handoff(project_id, stop["version"], "share-handoff", {
        "done": "核对采购交付", "next_step": "按第 14 页继续复查", "unchecked": "未核查新版蓝图",
        "pending_items": ["等采购负责人回复"],
        "assets": [{"asset_id": fixed["id"], "role": "continue"}, {"asset_id": evidence["id"], "role": "reference"}],
        "record_ids": [first["id"]],
    })
    # A stale upload carries a digest and proposal metadata, but grants no
    # access to bytes that happen to exist under that digest in another project.
    with pytest.raises(StoreError) as conflict:
        store.save_asset(project_id, 1, "unrecorded-asset", "未登记.md", foreign_bytes, [])
    assert conflict.value.status == 409

    erased = b"FOREIGN-ERASED-FREELIST" * 500
    erased_digest = hashlib.sha256(erased).hexdigest()
    with closing(store._connect()) as conn:
        conn.execute("PRAGMA secure_delete = OFF")
        conn.execute("INSERT INTO blobs VALUES (?, ?, ?)", (erased_digest, len(erased), erased))
        conn.commit()
        conn.execute("DELETE FROM blobs WHERE sha256 = ?", (erased_digest,))
        conn.commit()
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert b"FOREIGN-ERASED-FREELIST" in store.db_path.read_bytes()
    (source / ".codex").mkdir(exist_ok=True)
    (source / ".codex/config.toml").write_text("# LOCAL-CLIENT-CONFIG\n")
    (source / "未登记正式材料.md").write_text("LOCAL-UNREGISTERED-DOCUMENT")
    (source / "veda-web.log").write_text("LOCAL-LOG")

    context = store.context(project_id)
    reviews = store.delivery_reviews(project_id, include_history=True)
    revisions = store.record_revisions(project_id, first["id"])
    task = "继续核对采购蓝图"
    brief = build_task_context(store, project_id, task)
    preview = project_export_preview(source, project_id)
    assert preview["project"] == context["project"]
    assert preview["counts"] == {
        "assets": 2, "staged_assets": 0, "blobs": 2, "records": 2, "record_revisions": 3, "methods": 1,
        "method_history": 3, "checkpoints": 2, "history": len(context["history"]), "request_receipts": 13,
        "handoffs": 1, "scope_decisions": 4, "delivery_impacts": 2, "review_results": 1,
    }
    assert preview["blob_bytes"] == len(shared_bytes) + len(b"selected evidence")
    assert preview["files"] == [
        {"asset_id": asset["id"], "name": asset["name"], "sha256": asset["sha256"], "size": asset["size"],
         "created_version": asset["created_version"], "staged": False}
        for asset in (evidence, fixed)
    ]
    assert preview["pending"] == {
        "records": 1, "scope_decisions": 1, "delivery_reviews": 1, "handoffs": 0,
        "checkpoint_unchecked": "未核查新版蓝图", "items": ["等采购负责人回复"],
    }
    assert preview["scope"] == {
        "other_projects": False, "worktree_files": False, "cross_project_method_references": 1,
    }

    exported = export_project(source, project_id, tmp_path / "共享", source, expected_snapshot=preview["snapshot"])
    assert {p.relative_to(exported) for p in exported.rglob("*") if p.is_file()} == {
        Path(name) for name in (*PORTABLE_FILES, DATABASE_NAME, MARKER_NAME)
    }
    assert not (exported / ".codex/config.toml").exists()
    for marker in (b"FOREIGN-PRIVATE", b"FOREIGN-ERASED-FREELIST"):
        assert marker not in (exported / DATABASE_NAME).read_bytes()
    with closing(sqlite3.connect(exported / DATABASE_NAME)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {row[0] for row in conn.execute("SELECT sha256 FROM blobs")} == {evidence["sha256"], fixed["sha256"]}

    received = exported.rename(tmp_path / "接收方 % # 空格")
    env = {**os.environ, "VEDA_DATA_DIR": str(source)}
    env.pop("VEDA_VAULT", None)
    info = subprocess.run(
        [sys.executable, "-B", str(received / "veda.py"), "info"],
        cwd=tmp_path, env=env, text=True, capture_output=True, check=True, timeout=15,
    )
    receiver = Store(received, create=False)
    assert json.loads(info.stdout) == {"path": str(received), **vault_info(received, include_location=True)}
    assert vault_info(source)["vault_id"] != vault_info(received)["vault_id"]
    assert receiver.projects() == [{"id": project_id, "name": project["name"], "version": published["version"]}]
    assert receiver.context(project_id) == context
    assert receiver.record_revisions(project_id, first["id"]) == revisions
    assert receiver.delivery_reviews(project_id, include_history=True) == reviews
    assert build_task_context(receiver, project_id, task) == brief
    assert receiver.asset(project_id, fixed["id"])[1] == shared_bytes
    assert receiver.get_handoff(project_id, request_id="share-handoff") == published
    assert receiver.save_handoff(project_id, stop["version"], "share-handoff") == published
    assert receiver.save_delivery_review(project_id, impact["version"], "first-review", review) == checked
    assert receiver.create_project("匿名采购", "核对采购交付", request_id="create-selected") == project
    assert receiver.save_method(
        project_id, withdrawn["version"], "method-again", first["id"], 2, new_method,
    ) == saved_again
    assert receiver.reuse_method(
        project_id, 1, "reuse", other_id, foreign_record["id"], 1, method["version"], "复核本项目条件",
    ) == reused
    with pytest.raises(StoreError) as absent:
        receiver.asset(other_id, foreign["id"])
    assert absent.value.status == 404
    with pytest.raises(StoreError) as replay:
        receiver.save_asset(project_id, 1, "unrecorded-asset", "未登记.md", foreign_bytes, [])
    assert str(replay.value) == str(conflict.value)
    after = receiver.save_delivery_review(
        project_id, published["version"], "recipient-review", {**review, "record_revision": 2},
    )
    assert after["version"] == published["version"] + 1
    assert store.context(project_id) == context
    assert store.delivery_reviews(project_id, include_history=True) == reviews


def test_only_selected_handoff_staged_bytes_survive_and_can_resume(tmp_path, monkeypatch):
    store = Store(tmp_path / "source")
    selected = store.create_project("接续项目")
    other = store.create_project("其他项目")
    project_id = selected["id"]
    old_preview = project_export_preview(store.vault_path, project_id)

    def interrupt(*args, **kwargs):
        raise ConnectionError("交接原件尚未登记")

    def payload(content):
        return {"done": "已制作交付", "next_step": "继续固定稿",
                "assets": [{"role": "continue", "name": "Demo.html", "content_base64": base64.b64encode(content).decode()}]}

    selected_bytes = b"selected staged content"
    other_bytes = b"FOREIGN-STAGED-CONTENT"
    monkeypatch.setattr(store, "save_asset", interrupt)
    for project, data in [(selected, selected_bytes), (other, other_bytes)]:
        with pytest.raises(ConnectionError):
            store.save_handoff(project["id"], 1, "staged-run", payload(data))
    partial = store.get_handoff(project_id, request_id="staged-run")
    assert partial["status"] == "in_progress" and partial["assets"][0]["status"] == "planned"
    preview = project_export_preview(store.vault_path, project_id)
    assert old_preview["project"]["version"] == preview["project"]["version"] == 1
    assert old_preview["snapshot"] != preview["snapshot"]
    assert preview["counts"]["assets"] == 0 and preview["counts"]["staged_assets"] == 1
    assert preview["blob_bytes"] == len(selected_bytes) and preview["pending"]["handoffs"] == 1
    assert preview["files"] == [{
        "asset_id": None, "name": "Demo.html", "sha256": hashlib.sha256(selected_bytes).hexdigest(),
        "size": len(selected_bytes), "created_version": None, "staged": True,
    }]

    target = export_project(store.vault_path, project_id, tmp_path / "target", PROGRAM_ROOT)
    assert other_bytes not in (target / DATABASE_NAME).read_bytes()
    receiver = Store(target, create=False)
    assert receiver.get_handoff(project_id, request_id="staged-run") == partial
    published = receiver.save_handoff(project_id, 1, "staged-run")
    assert published["status"] == "published" and published["id"] == partial["id"]
    assert receiver.asset(project_id, published["assets"][0]["id"])[1] == selected_bytes
    assert receiver.save_handoff(project_id, 1, "staged-run") == published
    assert store.get_handoff(project_id, request_id="staged-run") == partial


def test_preview_lists_distinct_assets_with_same_bytes_and_a_single_entry_after_registration(tmp_path, monkeypatch):
    store = Store(tmp_path / "source")
    project_id = store.create_project("可核对的固定原件")["id"]
    content = b"same immutable file bytes"
    original = store.save_asset(project_id, 1, "original", "原件.md", content, [])
    save_asset = store.save_asset

    def interrupt(project_id, version, request_id, name, *args):
        if name == "待登记.md":
            raise ConnectionError("第二份原件尚未登记")
        return save_asset(project_id, version, request_id, name, *args)

    monkeypatch.setattr(store, "save_asset", interrupt)
    handoff = {"next_step": "核对附件", "assets": [
        {"name": name, "role": "reference", "content_base64": base64.b64encode(content).decode()}
        for name in ("已登记.md", "待登记.md")
    ]}
    with pytest.raises(ConnectionError):
        store.save_handoff(project_id, original["version"], "partial", handoff)
    partial = store.get_handoff(project_id, request_id="partial")
    preview = project_export_preview(store.vault_path, project_id)
    files = preview["files"]
    assert [entry["name"] for entry in files] == ["原件.md", "已登记.md", "待登记.md"]
    assert [entry["asset_id"] for entry in files] == [original["id"], partial["assets"][0]["id"], None]
    assert [entry["staged"] for entry in files] == [False, False, True]
    assert {entry["sha256"] for entry in files} == {original["sha256"]}
    assert {entry["size"] for entry in files} == {len(content)}
    assert preview["counts"]["assets"] == 2 and preview["counts"]["staged_assets"] == 1
    assert preview["counts"]["blobs"] == 1 and preview["blob_bytes"] == len(content)

    published = Store(store.vault_path).save_handoff(project_id, original["version"], "partial")
    after = project_export_preview(store.vault_path, project_id)
    assert published["status"] == "published" and after["snapshot"] != preview["snapshot"]
    assert [entry["name"] for entry in after["files"]] == ["原件.md", "已登记.md", "待登记.md"]
    assert [entry["asset_id"] for entry in after["files"]] == [original["id"], *published["checkpoint"]["asset_ids"]]
    assert not any(entry["staged"] for entry in after["files"])


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_preview_and_export_migrate_selected_metadata_without_modifying_source(tmp_path, version):
    store = Store(tmp_path / "old")
    project = store.create_project("旧工作库")
    store.create_project("其他旧项目")
    project_id = project["id"]
    record = store.save_record(project_id, 1, "r", {"title": "判断"})
    fixed = store.save_asset(project_id, record["version"], "a", "旧固定稿.md", b"legacy", [record["id"]])
    expected_version = fixed["version"]
    if version == 2:
        method = store.save_method(project_id, expected_version, "m", record["id"], 1, METHOD)
        expected_version = method["version"]
    with closing(store._connect()) as conn:
        for table in ("delivery_review_results", "delivery_impacts", "record_scope_decisions", "handoff_runs"):
            conn.execute(f"DROP TABLE {table}")
        if version == 1:
            conn.execute("DROP TABLE record_methods")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    original_database = store.db_path.read_bytes()
    preview = project_export_preview(store.vault_path, project_id)
    assert preview["project"]["version"] == expected_version
    assert preview["counts"]["methods"] == (1 if version == 2 else 0)
    assert preview["counts"]["delivery_impacts"] == preview["pending"]["delivery_reviews"] == 1
    assert preview["files"] == [{
        "asset_id": fixed["id"], "name": fixed["name"], "sha256": fixed["sha256"], "size": fixed["size"],
        "created_version": fixed["created_version"], "staged": False,
    }]
    target = export_project(
        store.vault_path, project_id, tmp_path / "restored", PROGRAM_ROOT, expected_snapshot=preview["snapshot"],
    )
    assert store.db_path.read_bytes() == original_database
    restored = Store(target, create=False)
    assert len(restored.projects()) == 1
    assert restored.asset(project_id, fixed["id"])[1] == b"legacy"
    [impact] = restored.delivery_reviews(project_id)["impacts"]
    assert impact["legacy"] and impact["status"] == "unchecked" and impact["asset_id"] == fixed["id"]
    assert restored.knowledge(project_id)["items"][0]["method_current"] is (version == 2)


def test_preview_is_scoped_and_rejects_conflict_history_written_at_same_version(tmp_path):
    store = Store(tmp_path / "source")
    project_id = store.create_project("项目")["id"]
    record = store.save_record(project_id, 1, "first", {"title": "最新判断"})
    preview = project_export_preview(store.vault_path, project_id)
    store.create_project("其他项目在预览后更新")
    assert project_export_preview(store.vault_path, project_id)["snapshot"] == preview["snapshot"]

    with pytest.raises(StoreError) as conflict:
        store.save_record(project_id, 1, "stale", {"title": "未提交的并发提议"})
    assert conflict.value.status == 409
    latest = project_export_preview(store.vault_path, project_id)
    assert latest["project"]["version"] == record["version"]
    assert latest["snapshot"] != preview["snapshot"]
    target = tmp_path / "new parent" / "project"
    with pytest.raises(StoreError) as stale:
        export_project(store.vault_path, project_id, target, PROGRAM_ROOT, expected_snapshot=preview["snapshot"])
    assert stale.value.status == 409
    assert not target.parent.exists()
    assert export_project(
        store.vault_path, project_id, target, PROGRAM_ROOT, expected_snapshot=latest["snapshot"],
    ) == target


def test_concurrent_commits_do_not_change_the_pinned_export_snapshot(tmp_path, monkeypatch):
    store = Store(tmp_path / "source")
    project_id = store.create_project("项目")["id"]
    with closing(store._connect()) as wal:
        assert wal.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
        before = store.save_asset(project_id, 1, "wal-committed", "WAL-before.md", b"before", [])
        expected = store.context(project_id)
        writer = Store(store.vault_path, create=False)
        real_copy = veda_project_export._copy_database

        def copy_after_commit(*args):
            writer.save_asset(project_id, before["version"], "wal-after", "WAL-after.md", b"after", [])
            return real_copy(*args)

        monkeypatch.setattr(veda_project_export, "_copy_database", copy_after_commit)
        preview = project_export_preview(store.vault_path, project_id)
        target = export_project(
            store.vault_path, project_id, tmp_path / "isolated", PROGRAM_ROOT, expected_snapshot=preview["snapshot"],
        )
    receiver = Store(target, create=False)
    assert receiver.context(project_id) == expected
    assert receiver.asset(project_id, before["id"])[1] == b"before"
    assert [item["name"] for item in store.context(project_id)["assets"]] == ["WAL-before.md", "WAL-after.md"]


def test_preview_detects_a_different_branch_at_the_same_version_and_path(tmp_path):
    source = bootstrap_vault(tmp_path / "source", PROGRAM_ROOT)
    store = Store(source, create=False)
    project_id = store.create_project("项目")["id"]
    backup = export_vault(source, tmp_path / "backup", PROGRAM_ROOT)
    sibling = Store(backup, create=False)
    store.save_asset(project_id, 1, "same-request-id", "原件.md", b"file A", [])
    sibling.save_asset(project_id, 1, "same-request-id", "原件.md", b"file B", [])
    prior = project_export_preview(source, project_id)
    assert prior["project"] == project_export_preview(backup, project_id)["project"]

    sibling.db_path.replace(store.db_path)
    latest = project_export_preview(source, project_id)
    assert latest["counts"] == prior["counts"] and latest["blob_bytes"] == prior["blob_bytes"]
    assert latest["snapshot"] != prior["snapshot"]
    with pytest.raises(StoreError) as stale:
        export_project(source, project_id, tmp_path / "copy", PROGRAM_ROOT, expected_snapshot=prior["snapshot"])
    assert stale.value.status == 409


def test_destination_is_exclusive_and_failures_can_retry(tmp_path):
    store = Store(tmp_path / "source")
    project_id = store.create_project("项目")["id"]
    asset = store.save_asset(project_id, 1, "fixed", "原件.md", b"verified", [])
    target = tmp_path / "export"
    gate = Barrier(2)

    def contender():
        gate.wait(timeout=5)
        try:
            return export_project(store.vault_path, project_id, target, PROGRAM_ROOT)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        workers = [pool.submit(contender) for _ in range(2)]
        assert [worker.result(timeout=10) for worker in workers].count(target) == 1
    with pytest.raises(FileExistsError):
        export_project(store.vault_path, project_id, target, PROGRAM_ROOT)
    with pytest.raises(VaultError, match="分开的文件夹"):
        export_project(store.vault_path, project_id, store.vault_path / "inner", PROGRAM_ROOT)
    with pytest.raises(StoreError) as unknown:
        project_export_preview(store.vault_path, "unknown-project")
    assert unknown.value.status == 404

    with closing(store._connect()) as conn:
        conn.execute("UPDATE blobs SET content = ? WHERE sha256 = ?", (b"tampered", asset["sha256"]))
        conn.commit()
    retry_target = tmp_path / "new parent" / "export"
    with pytest.raises(VaultError, match="固定原件校验失败"):
        export_project(store.vault_path, project_id, retry_target, PROGRAM_ROOT)
    assert not retry_target.parent.exists()
    with closing(store._connect()) as conn:
        conn.execute("UPDATE blobs SET content = ? WHERE sha256 = ?", (b"verified", asset["sha256"]))
        conn.commit()
    assert export_project(store.vault_path, project_id, retry_target, PROGRAM_ROOT) == retry_target


def test_vault_diff_reports_diverged_copies_and_cli_json(tmp_path):
    source = bootstrap_vault(tmp_path / "left", PROGRAM_ROOT)
    left = Store(source, create=False)
    project = left.create_project("共同项目")
    pid = project["id"]
    shared_rec = left.save_record(pid, project["version"], "r1", {"title": "退款口径", "body": "初始方案", "kind": "draft"})
    shared_asset = left.save_asset(pid, shared_rec["version"], "a1", "蓝图.md", b"v1", [shared_rec["id"]])
    impact = left.save_delivery_impact(pid, shared_asset["version"], "imp1", {
        "asset_id": shared_asset["id"], "record_id": shared_rec["id"], "record_revision": 1,
        "location": {"kind": "page", "value": "2"},
    })
    cp = left.save_checkpoint(pid, impact["version"], "cp1", "完成基线", "待两边复核")

    copied = export_vault(source, tmp_path / "right", PROGRAM_ROOT)
    identical = diff_vaults(source, copied)
    assert identical["same_vault_id"] and not identical["has_differences"]
    assert "没有差异" in format_vault_diff(identical)

    # Diverge both copies independently
    left_v = left.save_record(pid, cp["version"], "left-edit", {"id": shared_rec["id"], "body": "左侧改为手工"})["version"]
    left_only_rec = left.save_record(pid, left_v, "left-only", {"title": "左侧新增问题", "kind": "open"})
    left.save_asset(pid, left_only_rec["version"], "left-asset", "左侧纪要.md", b"left notes", [])

    right = Store(copied, create=False)
    right_only_proj = right.create_project("仅右侧项目")
    right_rev = right.save_delivery_review(pid, cp["version"], "right-review", {
        "impact_id": impact["id"], "record_revision": 1, "result": "passed",
        "evidence_asset_id": shared_asset["id"], "evidence_location": "第 1 行",
        "conclusion": "右侧已核查通过", "reviewer": "同行顾问",
    })
    right.save_checkpoint(pid, right_rev["version"], "right-cp", "右侧已核查", "等待合并")

    report = diff_vaults(source, copied)
    assert report["has_differences"] and report["same_vault_id"]
    assert [p["id"] for p in report["right_only_projects"]] == [right_only_proj["id"]]
    shared = report["shared_projects"][0]
    assert not shared["identical"]
    assert [r["id"] for r in shared["records"]["left_only"]] == [left_only_rec["id"]]
    assert shared["records"]["changed"][0]["changed_fields"] == ["body"]
    assert [a["name"] for a in shared["assets"]["left_only"]] == ["左侧纪要.md"]
    assert not shared["checkpoint"]["same"]
    assert shared["delivery_impacts"]["changed"][0]["left_status"] == "unchecked"
    assert shared["delivery_impacts"]["changed"][0]["right_status"] == "passed"

    rendered = format_vault_diff(report)
    for expected in ("同源副本", "仅右侧项目", "左侧新增问题", "左侧纪要.md", "左 unchecked / 右 passed", "等待合并"):
        assert expected in rendered

    cli_json = subprocess.run(
        [sys.executable, "-B", str(source / "veda.py"), "--vault", str(source), "diff", str(copied),
         "--project-id", pid, "--json"],
        cwd=tmp_path, capture_output=True, text=True, check=True, timeout=15,
    )
    parsed = json.loads(cli_json.stdout)
    assert parsed["has_differences"] and parsed["right_only_projects"] == []
    assert [p["id"] for p in parsed["shared_projects"]] == [pid]


def test_v3_columns_default_when_exported_to_current_schema(tmp_path):
    store = Store(tmp_path / "old-schema")
    project_id = store.create_project("实际旧列")["id"]
    record = store.save_record(project_id, 1, "original", {"title": "旧结构判断"})
    with closing(store._connect()) as conn:
        conn.execute("DROP INDEX record_versions_capture")
        for name in ("memory_type", "source_event_id", "sensitivity", "disputed_by", "outcome_refs_json"):
            conn.execute(f"ALTER TABLE record_versions DROP COLUMN {name}")
        conn.execute("ALTER TABLE history DROP COLUMN actor_id")
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    original = store.db_path.read_bytes()
    preview = project_export_preview(store.vault_path, project_id)
    target = export_project(
        store.vault_path, project_id, tmp_path / "restored-schema", PROGRAM_ROOT,
        expected_snapshot=preview["snapshot"],
    )
    assert store.db_path.read_bytes() == original
    with closing(sqlite3.connect(target / DATABASE_NAME)) as conn:
        assert conn.execute("SELECT memory_type, sensitivity FROM record_versions WHERE id = ?", (record["id"],)).fetchone() == (
            "judgment", "internal",
        )
        assert conn.execute("SELECT DISTINCT actor_id FROM history").fetchall() == [("local_owner",)]


def test_export_keeps_scoped_capture_provenance_and_strips_gateway_private_state(tmp_path):
    from veda_auth import Principal, create_token, use_principal
    from veda_capture import capture, get_event, import_commit

    store = Store(tmp_path / "source-captures")
    project_id = store.create_project("选择导出项目")["id"]
    other_id = store.create_project("另一个项目")["id"]
    first = project_export_preview(store.vault_path, project_id)
    capture(store, source="manual", text="UNASSIGNED-PRIVATE-CAPTURE", idempotency_key="unassigned")
    capture(store, source="manual", text="FOREIGN-PRIVATE-CAPTURE", idempotency_key="foreign", project_id=other_id)
    assert project_export_preview(store.vault_path, project_id)["snapshot"] == first["snapshot"]
    token = create_token(store, actor_id="project-writer", actor_type="agent", role="write", allowed_projects=[project_id])
    actor = Principal("project-writer", "agent", "write", frozenset({project_id}), token["id"])
    with use_principal(actor):
        event = capture(store, source="agent", text="SELECTED-CAPTURE", idempotency_key="this-project",
                        sensitivity="confidential", project_id=project_id)
        intermediate = project_export_preview(store.vault_path, project_id)
        assert intermediate["project"]["version"] == first["project"]["version"] == 1
        assert intermediate["snapshot"] != first["snapshot"]
        store.save_record(project_id, 1, "uses-capture", {"title": "有采集出处", "source_event_id": event["event_id"]})
    import_commit(store, b"- Project capture from import", "saved.md", batch_id="private-batch", project_id=project_id)
    before_aliases = project_export_preview(store.vault_path, project_id)
    capture(store, source="grok", text="FOREIGN-PRIVATE-CAPTURE", idempotency_key="foreign-ref",
            project_id=other_id, source_ref="SECRET FOREIGN SOURCE")
    assert project_export_preview(store.vault_path, project_id)["snapshot"] == before_aliases["snapshot"]
    selected_alias = import_commit(store, b"- SELECTED-CAPTURE", "saved.md", batch_id="private-alias-batch",
                                   project_id=project_id, sensitivity="confidential")
    assert selected_alias["duplicate_event_ids"] == [event["event_id"]]
    preview = project_export_preview(store.vault_path, project_id)
    assert preview["snapshot"] != before_aliases["snapshot"]
    assert preview["capture"]["count"] == 2
    assert not preview["capture"]["includes_global"] and not preview["capture"]["includes_other_projects"]
    assert any(row["sensitivity"] == "confidential" for row in preview["capture"]["events"])
    target = export_project(store.vault_path, project_id, tmp_path / "capture-export", PROGRAM_ROOT,
                            expected_snapshot=preview["snapshot"])
    copied = Store(target, create=False)
    selected = get_event(copied, event["event_id"])
    assert selected["text"] == "SELECTED-CAPTURE" and selected["status"] == "inbox"
    assert selected["actor_id"] == "project-writer"
    assert [source["source"] for source in selected["duplicate_sources"]] == ["chatgpt_export"]
    record = copied.context(project_id)["records"][0]
    assert record["source_event_id"] == event["event_id"]
    assert any(item["actor_id"] == "project-writer" for item in copied.context(project_id)["history"])
    with copied._read_transaction() as conn:
        assert conn.execute("SELECT count(*) FROM capture_events").fetchone()[0] == 2
        for table in ("api_tokens", "jobs", "capture_import_batches", "capture_import_events", "capture_import_pages"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT id FROM actors").fetchone()[0] == "local_owner"
    raw = copied.db_path.read_bytes()
    assert b"UNASSIGNED-PRIVATE-CAPTURE" not in raw and b"FOREIGN-PRIVATE-CAPTURE" not in raw
    assert b"SECRET FOREIGN SOURCE" not in raw and b"private-alias-batch" not in raw
    assert hashlib.sha256(token["token"].encode()).hexdigest().encode() not in raw
