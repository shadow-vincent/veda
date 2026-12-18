import hashlib

import pytest

from veda_store import Store, StoreError
from veda_tasks import MAX_ITEMS, MAX_SOURCES, build_task_context


def test_task_changes_records_and_purpose_changes_priority_and_fields(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("采购中台", "减少新供应商的入库差错")
    project_id = project["id"]
    raw = b"archived supplier table"
    original = store.save_asset(project_id, project["version"], "original", "供货报价.xlsx", raw, [])
    issue = store.save_record(project_id, original["version"], "open-price", {
        "title": "采购计价 加价口径", "body": "附加费与采购合同不一致", "kind": "open",
        "scope": "仅限更换供应商批次", "source_type": "original", "source_asset_id": original["id"],
        "source": "报价表!D14", "quote": "本次报价不含附加费", "confirmation": "original",
        "alternative": "按实际附加费单列", "revisit": "由合同负责人确认附加费来源",
    })
    control = store.save_record(project_id, issue["version"], "approved-price", {
        "title": "采购计价 常规控制", "body": "单价与报价一致", "kind": "adopted",
        "scope": "只用于常规采购", "revisit": "抽查下一批次报价",
    })
    delivery = store.save_asset(project_id, control["version"], "price-delivery", "确认稿.md", b"L1\nL2", [control["id"]])
    logistics = store.save_record(project_id, delivery["version"], "logistics", {
        "title": "仓储入库", "body": "设备扫描确认", "kind": "trial",
    })
    checklist = store.save_asset(project_id, logistics["version"], "logistics-fix", "现场清单.md", b"warehouse only", [logistics["id"]])
    checkpoint = store.save_checkpoint(project_id, checklist["version"], "logistics-stop", "确认扫描结果", "接着看扫码报错",
                                       checked="完成仓内自测", unchecked="第二批未验收", asset_ids=[checklist["id"]], record_ids=[logistics["id"]])

    meeting = build_task_context(store, project_id, "准备采购计价会议", "meeting")
    acceptance = build_task_context(store, project_id, "准备采购计价会议", "delivery")
    assert meeting["project"] == {**project, "version": checkpoint["version"]}
    assert [item["record"]["id"] for item in meeting["items"]] == [issue["id"], control["id"]]
    assert [item["record"]["id"] for item in acceptance["items"]] == [control["id"], issue["id"]]
    assert meeting["items"][0]["discussion"]["alternative"] == "按实际附加费单列"
    assert acceptance["items"][0]["verification"]["revisit"] == "抽查下一批次报价"
    assert "alternative" not in acceptance["items"][1]["verification"]
    assert meeting["items"][0]["sources"][0] == {
        "id": original["id"], "name": "供货报价.xlsx", "sha256": hashlib.sha256(raw).hexdigest(), "location": "",
        "created_version": original["version"],
        "needs_review": False, "relation": "record_source", "read_mode": "sheets",
        "text_url": f"/api/projects/{project_id}/assets/{original['id']}/text",
        "download_url": f"/api/projects/{project_id}/assets/{original['id']}/download",
    }
    assert all(part in meeting["brief"] for part in (
        "减少新供应商的入库差错", "仅限更换供应商批次", "报价表!D14", "本次报价不含附加费",
        "由合同负责人确认附加费来源", "供货报价.xlsx",
    ))
    assert all(part not in meeting["brief"] for part in (original["id"], original["sha256"], "veda_read_asset"))
    assert meeting["checkpoint"] is None
    assert meeting["coverage"]["checkpoint_status"] == "outside_selection"
    assert "现场清单.md" not in meeting["brief"]

    handoff = build_task_context(store, project_id, "接续仓储入库")
    assert [item["record"]["id"] for item in handoff["items"]] == [logistics["id"]]
    assert handoff["checkpoint"]["checked"] == "完成仓内自测"
    assert handoff["checkpoint"]["next_step"] == "接着看扫码报错"
    assert handoff["brief"].index("最近停点") < handoff["brief"].index("仓储入库", handoff["brief"].index("最近停点"))
    assert "供货报价.xlsx" not in handoff["brief"]


def test_selection_and_source_limits_with_an_unrelated_project(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("选取范围")
    other = store.create_project("另一项目")
    hidden = store.save_record(other["id"], other["version"], "outside", {"title": "外部保密内容"})
    chosen = []
    version = project["version"]
    for number in range(MAX_ITEMS + 2):
        record = store.save_record(project["id"], version, f"record-{number}", {
            "title": f"内部页签 {number}", "body": "某" * 800,
        })
        version = record["version"]
        chosen.append(record["id"])
    for number in range(MAX_SOURCES + 1):
        asset = store.save_asset(project["id"], version, f"source-{number}", f"稿件 {number}.md",
                                 f"snapshot {number}".encode(), [chosen[-1]])
        version = asset["version"]

    result = build_task_context(store, project["id"], "对齐手选范围", record_ids=[hidden["id"], *reversed(chosen), chosen[-1]])
    assert [item["record"]["id"] for item in result["items"]] == list(reversed(chosen))[:MAX_ITEMS]
    assert len(result["items"][0]["sources"]) == MAX_SOURCES
    assert result["items"][0]["clipped_fields"] == ["body"]
    assert result["coverage"]["missing_record_ids"] == [hidden["id"]]
    assert result["coverage"]["omitted_match_count"] == 2
    assert result["coverage"]["omitted_source_count"] == 1
    assert "外部保密内容" not in result["brief"]
    overview = build_task_context(store, project["id"], "分析园艺土壤温度")
    assert overview["items"] == []
    assert overview["coverage"]["selection"] == "project_overview"
    assert {record["id"] for record in overview["record_index"]} == set(chosen)


def test_latest_checkpoint_can_continue_without_presenting_old_revision_as_current(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("接手试验")
    project_id = project["id"]
    empty = build_task_context(store, project_id, "继续项目")
    assert empty["items"] == [] and empty["checkpoint"] is None
    assert empty["coverage"]["selection"] == "none"
    decision = store.save_record(project_id, project["version"], "decision", {"title": "首版测试结论"})
    file = store.save_asset(project_id, decision["version"], "file", "固定交接稿.md", b"checkpoint supplied version", [])
    stop = store.save_checkpoint(project_id, file["version"], "stop", "上一轮结束", "读固定稿", checked="已看测试",
                                 asset_ids=[file["id"]], record_ids=[decision["id"]])
    changed = store.save_record(project_id, stop["version"], "revise", {"id": decision["id"], "title": "最近一轮测试结论"})

    handoff = build_task_context(store, project_id, "继续接手试验")
    assert handoff["project"]["version"] == changed["version"]
    assert handoff["items"] == []
    assert handoff["coverage"]["selection"] == "checkpoint"
    assert handoff["coverage"]["checkpoint_status"] == "previous_revision"
    assert handoff["checkpoint"]["sources"][0]["text_url"].endswith(f"/{file['id']}/text")
    assert "读固定稿" in handoff["brief"] and "涉及旧修订" in handoff["brief"]
    selected = build_task_context(store, project_id, "审查新结论", record_ids=[decision["id"]])
    assert selected["checkpoint"]["id"] == stop["id"]
    assert selected["coverage"]["handoff_baseline"] == "checkpoint"
    assert selected["items"][0]["record"]["revision"] == changed["revision"]
    assert selected["delivery_assets"][0]["id"] == file["id"]


def test_method_keywords_find_current_method_and_stale_method_only_shows_status(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("运行记录")
    project_id = project["id"]
    record = store.save_record(project_id, project["version"], "record", {"title": "规则变更登记"})
    method = {"title": "排查周期漂移", "steps": "核算突发迁移", "applies_when": "存在累计折旧", "recheck": "设备重新分组时"}
    saved = store.save_method(project_id, record["version"], "method", record["id"], record["revision"], method)

    for phrase in ("周期漂移", "突发迁移", "累计折旧", "设备重新分组"):
        referenced = build_task_context(store, project_id, f"核查{phrase}")
        assert referenced["items"][0]["method"] == {**method, "version": saved["version"], "record_revision": record["revision"]}
        assert referenced["items"][0]["method_current"]
        assert "设备重新分组时" in referenced["brief"]

    store.save_record(project_id, saved["version"], "revise", {"id": record["id"], "body": "新增版本"})
    assert not build_task_context(store, project_id, "核查周期漂移")["items"]
    stale = build_task_context(store, project_id, "核查周期漂移", record_ids=[record["id"]])
    assert not stale["items"][0]["method_current"]
    assert set(stale["items"][0]["method"]) == {"title", "version", "record_revision"}
    assert "旧方法待复核" in stale["brief"]
    assert "核算突发迁移" not in stale["brief"]


def test_natural_chinese_short_topics_and_general_handoff(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("项目北极星")
    project_id = project["id"]
    finance = store.save_record(project_id, project["version"], "finance", {
        "title": "科目映射的例外", "body": "财务书面确认后执行。第一个问题待解决。",
        "kind": "open", "revisit": "由财务负责人逐项复核。",
    })
    drawing = store.save_record(project_id, finance["version"], "design", {
        "title": "落地设计", "body": "更新接口配置，并核对限流阈值。",
    })
    blueprint = store.save_asset(project_id, drawing["version"], "versioned-blueprint", "架构设计 V4.md",
                                 b"fixed design content", [drawing["id"]], "需求蓝图第七节")
    version = blueprint["version"]
    for number in range(MAX_SOURCES):
        other = store.save_asset(project_id, version, f"attachment-{number}", f"部署附件 {number}.md",
                                 f"different attachment {number}".encode(), [drawing["id"]])
        version = other["version"]
    stop = store.save_checkpoint(project_id, version, "handoff", "已初审", "锁定适用范围",
                                 asset_ids=[blueprint["id"]], record_ids=[finance["id"], drawing["id"]])

    for task in ("帮我准备跟财务的确认会", "科目应该怎么复核"):
        meeting = build_task_context(store, project_id, task, "meeting")
        assert [item["record"]["id"] for item in meeting["items"]] == [finance["id"]]
        assert "由财务负责人逐项复核" in meeting["brief"]
    delivery = build_task_context(store, project_id, "继续改蓝图", "delivery")
    assert [item["record"]["id"] for item in delivery["items"]] == [drawing["id"]]
    assert delivery["items"][0]["sources"][0]["id"] == blueprint["id"]
    assert "需求蓝图第七节" in delivery["brief"]
    handoff = build_task_context(store, project_id, "把项目交给另外一位实施顾问")
    assert handoff["coverage"]["selection"] == "checkpoint"
    assert handoff["checkpoint"]["version"] == stop["version"]
    assert handoff["checkpoint"]["next_step"] == "锁定适用范围"

    for purpose in ("meeting", "delivery", "pending"):
        unmatched = build_task_context(store, project_id, "三个火星气象问题", purpose)
        assert unmatched["items"] == [] and unmatched["sources"] == [] and unmatched["checkpoint"] is None
        assert "火星气象问题" in unmatched["coverage"]["search_terms"]
        assert {record["id"]: record["title"] for record in unmatched["record_index"]} == {
            drawing["id"]: "落地设计", finance["id"]: "科目映射的例外",
        }
        assert "匹配到 0 条专题记录" in unmatched["brief"] and "record_ids" in unmatched["brief"]
        assert "由财务负责人逐项复核" not in unmatched["brief"]
        assert "架构设计 V4.md" not in unmatched["brief"]


def test_colloquial_handoff_keeps_formal_stop_and_current_pending_outside_topic(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project("发行安排")["id"]
    pinned = store.save_asset(project_id, 1, "pinned", "费控蓝图.md", b"design accepted", [])
    newer = store.save_asset(project_id, pinned["version"], "unselected", "费控蓝图.md", b"another draft", [])
    accepted = store.save_record(project_id, newer["version"], "decision", {
        "title": "报销额度", "body": "按书面口径调整第一期额度", "kind": "adopted",
    })
    receipt = store.save_handoff(project_id, accepted["version"], "published", {
        "done": "第一期试运行", "next_step": "核查选定蓝图",
        "assets": [{"role": "continue", "asset_id": pinned["id"]}],
        "record_ids": [accepted["id"]], "pending_items": ["等待书面验收意见"],
    })
    pending = store.save_record(project_id, receipt["version"], "new-open", {
        "title": "财务例外", "body": "仍待财务确认", "kind": "open",
    })
    later = store.save_checkpoint(project_id, pending["version"], "later", "临时便笺", "另起工作",
                                  asset_ids=[newer["id"]])
    for task in ("我准备拉个同事一起用，现在是什么进度？", "同事明早要用，已经做到哪儿啦？"):
        result = build_task_context(store, project_id, task, "handoff")
        assert result["project"]["version"] == later["version"]
        assert result["coverage"]["selection"] == "checkpoint"
        assert result["coverage"]["handoff_baseline"] == "checkpoint"
        assert result["checkpoint"]["id"] == receipt["checkpoint"]["id"]
        assert [item["record"]["id"] for item in result["items"]] == [accepted["id"]]
        assert [(asset["id"], asset["role"]) for asset in result["delivery_assets"]] == [(pinned["id"], "continue")]
        assert result["asset_choices"] == []
        assert any(item.get("record_id") == pending["id"] for item in result["pending_items"])
        assert "等待书面验收意见" in result["brief"] and "临时便笺" not in result["brief"]

    matched = build_task_context(store, project_id, "继续财务例外", "handoff")
    assert matched["coverage"]["selection"] == "keywords"
    assert matched["checkpoint"]["id"] == receipt["checkpoint"]["id"]
    assert matched["items"][0]["record"]["id"] == pending["id"]


def test_task_brief_preserves_fixed_review_location_and_scoped_confirmation(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名蓝图核查")
    project_id = project["id"]
    evidence = store.save_asset(project_id, project["version"], "evidence", "书面确认.md", "只确认一期".encode(), [])
    record = store.save_record(project_id, evidence["version"], "decision", {
        "title": "报账核对规则", "scope_decisions": {
            "一期": {"scope": "一期上线范围", "body": "人工核对", "kind": "adopted", "confirmation": "original",
                   "source_type": "original", "source_asset_id": evidence["id"], "source": "回函第一行 L1",
                   "quote": "只确认一期", "confirmed_by": "客户代表"},
            "返工": {"scope": "返工费用", "body": "超额待确认", "kind": "open", "revisit": "请财务核对上限"},
        },
    })
    fixed = store.save_asset(project_id, record["version"], "fixed", "核对蓝图.md", b"fixed blueprint", [])
    newer = store.save_asset(project_id, fixed["version"], "unrelated", "核对蓝图.md", b"unselected version", [])
    pinned = store.save_delivery_impact(project_id, newer["version"], "location", {
        "asset_id": fixed["id"], "record_id": record["id"], "record_revision": record["revision"],
        "scope_key": "返工", "location": {"kind": "page", "value": "14"},
    })
    reviewed = store.save_delivery_review(project_id, pinned["version"], "review", {
        "impact_id": pinned["id"], "record_revision": pinned["required_revision"], "result": "needs_changes",
        "evidence_asset_id": evidence["id"], "evidence_location": "回函第二段", "conclusion": "财务仍需确认返工上限",
        "reviewer": "复核人",
    })
    receipt = store.save_handoff(project_id, reviewed["version"], "handoff", {
        "done": "登记本次蓝图核对", "next_step": "核对返工费用", "record_ids": [record["id"]],
        "assets": [{"role": "continue", "asset_id": fixed["id"]}],
    })
    snapshot = store.task_snapshot(project_id)
    later = store.save_record(project_id, receipt["version"], "later", {"title": "另一轮工作"})
    assert later["version"] > snapshot["project"]["version"]

    result = build_task_context(store, project_id, "继续返工费用", snapshot=snapshot)
    assert result["project"]["version"] == receipt["version"]
    assert result["delivery_assets"][0]["id"] == fixed["id"] and result["asset_choices"] == []
    impact = result["delivery_impacts"][0]
    assert (impact["asset_id"], impact["location"], impact["status"]) == (
        fixed["id"], {"kind": "page", "value": "14"}, "needs_changes",
    )
    assert any(item.get("scope_key") == "返工" for item in result["pending_items"])
    assert all(text in result["brief"] for text in ("页码 14", "仍需修改", "回函第二段", "客户代表", "请财务核对上限"))
    assert newer["sha256"] not in result["brief"]
    with pytest.raises(StoreError, match="快照不属于"):
        build_task_context(store, "another-project", "继续项目", snapshot=snapshot)


def test_pending_purpose_exhaustively_lists_unconfirmed_and_unchecked_items(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("一期审计")
    project_id = project["id"]
    version = project["version"]

    evidence = store.save_asset(project_id, version, "ev", "签认函.pdf", b"%PDF-1.4 fake", [])
    version = evidence["version"]
    confirmed = store.save_record(project_id, version, "confirmed", {
        "title": "已签认规则", "body": "已完成", "kind": "adopted",
        "source_type": "original", "source_asset_id": evidence["id"],
        "source": "签认函第 1 页", "quote": "同意执行", "confirmation": "original",
    })
    version = confirmed["version"]

    pending_ids = []
    for index in range(MAX_ITEMS + 3):
        scope = "财务模块" if index < 2 else "供应链模块"
        record = store.save_record(project_id, version, f"open-{index}", {
            "title": f"待定事项 {index}", "body": f"待确认细节 {index}",
            "scope": scope, "kind": "open" if index % 2 == 0 else "draft",
        })
        version = record["version"]
        pending_ids.append(record["id"])
    unconfirmed_adopted = store.save_record(project_id, version, "adopted-no-conf", {
        "title": "未签认的现行口径", "body": "暂按此执行", "scope": "财务模块",
        "kind": "adopted", "confirmation": "none",
    })
    version = unconfirmed_adopted["version"]
    pending_ids.append(unconfirmed_adopted["id"])

    deck = store.save_asset(project_id, version, "deck", "方案蓝图.pptx", b"placeholder", [])
    version = deck["version"]
    impact = store.save_delivery_impact(project_id, version, "impact", {
        "asset_id": deck["id"], "record_id": pending_ids[0], "record_revision": 1,
        "location": {"kind": "page", "value": "2"},
    })
    version = impact["version"]
    store.save_checkpoint(project_id, version, "cp", "完成初稿", "待核对财务", unchecked="财务确认函尚未回收")

    audit = build_task_context(store, project_id, "列全当前待确认和待复核事项", "pending")
    assert audit["coverage"]["selection"] == "pending_all"
    assert audit["coverage"]["omitted_match_count"] == 0
    assert len(audit["items"]) == len(pending_ids)
    assert confirmed["id"] not in {item["record"]["id"] for item in audit["items"]}
    assert audit["coverage"]["total_pending_item_count"] == len(audit["pending_items"])
    assert any("财务确认函尚未回收" in item["text"] for item in audit["pending_items"])
    assert any("已采用但尚未确认" in item["text"] for item in audit["pending_items"])
    assert [imp["id"] for imp in audit["delivery_impacts"]] == [impact["id"]]
    assert audit["items"][0]["sources"][0]["read_mode"] == "slides"

    filtered = build_task_context(store, project_id, "列全财务模块待确认事项", "pending")
    assert filtered["coverage"]["selection"] == "pending_filtered"
    assert {item["record"]["id"] for item in filtered["items"]} == {pending_ids[0], pending_ids[1], unconfirmed_adopted["id"]}

    pdf_check = build_task_context(store, project_id, "查看已签认规则", record_ids=[confirmed["id"]])
    assert pdf_check["items"][0]["sources"][0]["read_mode"] == "download"
    assert pdf_check["items"][0]["sources"][0]["text_url"] is None


def test_version_and_section_numbers_match_precisely(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("蓝图核查")
    project_id = project["id"]
    sec42 = store.save_record(project_id, project["version"], "s42", {
        "title": "第 4.2 节退款流程", "body": "蓝图 V2.4 仍写自动退款",
    })
    store.save_record(project_id, sec42["version"], "s51", {
        "title": "第 5.1 节余额校准", "body": "蓝图 V2.5 已改为只读提示",
    })

    by_section = build_task_context(store, project_id, "核对 4.2 节")
    assert [item["record"]["id"] for item in by_section["items"]] == [sec42["id"]]
    by_version = build_task_context(store, project_id, "检查 V2.4")
    assert [item["record"]["id"] for item in by_version["items"]] == [sec42["id"]]


def test_fts5_bm25_ranks_rare_terms_rebuilds_and_isolates_projects(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    store = Store(tmp_path)
    project = store.create_project("大库检索")
    other = store.create_project("外部项目")
    store.save_record(other["id"], other["version"], "other-rare", {
        "title": "跨库核销秘密", "body": "外部项目专有余额核销",
    })
    pid = project["id"]
    version = project["version"]
    for i in range(18):
        rec = store.save_record(pid, version, f"noise-{i}", {
            "title": f"常规单据 {i}", "body": "日常审批流转和通用说明。",
        })
        version = rec["version"]
    rare = store.save_record(pid, version, "rare-hit", {
        "title": "常规单据补充", "scope": "财务结算", "body": "出现差额时按余额核销规则处理。",
    })
    version = rare["version"]
    asset = store.save_asset(pid, version, "rare-file", "核销对照表.xlsx", b"placeholder", [rare["id"]])
    assert asset["version"] > rare["version"]

    fts_hits = store.search_records_fts(pid, ["余额", "核销"], expected_version=asset["version"])
    assert fts_hits is not None and rare["id"] in fts_hits
    assert len(fts_hits) == 1

    # Rare IDF term outranks 18 noisy records sharing "常规单据"
    ranked = build_task_context(store, pid, "常规单据 余额核销")
    assert ranked["items"][0]["record"]["id"] == rare["id"]
    assert "跨库核销秘密" not in ranked["brief"]

    # Index is reconstructible: dropping record_fts and reopening recreates it cleanly
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("DROP TABLE record_fts")
        conn.commit()
    reopened = Store(tmp_path, create=False)
    rebuilt_hits = reopened.search_records_fts(pid, ["核销对照表"])
    assert rebuilt_hits is not None and rare["id"] in rebuilt_hits
    assert reopened.rebuild_search_index(pid) is True

    # Graceful fallback when FTS5 is unavailable
    monkeypatch.setattr(reopened, "search_records_fts", lambda *a, **kw: None)
    fallback = build_task_context(reopened, pid, "余额核销")
    assert fallback["items"][0]["record"]["id"] == rare["id"]


def test_budget_coverage_matches_the_returned_brief(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("预算验收")
    pid, version = project["id"], project["version"]
    for index in range(MAX_ITEMS + 2):
        decision = store.save_record(pid, version, f"decision-{index}", {
            "title": f"采购额度 {index}", "kind": "adopted", "body": "按年度采购规则办理。" * 95,
        })
        version = decision["version"]
    for index in range(MAX_SOURCES + 1):
        asset = store.save_asset(pid, version, f"sheet-{index}", f"采购额度 {index}.md",
                                 f"采购额度 {index}".encode(), [])
        version = asset["version"]
    draft = store.save_asset(pid, version, "fixed", "续改草稿.md", b"pinned version", [])
    receipt = store.save_handoff(pid, draft["version"], "publish", {
        "done": "完成现行核对", "next_step": "修改当前稿", "pending_items": ["等待负责人签认"],
        "assets": [{"role": "continue", "asset_id": draft["id"]}],
    })

    full = build_task_context(store, pid, "采购额度")
    assert full["coverage"]["matched_record_count"] == MAX_ITEMS + 2
    assert full["coverage"]["matching_independent_file_count"] == MAX_SOURCES + 1
    assert len(full["items"]) == MAX_ITEMS and len(full["sources"]) == MAX_SOURCES
    assert f"纳入 {MAX_ITEMS} 条" in full["coverage"]["summary"]
    assert f"列出 {MAX_SOURCES} 份" in full["coverage"]["summary"]

    for max_tokens in (1, 1500, 4000, 8000, 100000):
        context = build_task_context(store, pid, "采购额度", max_tokens=max_tokens)
        coverage = context["coverage"]
        count, sources = len(context["items"]), len(context["sources"])
        summary = coverage["summary"]
        budget = context["token_budget"]
        assert coverage["selected_record_count"] == count
        assert coverage["omitted_match_count"] == MAX_ITEMS + 2 - count
        assert coverage["omitted_record_count"] == MAX_ITEMS + 2 - count
        assert coverage["clipped_field_count"] == count
        assert coverage["selected_independent_file_count"] == sources
        assert coverage["omitted_source_count"] == MAX_SOURCES + 1 - sources
        assert f"纳入 {count} 条" in summary
        assert f"未纳入 {MAX_ITEMS + 2 - count} 条" in summary
        assert f"另有 2 条符合选取条件的记录，超出 {MAX_ITEMS} 条上限" in summary
        if sources:
            assert f"列出 {sources} 份" in summary
        else:
            assert "份与任务关键词匹配的独立文件" not in summary
        if count < MAX_ITEMS or sources < MAX_SOURCES:
            assert "篇幅预算删减" in summary
        assert context["brief"].endswith(summary)
        assert context["delivery_assets"][0]["id"] == draft["id"]
        assert context["checkpoint"]["id"] == receipt["checkpoint"]["id"]
        assert "等待负责人签认" in context["brief"]
        assert budget["over_budget"] is (budget["estimated_tokens"] > max_tokens)
        if max_tokens == 1:
            assert not context["items"] and not context["sources"]
        if max_tokens == 100000:
            assert count == MAX_ITEMS and sources == MAX_SOURCES
            assert not budget["trimmed"]


def test_budget_does_not_advertise_removed_title_index(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("标题裁剪")
    store.save_record(project["id"], project["version"], "decision", {"title": "采购额度"})
    full = build_task_context(store, project["id"], "海洋水温", "meeting")
    assert full["record_index"]
    assert "用 record_ids 精查" in full["coverage"]["summary"]

    tight = build_task_context(store, project["id"], "海洋水温", "meeting", max_tokens=1)
    assert not tight["record_index"]
    assert tight["coverage"]["omitted_record_index_count"] == 1
    assert "匹配到 0 条专题记录" in tight["coverage"]["summary"]
    assert "用 record_ids 精查" not in tight["coverage"]["summary"]
    assert "篇幅预算删减了 1 条标题" in tight["coverage"]["summary"]
