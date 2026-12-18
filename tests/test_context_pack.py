import io
import json
import re
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest

from test_gateway_auth import bearer, issue
from test_local_app import QuietHandler
from test_prepare_packet import _claim
from test_working_model_foundation import foundation_method
from veda_auth import AuthError, Principal, use_principal
from veda_capture import capture, capture_return, get_event
from veda_core import propose_memory_update, set_policy
from veda_export import RETURN_SECTIONS, export_context_pack
from veda_foundation import save_foundation
from veda_mcp import veda_export_context_pack
from veda_memory import submit_outcome
from veda_packets import prepare_packet
from veda_profiles import decide_profile, propose_profile
from veda_store import Store, StoreError
from veda_workflow import export_handoff_markdown


ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-12-17"
FUTURE = "2027-01-01"
NOTE = "\n".join(f"## {title}\n示例原文第 {n} 段" for n, title in enumerate(RETURN_SECTIONS.values(), 1))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("VEDA_EMBED_MODEL", "off")
    return Store(tmp_path)


def save(store, project_id, key, **data):
    version = store.context(project_id, include_history=False)["project"]["version"]
    return store.save_record(project_id, version, key, data)


def asset(store, project_id, key, name, data, **options):
    version = store.context(project_id, include_history=False)["project"]["version"]
    return store.save_asset(project_id, version, key, name, data, [], **options)


@contextmanager
def api(store):
    with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        server.store = store
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx2.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                yield client
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_handoff_without_checkpoint_keeps_eight_business_records_and_fixed_source(ledger):
    pid = ledger.create_project("匿名机械 SRM", "统一采购系统")["id"]
    for index in range(8):
        save(ledger, pid, str(index), title=f"采购调研判断-{index}", kind="open" if index == 7 else "note",
             body=f"访谈发现-{index}", source="访谈纪要第 1 段")
    asset(ledger, pid, "file", "采购访谈.md", b"Interview source")
    assert ledger.context(pid)["checkpoint"] is None
    content = export_handoff_markdown(ledger, pid, as_of=DAY)
    assert "当前尚无正式停点，以下基于项目当前有效底账导出" in content
    assert content.count("### 采购调研判断-") == 8
    assert "访谈发现-7" in content.split("## 待确认")[1].split("## 判断依据")[0]
    assert "采购访谈.md" in content
    version = ledger.context(pid, False)["project"]["version"]
    ledger.save_checkpoint(pid, version, "empty-checkpoint", "整理原件", "复核待确认项")
    assert export_handoff_markdown(ledger, pid).count("### 采购调研判断-") == 8


def test_business_day_isolates_future_rules_and_working_notes(ledger):
    pid = ledger.create_project("匿名审批费控")["id"]
    first = save(ledger, pid, "before", title="审批门槛", kind="adopted", effective_from=DAY,
                 body="金额 3000", reason="当前制度", alternative="单笔金额上浮", verification_check="边界两例")
    save(ledger, pid, "after", id=first["id"], effective_from=FUTURE, body="金额 5000", reason="未来制度")
    note = save(ledger, pid, "old-note", title="系统现状", kind="note", body="当期基线", effective_from=DAY)
    save(ledger, pid, "future-note", id=note["id"], body="未来基线", effective_from=FUTURE)
    now = export_context_pack(ledger, pid, mode="json_bundle", as_of=DAY)
    current, future, scheduled_note = now["layers"]["L3"]
    assert current["body"] == "金额 3000" and current["status"] == "已采用"
    assert current["alternative"] == "单笔金额上浮" and current["verification_check"] == "边界两例"
    assert future["body"] == "金额 5000" and future["status"].startswith("未来修订")
    assert scheduled_note["body"] == "未来基线" and scheduled_note["status"].startswith("未来修订")
    assert [fact["body"] for fact in now["layers"]["L2"]] == ["当期基线"]
    later = export_context_pack(ledger, pid, mode="json_bundle", as_of=FUTURE)
    assert [rule["body"] for rule in later["layers"]["L3"]] == ["金额 5000"]
    assert [fact["body"] for fact in later["layers"]["L2"]] == ["未来基线"]
    fallback = export_handoff_markdown(ledger, pid, as_of=DAY)
    assert "金额 3000" in fallback and "金额 5000" not in fallback


