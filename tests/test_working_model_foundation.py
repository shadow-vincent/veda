import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from veda_auth import AuthError, Principal, create_token, use_principal
from veda_app import SheetHandler
from veda_foundation import (
    read_foundation_reference, record_foundation, reuse_foundation, review_foundation, save_foundation, search_foundation,
)
from veda_mcp import veda_propose_profile, veda_reuse_foundation, veda_save_foundation, veda_search_foundation
from veda_memory import search
from veda_profiles import decide_profile, propose_profile, save_profile, working_model
from veda_store import Store, StoreError
from veda_tasks import build_task_context


AGENT = Principal("test-host", "agent", "admin", frozenset({"*"}))
ROOT = Path(__file__).resolve().parents[1]


def foundation_method(quote="复核边界算例。", location="L2"):
    return {
        "title": "审批边界对照",
        "statement": "确认金额计算范围和适用日期，再比较边界内外。",
        "applies_when": "变更阈值或审批范围时。",
        "limits": "临时豁免需独立核对。",
        "check": "各取一个边界内外算例。",
        "reference": {"name": "通用工作法.md", "text": "# 复核\n" + quote + "\n",
                      "location": location, "quote": quote},
    }


def test_proposal_review_is_human_only_and_versioned(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名执行演练")
    with use_principal(AGENT):
        first = propose_profile(store, "evidence", "先列固定原件和段落", "user_statement", "用户要求核对原文")
        other = propose_profile(store, "evidence", "提前列固定版本", "working_observation", "交接多次遇到版本差异")
        with pytest.raises(AuthError):
            decide_profile(store, first["id"], "confirm")
        with pytest.raises(AuthError):
            decide_profile(store, first["id"], "discard")
        with pytest.raises(AuthError):
            save_profile(store, "legacy", 0, {"preferences": "越过审核"})
        with pytest.raises(AuthError):
            create_token(store, name="伪装真人", actor_type="human", role="admin", allowed_projects=["*"])
        prefs = build_task_context(store, project["id"], "复核", include_profile=True)
        assert prefs["profile"] == []
        assert "先列固定原件" not in prefs["brief"]
    confirmed = decide_profile(store, first["id"], "confirm")
    assert confirmed["active_version"] == 1
    assert confirmed["decided_by"] == "local_owner"
    assert decide_profile(store, first["id"], "confirm") == confirmed
    with pytest.raises(StoreError, match="已更新"):
        decide_profile(store, other["id"], "confirm")
    assert decide_profile(store, other["id"], "discard")["active_version"] is None
    result = build_task_context(store, project["id"], "复核", include_profile=True)
    assert result["profile"][0]["category"] == "evidence"
    assert "先列固定原件和段落" in result["brief"]
    assert "提前列固定版本" not in result["brief"]
    assert set(row["status"] for row in working_model(store)["proposals"]) == {"confirmed", "discarded"}


@pytest.mark.parametrize("unsafe", [
    "首行\n次行", "首行\r次行", "首行\u2028次行", "A" * 161, "token=abcdefghijklmn",
    "sk-abcdefghijklmno", "密码为 synthetic-pass", "客户联系人：占位名", "费用 9988元",
    "mock@example.test",
])
def test_working_model_filters_both_preference_and_basis(tmp_path, unsafe):
    store = Store(tmp_path)
    with use_principal(AGENT):
        with pytest.raises(StoreError):
            propose_profile(store, "communication", unsafe, "user_correction", "调整表达")
        with pytest.raises(StoreError):
            propose_profile(store, "communication", "分点说明", "user_correction", unsafe * 2)


def test_foundation_is_independent_fixed_and_blocked_on_citation_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("VEDA_EMBED_MODEL", "off")
    store = Store(tmp_path)
    first = store.create_project("演练专有机构甲")
    target = store.create_project("演练专有机构乙")
    store.save_record(first["id"], first["version"], "first", {
        "title": "演练专有机构甲批复", "body": "客户已签认，付款预算 90210 元",
    })
    with pytest.raises(StoreError, match="位置"):
        save_foundation(store, foundation_method(location="L1"))
    for excluded in ("演练专有机构甲", "90210 元", "合同金额：90210", "客户已签认", "示例科技有限公司", "Example Corp"):
        data = foundation_method()
        data["statement"] += excluded
        with pytest.raises(StoreError):
            save_foundation(store, data)
    first_method = save_foundation(store, foundation_method())
    assert search_foundation(store, "审批边界")["methods"] == [first_method]
    origin = first_method["reference"]
    assert origin["sha256"] == hashlib.sha256(foundation_method()["reference"]["text"].encode()).hexdigest()
    page = read_foundation_reference(store, origin["id"], offset=1, limit=1)
    assert page["lines"] == [{"number": 2, "text": "复核边界算例。"}]
    assert page["next_offset"] is None

    receipt = reuse_foundation(store, target["id"], target["version"], "bring", first_method["id"], 1, "复核审批")
    assert reuse_foundation(store, target["id"], target["version"], "bring", first_method["id"], 1, "复核审批") == receipt
    record = store.context(target["id"])["records"][0]
    assert (record["confirmation"], record["kind"], record["source_type"], record["source_asset_id"]) == (
        "none", "draft", "inferred", None,
    )
    assert record["verification_check"] == first_method["check"]
    assert record["counterevidence"] == first_method["limits"]
    exported_fields = json.dumps(record, ensure_ascii=False)
    assert all(item not in exported_fields for item in ("90210", "演练专有机构甲", "客户已签认"))
    replacement = save_foundation(store, foundation_method("复核边界及例外算例。"),
                                  method_id=first_method["id"], expected_version=1)
    assert replacement["reference"]["replaces_id"] == origin["id"]
    assert read_foundation_reference(store, origin["id"], offset=1)["lines"][0]["text"] == "复核边界算例。"
    newest = store.context(target["id"])["records"][0]
    assert newest["evidence_stale"]
    assert newest["foundation_ref"]["current_reference_id"] == replacement["reference"]["id"]
    context = build_task_context(store, target["id"], "审批边界", purpose="pending")
    assert "待复核" in context["brief"]
    assert search(store, "审批边界", target["id"])["results"][0]["record"]["evidence_stale"]
    params = dict(project_id=target["id"], expected_version=receipt["version"], request_id="recheck",
                  method_id=first_method["id"], method_version=2, record_id=record["id"], record_revision=1,
                  check_result="按目标项目规格补查临界和例外，均可继续沿用。")
    with use_principal(AGENT), pytest.raises(AuthError):
        review_foundation(store, **params)
    reviewed = review_foundation(store, **params)
    assert review_foundation(store, **params) == reviewed
    assert reviewed["check_result"] == params["check_result"]
    assert not reviewed["foundation_ref"]["evidence_stale"]
    now = store.context(target["id"])["records"][0]
    assert not now.get("evidence_stale") and now["kind"] == "draft" and now["confirmation"] == "none"
    with store._read_transaction() as conn:
        assert record_foundation(conn, target["id"], record["id"], 1)["evidence_stale"]


def test_cli_and_mcp_adapters_use_requested_vault(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("匿名接手试验")
    monkeypatch.setenv("VEDA_DATA_DIR", str(tmp_path))
    proposal = veda_propose_profile("review", "交付前先按位置抽查", "user_statement", "本人要求核对位置")
    saved = veda_save_foundation(foundation_method())
    assert veda_search_foundation(method_id=saved["id"])["methods"][0]["version"] == 1
    assert veda_reuse_foundation(project["id"], project["version"], "adopt", saved["id"], 1, "核查阈值")["id"]
    base = [sys.executable, str(ROOT / "veda.py"), "--vault", str(tmp_path)]
    env = {**os.environ, "PYTHONUTF8": "1"}
    found = subprocess.run([*base, "foundation", "search", "审批边界"], capture_output=True, env=env, check=True)
    assert json.loads(found.stdout)["methods"][0]["id"] == saved["id"]
    failed = subprocess.run([*base, "working-model", "confirm", proposal["id"]],
                            input="confirm " + proposal["id"][:8], capture_output=True, env=env, text=True)
    assert failed.returncode == 1 and json.loads(failed.stdout)["status"] == 403
    assert [row["status"] for row in working_model(store)["proposals"]] == ["proposed"]


def test_rest_confirmation_requires_a_human_surface(tmp_path):
    store = Store(tmp_path)
    proposed = propose_profile(store, "review", "交付前查证据", "user_statement", "本人明确要求")
    path = ["api", "working-model", "proposals", proposed["id"], "confirm"]
    handler = object.__new__(SheetHandler)
    handler.headers = {}
    with pytest.raises(AuthError):
        handler._dispatch_request(path, urlsplit("/"), store, post=True)
    with pytest.raises(AuthError):
        handler._dispatch_request(["api", "profiles", "legacy"], urlsplit("/"), store, post=True)

    from email.message import Message

    handler.headers = Message()
    for name, value in {
        "Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1", "Content-Type": "application/x-www-form-urlencoded", "Content-Length": "0",
    }.items():
        handler.headers[name] = value
    handler.rfile = io.BytesIO(b"")
    handler._redirect = lambda target: target
    with use_principal(AGENT), pytest.raises(AuthError):
        handler._dispatch_request(path, urlsplit("/"), store, post=True)
    assert handler._dispatch_request(path, urlsplit("/"), store, post=True) == "/?working_model=1"
    assert working_model(store)["proposals"][0]["status"] == "confirmed"
