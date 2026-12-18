import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from veda_store import Store, StoreError
from veda_vault import PROGRAM_ROOT, SCHEMA_VERSION, VaultError, export_vault


def impact_body(asset, record, kind, value, scope_key=None):
    return {
        "asset_id": asset["id"], "record_id": record["id"], "record_revision": record["revision"],
        "location": {"kind": kind, "value": value}, "scope_key": scope_key,
    }


def review_body(impact, evidence, result="passed"):
    return {
        "impact_id": impact["id"], "record_revision": impact["required_revision"], "result": result,
        "evidence_asset_id": evidence["id"], "evidence_location": "复核截图第二段",
        "conclusion": "逐项检查指定范围", "reviewer": "项目负责人",
    }


@pytest.fixture
def case(tmp_path):
    store = Store(tmp_path / "working-vault")
    project_id = store.create_project("匿名业务交付案例")["id"]
    evidence = store.save_asset(
        project_id, 1, "evidence", "复核会议原件.txt",
        "一期发票场景由财务手工处理。\n二期和余额校准暂未确认。".encode(), [],
    )
    record = store.save_record(project_id, evidence["version"], "decision", {
        "title": "费用处理方式",
        "body": "按分项记录执行",
        "kind": "adopted",
        "scope_decisions": {
            "invoice": {"scope": "发票场景", "body": "可手工处理", "kind": "trial", "reason": "原先仅试行"},
            "balance": {"scope": "余额校准", "body": "须财务回答", "kind": "open"},
        },
    })
    blueprint = store.save_asset(project_id, record["version"], "blueprint", "蓝图.pptx", b"blueprint 1", [record["id"]])
    demo = store.save_asset(project_id, blueprint["version"], "demo", "Demo.html", b"demo 1", [])
    unrelated = store.save_asset(project_id, demo["version"], "unrelated", "范围外.md", b"unrelated", [])
    page = store.save_delivery_impact(project_id, unrelated["version"], "page",
                                      impact_body(blueprint, record, "page", "14", "invoice"))
    section = store.save_delivery_impact(project_id, page["version"], "section",
                                         impact_body(blueprint, record, "section", "5.1", "balance"))
    scene = store.save_delivery_impact(project_id, section["version"], "scene",
                                       impact_body(demo, record, "scene", "发票补录", "invoice"))
    return store, project_id, evidence, record, blueprint, unrelated, page, section, scene


def test_local_revision_preserves_independent_checks_and_pins_new_version(case):
    store, project_id, evidence, original, blueprint, unrelated, page, section, scene = case
    version = scene["version"]
    for check in (page, section, scene):
        passed = store.save_delivery_review(project_id, version, f"pass-{check['id']}", review_body(check, evidence))
        assert passed["asset_id"] == check["asset_id"]
        assert passed["location"] == check["location"]
        version = passed["version"]
    assert store.asset(project_id, blueprint["id"])[0]["needs_review"] is False

    receipt = store.save_record(project_id, version, "invoice-decision", {
        "id": original["id"],
        "scope_decisions": {"invoice": {
            "scope": "一期发票场景", "body": "一期由财务手工处理", "kind": "adopted",
            "confirmation": "original", "source_type": "original", "source_asset_id": evidence["id"],
            "source": "L1", "quote": "一期发票场景由财务手工处理。", "confirmed_by": "财务负责人",
            "reason": "接受已核实意见", "alternative": "二期考虑自动化", "counterevidence": "二期未确认",
        }},
    })
    assert receipt["confirmation"] == "none"
    assert receipt["scope_decisions"]["invoice"]["confirmation"] == "original"
    assert receipt["scope_decisions"]["balance"] == original["scope_decisions"]["balance"]
    assert {row["id"] for row in receipt["affected_impacts"]} == {page["id"], scene["id"]}
    assert store.asset(project_id, blueprint["id"])[0]["needs_review"] is True
    assert store.asset(project_id, unrelated["id"])[0]["needs_review"] is False

    reviews = store.delivery_reviews(project_id)
    current = {row["id"]: row for row in reviews["impacts"]}
    assert set(current) == {page["id"], section["id"], scene["id"]}
    assert current[page["id"]]["record_revision"] == 1
    assert current[page["id"]]["required_revision"] == 2
    assert current[page["id"]]["status"] == current[scene["id"]]["status"] == "unchecked"
    assert current[section["id"]]["status"] == "passed"
    assert current[section["id"]]["required_revision"] == 1
    assert store.task_snapshot(project_id)["delivery_impacts"] == reviews["impacts"]

    revisions = store.record_revisions(project_id, original["id"])["revisions"]
    assert revisions[0]["record"]["scope_decisions"]["invoice"]["reason"] == "原先仅试行"
    assert revisions[0]["is_current"] is False and revisions[1]["is_current"] is True
    assert revisions[1]["changes"] == {}
    assert set(revisions[1]["scope_changes"]) == {"invoice"}
    assert revisions[1]["scope_changes"]["invoice"]["kind"] == {"before": "trial", "after": "adopted"}
    assert revisions[1]["scope_changes"]["invoice"]["confirmation"] == {"before": "none", "after": "original"}

    new = store.save_asset(project_id, receipt["version"], "replacement", "蓝图.pptx", b"blueprint 2", [original["id"]])
    assert new["id"] != blueprint["id"] and new["sha256"] != blueprint["sha256"]
    [file_level] = store.delivery_reviews(project_id, asset_id=new["id"])["impacts"]
    assert file_level["legacy"] and file_level["location"]["kind"] == "file"
    assert file_level["status"] == "unchecked"
    new_page = store.save_delivery_impact(project_id, new["version"], "replacement-page",
                                          impact_body(new, receipt, "page", "14", "invoice"))
    assert new_page["status"] == "unchecked"
    fixed = store.save_delivery_review(project_id, new_page["version"], "pass-replacement",
                                       review_body(new_page, evidence))
    assert store.asset(project_id, new["id"])[0]["needs_review"] is False
    assert store.asset(project_id, blueprint["id"])[0]["needs_review"] is True

    reopened = Store(store.data_dir, create=False)
    meta, data = reopened.asset(project_id, new["id"])
    assert meta["sha256"] == hashlib.sha256(data).hexdigest() == new["sha256"]
    [new_current] = reopened.delivery_reviews(project_id, asset_id=new["id"])["impacts"]
    assert new_current["latest_review"]["id"] == fixed["id"]
    older = reopened.delivery_reviews(project_id, asset_id=blueprint["id"], include_history=True)["impacts"]
    old_current = {row["id"]: row for row in older}
    assert old_current[page["id"]]["status"] == "unchecked"
    assert old_current[page["id"]]["review_history"][0]["result"] == "passed"
    assert old_current[page["id"]]["review_history"][0]["record_revision"] == 1
    assert any(row["legacy"] and row["superseded"] for row in older)


