"""Anonymous handoff drill across three independent MCP sessions."""

import asyncio
import base64
import hashlib
import re
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from test_mcp import COMMAND, ROOT, _test_environment


PROJECT = "匿名采购费控试点"
MANUSCRIPT = "采购费控蓝图.md"
UNRESOLVED = "例外审批人在财务经理和业务负责人之间仍待书面确认。"
POSITIONS = (("page", "14"), ("scene", "Demo 采购审批"))
BEFORE, AFTER = "2026-12-31", "2027-01-01"


def _encoded(data):
    return base64.b64encode(data).decode("ascii")


@asynccontextmanager
async def _client(parameters):
    async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(tool, **arguments):
            result = await session.call_tool("veda_" + tool, arguments)
            assert not result.is_error, (tool, result.content)
            return result.structured_content

        yield call


def _writer(call, project_id, version):
    async def write(tool, request_id, **arguments):
        nonlocal version
        receipt = await call(tool, project_id=project_id, expected_version=version,
                             request_id=request_id, **arguments)
        version = receipt["version"]
        return receipt

    return write


async def _publish(call, project_id, version, request_id, handoff):
    preview = await call("preview_handoff", project_id=project_id, expected_version=version, handoff=handoff)
    assert preview["status"] == "ready", preview["issues"]
    receipt = await call("save_handoff", project_id=project_id, expected_version=version,
                         request_id=request_id, handoff=handoff)
    assert receipt["status"] == "published", receipt["issues"]
    return receipt


async def _read_fixed(call, project_id, asset):
    data = bytearray()
    while True:
        part = await call("read_asset_bytes", project_id=project_id, asset_id=asset["id"],
                          offset=len(data), limit=97)
        data.extend(base64.b64decode(part["content_base64"], validate=True))
        assert part["end_offset"] == len(data)
        assert part["sha256"] == asset["sha256"]
        if part["next_offset"] is None:
            assert len(data) == part["size"]
            assert hashlib.sha256(data).hexdigest() == asset["sha256"]
            return bytes(data)
        assert part["next_offset"] == len(data)


def _pin(asset, record, kind, value):
    return {"asset_id": asset["id"], "record_id": record["id"], "record_revision": record["revision"],
            "location": {"kind": kind, "value": value}}


def _review(impact, evidence, conclusion):
    return {"impact_id": impact["id"], "record_revision": impact["required_revision"], "result": "passed",
            "evidence_asset_id": evidence["id"], "evidence_location": "规则回函 L1–L2",
            "conclusion": conclusion, "reviewer": "匿名演练复核人"}


async def _prepare_project(call):
    project = await call("create_project", name=PROJECT)
    pid = project["id"]
    write = _writer(call, pid, project["version"])
    policy = await write("save_asset", "policy", name="规则回函.md", content_base64=_encoded(
        "2026 年采购满 3000 元需经理审批。\n2027 年采购满 5000 元需经理审批。\n".encode(),
    ))
    old = await write("save_record", "threshold-before", record={
        "title": "采购审批额度", "scope": "普通采购", "kind": "adopted", "effective_from": "2026-01-01",
        "body": "采购满 3000 元需经理审批。", "source_asset_id": policy["id"],
        "source": "L1", "quote": "2026 年采购满 3000 元需经理审批。", "source_type": "original",
    })
    role = await write("save_record", "role", record={
        "title": "例外审批人", "kind": "open", "body": UNRESOLVED, "revisit": "取得书面确认。",
    })
    archive = await write("save_record", "archive", record={
        "title": "凭证归档", "kind": "adopted", "body": "归档编码沿用 A-17。",
    })
    draft = (
        "# 采购费控蓝图\n\n"
        "## 第 14 页\n2026 年满 3000 元。2027 年待填。\n\n"
        "## Demo 采购审批\n2026 年满 3000 元。2027 年待填。\n\n"
        "## 凭证归档\n归档编码沿用 A-17。\n"
    ).encode()
    baseline = await write("save_asset", "baseline", name=MANUSCRIPT, content_base64=_encoded(draft))
    stale = await write("save_asset", "stale", name=MANUSCRIPT, content_base64=_encoded(b"superseded draft"))
    for position in POSITIONS:
        impact = await write("save_delivery_impact", f"base-{position[0]}",
                             impact=_pin(baseline, old, *position))
        await write("save_delivery_review", f"review-{position[0]}",
                    review=_review(impact, policy, "对照 2026 年规则确认该位置。"))
    impact = await write("save_delivery_impact", "unrelated",
                         impact=_pin(baseline, archive, "section", "凭证归档"))
    await write("save_delivery_review", "review-unrelated", review={
        **_review(impact, baseline, "确认无关章节的归档编码。"), "evidence_location": "凭证归档",
    })
    new = await write("save_record", "threshold-after", record={
        "id": old["id"], "effective_from": AFTER, "body": "采购满 5000 元需经理审批。",
        "source": "L2", "quote": "2027 年采购满 5000 元需经理审批。",
    })
    handoff = await _publish(call, pid, new["version"], "prepare", {
        "done": "选择现用蓝图并登记两期规则。", "next_step": "更新第 14 页与 Demo 采购审批。",
        "pending_items": [UNRESOLVED], "record_ids": [old["id"], role["id"]],
        "assets": [{"asset_id": baseline["id"], "role": "continue"},
                   {"asset_id": policy["id"], "role": "reference"}],
    })
    return baseline, stale, handoff


