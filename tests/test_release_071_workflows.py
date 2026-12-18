import asyncio
import base64
import json
import re
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest

from test_context_pack import api
from test_gateway_auth import bearer, issue
from test_mcp import EXPECTED_TOOLS, _http_server, _test_environment
from test_prepare_packet import _claim
from veda_auth import Principal, use_principal
from veda_capture import assign_event, get_event, import_commit, import_preview, import_rollback
from veda_core import apply_proposal, propose_memory_update
from veda_export import export_context_pack
from veda_mcp import SERVER_INSTRUCTIONS
from veda_packets import prepare_packet
from veda_store import Store, StoreError
from veda_tasks import build_task_context


TRANSCRIPT = """# 匿名采购讨论
- **Platform:** Claude
- **Conversation ID:** source-session-a
- **URL:** [原对话](https://claude.ai/chat/example-a)
- **Created At:** 2026-12-17T09:00:00+08:00

## 👤 User
Message ID: message-1
确认抬头和发票范围。

## 🤖 Assistant
先登记检查范围。
```markdown
## User
这是代码区内容。
```
末尾保持在同一轮。

# 匿名跨期问答
- 平台：Gemini
- 原始链接：https://gemini.google.com/app/example-b

**用户：** 先核对适用业务日期。
**助手：** 保留旧规则用于本期。
""".encode()

SECOND = b"# Offline conversation\n\n### Human\nAn unrelated fragment.\n"
ROOT = Path(__file__).resolve().parents[1]