def test_confirmation_changes_require_a_current_claim_and_fixed_project_evidence(case):
    store, project_id, evidence, original, _, _, _, _, scene = case
    with pytest.raises(StoreError, match="推断不能登记为客户确认"):
        store.save_record(project_id, scene["version"], "fabricated", {
            "title": "未核实", "source_type": "inferred", "confirmation": "reported",
        })
    accepted = store.save_record(project_id, scene["version"], "accepted", {
        "id": original["id"], "confirmation": "original", "source_type": "original",
        "source_asset_id": evidence["id"], "source": "L1", "quote": "一期发票场景由财务手工处理。",
    })

    before = store.context(project_id, include_history=False)["records"][0]
    with pytest.raises(StoreError, match="新内容的证据"):
        store.save_record(project_id, accepted["version"], "obsolete-proof", {**before, "scope": "范围扩充到二期"})
    with pytest.raises(StoreError, match="请明确本次 confirmation"):
        store.save_record(project_id, accepted["version"], "released-proof", {
            "id": original["id"], "source": "没有明确确认的新材料",
        })
    foreign_project = store.create_project("其他项目")["id"]
    foreign = store.save_asset(foreign_project, 1, "foreign", "复核.txt", b"unrelated", [])
    with pytest.raises(StoreError, match="不属于当前项目"):
        store.save_record(project_id, accepted["version"], "foreign-proof", {
            "id": original["id"],
            "scope_decisions": {"invoice": {"source_asset_id": foreign["id"]}},
        })
    with pytest.raises(StoreError, match="推断不能登记为客户确认"):
        store.save_record(project_id, accepted["version"], "fabricated-scope", {
            "id": original["id"],
            "scope_decisions": {"invoice": {"confirmation": "reported", "source_type": "inferred",
                                           "confirmed_by": "财务负责人", "quote": "假设", "source": "模型推断"}},
        })
    latest = store.save_record(project_id, accepted["version"], "change-adoption", {
        "id": original["id"], "kind": "trial", "reason": "暂时仅试用",
    })
    assert latest["confirmation"] == "original"
    assert latest["scope_decisions"] == original["scope_decisions"]
    assert latest["version"] == accepted["version"] + 1