async def _take_over(call):
    listed = await call("list_projects")
    [project] = [project for project in listed["result"] if project["name"] == PROJECT]
    pid = project["id"]
    task = {"project_id": pid, "task": "采购审批额度 例外审批人"}
    before = await call("task_context", **task, as_of=BEFORE)
    after = await call("task_context", **task, as_of=AFTER)
    previous, scheduled = (
        next(item["record"] for item in context["items"] if item["record"]["title"] == "采购审批额度")
        for context in (before, after)
    )
    assert previous["time_status"] == scheduled["time_status"] == "active"
    assert previous["revision"] < scheduled["revision"]
    assert previous["latest_revision"]["time_status"] == "future"
    assert previous["latest_revision"]["revision"] == scheduled["revision"]
    assert any(item["text"] == UNRESOLVED for item in before["pending_items"])
    [role] = [item["record"] for item in after["items"] if item["record"]["title"] == "例外审批人"]
    assert role["kind"] == "open" and role["confirmation"] == "none"
    baseline = next(asset for asset in before["delivery_assets"] if asset["role"] == "continue")
    policy = next(asset for asset in before["delivery_assets"] if asset["role"] == "reference")
    original = (await _read_fixed(call, pid, baseline)).decode()
    affected = await call("delivery_reviews", project_id=pid, asset_id=baseline["id"])
    assert {(pin["location"]["kind"], pin["location"]["value"]): pin["status"] for pin in affected["impacts"]} == {
        POSITIONS[0]: "unchecked", POSITIONS[1]: "unchecked", ("section", "凭证归档"): "passed",
    }

    # The drill edits the Markdown blueprint and checks the amounts in its examples.
    # It does not execute a production payment approval workflow.
    old_limit = int(re.search(r"满 (\d+) 元", previous["body"])[1])
    new_limit = int(re.search(r"满 (\d+) 元", scheduled["body"])[1])
    amounts = (2999, 3000, 4999, 5000)
    examples = {year: tuple(amount >= limit for amount in amounts)
                for year, limit in ((2026, old_limit), (2027, new_limit))}
    assert examples == {2026: (False, True, True, True), 2027: (False, False, False, True)}
    revised = original.replace("2027 年待填。", f"2027 年满 {new_limit} 元。")
    assert revised.count(f"2026 年满 {old_limit} 元。2027 年满 {new_limit} 元。") == 2
    assert revised.split("## 凭证归档", 1)[1] == original.split("## 凭证归档", 1)[1]
    write = _writer(call, pid, after["project"]["version"])
    artifact = await write("save_asset", "revised", name=MANUSCRIPT, content_base64=_encoded(revised.encode()))
    for position in POSITIONS:
        impact = await write("save_delivery_impact", f"new-{position[0]}",
                             impact=_pin(artifact, scheduled, *position))
        checked = await write("save_delivery_review", f"new-review-{position[0]}",
                              review=_review(impact, policy, "两期金额与原件一致，例外审批待确认。"))
    receipt = await _publish(call, pid, checked["version"], "closeout", {
        "done": "修改第 14 页与 Demo 采购审批，保留归档章节。",
        "checked": "已比对两期原文与金额示例。", "next_step": "等待例外审批人书面确认。",
        "pending_items": [UNRESOLVED], "record_ids": [scheduled["id"], role["id"]],
        "assets": [{"asset_id": artifact["id"], "sha256": artifact["sha256"], "role": "continue"},
                   {"asset_id": policy["id"], "role": "reference"}],
    })
    return baseline, revised.encode(), receipt


def test_anonymous_fee_control_handoff_keeps_exact_bytes_and_pending_roles(tmp_path):
    parameters = StdioServerParameters(
        command=COMMAND[0], args=COMMAND[1:], cwd=ROOT,
        env={**_test_environment(tmp_path), "VEDA_EMBED_URL": "off"},
    )

    async def run():
        async with _client(parameters) as first:
            baseline, stale, opening = await _prepare_project(first)
        assert baseline["name"] == stale["name"] and baseline["version"] < stale["version"]
        async with _client(parameters) as second:
            opened, edited, closing = await _take_over(second)
        assert opened["id"] == baseline["id"] and opened["id"] != stale["id"]
        assert closing["checkpoint"]["id"] != opening["checkpoint"]["id"]
        async with _client(parameters) as third:
            pid = closing["project_id"]
            handoff = await third("get_handoff", project_id=pid, request_id="closeout")
            assert handoff["status"] == "published"
            assert handoff["checkpoint"]["id"] == closing["checkpoint"]["id"]
            assert handoff["pending_items"] == [UNRESOLVED]
            [fixed] = [asset for asset in handoff["assets"] if asset["role"] == "continue"]
            assert fixed["name"] == MANUSCRIPT
            assert fixed["id"] not in {baseline["id"], stale["id"]}
            assert (await _read_fixed(third, pid, fixed)) == edited
            assert fixed["sha256"] == hashlib.sha256(edited).hexdigest()
            reviews = await third("delivery_reviews", project_id=pid, asset_id=fixed["id"])
            assert {(pin["location"]["kind"], pin["location"]["value"], pin["status"])
                    for pin in reviews["impacts"]} == {(kind, location, "passed") for kind, location in POSITIONS}

    asyncio.run(run())