def test_scoped_gateway_pack_and_agent_confirmation(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("审阅项目")
    r = issue(store, "Reviewer", "read", [project["id"]])
    w = issue(store, "Agent", "write", [project["id"]])

    async def exercise():
        async with _http_server(dict(_test_environment(tmp_path), VEDA_REQUIRE_AUTH="1")) as url:
            async with httpx2.AsyncClient(trust_env=False) as client:
                async def connect(credential):
                    headers = {"Accept":"application/json, text/event-stream", **bearer(credential)}
                    init = await client.post(url, headers=headers, json={"jsonrpc":"2.0","id":1,"method":"initialize",
                        "params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"test","version":"1"}}})
                    assert init.status_code == 200
                    headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
                    headers["MCP-Protocol-Version"] = init.json()["result"]["protocolVersion"]
                    await client.post(url, headers=headers, json={"jsonrpc":"2.0","method":"notifications/initialized"})
                    return headers

                async def call(headers, tool, **kwargs):
                    return await client.post(url, headers=headers, json={"jsonrpc":"2.0","id":2,"method":"tools/call",
                        "params":{"name":tool,"arguments":{"project_id":project["id"], **kwargs}}})

                reader, writer = await connect(r), await connect(w)
                exported = await call(reader, "veda_export_context_pack", mode="json_bundle")
                assert exported.status_code == 200 and exported.json()["result"]["structuredContent"]["schema"] == "veda-context-pack-v1"
                assert (await call(reader, "veda_export_context_pack", include_profile=True)).status_code == 403
                for i, record in enumerate((
                    {"title":"转述","confirmation":"reported"}, {"title":"原件","confirmation":"original"},
                    {"title":"范围","scope_decisions":{"all":{"confirmation":"original"}}},
                    {"title":"范围","scope_decisions":{"all":{"confirmation":"reported"}}},
                )):
                    response = await call(writer, "veda_save_record", expected_version=project["version"],
                                          request_id=f"denied-{i}", record=record)
                    assert response.status_code == 403 and "veda_propose_update" in response.text
                accepted = await call(writer, "veda_save_record", expected_version=project["version"],
                                      request_id="allowed", record={"title":"仅留草案","kind":"draft"})
                assert accepted.status_code == 200 and not accepted.json()["result"].get("isError")
    asyncio.run(exercise())
    assert [record["title"] for record in store.context(project["id"])["records"]] == ["仅留草案"]


def test_readable_quote_and_scanned_original(tmp_path):
    store = Store(tmp_path)
    pid = store.create_project("原文核对")["id"]
    fixed = store.save_asset(pid, 1, "fixed", "来源.md", "采购范围\n对账由财务复核".encode(), [])
    claim = dict(title="核对", source_asset_id=fixed["id"], source_type="original", confirmation="original")
    for i, (quote, location) in enumerate((("对账不需财务复核", "L2"), ("对账由财务复核", "L1"))):
        with pytest.raises(StoreError, match="引文") as rejected:
            store.save_record(pid, fixed["version"], f"wrong-{i}", dict(claim, quote=quote, source=location))
        assert rejected.value.status == 422
    with pytest.raises(StoreError) as bad_scope:
        store.save_record(pid, fixed["version"], "scope", {"title":"Scope", "scope_decisions":{
            "sub": {"scope":"核对", "confirmed_by":"负责人", "body":"正文",
                    **{key: value for key,value in claim.items() if key != "title"}, "source":"L1", "quote":"对账由财务复核"},
        }})
    assert bad_scope.value.status == 422
    accepted = store.save_record(pid, fixed["version"], "quote", dict(claim, quote="对账由财务复核", source="L2"))
    scan = store.save_asset(pid, accepted["version"], "scan", "签字扫描件.pdf", b"%PDF-1.6\nnon-OCR evidence", [])
    proof = store.save_record(pid, scan["version"], "manual", dict(claim, title="人工核验扫描件", source_asset_id=scan["id"],
                                                                  quote="人工核对签字", source="第 1 页"))
    assert proof["confirmation"] == "original"


def test_agent_cannot_confirm_through_local_handoff_and_instructions_cover_tools(tmp_path):
    assert set(re.findall(r"\bveda_[a-z_]+\b", SERVER_INSTRUCTIONS)) == EXPECTED_TOOLS
    s = Store(tmp_path)
    project = s.create_project("交接确认门槛")
    with use_principal(Principal("agent", "agent", "write", frozenset({project["id"]}))):
        with pytest.raises(StoreError) as error:
            s.preview_handoff(project["id"], project["version"], {
                "done":"提出口径", "records":[{"mode":"save","record":{"title":"代确认", "confirmation":"reported"}}],
            })
    assert error.value.status == 403


def test_live_brief_retains_long_research_and_shows_anchor_first(tmp_path):
    store = Store(tmp_path)
    pid = store.create_project("匿名调研", "核对上线组织分工")["id"]
    marker = "后半段关键阻力是运营尚未确认交接岗位"
    fact = ("采购记录需要逐一按会议纪要核对。" * 31) + marker
    assert len(fact) >= 450
    first = store.save_record(pid, 1, "fact", {"title":"现状调研", "body":fact, "kind":"note",
        "source":"veda_read_asset SHA-256 mcp source_asset_id 0123456789abcdef0123456789abcdef"})
    store.save_record(pid, first["version"], "open", {"title":"上线红线", "kind":"open", "body":"主管待拍板"})
    brief = export_context_pack(store, pid, topic="组织分工")
    content = brief["markdown"]
    assert content.index("## L1") < content.index("## L4") < content.index("## L2")
    assert marker in content and len(content) <= 3200
    assert not re.search(r"veda_|sha[ -]?256|mcp|[a-f\d]{32}", content, re.I)
    tight = export_context_pack(store, pid, max_chars=512, topic="重" * 480)
    assert tight["char_count"] <= 512 and "上线红线" in tight["markdown"]
    assert f"已省略 {tight['omitted_count']} 条" in tight["markdown"]


def test_markdown_import_dedup_rollback_and_origin_after_host_review(tmp_path):
    store = Store(tmp_path)
    pid = store.create_project("对话归档")["id"]
    files = [("chat-memo.md", TRANSCRIPT), ("second.md", SECOND)]
    params = {"project_id":pid, "sensitivity":"confidential", "markdown_kind":"conversation"}
    preview = import_preview(store, files, "批次", **params)
    assert preview["conversation_titles"] == ["匿名采购讨论","匿名跨期问答","Offline conversation"]
    assert preview["conversation_count"] == 3 and preview["fragment_count"] == 5
    assert preview["time_range"]["from"].startswith("2026-12-17T01:00")
    assert [entry["source_ref"]["origin"]["platform"] for entry in preview["fragments"]] == ["Claude","Claude","Gemini","Gemini",""]
    assert import_commit(store, files, "批次", batch_id="initial", **params)["inserted"] == 5
    assert import_preview(store, files, "批次", **params)["duplicate_count"] == 5
    duplicate = import_commit(store, files, "批次", batch_id="duplicate", **params)
    assert duplicate["inserted"] == 0 and duplicate["skipped"] == 5
    assert import_rollback(store, "initial")["archived"] == 5
    assert import_preview(store, files, "批次", **params)["new_count"] == 5
    returned = import_commit(store, files, "批次", batch_id="second-pass", **params)
    assert returned["inserted"] == 5
    event = get_event(store, returned["event_ids"][0])
    assert event["status"] == "inbox" and event["sensitivity"] == "confidential"
    assert event["metadata"]["origin"] == {"platform":"Claude","conversation_id":"source-session-a","title":"匿名采购讨论",
        "message_ref":"message-1","deep_link":"https://claude.ai/chat/example-a","captured_at":"2026-12-17T09:00:00+08:00"}
    event_id = event["id"]
    packet = prepare_packet(store, project_id=pid, event_ids=[event_id])
    assert "L1  确认抬头和发票范围。" in packet["packet"]
    plan = {"records":[_claim("发票讨论","确认抬头和发票范围。","L1",source_event_id=event_id)]}
    proposal = propose_memory_update(store, pid, candidate_plan=plan, source_event_ids=[event_id], request_id="extract")
    assert store.context(pid)["records"] == []
    apply_proposal(store, pid, proposal["id"], store.context(pid)["project"]["version"], "review", confirmation="none")
    record, = store.context(pid)["records"]
    assert record["origin"]["deep_link"] == "https://claude.ai/chat/example-a" and record["sensitivity"] == "confidential"
    assert record["origin"]["source_ref"].startswith("chat-memo.md L")
    assert store.record_revisions(pid, record["id"])["revisions"][0]["record"]["origin"] == record["origin"]
    task = build_task_context(store, pid, "发票讨论", record_ids=[record["id"]])
    assert task["items"][0]["record"]["origin"] == record["origin"] and "原对话出处" in task["brief"]
    assert "https://claude.ai/chat/example-a" in export_context_pack(store, pid, mode="full_pack")["markdown"]
    assert "https://claude.ai/chat/example-a" not in export_context_pack(store, pid)["markdown"]
    assert import_rollback(store, "second-pass")["kept"] == 1


def test_markdown_rest_batch_cli_and_quick_assignment(tmp_path):
    ledger = Store(tmp_path)
    pid = ledger.create_project("匿名归档")["id"]
    one, two = tmp_path / "one.md", tmp_path / "two.md"
    one.write_bytes(TRANSCRIPT)
    two.write_bytes(SECOND)
    with api(ledger) as client:
        base = client.base_url.port
        def cli(operation, *args):
            run = subprocess.run([sys.executable, str(ROOT / "veda.py"), "gateway", operation, "--port", str(base), *map(str,args)],
                                 check=True, capture_output=True, text=True, timeout=15)
            return json.loads(run.stdout)
        report = cli("import-preview", one, two)
        assert report["conversation_count"] == 3
        data = {"filename":two.name, "content_base64":base64.b64encode(SECOND).decode(), "markdown_kind":"conversation",
                "batch_id":"rest", "sensitivity":"confidential"}
        saved = client.post("/api/import/commit", json=data)
        assert saved.status_code == 200
        eid, = saved.json()["event_ids"]
        assigned = client.post(f"/api/inbox/{eid}/assign", json={"project_id":pid, "prepare":True}).json()
        assert assigned["status"] == "inbox" and assigned["prepare_packet"] == {"project_id":pid,"event_ids":[eid]}
        assert assign_event(ledger, eid, pid, prepare=True)["prepare_packet"] == assigned["prepare_packet"]
        assert "An unrelated fragment." in prepare_packet(ledger, **assigned["prepare_packet"])["packet"]
