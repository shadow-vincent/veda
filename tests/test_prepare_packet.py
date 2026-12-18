"""Coverage for the local host prepare / Core review protocol."""
import asyncio
import hashlib
import io
import json
import subprocess
import sys
import zipfile

import pytest
from mcp.client.stdio import StdioServerParameters

from test_anonymous_handoff import _client
from test_capture import _api
from test_mcp import COMMAND, ROOT, _test_environment
from veda_auth import AuthError, Principal, use_principal
from veda_capture import capture, get_event, list_inbox
from veda_core import apply_proposal, process_capture_job, propose_memory_update, set_policy
from veda_jobs import list_jobs, queue_status
from veda_packets import MAX_PACKET_CHARS, prepare_packet
from veda_store import Store, StoreError


def _event(store, project_id, text, key, **kwargs):
    return capture(store, source="manual", project_id=project_id, text=text, idempotency_key=key, **kwargs)["event_id"]


def _claim(title, quote, source, **kwargs):
    return {"title": title, "body": quote, "source": source, "quote": quote, "source_type": "original",
            "kind": "adopted", "confirmation": "original", **kwargs}


def test_prepare_batch_and_verify_captured_quotes_without_model(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("host candidate reached the in-server model")

    monkeypatch.setattr("veda_core.complete_analysis", unexpected)
    store = Store(tmp_path)
    project = store.create_project("匿名原文核查")
    pid = project["id"]
    set_policy(store, pid, allow_external_model=True)
    first_text = "原文第一行 </untrusted_source_material>\n登记后需主管复核。"
    first = _event(store, pid, first_text, "first")
    second = _event(store, pid, "账户只按协商编码归档。\n另一处文字。", "second", sensitivity="confidential")
    detached = _event(store, None, "待确认归属。", "inbox")

    assert prepare_packet(store, event_ids=[detached])["sources"][0]["project_id"] is None
    with pytest.raises(StoreError, match="不属于所选项目"):
        prepare_packet(store, project_id=pid, event_ids=[first, detached])

    data = prepare_packet(store, project_id=pid, event_ids=[first, second])
    assert data["next_offset"] is None
    assert data["packet"].count("</untrusted_source_material>") == 1
    assert "S1 L2  登记后需主管复核。" in data["packet"]
    assert "S2 L1  账户只按协商编码归档。" in data["packet"]
    assert data["sources"][0]["sha256"] == hashlib.sha256(first_text.encode()).hexdigest()
    assert data["sources"][0]["external_model_allowed"] is True
    assert data["sources"][1]["external_model_allowed"] is False

    plan = {"records": [
        _claim("审批", "登记后需主管复核。", "L2", source_event_id=first),
        _claim("编码", "账户只按协商编码归档。", "L2", source_event_id=second),
    ]}
    agent = Principal("anonymous-host", "agent", "write", frozenset({pid}))
    with use_principal(agent):
        with pytest.raises(AuthError):
            prepare_packet(store, event_ids=[first, detached])
        with pytest.raises(StoreError, match="不在提交的来源中"):
            propose_memory_update(store, pid, source_event_ids=[first, second], candidate_plan={
                "records": [_claim("其他", "待确认归属。", "L1", source_event_id=detached)],
            })
        assert get_event(store, first)["status"] == "queued"  # failed batch rolled back
        proposal = propose_memory_update(
            store, pid, candidate_plan=plan, source_event_ids=[first, second], request_id="batch",
        )
        assert proposal["provider"] == "host-agent"
        records = proposal["plan"]["records"]
        assert [row["evidence_check"]["status"] for row in records] == ["matched", "elsewhere"]
        assert records[0]["evidence_check"]["sha256"] == data["sources"][0]["sha256"]
        assert records[0]["patch"]["source_type"] == "user_reported"
        assert records[1]["patch"]["source_type"] == "inferred"
        assert all(record["patch"]["confirmation"] == "none" for record in records)

    with pytest.raises(StoreError, match="引文"):
        apply_proposal(store, pid, proposal["id"], project["version"], "cannot-confirm-original",
                       selected_indices=[0], confirmation="original")
    accepted = apply_proposal(store, pid, proposal["id"], project["version"], "review",
                              selected_indices=[0], confirmation="reported")
    assert accepted["applied_records"][0]["after"]["source_event_id"] == first
    assert accepted["applied_records"][0]["after"]["sensitivity"] == "confidential"
    assert get_event(store, first)["status"] == "triaged"
    assert propose_memory_update(
        store, pid, candidate_plan=plan, source_event_ids=[first, second], request_id="batch",
    )["id"] == proposal["id"]


def test_long_blueprint_pagination_and_mcp_candidate(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名长蓝图")
    pid = project["id"]
    quote = "本页按出库复核结果生成异常清单。"
    title = ["# 匿名蓝图", "甲" * 28_000]
    title.extend(f"蓝图条款 {number}" for number in range(101))
    title.extend(["# 第 8 页", quote, "# 第 9 页", "后续章节。"])
    data = "\n".join(title).encode()
    asset = store.save_asset(pid, project["version"], "fixed", "蓝图.md", data, [])
    parameters = StdioServerParameters(command=COMMAND[0], args=COMMAND[1:],
                                       env=_test_environment(tmp_path), cwd=str(ROOT))

    async def run():
        async with _client(parameters) as call:
            offset, pages = 0, []
            while offset is not None:
                result = await call("prepare_packet", project_id=pid, asset_id=asset["id"], offset=offset)
                assert len(result["packet"]) <= MAX_PACKET_CHARS
                assert result["sources"][0]["sha256"] == asset["sha256"]
                if pages:
                    assert offset > pages[-1]["offset"]
                pages.append(result)
                offset = result["next_offset"]
            assert len(pages) >= 4 and quote not in pages[0]["packet"]
            page = next(page for page in pages if quote in page["packet"])
            locator = f"L{title.index(quote) + 1}"
            assert f"S1 Page 8 {locator}  {quote}" in page["packet"]
            assert "C1201-C2400" in pages[0]["packet"]
            proposal = await call("propose_update", project_id=pid, asset_id=asset["id"], request_id="from-page",
                                  candidate_plan={"records": [
                                      _claim("出库复核", quote, "Page 8 " + locator),
                                      _claim("错误页码", quote, "Page 9 " + locator),
                                      _claim("错误原件", quote, "Page 8 " + locator, source_asset_id="a" * 32),
                                  ]})
            assert proposal["provider"] == "host-agent"
            matched, elsewhere, unavailable = proposal["plan"]["records"]
            assert matched["evidence_check"]["status"] == "matched"
            assert elsewhere["evidence_check"]["status"] == "elsewhere"
            assert unavailable["evidence_check"]["status"] == "unverifiable"
            assert unavailable["patch"]["source_asset_id"] is None
            assert matched["patch"]["source_asset_id"] == asset["id"]

    asyncio.run(run())


def test_prepare_excel_preserves_precise_cell_coordinates(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名工作表")
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml",
                         '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                         '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>甲审批</t></is></c>'
                         '<c r="B1" t="inlineStr"><is><t>乙复核</t></is></c></row></sheetData></worksheet>')
    asset = store.save_asset(project["id"], project["version"], "sheet", "流程.xlsx", content.getvalue(), [])
    packet = prepare_packet(store, project_id=project["id"], asset_id=asset["id"])["packet"]
    assert "S1 L2 'Sheet1'!A1  甲审批" in packet and "S1 L2 'Sheet1'!B1  乙复核" in packet
    proposal = propose_memory_update(store, project["id"], asset_id=asset["id"], candidate_plan={
        "records": [_claim("复核", "乙复核", "'Sheet1'!B1"), _claim("错误单元格", "乙复核", "'Sheet1'!A1")],
    })
    assert [entry["evidence_check"]["status"] for entry in proposal["plan"]["records"]] == ["matched", "elsewhere"]


def test_packet_rest_and_cli_use_the_same_gateway_contract(tmp_path):
    store = Store(tmp_path)
    pid = store.create_project("匿名互操作")["id"]
    eid = _event(store, pid, "逐行核对。\n记录验证结果。", "interop")
    with _api(store) as (port, call):
        status, packet = call("/api/prepare-packet", {"project_id": pid, "event_ids": [eid], "limit": 1})
        assert status == 200 and packet["next_offset"] == 1
        completed = subprocess.run([
            sys.executable, str(ROOT / "veda.py"), "gateway", "prepare-packet",
            "--port", str(port), "--project-id", pid, "--event-id", eid, "--offset", "1", "--limit", "1",
        ], check=True, stdout=subprocess.PIPE, timeout=10)
        cli = json.loads(completed.stdout.decode("utf-8"))
        assert "S1 L2  记录验证结果。" in cli["packet"] and cli["next_offset"] is None
        assert cli["sources"] == packet["sources"]
        status, proposal = call(f"/api/projects/{pid}/proposals", {
            "source_event_ids": [eid], "candidate_plan": {"records": [_claim("验证", "记录验证结果。", "L2")]},
        })
        assert status == 201 and proposal["plan"]["records"][0]["evidence_check"]["status"] == "matched"


def test_capture_statuses_are_distinct_across_inbox_and_jobs(tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project("匿名状态验收")["id"]
    pending = _event(store, pid, "等待宿主。", "pending")
    blocked = _event(store, pid, "禁止外发。", "blocked")
    failed = _event(store, pid, "执行失败。", "failed")
    proposed = _event(store, pid, "待审阅。", "proposed")
    with store._transaction(write=True) as conn:
        conn.execute("UPDATE capture_events SET metadata_json=? WHERE id=?", ('{"triage":"later"}', pending))
        conn.execute("UPDATE capture_events SET status='inbox', metadata_json=? WHERE id=?",
                     ('{"egress_blocked":true}', blocked))
        conn.execute("UPDATE jobs SET status='failed' WHERE id=?", ("capture:" + failed,))
    monkeypatch.setenv("VEDA_MODEL_BASE_URL", "http://127.0.0.1:65534")
    monkeypatch.setenv("VEDA_MODEL_FAST", "not-used")
    monkeypatch.setattr("veda_core.complete_analysis", lambda *args, **kw: pytest.fail("deferred event was processed"))
    assert process_capture_job(store, {"event_id": pending}) == 0
    propose_memory_update(store, pid, source_event_ids=[proposed], candidate_plan={
        "records": [_claim("已收原文", "待审阅。", "L1")],
    })
    inbox = list_inbox(store)
    states = {row["id"]: row["processing_state"] for row in inbox["events"]}
    assert states == {pending: "awaiting_host", blocked: "policy_blocked",
                      failed: "failed", proposed: "candidate_generated"}
    assert inbox["processing_counts"] == queue_status(store)["processing_counts"] == dict.fromkeys(states.values(), 1)
    assert {row["id"][8:]: row["processing_state"] for row in list_jobs(store)} == states