def test_live_budget_and_priority_keep_high_risk_content_and_strip_technical_tokens(ledger):
    pid = ledger.create_project("匿名资料审查", "基线目标")["id"]
    save(ledger, pid, "first-risk", title="讨论异常收货", kind="open", body="关键红线需核对",
         counterevidence="禁止合并两个角色", revisit="补原件 VEDA_READ_ASSET 和 SHA-256")
    for i in range(10):
        save(ledger, pid, f"second-{i}", title=f"遗留议题 {i}", kind="open", body="待定条目" * 85)
    save(ledger, pid, "fact", title="采购系统基线", kind="note",
         body="veda_read_asset veda_list_projects SHA-256 MCP UUID " + "d" * 64
         + " 12345678-1234-5678-a234-123456789abc source_asset_id " + "a" * 32)
    asset(ledger, pid, "sample", "低优先级固定原件.txt", b"sample")
    tight = export_context_pack(ledger, pid, topic="异常收货", max_chars=690)
    assert tight["char_count"] == len(tight["markdown"]) <= 690
    assert tight["omitted_count"] and f"已省略 {tight['omitted_count']} 条" in tight["markdown"]
    assert "关键红线需核对" in tight["markdown"] and "低优先级固定原件.txt" not in tight["markdown"]
    full = export_context_pack(ledger, pid, max_chars=9980)["markdown"]
    assert re.search(r"mcp|uuid|sha.256|veda[_-]|source_asset_id|[a-f\d]{32}", full, re.I) is None
    assert "本次议题" in tight["markdown"] and "生成 Veda 回流纪要" in full
    assert "禁止合并两个角色" in full
    for size in (512, 513, 600, 1600, 3200):
        result = export_context_pack(ledger, pid, max_chars=size, topic="议" * 500)
        assert result["char_count"] <= size


def test_pack_contract_and_only_confirmed_personal_views(ledger):
    pid = ledger.create_project("匿名审批费控", "核对审批边界")["id"]
    with use_principal(Principal("host", "agent", "admin", frozenset({"*"}))):
        accepted = propose_profile(ledger, "evidence", "先标原文位置", "user_statement", "交付核对")
        propose_profile(ledger, "review", "尚未确认的复核要求", "user_statement", "交付核对")
    decide_profile(ledger, accepted["id"], "confirm")
    method = save_foundation(ledger, foundation_method())
    result = export_context_pack(ledger, pid, mode="json_bundle", as_of=DAY, topic="审批边界",
                                 include_profile=True, include_foundations=True)
    assert result["schema"] == "veda-context-pack-v1"
    assert result["as_of"] == DAY and result["exported_at"]
    assert set(result["layers"]) == {f"L{i}" for i in range(1, 7)}
    assert all(isinstance(layer, list) for layer in result["layers"].values())
    assert [section["key"] for section in result["return_contract"]["sections"]] == list(RETURN_SECTIONS)
    views = result["layers"]["L6"]
    assert any(view["statement"] == "先标原文位置" for view in views)
    assert "尚未确认" not in json.dumps(views, ensure_ascii=False)
    assert {key: method[key] for key in ("title", "statement", "applies_when", "check")} in views
    assert export_context_pack(ledger, pid, mode="json_bundle")["layers"]["L6"] == []
    with use_principal(Principal("scoped", "agent", "read", frozenset({pid}))):
        with pytest.raises(AuthError) as denied:
            export_context_pack(ledger, pid, mode="json_bundle", include_profile=True)
        assert denied.value.status == 403
        assert export_context_pack(ledger, pid, mode="json_bundle", include_foundations=True)["layers"]["L6"] == []


