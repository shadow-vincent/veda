from pathlib import Path

import pytest

from veda_auth import Principal, use_principal
from veda_memory import search, submit_outcome
from veda_store import Store, StoreError
from veda_tasks import build_task_context


def save_file(store, project_id, name, body, *, replaces=None):
    version = store.context(project_id)["project"]["version"]
    return store.save_asset(
        project_id, version, f"register-{version}", name, body.encode(), [],
        replaces_asset_id=replaces,
    )


def test_replacement_stales_only_evidentiary_dependencies_and_requires_recheck(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.setenv("VEDA_EMBED_URL", "off")
    store = Store(tmp_path)
    project = store.create_project("匿名核验项目")
    project_id = project["id"]
    old = save_file(store, project_id, "规则.md", "标题\n采购必须经过预检。")
    other = save_file(store, project_id, "独立依据.md", "标题\n归档必须检查附件。")
    delivery = save_file(store, project_id, "交付.md", "第一节采购\n第二节归档")
    record = store.save_record(project_id, delivery["version"], "judgment", {
        "title": "采购复核阈值", "body": "已按场景分拆核对", "kind": "adopted",
        "scope_decisions": {
            "procurement": {
                "scope": "采购", "body": "采购必须经过预检。", "kind": "adopted",
                "source_type": "original", "confirmation": "original", "confirmed_by": "复核者",
                "source_asset_id": old["id"], "source": "L2", "quote": "采购必须经过预检。",
                "verification_check": "查看预检记录",
            },
            "archive": {
                "scope": "归档", "body": "归档必须检查附件。", "kind": "adopted",
                "source_type": "original", "confirmation": "original", "confirmed_by": "复核者",
                "source_asset_id": other["id"], "source": "L2", "quote": "归档必须检查附件。",
            },
        },
    })
    method = store.save_method(
        project_id, record["version"], "method", record["id"], 1, {
            "title": "检查单", "steps": "按分项验证依据", "applies_when": "交付前", "recheck": "检查回执",
        },
    )
    version = method["version"]
    for number, scope in enumerate(("procurement", "archive"), 1):
        impact = store.save_delivery_impact(project_id, version, f"impact-{scope}", {
            "asset_id": delivery["id"], "record_id": record["id"], "record_revision": 1,
            "scope_key": scope, "location": {"kind": "section", "value": str(number)},
        })
        review = store.save_delivery_review(project_id, impact["version"], f"review-{scope}", {
            "impact_id": impact["id"], "record_revision": 1, "result": "passed",
            "evidence_asset_id": delivery["id"], "evidence_location": f"L{number}",
            "conclusion": "检查通过", "reviewer": "复核者",
            "verification_check": "按分项核对", "check_result": "原交付已核对",
        })
        assert review["check_result"] == "原交付已核对"
        version = review["version"]

    same_name = save_file(store, project_id, "规则.md", "独立草案")
    assert not store.context(project_id)["records"][0].get("evidence_stale")
    replacement = save_file(
        store, project_id, "规则.md", "标题\n采购必须经过双人预检。", replaces=old["id"],
    )
    context = store.context(project_id, include_business=True)
    current = context["business_records"][0]
    assert current["evidence_stale"]
    assert current["scope_decisions"]["procurement"]["evidence_stale"]
    assert not current["scope_decisions"]["archive"].get("evidence_stale")
    assert current["stale_evidence"] == [{
        "asset_id": old["id"], "replacement_asset_id": replacement["id"], "scope_key": "procurement",
    }]
    assets = {asset["id"]: asset for asset in context["assets"]}
    assert assets[old["id"]]["replaced_by_asset_id"] == replacement["id"]
    assert assets[replacement["id"]]["replaces_asset_id"] == old["id"]
    assert "replaces_asset_id" not in assets[same_name["id"]]
    assert assets[delivery["id"]]["needs_review"]
    assert store.asset(project_id, old["id"])[1] == "标题\n采购必须经过预检。".encode()

    task = build_task_context(store, project_id, "全部待确认", "pending")
    assert task["items"][0]["method"]["evidence_stale"]
    assert "依据原件已更新，待复核" in task["brief"]
    assert any(item.get("scope_key") == "procurement" for item in task["pending_items"])
    result = search(store, "采购复核阈值", project_id)["results"][0]
    assert result["record"]["evidence_stale"]
    assert result["evidence"]["evidence_stale"]
    impacts = {row["scope_key"]: row for row in store.delivery_reviews(project_id, include_history=True)["impacts"]}
    assert impacts["procurement"]["status"] == "unchecked"
    assert impacts["procurement"]["verification_check"] == "查看预检记录"
    assert impacts["procurement"]["review_history"][0]["check_result"] == "原交付已核对"
    assert impacts["archive"]["status"] == "passed"

    refreshed_scope = {
        "source_asset_id": replacement["id"], "source": "L2", "quote": "采购必须经过双人预检。",
        "body": "采购必须经过双人预检。", "confirmation": "original", "confirmed_by": "复核者",
    }
    recheck = {"id": record["id"], "scope_decisions": {"procurement": refreshed_scope}}
    agent = Principal("consulting_agent", "agent", "write", frozenset({project_id}))
    with use_principal(agent), pytest.raises(StoreError, match="人工复核"):
        store.save_record(project_id, replacement["version"], "agent-recheck", recheck)
    wrong_scope = {**refreshed_scope, "source": "L1"}
    with pytest.raises(StoreError, match="没有匹配引文"):
        store.save_record(project_id, replacement["version"], "wrong-recheck", {
            "id": record["id"], "scope_decisions": {"procurement": wrong_scope},
        })
    saved = store.save_record(project_id, replacement["version"], "human-recheck", recheck)
    assert saved["revision"] == 2
    assert not store.context(project_id)["records"][0].get("evidence_stale")
    impacts = {row["scope_key"]: row for row in store.delivery_reviews(project_id)["impacts"]}
    assert impacts["procurement"]["required_revision"] == 2
    assert "evidence_stale" not in impacts["procurement"]
    assert impacts["archive"]["status"] == "passed"


def test_verification_check_is_kept_with_record_and_each_outcome(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("校验闭环")
    project_id = project["id"]
    record = store.save_record(project_id, project["version"], "save", {
        "title": "费用结果", "kind": "adopted",
        "verification_check": "复算附表三处边界值", "check_result": "两处吻合，第三处待查",
    })
    assert store.context(project_id)["records"][0]["check_result"] == "两处吻合，第三处待查"
    receipt = submit_outcome(
        store, project_id, record["version"], "feedback", "核对边界",
        feedback=[{
            "record_id": record["id"], "record_revision": 1, "verdict": "validated", "note": "第三处已复算",
            "verification_check": "复算第三处", "check_result": "三处全部吻合",
        }],
        verification_check="逐条复核", check_result="通过",
    )
    assert receipt["verification_check"] == "逐条复核"
    assert receipt["feedback"][0]["check_result"] == "三处全部吻合"
    current = store.context(project_id)["records"][0]
    assert current["verification_check"] == "复算附表三处边界值"
    assert current["outcome_refs"][0]["verification_check"] == "复算第三处"
    brief = build_task_context(store, project_id, "费用结果", "delivery")
    assert "验证检查" in brief["brief"]