def test_legacy_migration_keeps_frozen_versions_and_flags_file_level_check(tmp_path, monkeypatch):
    old = Store(tmp_path)
    project_id = old.create_project("迁移原件")["id"]
    record = old.save_record(project_id, 1, "legacy-record", {"title": "旧规则", "body": "旧依据"})
    asset = old.save_asset(project_id, record["version"], "legacy-asset", "蓝图.pptx", b"legacy", [record["id"]])
    revised = old.save_record(project_id, asset["version"], "revise-legacy", {"id": record["id"], "body": "新依据"})
    prior_context = old.context(project_id)
    with closing(sqlite3.connect(old.db_path)) as conn:
        for table in ("delivery_review_results", "delivery_impacts", "record_scope_decisions", "handoff_runs"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()

    store = Store(tmp_path, create=False)
    assert store.context(project_id) == prior_context
    assert store.asset(project_id, asset["id"])[1] == b"legacy"
    [fallback] = store.delivery_reviews(project_id)["impacts"]
    assert fallback["legacy"] and fallback["status"] == "unchecked"
    assert fallback["location"] == {"kind": "file", "value": ""}
    assert fallback["record_revision"] == record["revision"] and fallback["required_revision"] == revised["revision"]
    with closing(sqlite3.connect(old.db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM delivery_impacts").fetchone() == (1,)
    monkeypatch.setattr(Store, "_SCHEMA_VERSION", 2)
    with pytest.raises(VaultError):
        Store(tmp_path)


def test_exact_check_keeps_status_history_and_rejects_stale_or_foreign_writes(case):
    store, project_id, evidence, record, _, _, page, _, scene = case
    old_attempt = review_body(page, evidence, "needs_changes")
    first = store.save_delivery_review(project_id, scene["version"], "needs-repair", old_attempt)
    assert store.save_delivery_review(project_id, scene["version"], "needs-repair", old_attempt) == first
    with pytest.raises(StoreError) as reused:
        store.save_delivery_review(project_id, scene["version"], "needs-repair",
                                   {**old_attempt, "result": "passed"})
    assert reused.value.status == 409

    repaired = store.save_delivery_review(project_id, first["version"], "repair-now", review_body(page, evidence))
    [current] = [row for row in store.delivery_reviews(project_id, include_history=True)["impacts"]
                 if row["id"] == page["id"]]
    assert current["latest_review"]["id"] == repaired["id"]
    assert [event["result"] for event in current["review_history"]] == ["needs_changes", "passed"]

    other = store.create_project("独立项目")["id"]
    private = store.save_asset(other, 1, "private", "其他原件", b"other", [])
    with pytest.raises(StoreError) as foreign:
        store.save_delivery_review(project_id, repaired["version"], "foreign-check",
                                   review_body(page, private))
    assert foreign.value.status == 404
    with pytest.raises(StoreError) as invalid_location:
        store.save_delivery_impact(
            project_id, repaired["version"], "bad-location",
            {**impact_body(private, record, "page", "14"), "location": {"kind": "page", "value": ""}},
        )
    assert invalid_location.value.status == 400

    revised = store.save_record(project_id, repaired["version"], "changed-invoice", {
        "id": record["id"], "scope_decisions": {"invoice": {"body": "新的发票依据"}},
    })
    with pytest.raises(StoreError, match="判断修订 2") as stale_revision:
        store.save_delivery_review(project_id, revised["version"], "old-assumption", review_body(page, evidence))
    assert stale_revision.value.status == 409
    with pytest.raises(StoreError) as stale_version:
        store.save_delivery_review(project_id, repaired["version"], "old-project", review_body(page, evidence))
    assert stale_version.value.status == 409
    context = store.context(project_id)
    assert context["project"]["version"] == revised["version"]
    assert context["history"][-1]["type"] == "delivery_review_conflict_proposal"
    assert context["history"][-1]["after"]["record_revision"] == record["revision"]


def test_concurrent_writers_single_version_and_retry_return_same_receipt(case):
    store, project_id, evidence, _, _, _, page, _, scene = case
    barrier = Barrier(2)
    review = review_body(page, evidence)

    def write(request_id):
        barrier.wait()
        try:
            return store.save_delivery_review(project_id, scene["version"], request_id, review)
        except StoreError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ("first-review", "concurrent-review")))
    assert outcomes.count(409) == 1
    index = next(index for index, outcome in enumerate(outcomes) if isinstance(outcome, dict))
    request_id = ("first-review", "concurrent-review")[index]
    assert store.save_delivery_review(project_id, scene["version"], request_id, review) == outcomes[index]
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM delivery_review_results").fetchone() == (1,)


def test_portable_copy_retains_old_reviews_and_exact_checkpoint_scope(case, tmp_path):
    store, project_id, evidence, record, blueprint, _, page, _, scene = case
    passed = store.save_delivery_review(project_id, scene["version"], "old-pass", review_body(page, evidence))
    checkpoint = store.save_checkpoint(
        project_id, passed["version"], "fixed", "一次校对完成", "继续补正",
        asset_ids=[blueprint["id"]], record_ids=[record["id"]],
    )
    store.save_record(project_id, checkpoint["version"], "updated-scope", {
        "id": record["id"], "scope_decisions": {"invoice": {"body": "仍待重新确认"}},
    })

    folder = export_vault(store.data_dir, tmp_path / "restored-vault", PROGRAM_ROOT)
    restored = Store(folder, create=False)
    reviews = restored.delivery_reviews(project_id, include_history=True)
    assert reviews == store.delivery_reviews(project_id, include_history=True)
    [reviewed] = [row for row in reviews["impacts"] if row["id"] == page["id"]]
    assert reviewed["status"] == "unchecked"
    assert reviewed["review_history"][0]["id"] == passed["id"]
    assert restored.record_revisions(project_id, record["id"]) == store.record_revisions(project_id, record["id"])
    [at_checkpoint] = restored.task_snapshot(project_id)["checkpoint_records"]
    assert at_checkpoint["revision"] == record["revision"]
    assert at_checkpoint["scope_decisions"] == record["scope_decisions"]
    assert restored.asset(project_id, blueprint["id"]) == store.asset(project_id, blueprint["id"])
