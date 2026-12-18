import io
import zipfile

import pytest

from veda_content import extract_citation_text, verify_asset_quote
from veda_core import apply_proposal, propose_memory_update
from veda_store import Store, StoreError


def _candidate(asset, quote, source):
    return {"records": [{
        "title": "采购规则", "body": quote, "quote": quote, "source": source,
        "source_type": "original", "kind": "adopted", "source_asset_id": asset["id"],
        "confirmation": "original",
    }]}


@pytest.mark.parametrize(("source", "quote", "status", "lines"), [
    ("规则.md L2", "采购满 3,000 元需经理审批。", "matched", [2, 2]),
    ("规则.md L2", "采购满 8,000 元需经理审批。", "not_found", None),
    ("第 2 页 L2", "采购满 3,000 元需经理审批。", "elsewhere", [2, 2]),
    ("规则.md 第 2 页", "采购满 3,000 元需经理审批。", "elsewhere", [2, 2]),
    ("采购讨论", "采购满 3,000 元需经理审批。", "unverifiable", [2, 2]),
    ("L4–L5", "未经核对 不可以报销。", "matched", [4, 5]),
    ("L5", "可以报销。", "not_found", None),
    ("L2", "000 元", "not_found", None),
])
def test_quote_matches_fixed_version_and_location(tmp_path, source, quote, status, lines):
    store = Store(tmp_path)
    project = store.create_project("合成采购")
    pid = project["id"]
    content = "# 第 1 页\n采购满 3,000  元需经理审批。\n# 第 2 页\n未经核对\n不可以报销。"
    asset = store.save_asset(pid, project["version"], "asset", "规则.md", content.encode(), [])
    proposal = propose_memory_update(store, pid, candidate_plan=_candidate(asset, quote, source))
    record = proposal["plan"]["records"][0]
    assert record["evidence_check"] == {
        "asset_id": asset["id"], "sha256": asset["sha256"], "source": source, "status": status,
        "matched_lines": lines,
    }
    assert record["patch"]["confirmation"] == "none"
    if status == "matched":
        receipt = apply_proposal(store, pid, proposal["id"], asset["version"], "apply", confirmation="original")
        assert receipt["applied_records"][0]["after"]["confirmation"] == "original"
    else:
        assert record["patch"]["source_type"] == "inferred"
        assert proposal["plan"]["warnings"]
        with pytest.raises(StoreError, match="核验"):
            apply_proposal(store, pid, proposal["id"], asset["version"], "original", confirmation="original")
        assert store.context(pid)["project"]["version"] == asset["version"]
        receipt = apply_proposal(store, pid, proposal["id"], asset["version"], "draft")
        assert receipt["applied_records"][0]["after"]["kind"] == "draft"


def test_excel_quote_cannot_borrow_an_adjacent_cell():
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml",
                         '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                         '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>3,000 元</t></is></c>'
                         '<c r="B1" t="inlineStr"><is><t>8,000 元</t></is></c></row></sheetData></worksheet>')
    meta = {"name": "规则.xlsx", "sha256": "digest", "id": "asset"}
    extracted = extract_citation_text(meta, content.getvalue())
    found = verify_asset_quote(meta, extracted, "'Sheet1'!$A$1", "3,000 元")
    assert (found["status"], found["matched_lines"]) == ("matched", [2, 2])
    wrong_cell = verify_asset_quote(meta, extracted, "Sheet1!A1", "8,000 元")
    assert wrong_cell["status"] == "elsewhere"


def test_unsupported_asset_remains_available_for_manual_review():
    meta = {"name": "扫描件.pdf", "sha256": "digest", "id": "asset"}
    extracted = extract_citation_text(meta, b"synthetic PDF bytes")
    assert verify_asset_quote(meta, extracted, "第 1 页", "人工意见")["status"] == "unverifiable"
