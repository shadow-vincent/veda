import base64
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from veda_app import SheetHandler
from veda_auth import AuthError, Principal, create_token, use_principal
from veda_capture import capture, get_event, import_commit, import_preview, import_rollback, list_inbox
from veda_store import Store, StoreError


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "isolated-vault")


def test_capture_is_concurrently_idempotent_without_ledger_version(store):
    project = store.create_project("Synthetic project")
    project_id = project["id"]

    def submit(_):
        return capture(store, source="agent", text="原始片段", idempotency_key="retry", project_id=project_id)

    with ThreadPoolExecutor(max_workers=12) as callers:
        results = list(callers.map(submit, range(36)))
    assert len({row["event_id"] for row in results}) == 1
    assert sum(row["created"] for row in results) == 1
    assert store.context(project_id)["project"]["version"] == 1
    with store._read_transaction() as conn:
        for table in ("capture_events", "blobs", "jobs"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1


def test_capture_and_import_reuse_same_inbox_item_and_keep_each_source(store):
    original = "客户方案优先解释实际业务过程和控制点"
    first = capture(store, source="chatgpt_capture", text=original, idempotency_key="selected-a",
                    source_ref="chat:original", sensitivity="confidential")
    plan = import_preview(store, f"- {original}".encode(), "saved.md", sensitivity="confidential")
    assert plan["new_count"] == 0 and plan["content_duplicate_count"] == 1
    result = import_commit(store, f"- {original}".encode(), "saved.md", batch_id="saved", sensitivity="confidential")
    assert result["inserted"] == 0 and result["duplicate_event_ids"] == [first["event_id"]]
    assert import_preview(store, f"- {original}".encode(), "saved.md", sensitivity="confidential")["duplicate_count"] == 1

    def submit(_):
        return capture(store, source="agent", text=original, idempotency_key="nightly",
                       source_ref="agent:nightly", sensitivity="confidential")

    with ThreadPoolExecutor(max_workers=6) as workers:
        results = list(workers.map(submit, range(12)))
    assert all(result["event_id"] == first["event_id"] and not result["created"]
               and result["duplicate_reason"] == "same_content" for result in results)
    entries = list_inbox(store)["events"]
    assert len(entries) == 1 and entries[0]["duplicate_source_count"] == 2
    details = get_event(store, first["event_id"])
    assert details["text"] == original and details["source_ref"] == "chat:original"
    assert {source["source"] for source in details["duplicate_sources"]} == {"agent", "chatgpt_export"}
    assert import_rollback(store, "saved")["archived"] == 0
    assert list_inbox(store)["events"][0]["duplicate_source_count"] == 1
    assert any(source["rolled_back_at"] for source in get_event(store, first["event_id"])["duplicate_sources"])


def test_rolling_back_canonical_import_preserves_another_active_source(store):
    content = b"- Synthetic policy with independent provenance"
    original = import_commit(store, content, "saved.md", batch_id="first")
    first_id = original["event_ids"][0]
    later = capture(store, source="agent", text="Synthetic policy with independent provenance",
                    idempotency_key="new-source", source_ref="chat:second")
    assert later["event_id"] == first_id and not later["created"]
    rolled_back = import_rollback(store, "first")
    assert rolled_back["archived"] == 0 and rolled_back["kept_event_ids"] == [first_id]
    assert get_event(store, first_id)["status"] == "inbox"


def test_cross_message_dedup_withdraws_only_when_all_batches_are_rolled_back(store):
    def export_message(key):
        samples = _export()
        samples[0]["id"] = key
        return json.dumps(samples[:1]).encode()

    first = import_commit(store, export_message("older"), "conversations.json", batch_id="older")
    first_id = first["event_ids"][0]
    second = import_commit(store, export_message("newer"), "conversations.json", batch_id="newer")
    assert second["event_ids"] == [] and second["duplicate_event_ids"] == [first_id]
    assert import_rollback(store, "older")["kept_event_ids"] == [first_id]
    assert import_rollback(store, "newer")["archived_event_ids"] == [first_id]
    assert get_event(store, first_id)["status"] == "archived"


def test_dedup_does_not_cross_project_or_sensitivity_and_flags_wording_variants(store):
    source = "同一采购业务场景的审批金额上限为1000元，审批通过后由采购员发订单。"
    changed = source.replace("1000", "2000")
    p1 = store.create_project("Project A")["id"]
    p2 = store.create_project("Project B")["id"]
    original = capture(store, source="manual", text=source, idempotency_key="scope-a", project_id=p1)
    global_copy = capture(store, source="manual", text=source, idempotency_key="out-inbox")
    with use_principal(Principal("project-b", "agent", "write", frozenset({p2}))):
        data = f"- {source}".encode()
        assert import_preview(store, data, "saved.md", project_id=p2)["new_count"] == 1
        other = capture(store, source="manual", text=source, idempotency_key="scope-b", project_id=p2)
        assert other["created"]
        assert [event["id"] for event in list_inbox(store)["events"]] == [other["event_id"]]
    confidential = capture(store, source="manual", text=source, idempotency_key="different-policy",
                           project_id=p1, sensitivity="confidential")
    changed_entry = capture(store, source="agent", text=changed, idempotency_key="new-number", project_id=p1)
    assert global_copy["created"] and confidential["created"] and changed_entry["created"]
    assert get_event(store, changed_entry["event_id"])["text"] == changed
    assert get_event(store, original["event_id"])["text"] == source
    listing = {event["id"]: event for event in list_inbox(store)["events"]}
    assert listing[original["event_id"]]["possible_duplicates"] == [changed_entry["event_id"]]
    assert listing[changed_entry["event_id"]]["possible_duplicates"] == [original["event_id"]]
    assert listing[confidential["event_id"]]["possible_duplicates"] == []


def test_existing_schema_four_opens_with_capture_source_support(store):
    original = capture(store, source="manual", text="Pre-upgrade capture", idempotency_key="before")
    with store._transaction(write=True) as conn:
        conn.execute("PRAGMA user_version = 4")
        conn.execute("DROP TABLE capture_sources")
        conn.execute("DROP INDEX capture_by_content")
    reopened = Store(store.vault_path)
    merged = capture(reopened, source="agent", text="Pre-upgrade capture", idempotency_key="after")
    assert not merged["created"] and merged["event_id"] == original["event_id"]
    with reopened._read_transaction() as conn:
        from veda_vault import SCHEMA_VERSION

        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def _export():
    def conversation(cid, title, parts, timestamp):
        return {
            "id": cid, "title": title, "create_time": timestamp,
            "mapping": {
                "nothing": {"message": None},
                "message": {"message": {"id": "message", "author": {"role": "user"},
                                        "content": {"parts": parts}, "create_time": timestamp + 10}},
            },
        }

    return [
        conversation("train-a", "线路 A", ["甲站的测试素材"], 1700000000),
        conversation("train-b", "线路 B", ["乙站的测试素材", {"text": "站点证据"}], 1700001000),
    ]


def test_edited_export_message_stays_independent_with_same_source_identity(store):
    original = _export()[:1]
    first = import_commit(store, json.dumps(original).encode(), "conversations.json", batch_id="before-edit")
    before_id = first["event_ids"][0]
    original[0]["mapping"]["message"]["message"]["content"]["parts"] = ["甲站费用从 1000 元修订为 2000 元"]
    changed = json.dumps(original).encode()
    assert import_preview(store, changed, "conversations.json")["new_count"] == 1
    updated = import_commit(store, changed, "conversations.json", batch_id="after-edit")
    assert updated["inserted"] == 1 and updated["event_ids"][0] != before_id
    assert get_event(store, before_id)["text"] == "甲站的测试素材"
    assert get_event(store, updated["event_ids"][0])["text"].endswith("2000 元")
    assert import_preview(store, changed, "conversations.json")["duplicate_count"] == 1


def test_official_zip_and_json_import_preview_batch_replay_and_rollback(store):
    conversations = _export()
    data = json.dumps(conversations + [conversations[1]]).encode()
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("export/conversations.json", data)
        archive.writestr("chat.html", "ignored")
    preview = import_preview(store, bundle.getvalue(), "export.zip", limit=1)
    assert preview["conversation_count"] == 2
    assert preview["fragment_count"] == 2
    assert preview["input_duplicate_count"] == 1
    assert preview["time_range"]["from"] < preview["time_range"]["to"]
    assert preview["next_offset"] == 1

    filtered = import_preview(store, data, "conversations.json", title_filter="线路 b")
    assert filtered["conversation_count"] == 1
    ref = filtered["fragments"][0]["source_ref"]
    assert ref["conversation_id"] == "train-b"
    assert ref["title"] == "线路 B"
    assert ref["timestamp"].startswith("2023-11-14T")
    assert ref["message_id"] == "message"

    first = import_commit(store, data, "conversations.json", batch_id="batch", limit=1)
    assert first["inserted"] == 1 and first["next_offset"] == 1
    assert import_commit(store, data, "conversations.json", batch_id="batch", limit=1) == first
    second = import_commit(store, data, "conversations.json", batch_id="batch", offset=1, limit=1)
    assert second["inserted"] == 1 and second["next_offset"] is None

    full_preview = import_preview(store, data, "conversations.json")
    assert full_preview["duplicate_count"] == 2 and full_preview["new_count"] == 0
    dupe_batch = import_commit(store, bundle.getvalue(), "export.zip", batch_id="duplicates")
    assert dupe_batch["skipped"] == 2 and dupe_batch["inserted"] == 0
    assert import_rollback(store, "duplicates")["archived"] == 0
    assert len(list_inbox(store)["events"]) == 2

    rollback = import_rollback(store, "batch")
    assert rollback["archived"] == 2 and rollback["kept"] == 0
    assert import_rollback(store, "batch") == rollback
    assert not list_inbox(store)["events"]
    assert len(list_inbox(store, status="archived")["events"]) == 2
    with pytest.raises(StoreError, match="已撤销"):
        import_commit(store, data, "conversations.json", batch_id="batch", limit=1)


def test_memory_markdown_preview_preserves_reviewed_fragment_on_rollback(store):
    data = "# Saved Memories\n\n- 喜欢本地处理\n- 每次交接须附固定原件\n- 喜欢本地处理\n".encode()
    preview = import_preview(store, data, "saved-memories.md")
    assert preview["format"] == "saved_memories"
    assert preview["fragment_count"] == 2 and preview["input_duplicate_count"] == 1
    selected = import_preview(store, data, "saved-memories.md", title_filter="固定原件")
    assert selected["fragment_count"] == 1
    imported = import_commit(store, data, "saved-memories.md", batch_id="memory")
    first, second = imported["event_ids"]
    with store._transaction(write=True) as conn:
        conn.execute("UPDATE capture_events SET status = 'triaged' WHERE id = ?", (first,))
    rollback = import_rollback(store, "memory")
    assert rollback["kept_event_ids"] == [first]
    assert rollback["archived_event_ids"] == [second]


def test_scoped_replay_cannot_expose_another_project_event(store):
    original = store.create_project("Original")
    other = store.create_project("Other")
    capture(store, source="agent", idempotency_key="same-key", text="private", project_id=original["id"])
    scoped = Principal("runner", "agent", "write", frozenset({other["id"]}))
    with use_principal(scoped):
        assert list_inbox(store)["events"] == []
        with pytest.raises(AuthError) as denied:
            capture(store, source="agent", idempotency_key="same-key", text="same key", project_id=other["id"])
        assert denied.value.status == 403


class _Handler(SheetHandler):
    def log_message(self, fmt, *args):
        pass


@contextmanager
def _api(store):
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        server.store = store
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opener = build_opener(ProxyHandler({}))

        def call(path, data=None, token=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            request = Request(base + path, headers=headers,
                              data=None if data is None else json.dumps(data).encode())
            try:
                with opener.open(request, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                with error:
                    return error.code, json.load(error)

        try:
            yield server.server_port, call
        finally:
            server.shutdown()
            worker.join()


def test_capture_routes_deny_actor_spoofing_and_scope_changes(store):
    project = store.create_project("Allowed project")
    project_id = project["id"]
    denied_project = store.create_project("Denied project")["id"]
    token = create_token(store, actor_id="shortcut", actor_type="capture", role="write", allowed_projects=["*"])["token"]
    scoped = create_token(store, actor_id="reviewer", actor_type="human", role="write",
                          allowed_projects=[project_id])["token"]
    with _api(store) as (_, call):
        submitted = {"source": "chatgpt_capture", "text": "用户主动提交的片段", "idempotency_key": "selected",
                     "actor_id": "spoofed", "sensitivity": "confidential"}
        status, receipt = call("/api/capture", submitted, token)
        assert status == 201 and receipt["status"] == "inbox"
        event_id = receipt["event_id"]
        event = "/api/inbox/" + event_id
        duplicate, repeated = call("/api/capture", submitted, token)
        assert duplicate == 200 and repeated["event_id"] == event_id and not repeated["created"]
        cross_source, matched = call("/api/capture", {**submitted, "source": "agent", "source_ref": "nightly"}, token)
        assert cross_source == 200 and matched["event_id"] == event_id and not matched["created"]
        assert matched["duplicate_reason"] == "same_content"
        assert call("/api/inbox", token=token)[0] == 403
        assert call(event, token=scoped)[0] == 403
        assert call(event + "/assign", {"project_id": project_id}, scoped)[0] == 403
        _, queued = call(event + "/assign", {"project_id": project_id})
        assert queued["status"] == "queued" and queued["project_id"] == project_id
        assert call(event + "/assign", {"project_id": denied_project}, scoped)[0] == 403
        _, seen = call(event, token=scoped)
        assert seen["actor_id"] == "shortcut" and seen["text"] == submitted["text"]
        assert seen["sensitivity"] == "confidential" and seen["metadata"]["assigned_by"] == "local_owner"
        assert [(source["source_ref"], source["actor_id"]) for source in seen["duplicate_sources"]] == [
            ("nightly", "shortcut")
        ]
        _, archived = call(event + "/archive", {}, scoped)
        assert archived["status"] == "archived"
        assert archived["content_blob_sha256"] == seen["content_blob_sha256"]
        _, archived_detail = call(event, token=scoped)
        assert archived_detail["text"] == submitted["text"]
        assert call("/api/inbox", token=scoped)[1]["events"] == []


def test_capture_shortcut_script_and_gateway_import_routes(store):
    token = create_token(store, actor_id="shortcut", actor_type="capture", role="write", allowed_projects=["*"])["token"]
    program = Path(__file__).resolve().parents[1]
    shell = program / "integrations/macos-capture/capture.sh"
    if not Path("/bin/sh").is_file() or not shutil.which("shasum"):
        pytest.skip("macOS shortcut script requires POSIX shell and shasum")
    with _api(store) as (port, call):
        command_env = {**os.environ, "VEDA_CAPTURE_TOKEN": token, "VEDA_CAPTURE_PORT": str(port),
                       "VEDA_PYTHON": sys.executable}
        command_env.pop("VEDA_CAPTURE_PROJECT_ID", None)
        first = subprocess.run(["/bin/sh", str(shell)], input="主动选中的合成文本", text=True,
                               capture_output=True, check=True, env=command_env, timeout=10)
        second = subprocess.run(["/bin/sh", str(shell)], input="主动选中的合成文本", text=True,
                                capture_output=True, check=True, env=command_env, timeout=10)
        first_receipt, second_receipt = json.loads(first.stdout), json.loads(second.stdout)
        assert first_receipt["created"] and not second_receipt["created"]
        assert first_receipt["event_id"] == second_receipt["event_id"]
        body = {"filename": "Saved Memories.md", "batch_id": "memory-http",
                "content_base64": base64.b64encode(b"- A synthetic memory\n").decode()}
        assert call("/api/import/preview", body)[1]["fragment_count"] == 1
        assert call("/api/import/commit", body)[1]["inserted"] == 1
        assert call("/api/import/rollback", {"batch_id": "memory-http"})[1]["archived"] == 1


def test_import_rollback_rejects_pending_core_candidates_atomically(store):
    from veda_core import apply_proposal, get_proposal, propose_memory_update

    project_id = store.create_project("Synthetic proposal")["id"]
    document = b"- Accepted capture\n- Waiting for review"
    imported = import_commit(store, document, "memories.md", batch_id="proposals", project_id=project_id)
    recorded, pending = imported["event_ids"]
    applied_plan, open_plan = [
        propose_memory_update(store, project_id, source_event_id=event_id,
                              candidate_plan={"summary": "待核对候选", "records": [{"title": title}]})
        for event_id, title in ((recorded, "Accepted capture"), (pending, "Waiting for review"))
    ]
    apply_proposal(store, project_id, applied_plan["id"], 1, "adopted-1")
    report = import_rollback(store, "proposals")
    assert report["kept_event_ids"] == [recorded]
    assert report["archived_event_ids"] == [pending]
    assert report["rejected_proposal_ids"] == [open_plan["id"]]
    assert get_proposal(store, project_id, open_plan["id"])["status"] == "rejected"
    assert get_proposal(store, project_id, applied_plan["id"])["status"] == "applied"
    with pytest.raises(StoreError, match="rejected"):
        apply_proposal(store, project_id, open_plan["id"], 2, "no-longer-pending")


def test_defer_keep_resume_and_archive_retain_the_original(store):
    from veda_capture import triage_event, archive_event
    from veda_core import process_capture_job
    pid = store.create_project("收件箱演练")["id"]
    source = "核对修订前后的签名"
    eid = capture(store, source="manual", text=source, project_id=pid, idempotency_key="a")["event_id"]
    for state in ("later", "keep", "resume"):
        event = triage_event(store, eid, state)
        assert event["metadata"]["triage"] == state
        if state != "resume":
            process_capture_job(store, {"event_id": eid})
            assert get_event(store, eid)["status"] == "queued"
    archive_event(store, eid)
    assert get_event(store, eid)["text"] == source and not list_inbox(store)["events"]