def test_dispute_stale_source_and_unchecked_delivery_stay_in_layer_four(ledger):
    pid = ledger.create_project("复核边界测试")["id"]
    original = asset(ledger, pid, "source", "验收条件.md", "需经过预检".encode())
    delivery = asset(ledger, pid, "delivery", "交付稿.md", "第六页".encode())
    record = save(ledger, pid, "record", title="预检边界", body="需经过预检", kind="adopted",
                  source_asset_id=original["id"], source="L1", quote="需经过预检", sensitivity="confidential",
                  counterevidence="无需预检的历史样例", revisit="复查已归档清单")
    impact = ledger.save_delivery_impact(pid, record["version"], "impact", {
        "asset_id": delivery["id"], "record_id": record["id"], "record_revision": 1,
        "location": {"kind": "page", "value": "6"},
    })
    submit_outcome(ledger, pid, impact["version"], "outcome", "复查出现反例", feedback=[{
        "record_id": record["id"], "record_revision": 1, "verdict": "contradicted", "note": "旧样例未执行预检",
    }])
    asset(ledger, pid, "replacement", "新版验收条件.md", "需经过双人预检".encode(), replaces_asset_id=original["id"])
    set_policy(ledger, pid, allow_external_model=True)
    bundle = export_context_pack(ledger, pid, mode="json_bundle")
    assert bundle["external_model_allowed"] is False
    risk, review = bundle["layers"]["L4"]
    assert "存在冲突" in risk["alert"] and "重新复核" in risk["alert"]
    assert risk["counterevidence"] == "无需预检的历史样例" and risk["revisit"] == "复查已归档清单"
    assert review["title"] == "交付稿.md" and review["location"] == "页码 6" and review["status"] == "未检查"


def test_export_rest_full_pack_and_zip_enforce_project_bounds(ledger):
    pid = ledger.create_project("允许项目")["id"]
    peer = ledger.create_project("隔离项目名称")["id"]
    a = asset(ledger, pid, "allowed", "采购材料.md", "采购材料只属于当前项目".encode())
    asset(ledger, pid, "allowed2", "采购材料.md", "第二个同名固定件".encode())
    asset(ledger, peer, "private", "隔离项目秘密.md", b"PRIVATE_OTHER_PLAN")
    save(ledger, pid, "rule", title="判断", kind="draft", reason="完整理由", alternative="完整排除项",
         counterevidence="完整反证", revisit="具体复看条件")
    reader = bearer(issue(ledger, "Scoped reader", "read", [pid]))
    with api(ledger) as client:
        path = f"/api/projects/{pid}/context-pack"
        denied = f"/api/projects/{peer}/context-pack"
        response = client.post(path, json={"mode":"full_pack"}, headers=reader)
        assert response.status_code == 200 and response.json()["external_model_allowed"] is False
        markdown = response.json()["markdown"]
        assert all(value in markdown for value in ("完整理由", "完整排除项", "完整反证", "具体复看条件", "采购材料只属于当前项目"))
        assert not any(value in markdown for value in (a["id"], "隔离项目", "veda_read_asset"))
        assert client.get(path + "?mode=full_pack&download=md", headers=reader).text == markdown
        data = client.get(path + "?mode=full_pack&format=zip", headers=reader)
        assert data.status_code == 200 and "attachment" in data.headers["Content-Disposition"]
        with zipfile.ZipFile(io.BytesIO(data.content)) as pack:
            assert len(pack.namelist()) == 3
            assert all(".." not in name and not name.startswith("/") for name in pack.namelist())
            assert "PROJECT_MEMORY.md" in pack.namelist()
            assert len([name for name in pack.namelist() if name.endswith("采购材料.md")]) == 2
            joined = b"\n".join(pack.read(name) for name in pack.namelist())
            assert "采购材料只属于当前项目".encode() in joined and b"PRIVATE_OTHER_PLAN" not in joined
        assert client.get(denied + "?download=zip", headers=reader).status_code == 403
        assert client.get(denied + "?download=md", headers=reader).status_code == 403
        assert client.get(path + "?mode=live_brief&download=zip", headers=reader).status_code == 400
        assert client.get(path + "?download=json", headers=reader).json()["schema"] == "veda-context-pack-v1"


