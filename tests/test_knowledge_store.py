import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from veda_store import Store, StoreError
from veda_vault import SCHEMA_VERSION


METHOD = {
    "title": "按证据核对拟采用的口径",
    "steps": "定位原始材料中的生效条件。\n逐条比对拟采用的处理方式。",
    "applies_when": "规则需要由业务负责人确认的场景。",
    "recheck": "规则更新或责任方发生变化时，重新核对。",
}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


@pytest.fixture
def source(store):
    project = store.create_project("保密客户甲")
    evidence = store.save_asset(project["id"], 1, "source-evidence", "保密附件.md", "private contents\n财务原件确认行".encode(), [])
    record = store.save_record(project["id"], evidence["version"], "source-record", {
        "title": "客户业务问题 CJ-A179",
        "body": "客户现场讨论原话",
        "scope": "仅甲方第七部门",
        "kind": "adopted",
        "source_type": "original",
        "source": "保密附件 L2",
        "quote": "财务原件确认行",
        "confirmation": "original",
        "source_asset_id": evidence["id"],
    })
    deliverable = store.save_asset(
        project["id"], record["version"], "source-artifact", "保密交付.md", b"internal output", [record["id"]],
    )
    return project, record, evidence, deliverable


def test_existing_database_lists_evidence_and_delivery_without_inventing_methods(store, source):
    project, record, evidence, deliverable = source
    project_id = project["id"]
    checkpoint_only = store.save_asset(
        project_id, deliverable["version"], "unlinked", "交接文件.md", b"handoff only", [],
    )
    checkpoint = store.save_checkpoint(
        project_id, checkpoint_only["version"], "checkpoint", "已交接", "继续复核",
        asset_ids=[checkpoint_only["id"], deliverable["id"]],
    )
    before = store.context(project_id)

    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("DROP TABLE record_methods")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

    reopened = Store(store.data_dir)
    assert reopened.context(project_id) == before
    view = reopened.knowledge(project_id)
    assert view == {
        "project": before["project"],
        "items": [{"record": before["records"][0], "assets": before["assets"][:2],
                   "method": None, "method_current": False}],
    }
    assert view["items"][0]["record"]["id"] == record["id"]
    assert [(asset["id"], asset["sha256"]) for asset in view["items"][0]["assets"]] == [
        (asset["id"], asset["sha256"]) for asset in (evidence, deliverable)
    ]
    task_snapshot = reopened.task_snapshot(project_id)
    assert task_snapshot["project"] == view["project"]
    assert task_snapshot["items"] == view["items"]
    assert task_snapshot["assets"] == before["assets"]
    assert task_snapshot["checkpoint"] == checkpoint
    assert task_snapshot["checkpoint_assets"] == [before["assets"][2], before["assets"][1]]
    assert task_snapshot["checkpoint_records"] == []
    assert [(i["asset_id"], i["record_id"], i["location"]["kind"], i["status"])
            for i in task_snapshot["delivery_impacts"]] == [(deliverable["id"], record["id"], "file", "unchecked")]
    with closing(sqlite3.connect(reopened.db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_method_is_explicit_and_does_not_revise_record_or_stale_delivery(store, source):
    project, record, _, deliverable = source
    project_id = project["id"]
    inputs = (project_id, deliverable["version"], "extract", record["id"], record["revision"])
    for invalid in (
        {**METHOD, "source_asset_id": deliverable["id"]},
        {**METHOD, "steps": ["提取", "复核"]},
        {**METHOD, "recheck": " \n "},
        {key: value for key, value in METHOD.items() if key != "title"},
    ):
        with pytest.raises(StoreError) as rejected:
            store.save_method(*inputs, invalid)
        assert rejected.value.status == 400
    before = store.knowledge(project_id)

    receipt = store.save_method(*inputs, METHOD)
    assert receipt == {"id": record["id"], "version": deliverable["version"] + 1, "record_revision": 1}
    assert store.save_method(*inputs, METHOD) == receipt
    with pytest.raises(StoreError) as changed_payload:
        store.save_method(*inputs, {**METHOD, "title": "另一个方法"})
    assert changed_payload.value.status == 409

    view = store.knowledge(project_id)
    item = view["items"][0]
    assert view["project"]["version"] == receipt["version"]
    assert item["record"] == before["items"][0]["record"]
    assert item["assets"] == before["items"][0]["assets"]
    assert item["method_current"]
    assert item["method"] == {**METHOD, "record_revision": 1, "version": receipt["version"]}
    history = store.context(project_id)["history"]
    assert [event["type"] for event in history].count("record_saved") == 1
    assert [event["type"] for event in history].count("method_saved") == 1
    assert history[-1]["before"] is None
    assert history[-1]["after"] == item["method"]


def test_cross_project_candidate_uses_selected_fields_and_keeps_target_isolated(store, source):
    project, record, evidence, deliverable = source
    target = store.create_project("乙方")
    third = store.create_project("丙方")
    method = store.save_method(project["id"], deliverable["version"], "extract", record["id"], 1, METHOD)
    source_before = store.context(project["id"])
    provenance = {
        "source_project_id": project["id"],
        "source_record_id": record["id"],
        "source_revision": 1,
        "method_version": method["version"],
    }
    task = "核对目标项目的审批口径"
    result = store.reuse_method(target["id"], 1, "reuse", task=task, **provenance)
    context = store.context(target["id"])
    assert context["records"] == [{
        "id": result["id"], "revision": 1,
        "title": METHOD["title"], "body": METHOD["steps"], "scope": METHOD["applies_when"],
        "revisit": METHOD["recheck"], "reason": task,
        "kind": "draft", "source_type": "inferred", "confirmation": "none",
        "source": "", "quote": "", "alternative": "", "counterevidence": "", "source_asset_id": None,
    }]
    assert context["project"]["version"] == result["version"]
    assert context["assets"] == []
    assert context["history"][-1]["type"] == "method_reused"
    assert context["history"][-1]["details"] == provenance
    serialized = json.dumps(context, ensure_ascii=False)
    for private in (
        project["name"], "CJ-A179", record["body"], record["scope"], record["source"], record["quote"],
        evidence["name"], deliverable["name"], evidence["sha256"], deliverable["sha256"],
    ):
        assert private not in serialized
    assert store.context(project["id"]) == source_before
    item = store.knowledge(target["id"])["items"][0]
    assert item["method"] is None
    assert item["assets"] == []

    with pytest.raises(StoreError) as same_project:
        store.reuse_method(project["id"], method["version"], "same", task=task, **provenance)
    assert same_project.value.status == 400
    with pytest.raises(StoreError) as candidate_has_no_method:
        store.reuse_method(third["id"], 1, "re-export", target["id"], result["id"], 1, result["version"], task)
    assert candidate_has_no_method.value.status == 409
    with pytest.raises(StoreError) as wrong_project:
        store.reuse_method(third["id"], 1, "wrong-project", target["id"], record["id"], 1, method["version"], task)
    assert wrong_project.value.status == 404
    assert store.context(third["id"])["records"] == []


def test_revised_replaced_and_withdrawn_methods_reject_new_reuse_and_preserve_original_receipt(store, source):
    project, record, _, deliverable = source
    project_id, record_id = project["id"], record["id"]
    target = store.create_project("目标")
    method = store.save_method(project_id, deliverable["version"], "extract", record_id, 1, METHOD)
    args = (project_id, record_id, 1, method["version"], "核对目标任务")
    reuse = store.reuse_method(target["id"], 1, "first", *args)
    candidate = store.context(target["id"])["records"][0]

    revised = store.save_record(project_id, method["version"], "revise", {
        "id": record_id, "body": "业务口径更新", "confirmation": "none",
    })
    after_revision = store.knowledge(project_id)["items"][0]
    assert not after_revision["method_current"]
    assert after_revision["method"]["record_revision"] == 1
    assert after_revision["assets"][1]["needs_review"]
    for _ in range(2):
        with pytest.raises(StoreError) as stale_reuse:
            store.reuse_method(target["id"], reuse["version"], "stale-revision", *args)
        assert stale_reuse.value.status == 409
    with pytest.raises(StoreError) as stale_method_save:
        store.save_method(project_id, revised["version"], "stale-extract", record_id, 1, METHOD)
    assert stale_method_save.value.status == 409

    reviewed = store.save_method(project_id, revised["version"], "recheck", record_id, 2, METHOD)
    assert store.knowledge(project_id)["items"][0]["method_current"]
    assert store.knowledge(project_id)["items"][0]["assets"][1]["needs_review"]
    reviewed_again = store.save_method(
        project_id, reviewed["version"], "replace", record_id, 2, {**METHOD, "steps": "新版步骤。"},
    )
    with pytest.raises(StoreError) as replaced:
        store.reuse_method(target["id"], reuse["version"], "replacement", project_id, record_id,
                           2, reviewed["version"], "核对目标任务")
    assert replaced.value.status == 409

    withdrawal_inputs = (project_id, reviewed_again["version"], "withdraw", record_id, 2, None)
    withdrawn = store.save_method(*withdrawal_inputs)
    reopened = Store(store.data_dir)
    assert reopened.save_method(*withdrawal_inputs) == withdrawn
    assert reopened.reuse_method(target["id"], 1, "first", *args) == reuse
    item = reopened.knowledge(project_id)["items"][0]
    assert item["method"] is None and not item["method_current"]
    with pytest.raises(StoreError) as gone:
        reopened.reuse_method(target["id"], reuse["version"], "after-withdraw", project_id, record_id,
                              2, reviewed_again["version"], "核对目标任务")
    assert gone.value.status == 409
    restored = reopened.save_method(project_id, withdrawn["version"], "extract-again", record_id, 2, METHOD)
    assert restored["version"] > reviewed_again["version"]
    with pytest.raises(StoreError) as old_version_after_resave:
        reopened.reuse_method(target["id"], reuse["version"], "resaved", project_id, record_id,
                              2, reviewed_again["version"], "核对目标任务")
    assert old_version_after_resave.value.status == 409
    target_context = reopened.context(target["id"])
    assert target_context["records"] == [candidate]
    assert target_context["project"]["version"] == reuse["version"]
    assert [event["request_id"] for event in target_context["history"]].count("stale-revision") == 1
    withdrawal = next(event for event in reopened.context(project_id)["history"] if event["type"] == "method_withdrawn")
    assert withdrawal["before"]["version"] == reviewed_again["version"]
    assert withdrawal["after"] is None


def test_unavailable_source_preserves_candidate_and_lineage(store, source):
    project, record, _, deliverable = source
    project_id, record_id = project["id"], record["id"]
    method = store.save_method(project_id, deliverable["version"], "extract", record_id, 1, METHOD)
    target = store.create_project("目标")
    args = (project_id, record_id, 1, method["version"], "核对目标任务")
    reuse = store.reuse_method(target["id"], 1, "first", *args)
    context = store.context(target["id"])

    # Simulate a source that is no longer present in this isolated ledger.
    with closing(store._connect()) as conn:
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(StoreError) as absent:
        store.reuse_method(target["id"], reuse["version"], "lost-source", *args)
    assert absent.value.status == 404
    assert store.reuse_method(target["id"], 1, "first", *args) == reuse
    assert store.context(target["id"]) == context


def test_concurrent_target_reuse_accepts_one_version_and_replays_each_result(store, source):
    project, record, _, deliverable = source
    method = store.save_method(project["id"], deliverable["version"], "extract", record["id"], 1, METHOD)
    target = store.create_project("目标")
    args = (project["id"], record["id"], 1, method["version"], "核对目标任务")
    stores = (Store(store.data_dir), Store(store.data_dir))
    barrier = Barrier(2)

    def reuse(client, request_id):
        barrier.wait(timeout=5)
        try:
            return client.reuse_method(target["id"], 1, request_id, *args)
        except StoreError as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = {f"reuse-{i}": workers.submit(reuse, client, f"reuse-{i}") for i, client in enumerate(stores)}
        results = {request_id: future.result(timeout=5) for request_id, future in futures.items()}
    winner = next(request_id for request_id, result in results.items() if isinstance(result, dict))
    loser = next(request_id for request_id in results if request_id != winner)
    assert results[loser] == 409
    assert store.reuse_method(target["id"], 1, winner, *args) == results[winner]
    with pytest.raises(StoreError) as replayed_conflict:
        store.reuse_method(target["id"], 1, loser, *args)
    assert replayed_conflict.value.status == 409
    context = store.context(target["id"])
    assert len(context["records"]) == 1
    assert context["project"]["version"] == 2
    assert [event["type"] for event in context["history"]] == [
        "project_created", "method_reused", "method_reuse_conflict_proposal",
    ]
