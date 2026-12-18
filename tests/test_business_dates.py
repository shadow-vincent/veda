import pytest

from veda_memory import check_conflict, search
from veda_store import Store, StoreError
from veda_tasks import build_task_context


@pytest.fixture
def purchase(tmp_path, monkeypatch):
    monkeypatch.setenv("VEDA_EMBED_URL", "off")
    store = Store(tmp_path)
    project = store.create_project("合成采购")
    first = store.save_record(project["id"], project["version"], "first", {
        "title": "采购审批额度", "body": "历史额度 3000 元需经理审批。", "kind": "adopted",
        "scope": "采购", "effective_from": "2026-01-01",
        "scope_decisions": {"travel": {"scope": "差旅", "body": "差旅仍待核对", "kind": "open"}},
    })
    second = store.save_record(project["id"], first["version"], "future", {
        "id": first["id"], "body": "新增额度 5000 元需经理审批。", "effective_from": "2027-01-01",
        "scope_decisions": {"travel": {"scope": "差旅", "body": "差旅需财务审批", "kind": "adopted"}},
    })
    return store, project["id"], first, second


@pytest.mark.parametrize(("day", "revision", "amount"), [("2026-12-31", 1, "3000"), ("2027-01-01", 2, "5000")])
def test_read_entrypoints_agree_on_effective_revision(purchase, day, revision, amount):
    store, project_id, first, second = purchase
    ident = first["id"]
    view = store.context(project_id, include_business=True, as_of=day)
    assert view["records"][0]["revision"] == second["revision"]  # Editing always targets the latest row.
    [selected] = view["business_records"]
    assert selected["revision"] == revision
    assert selected["time_status"] == "active"
    assert selected["confirmation"] == "none"
    assert amount in selected["body"]
    assert selected["scope_decisions"]["travel"]["kind"] == ("open" if revision == 1 else "adopted")

    [item] = build_task_context(store, project_id, "采购审批额度", as_of=day)["items"]
    assert item["record"]["revision"] == revision
    [found] = search(store, "历史额度" if revision == 1 else "新增额度", project_id, as_of=day)["results"]
    assert found["record"]["revision"] == revision
    [conflict] = check_conflict(store, project_id, {"id": ident, "body": "超过 4000 元需审批"}, as_of=day)["conflicts"]
    assert conflict["record"]["revision"] == revision

    if revision == 1:
        assert selected["latest_revision"]["time_status"] == "future"
        assert item["record"]["latest_revision"]["revision"] == 2
        assert "5000" in item["record"]["latest_revision"]["body"]
        assert search(store, "新增", project_id, as_of=day)["results"] == []
    else:
        assert "latest_revision" not in selected


def test_checkpoint_preserves_operative_revision_when_latest_is_future(purchase):
    store, project_id, first, second = purchase
    store.save_handoff(project_id, second["version"], "handoff", {
        "done": "整理审批变更", "next_step": "继续验证不同日期的适用范围", "record_ids": [first["id"]],
    })
    brief = build_task_context(store, project_id, "火星含水率", as_of="2026-12-31")
    assert brief["coverage"]["selection"] == "checkpoint"
    assert brief["coverage"]["checkpoint_status"] == "previous_revision"
    assert brief["items"][0]["record"]["revision"] == first["revision"]
    assert brief["items"][0]["record"]["latest_revision"]["revision"] == second["revision"]
    assert "未来生效" in brief["brief"]


def test_future_first_pending_edit_and_withdrawal(purchase):
    store, project_id, first, second = purchase
    ident = first["id"]
    draft = store.save_record(project_id, second["version"], "draft", {
        "id": ident, "kind": "draft", "body": "尚未决定调到 8000 元", "effective_from": None,
    })
    future_first = store.save_record(project_id, draft["version"], "future-first", {
        "title": "新合同金额", "body": "合同每年最多 9000 元", "kind": "adopted", "effective_from": "2028-03-01",
    })
    before = store.context(project_id, as_of="2027-01-01")["business_records"]
    by_id = {record["id"]: record for record in before}
    assert by_id[ident]["revision"] == second["revision"]
    assert by_id[ident]["latest_revision"]["time_status"] == "pending"
    assert by_id[future_first["id"]]["time_status"] == "future"
    assert check_conflict(store, project_id, {"id": future_first["id"], "body": " 7000 元 "},
                          as_of="2027-01-01")["conflicts"] == []

    cancelled = store.save_record(project_id, future_first["version"], "cancelled", {
        "id": ident, "kind": "rejected", "body": "撤回旧审批额度", "effective_from": "2027-01-02",
    })
    for day, expected in (("2027-01-01", "active"), ("2027-01-02", "withdrawn")):
        [item] = build_task_context(store, project_id, "采购审批额度", record_ids=[ident], as_of=day)["items"]
        assert item["record"]["time_status"] == expected
        conflicts = check_conflict(store, project_id, {"id": ident, "body": "超过 4000 元需审批"}, as_of=day)["conflicts"]
        assert bool(conflicts) == (expected == "active")

    restored = store.save_record(project_id, cancelled["version"], "same-day", {
        "id": ident, "kind": "adopted", "body": "超过 6000 元需审批", "effective_from": "2027-01-02",
    })
    operative = next(record for record in store.context(project_id, as_of="2027-01-02")["business_records"]
                     if record["id"] == ident)
    assert operative["revision"] == restored["revision"]
    assert operative["time_status"] == "active"


@pytest.mark.parametrize("invalid", ["20261231", "2026-02-29", "2026-12-31T23:30:00+08:00", ""])
def test_business_day_is_a_calendar_date_across_entrypoints(purchase, invalid):
    store, project_id, first, _ = purchase
    for call in (
        lambda: store.context(project_id, as_of=invalid),
        lambda: build_task_context(store, project_id, "采购审批额度", as_of=invalid),
        lambda: search(store, "采购审批额度", project_id, as_of=invalid),
        lambda: check_conflict(store, project_id, {"id": first["id"], "body": "变更"}, as_of=invalid),
    ):
        with pytest.raises(StoreError, match="as_of"):
            call()
