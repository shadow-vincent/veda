import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from veda_store import Store, StoreError
from veda_tasks import build_task_context
from veda_vault import PROGRAM_ROOT, export_vault


def inline_asset(name="Demo.html", content=b"<main>reviewed scenario</main>", **other):
    return {"role": "continue", "name": name, "content_base64": base64.b64encode(content).decode(), **other}


def test_closeout_keeps_business_and_delivery_checks_visible_in_preview_and_receipt(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名费控")
    project_id = project["id"]
    open_record = store.save_record(project_id, project["version"], "matter", {
        "title": "批量报销上限待确认", "kind": "open", "body": "等待客户财务答复",
    })
    chosen = store.save_asset(project_id, open_record["version"], "chosen", "蓝图.md", b"reviewed", [])
    impact = store.save_delivery_impact(project_id, chosen["version"], "impact", {
        "record_id": open_record["id"], "record_revision": open_record["revision"], "asset_id": chosen["id"],
        "location": {"kind": "page", "value": "第 5 页"},
    })
    reference = store.save_asset(project_id, impact["version"], "reference", "参考.md", b"reference", [])
    formal = store.save_handoff(project_id, reference["version"], "formal", {
        "done": "初稿完成", "pending_items": ["等采购给附表"],
        "assets": [{"role": "continue", "asset_id": chosen["id"]}, {"role": "reference", "asset_id": reference["id"]}],
    })
    legacy = store.save_checkpoint(project_id, formal["version"], "legacy", "日常过渡记录",
                                   "等回复", unchecked="仍要核对税率")
    updated = b"updated blueprint"
    payload = {
        "done": "已改蓝图",
        "assets": [inline_asset("蓝图.md", updated)],
        "workspace_changes": [
            {"name": "蓝图.md", "sha256": hashlib.sha256(updated).hexdigest()},
            {"name": "Demo.html", "sha256": hashlib.sha256(b"new demo").hexdigest()},
            {"name": "参考.md"},
            {"name": "参考.md", "sha256": reference["sha256"]},
        ],
    }
    preview = store.preview_handoff(project_id, legacy["version"], payload)
    assert preview["status"] == "ready" and preview["issues"] == []
    checks = preview["closeout"]
    assert checks["previous_delivery"]["handoff_id"] == formal["id"]
    assert checks["previous_delivery"]["assets"] == [{
        "id": chosen["id"], "name": chosen["name"], "sha256": chosen["sha256"], "created_version": chosen["version"],
    }]
    assert any(item.get("record_id") == open_record["id"] for item in checks["pending_items"])
    assert {item["text"] for item in checks["pending_items"]} >= {"等采购给附表", "仍要核对税率"}
    assert [item["id"] for item in checks["delivery_reviews"]] == [impact["id"]]
    assert [item["status"] for item in checks["workspace_changes"]] == [
        "attached", "possibly_unregistered", "unverified", "registered",
    ]
    message = "\n".join(checks["messages"])
    assert all(term in message for term in ("批量报销上限", "第 5 页", "蓝图.md", "Demo.html"))
    receipt = store.save_handoff(project_id, legacy["version"], "next", payload)
    assert receipt["status"] == "published" and receipt["closeout"] == checks
    replay = store.save_handoff(project_id, legacy["version"], "next")
    assert replay == receipt
    assert store.context(project_id)["records"][0]["kind"] == "open"


def test_publish_exact_versions_and_keep_client_confirmation_and_agent_draft_distinct(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("匿名咨询交付")["id"]
    original = store.save_asset(project_id, 1, "minutes", "客户意见.txt",
                                "一期采用人工复核\n其余场景待定".encode(), [])
    decision = store.save_record(project_id, original["version"], "decision", {
        "title": "处理口径", "body": "评估自动复核", "kind": "trial", "scope": "一期", "reason": "待会审",
    })
    follow_up = store.save_record(project_id, decision["version"], "follow-up", {
        "title": "新场景会计科目", "body": "二期科目待财务书面确认", "kind": "open", "scope": "二期",
    })
    fixed = store.save_asset(project_id, follow_up["version"], "reviewed-blueprint", "蓝图.md", b"reviewed", [])
    later = store.save_asset(project_id, fixed["version"], "discarded-blueprint", "蓝图.md", b"unreviewed", [])
    previous = store.save_checkpoint(project_id, later["version"], "old-checkpoint", "整理会审问题", "等回函",
                                     asset_ids=[fixed["id"]], record_ids=[decision["id"]])
    version = previous["version"]
    handoff = {
        "done": "复核一期蓝图和可运行演示", "next_step": "用固定稿核对二期科目",
        "checked": "核查一期来源", "unchecked": "等待书面答复", "pending_items": ["二期由财务书面确认"],
        "records": [
            {"confirmed_by": "客户财务负责人", "record": {
                "id": decision["id"], "revision": decision["revision"], "body": "一期采用人工复核",
                "kind": "adopted", "scope": "仅一期", "confirmation": "original", "source_type": "original",
                "source_asset_id": original["id"], "source": "客户意见.txt 第 1 行", "quote": "一期采用人工复核",
            }},
            {"mode": "save", "record": {
                "id": follow_up["id"], "body": "初步推测使用过渡科目", "kind": "adopted", "source_type": "inferred",
            }},
        ],
        "assets": [
            {"request_id": "reviewed-blueprint", "role": "continue", "sha256": fixed["sha256"]},
            {"asset_id": original["id"], "role": "reference"},
            inline_asset(record_ids=[decision["id"]], location="待补票场景"),
        ],
    }

    preview = store.preview_handoff(project_id, version, handoff)
    assert preview["status"] == "ready" and preview["checkpoint"] is None
    assert preview["records"][0]["before"]["body"] == "评估自动复核"
    assert preview["records"][0]["after"]["scope"] == "仅一期"
    assert preview["records"][1]["mode"] == "candidate"
    assert preview["assets"][2]["status"] == "planned"
    assert store.context(project_id)["checkpoint"] == previous
    assert store.list_handoffs(project_id) == []

    receipt = store.save_handoff(project_id, version, "handoff-1", handoff)
    assert receipt["status"] == "published" and receipt["version"] == version + 4
    assert receipt["pending_items"] == ["二期由财务书面确认"]
    assert receipt["checkpoint"]["asset_ids"][:2] == [fixed["id"], original["id"]]
    demo = receipt["assets"][2]
    assert store.asset(project_id, demo["id"])[1] == b"<main>reviewed scenario</main>"
    assert demo["sha256"] == hashlib.sha256(b"<main>reviewed scenario</main>").hexdigest()
    assert demo["record_refs"] == [{"id": decision["id"], "revision": 2}]
    draft = receipt["records"][1]["saved_record"]
    assert draft["kind"] == "draft" and draft["confirmation"] == "none" and draft["id"] != follow_up["id"]
    assert receipt["records"][1]["before"]["id"] == follow_up["id"]
    assert set(receipt["checkpoint"]["record_ids"]) == {follow_up["id"], draft["id"], decision["id"]}
    ledger = store.context(project_id)
    assert ledger["checkpoint"] == receipt["checkpoint"]
    current = {record["id"]: record for record in ledger["records"]}
    assert current[follow_up["id"]]["kind"] == "open"
    assert current[follow_up["id"]]["body"] == "二期科目待财务书面确认"
    assert current[draft["id"]]["body"] == "初步推测使用过渡科目"
    assert current[decision["id"]]["confirmation"] == "original"

    reader = Store(tmp_path)
    assert reader.get_handoff(project_id, request_id="handoff-1") == receipt
    assert reader.save_handoff(project_id, version, "handoff-1", handoff) == receipt
    assert reader.save_handoff(project_id, version, "handoff-1") == receipt
    assert reader.list_handoffs(project_id, limit=1)[0]["done"] == handoff["done"]
    assert reader.context(project_id) == ledger
    with pytest.raises(StoreError, match="另一份交接"):
        reader.save_handoff(project_id, version, "handoff-1", {**handoff, "done": "另份计划"})
    brief = build_task_context(reader, project_id, "继续匿名咨询交付")
    assert [(asset["id"], asset["role"]) for asset in brief["delivery_assets"]] == [
        (fixed["id"], "continue"), (demo["id"], "continue"), (original["id"], "reference"),
    ]
    assert later["sha256"] not in brief["brief"]
    assert all(text in brief["brief"] for text in ("二期由财务书面确认", "客户财务负责人", "客户意见.txt 第 1 行"))
    candidate = next(item["record"] for item in brief["items"] if item["record"]["id"] == draft["id"])
    assert candidate["candidate_for"] == {"id": follow_up["id"], "revision": 1}


def test_same_name_is_pending_until_exact_version_is_selected(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("匿名交接")["id"]
    chosen = store.save_asset(project_id, 1, "version-to-continue", "蓝图.md", b"reviewed", [])
    other = store.save_asset(project_id, chosen["version"], "revision-to-omit", "蓝图.md", b"another", [])
    version = other["version"]
    unresolved = {"next_step": "续改蓝图", "assets": [{"name": "蓝图.md", "role": "continue"}]}
    brief = build_task_context(store, project_id, "继续改蓝图")
    assert {source["selection"] for source in brief["sources"]} == {"unresolved"}
    assert brief["delivery_assets"] == []
    assert brief["asset_choices"][0]["candidate_count"] == 2
    assert {asset["id"] for asset in brief["asset_choices"][0]["candidates"]} == {chosen["id"], other["id"]}
    assert brief["pending_items"][0]["source"] == "asset_choice"
    preview = store.preview_handoff(project_id, version, unresolved)
    receipt = store.save_handoff(project_id, version, "choose-version", unresolved)
    assert preview["status"] == receipt["status"] == "pending"
    assert receipt["issues"][0]["code"] == "asset_choice_required"
    assert store.context(project_id)["checkpoint"] is None
    assert store.context(project_id)["project"]["version"] == version

    resolved = {**unresolved, "assets": [{"asset_id": chosen["id"], "role": "continue", "sha256": chosen["sha256"]}]}
    with pytest.raises(StoreError, match="另一份交接"):
        store.save_handoff(project_id, version, "choose-version", resolved)
    store.save_handoff(project_id, version, "version-confirmed", resolved)
    result = build_task_context(store, project_id, "继续改蓝图")
    assert result["asset_choices"] == []
    assert {source["id"]: source["selection"] for source in result["sources"]} == {
        chosen["id"]: "continue", other["id"]: "unselected",
    }
    assert [asset["id"] for asset in result["delivery_assets"]] == [chosen["id"]]
    assert chosen["sha256"] in result["brief"] and other["sha256"] not in result["brief"]


def test_retry_after_lost_asset_and_checkpoint_receipts(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project_id = store.create_project("断点续交")["id"]
    previous = store.save_checkpoint(project_id, 1, "previous", "已做基线", "恢复操作")
    payload = {"done": "核对基线", "next_step": "复查结果", "assets": [inline_asset()],
               "records": [{"record": {"title": "复核草案", "source_type": "inferred"}}]}
    original_asset_save = store.save_asset

    def asset_transport_disconnected(*args, **kwargs):
        original_asset_save(*args, **kwargs)
        raise ConnectionError("connection ended after asset commit")

    monkeypatch.setattr(store, "save_asset", asset_transport_disconnected)
    with pytest.raises(ConnectionError):
        store.save_handoff(project_id, previous["version"], "lost-return", payload)
    reader = Store(tmp_path)
    partial = reader.get_handoff(project_id, request_id="lost-return")
    assert partial["status"] == "in_progress" and partial["checkpoint"] is None
    assert partial["records"][0]["saved_record"]["kind"] == "draft"
    assert partial["assets"][0]["status"] == "registered"
    assert reader.context(project_id)["checkpoint"] == previous

    original_checkpoint_save = reader.save_checkpoint

    def checkpoint_transport_disconnected(*args, **kwargs):
        original_checkpoint_save(*args, **kwargs)
        raise ConnectionError("connection ended after checkpoint commit")

    monkeypatch.setattr(reader, "save_checkpoint", checkpoint_transport_disconnected)
    with pytest.raises(ConnectionError):
        reader.save_handoff(project_id, previous["version"], "lost-return")
    reopened = Store(tmp_path)
    receipt = reopened.save_handoff(project_id, previous["version"], "lost-return")
    assert receipt["status"] == "published" and receipt["id"] == partial["id"]
    assert receipt["assets"][0]["id"] == partial["assets"][0]["id"]
    assert receipt["version"] == previous["version"] + 3
    assert reopened.context(project_id)["checkpoint"] == receipt["checkpoint"]
    events = [event["type"] for event in reopened.context(project_id)["history"]]
    assert events.count("asset_saved") == events.count("record_saved") == 1
    assert events.count("checkpoint_saved") == 2


def test_failed_step_and_staged_original_survive_export(tmp_path, monkeypatch):
    source = tmp_path / "source"
    store = Store(source)
    project_id = store.create_project("恢复实际交付")["id"]
    previous = store.save_checkpoint(project_id, 1, "old", "已核查一版", "继续")
    payload = {"done": "已制作实物", "records": [{"record": {"title": "登记完成材料"}}],
               "assets": [inline_asset(content=b"actual version bytes")]}

    def step_fails(*args, **kwargs):
        raise StoreError("临时原件写入失败", 503)

    monkeypatch.setattr(store, "save_asset", step_fails)
    partial = store.save_handoff(project_id, previous["version"], "finish", payload)
    assert partial["status"] == "pending"
    assert partial["records"][0]["status"] == "saved" and partial["assets"][0]["status"] == "planned"
    assert partial["issues"] == [{"code": "step_failed", "step": "asset", "message": "临时原件写入失败"}]
    assert "content_base64" not in str(partial)
    assert store.context(project_id)["checkpoint"] == previous

    target = export_vault(source, tmp_path / "moved", PROGRAM_ROOT)
    restored = Store(target, create=False)
    assert restored.get_handoff(project_id, request_id="finish") == partial
    saved = restored.save_handoff(project_id, previous["version"], "finish")
    assert saved["status"] == "published" and saved["issues"] == []
    assert restored.asset(project_id, saved["assets"][0]["id"])[1] == b"actual version bytes"
    assert store.context(project_id)["checkpoint"] == previous


def test_interleaved_write_blocks_old_plan_without_rolling_checkpoint_forward(tmp_path, monkeypatch):
    store = Store(tmp_path)
    writer = Store(tmp_path)
    project_id = store.create_project("并发交接")["id"]
    previous = store.save_checkpoint(project_id, 1, "old", "复核仍待处理", "继续")
    payload = {"done": "计划新交接", "records": [{"record": {"title": "工作记录"}}], "assets": [inline_asset()]}
    original_save = store.save_asset

    def write_interleaved_asset(*args, **kwargs):
        writer.save_record(project_id, args[1], "other-session", {"title": "另一会话的较新结论"})
        return original_save(*args, **kwargs)

    monkeypatch.setattr(store, "save_asset", write_interleaved_asset)
    conflicted = store.save_handoff(project_id, previous["version"], "interleaved", payload)
    assert conflicted["status"] == "conflict"
    assert conflicted["records"][0]["status"] == "saved" and conflicted["assets"][0]["status"] == "planned"
    assert any(issue["code"] == "project_version_changed" for issue in conflicted["issues"])
    assert writer.save_handoff(project_id, previous["version"], "interleaved") == conflicted
    assert writer.context(project_id)["checkpoint"] == previous
    stale = writer.save_handoff(project_id, previous["version"], "not-rebased", {"done": "原会话提议"})
    assert stale["status"] == "conflict" and stale["done"] == "原会话提议"
    assert [row["status"] for row in writer.list_handoffs(project_id)] == ["conflict", "conflict"]
    assert writer.context(project_id)["checkpoint"] == previous


def test_old_proposal_survives_a_new_confirmation_under_the_same_record_id(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("确认发生在并发会话")["id"]
    evidence = store.save_asset(project_id, 1, "evidence", "原件.txt", "仅确认一期。".encode(), [])
    old = store.save_record(project_id, evidence["version"], "old-decision", {
        "title": "适用口径", "body": "试行人工复核", "scope": "一期", "kind": "trial",
    })
    current = store.save_record(project_id, old["version"], "signed", {
        "id": old["id"], "confirmation": "original", "source_type": "original", "source_asset_id": evidence["id"],
        "source": "原件第一句", "quote": "仅确认一期。", "kind": "adopted",
    })
    patch = {"id": old["id"], "revision": old["revision"], "scope": "全部阶段", "body": "扩大试行范围"}
    payload = {"done": "提出扩大范围", "records": [{"record": patch}]}
    preview = store.preview_handoff(project_id, old["version"], payload)
    assert preview["status"] == "conflict"
    receipt = store.save_handoff(project_id, old["version"], "old-scenario", payload)
    assert receipt["status"] == "conflict" and receipt["checkpoint"] is None
    assert {issue["code"] for issue in receipt["issues"]} == {"project_version_changed", "record_requires_rebase"}
    assert receipt["records"][0]["submitted_patch"] == patch
    assert receipt["records"][0]["before"]["revision"] == current["revision"]
    assert receipt["records"][0]["saved_record"] is None
    ledger = store.context(project_id)
    assert ledger["records"][0]["scope"] == "一期" and ledger["records"][0]["confirmation"] == "original"


def test_two_agents_repeating_same_request_save_once(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("同一请求并发")["id"]
    gate = Barrier(2)
    payload = {"done": "一起确认上传成功", "assets": [inline_asset()], "records": [
        {"record": {"title": "待核定推断", "source_type": "inferred"}},
    ]}

    def save():
        client = Store(tmp_path)
        gate.wait(timeout=5)
        return client.save_handoff(project_id, 1, "same-request", payload)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [f.result(timeout=10) for f in [executor.submit(save), executor.submit(save)]]
    assert first == second and first["status"] == "published" and first["version"] == 4
    ledger = store.context(project_id)
    assert len(ledger["records"]) == len(ledger["assets"]) == 1
    assert ledger["checkpoint"]["id"] == first["checkpoint"]["id"]


def test_confirmed_scope_cannot_be_inherited_by_inferred_candidate(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("客户范围证据")["id"]
    evidence = store.save_asset(project_id, 1, "evidence", "客户回函.txt", "一期依旧采用人工。".encode(), [])
    original = store.save_record(project_id, evidence["version"], "confirmed", {
        "title": "处理口径", "kind": "adopted", "scope": "一期", "body": "人工处理",
        "confirmation": "original", "source_type": "original", "source_asset_id": evidence["id"],
        "quote": "一期依旧采用人工。", "source": "回函第一句",
        "scope_decisions": {"invoice": {"scope": "一期发票", "body": "人工处理", "kind": "adopted",
                            "confirmation": "original", "source_type": "original", "source_asset_id": evidence["id"],
                            "quote": "一期依旧采用人工。", "source": "回函第一句", "confirmed_by": "客户财务"}},
    })
    payload = {"done": "新增待核定假设", "records": [{"record": {
        "id": original["id"], "scope_decisions": {"invoice": {"source_type": "inferred", "body": "可能改为自动"}},
    }}]}
    assert store.preview_handoff(project_id, original["version"], payload)["records"][0]["mode"] == "candidate"
    saved = store.save_handoff(project_id, original["version"], "scoped-candidate", payload)
    draft = saved["records"][0]["saved_record"]
    assert draft["id"] != original["id"] and draft["confirmation"] == "none"
    invoice = draft["scope_decisions"]["invoice"]
    assert (invoice["kind"], invoice["confirmation"], invoice["confirmed_by"]) == ("draft", "none", "")
    records = {record["id"]: record for record in store.context(project_id)["records"]}
    assert records[original["id"]]["scope_decisions"]["invoice"]["confirmation"] == "original"
    assert records[original["id"]]["scope_decisions"]["invoice"]["body"] == "人工处理"