def test_return_capture_concurrent_idempotency_and_host_preparation(ledger):
    pid = ledger.create_project("回流项目")["id"]
    peer = ledger.create_project("另一个回流项目")["id"]
    save(ledger, pid, "protected", title="正式台账记录", body="保持原判断", kind="adopted")
    before = ledger.context(pid)
    capture(ledger, source="manual", text=NOTE, idempotency_key="old", project_id=pid)
    with ThreadPoolExecutor(max_workers=5) as workers:
        receipts = list(workers.map(lambda _: capture_return(ledger, pid, text=NOTE, agent_name="gemini-live",
                                                            idempotency_key="retry"), range(10)))
    receipt = receipts[0]
    assert len({row["event_id"] for row in receipts}) == 1
    assert sum(row["created"] for row in receipts) == 1
    assert [part["key"] for part in receipt["sections"]] == list(RETURN_SECTIONS)
    assert receipt["missing_sections"] == []
    event = get_event(ledger, receipt["event_id"])
    assert event["source"] == "external_agent_return" and event["text"] == NOTE and event["status"] == "inbox"
    assert capture_return(ledger, peer, text=NOTE, idempotency_key="retry")["event_id"] != receipt["event_id"]
    with pytest.raises(StoreError) as error:
        capture_return(ledger, pid, text=NOTE + "\n不同内容", agent_name="gemini-live", idempotency_key="retry")
    assert error.value.status == 409
    with ledger._read_transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM core_proposals").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE id=?", ("capture:" + receipt["event_id"],)).fetchone()[0] == 0
    packet = prepare_packet(ledger, **receipt["prepare_packet"])
    assert "示例原文第 1 段" in json.dumps(packet, ensure_ascii=False)
    assert ledger.context(pid) == before
    proposed = propose_memory_update(ledger, pid, request_id="extract-return", source_event_ids=[receipt["event_id"]],
        candidate_plan={"records": [_claim("回流事实待查", "示例原文第 1 段", "L2", source_event_id=receipt["event_id"])]})
    assert proposed["plan"]["records"][0]["evidence_check"]["status"] == "matched"
    assert get_event(ledger, receipt["event_id"])["status"] == "proposed"
    assert ledger.context(pid)["records"] == before["records"]


def test_return_rest_does_not_grant_write_or_foreign_scope(ledger):
    pid = ledger.create_project("回流权限测试")["id"]
    peer = ledger.create_project("不可写入的项目")["id"]
    reader = bearer(issue(ledger, "reader", "read", [pid]))
    writer = bearer(issue(ledger, "writer", "write", [pid]))
    parameters = {"text": "1. **新增客观事实**：只登记原文", "agent_name": "claude", "idempotency_key": "rest"}
    endpoint = f"/api/projects/{pid}/return-capture"
    with api(ledger) as client:
        assert client.post(endpoint, json=parameters, headers=reader).status_code == 403
        assert client.post(f"/api/projects/{peer}/return-capture", json=parameters, headers=writer).status_code == 403
        created = client.post(endpoint, json=parameters, headers=writer)
        assert created.status_code == 201
        assert created.json()["sections"][0]["start_line"] == 1
        assert len(created.json()["missing_sections"]) == 3
        duplicate = client.post(endpoint, json=parameters, headers=writer)
        assert duplicate.status_code == 200 and duplicate.json()["event_id"] == created.json()["event_id"]


def test_export_cli_and_mcp_tool(ledger, monkeypatch, tmp_path):
    pid = ledger.create_project("核对三端", "工具接入")["id"]
    save(ledger, pid, "mcp", title="来源核对", kind="note", body="CLI 与 MCP 读取同一底账")
    monkeypatch.setattr("veda_mcp.Store", lambda: ledger)
    called = veda_export_context_pack(pid, "json_bundle", DAY, "来源核对")
    assert called["layers"]["L2"][0]["body"] == "CLI 与 MCP 读取同一底账"
    target = tmp_path / "bundle.json"
    result = subprocess.run([sys.executable, str(ROOT / "veda.py"), "--vault", str(ledger.vault_path), "export-pack",
                             pid, "--mode", "json_bundle", "--as-of", DAY, "--topic", "来源核对", "--out", str(target)],
                            check=True, capture_output=True, text=True, timeout=15)
    assert not result.stdout
    from_cli = json.loads(target.read_text(encoding="utf8"))
    assert from_cli.pop("exported_at") and called.pop("exported_at")
    assert called == from_cli
