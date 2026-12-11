import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from veda_store import Store, StoreError
from veda_vault import bootstrap_vault, vault_info
from veda_workflow import configure_project_hooks, export_handoff_markdown, lifecycle_hint


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "veda.py"


def test_markdown_carries_exact_sources_delivery_roles_and_review_location(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名咨询试点", "核对审批规则")
    project_id = project["id"]
    minutes = "\n".join(["匿名审批试点"] * 6 + ["只同意常规申请。", "例外请单列。"]).encode()
    evidence = store.save_asset(project_id, project["version"], "source", "确认纪要.md", minutes, [], "第 7 行")
    record = store.save_record(project_id, evidence["version"], "decision", {
        "title": "仅审批环节采用", "body": "试行审批规则", "scope": "仅常规申请",
        "kind": "adopted", "source_type": "original", "source": "确认纪要.md 第 7 行",
        "quote": "只同意常规申请。\n例外请单列。", "reason": "主管确认当前范围",
        "confirmation": "original", "source_asset_id": evidence["id"],
    })
    earlier = store.save_asset(project_id, record["version"], "old", "蓝图.md", b"unselected version", [])
    blueprint = store.save_asset(project_id, earlier["version"], "new", "蓝图.md", b"selected version", [])
    demo = store.save_asset(project_id, blueprint["version"], "demo", "Demo.html", b"demo source", [])
    impact = store.save_delivery_impact(project_id, demo["version"], "impact", {
        "record_id": record["id"], "record_revision": record["revision"], "asset_id": blueprint["id"],
        "location": {"kind": "section", "value": "4.2 非常规审批"},
    })
    review = store.save_delivery_review(project_id, impact["version"], "review", {
        "impact_id": impact["id"], "record_revision": record["revision"], "result": "needs_changes",
        "evidence_asset_id": evidence["id"], "evidence_location": "第 8 行",
        "reviewer": "试点顾问", "conclusion": "例外申请须由业务再次确认",
    })
    receipt = store.save_handoff(project_id, review["version"], "shipment", {
        "done": "登记演示与当前蓝图", "checked": "已对照常规分支", "unchecked": "未核查例外分支",
        "next_step": "确认例外申请后修改第 4.2 节", "pending_items": ["请确认例外申请的范围"],
        "record_ids": [record["id"]],
        "assets": [{"role": "continue", "asset_id": blueprint["id"]}, {"role": "reference", "asset_id": demo["id"]}],
    })
    assert receipt["status"] == "published"
    with_review = export_handoff_markdown(store, project_id)
    assert all(value in with_review for value in (
        "**复核状态** 仍需修改", "例外申请须由业务再次确认", "**证据位置** 第 8 行", evidence["id"],
    ))

    version = store.save_record(project_id, receipt["version"], "revised", {
        "id": record["id"], "body": "未列入已登记交接的较新修订", "confirmation": "none",
    })["version"]
    markdown = export_handoff_markdown(store, project_id)
    contents = (
        "匿名咨询试点", f"**项目版本** {version}", f"**交接 ID** {receipt['id']}", "**请求编号** shipment",
        "登记演示与当前蓝图", "已对照常规分支", "未核查例外分支", "试行审批规则", "确认纪要.md 第 7 行",
        "只同意常规申请。", "例外请单列。", "仅常规申请", "主管确认当前范围", "底账标记为已核对原件",
        "**固定修订** 1", "**当前判断另有修订** 2", "4.2 非常规审批", "**复核状态** 未检查",
        "请确认例外申请的范围", "确认例外申请后修改第 4.2 节", "## 固定原件清单",
        "下次续改", "参考原件", "判断依据", evidence["id"], evidence["sha256"], blueprint["id"],
        blueprint["sha256"], demo["id"], demo["sha256"],
    )
    assert all(value in markdown for value in contents)
    assert earlier["id"] not in markdown and earlier["sha256"] not in markdown
    assert "未列入已登记交接的较新修订" not in markdown
    assert hashlib.sha256(store.asset(project_id, blueprint["id"])[1]).hexdigest() == blueprint["sha256"]
    assert store.asset(project_id, evidence["id"])[1].decode().splitlines()[6] == "只同意常规申请。"

    matched = export_handoff_markdown(store, project_id, "检查较新修订")
    assert all(value in matched for value in (
        "检查较新修订", "任务参考", "任务简报覆盖范围", "未列入已登记交接的较新修订", receipt["id"],
    ))


def test_markdown_legacy_checkpoint_and_cli_keep_the_recorded_version(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名设备验收")
    project_id = project["id"]
    record = store.save_record(project_id, project["version"], "basis", {
        "title": "设备到货", "body": "以前的交接判断", "source": "到货清单第 2 条",
    })
    asset = store.save_asset(project_id, record["version"], "file", "验收记录.md", b"reviewed version", [])
    stop = store.save_checkpoint(project_id, asset["version"], "stop", "检查到货单", "核对数量",
                                 asset_ids=[asset["id"]], record_ids=[record["id"]])
    store.save_record(project_id, stop["version"], "newer", {"id": record["id"], "body": "最近才录入"})

    output = tmp_path / "首次交接.md"
    command = [sys.executable, str(LAUNCHER), "--vault", str(tmp_path), "handoff-markdown",
               "--project-id", project_id, "--output", str(output)]
    subprocess.run(command, capture_output=True, check=True, timeout=15)
    rendered = output.read_text(encoding="utf-8")
    assert rendered == export_handoff_markdown(store, project_id)
    assert all(value in rendered for value in ("以前的交接判断", "到货清单第 2 条", asset["sha256"], "用途待确认", "核对数量"))
    assert "最近才录入" not in rendered
    assert subprocess.run(command, capture_output=True, timeout=15).returncode != 0
    assert output.read_text(encoding="utf-8") == rendered


def test_markdown_only_lists_unresolved_same_name_files_as_candidates(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("匿名蓝图试点")
    asset = store.save_asset(project["id"], project["version"], "former", "审批蓝图.md", b"version A", [])
    newer = store.save_asset(project["id"], asset["version"], "newer", "审批蓝图.md", b"version B", [])
    rendered = export_handoff_markdown(store, project["id"], "找回审批蓝图")
    assert "## 同名交付待选择" in rendered
    assert all(value in rendered for value in (asset["id"], asset["sha256"], newer["id"], newer["sha256"]))
    assert rendered.count("**用途** 同名待选") == 2
    assert "任务来源" not in rendered and "下次续改" not in rendered


@pytest.mark.skipif(os.name != "posix", reason="project hook hosts use POSIX command quoting")
@pytest.mark.parametrize(("host", "config_path"), [("codex", ".codex/hooks.json"), ("claude", ".claude/settings.local.json")])
def test_project_hook_install_is_idempotent_and_refuses_other_workspaces_and_moved_vaults(tmp_path, host, config_path):
    vault = bootstrap_vault(tmp_path / "匿名库", ROOT)
    store = Store(vault, create=False)
    project = store.create_project("匿名项目")
    another_project = store.create_project("另一个匿名项目")
    workspace = tmp_path / "项目目录 '$(exit 91)"
    workspace.mkdir()
    config = workspace / config_path
    config.parent.mkdir()
    existing = {"permissions": {"allow": ["Read"]}, "hooks": {
        "SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "true"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "true"}]}],
    }}
    config.write_text(json.dumps(existing), encoding="utf-8")
    config.chmod(0o640)
    options = {"vault": vault, "project_id": project["id"], "python": sys.executable, "launcher": LAUNCHER}
    installed = configure_project_hooks(host, workspace, **options)
    assert installed["enabled"] and installed["changed"]
    first = config.read_bytes()
    assert not configure_project_hooks(host, workspace, **options)["changed"]
    assert config.read_bytes() == first
    assert config.stat().st_mode & 0o777 == 0o640
    merged = json.loads(first)
    assert merged["permissions"] == existing["permissions"] and merged["hooks"]["UserPromptSubmit"] == existing["hooks"]["UserPromptSubmit"]
    assert merged["hooks"]["SessionStart"][0] == existing["hooks"]["SessionStart"][0]

    def event(name, cwd=workspace, **data):
        command = merged["hooks"][name][-1]["hooks"][0]["command"]
        reply = subprocess.run(command, shell=True, capture_output=True, check=True, text=True, timeout=15,
                               input=json.dumps({"hook_event_name": name, "cwd": str(cwd), **data}))
        return json.loads(reply.stdout)

    startup = event("SessionStart", source="startup", transcript_path="/missing/private-transcript.jsonl")
    hint = startup["hookSpecificOutput"]["additionalContext"]
    assert all(value in hint for value in (project["id"], installed["vault_id"], installed["vault_location"], "veda_task_context"))
    assert another_project["id"] not in hint and "private-transcript" not in hint
    child = workspace / "可能是另一项目"
    child.mkdir()
    assert event("SessionStart", cwd=child) == {}
    assert event("Stop", cwd=tmp_path) == {}
    assert event("Stop", stop_hook_active=True) == {}

    # A copied binding at another directory or a symlink replacing a moved vault cannot open the old context.
    moved = vault.rename(tmp_path / "搬迁后的库")
    vault.symlink_to(moved, target_is_directory=True)
    moved_hint = event("SessionStart")
    assert set(moved_hint) == {"systemMessage"} and project["id"] not in moved_hint["systemMessage"]

    replacement = configure_project_hooks(host, workspace, **dict(options, vault=moved, project_id=another_project["id"]))
    assert replacement["changed"] and replacement["vault_location"] != installed["vault_location"]
    assert replacement["vault_id"] == installed["vault_id"]
    merged = json.loads(config.read_text(encoding="utf-8"))
    assert len(merged["hooks"]["SessionStart"]) == 2 and len(merged["hooks"]["Stop"]) == 1
    rebound = event("SessionStart")["hookSpecificOutput"]["additionalContext"]
    assert another_project["id"] in rebound and project["id"] not in rebound
    assert configure_project_hooks(host, workspace)["changed"]
    assert not configure_project_hooks(host, workspace)["changed"]
    assert json.loads(config.read_text(encoding="utf-8")) == existing


@pytest.mark.skipif(os.name != "posix", reason="project hook hosts use POSIX command quoting")
def test_hook_scope_check_preserves_unusable_or_global_config(tmp_path, monkeypatch):
    store = Store(tmp_path / "vault")
    project = store.create_project("仅测试项目")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    config_dir = workspace / ".codex"
    config_dir.mkdir()
    config = config_dir / "hooks.json"
    malformed = b'{"hooks": {}, "hooks": {}}\n'
    config.write_bytes(malformed)
    options = {"vault": store.vault_path, "project_id": project["id"], "python": sys.executable, "launcher": LAUNCHER}
    with pytest.raises(StoreError, match="没有这个项目"):
        configure_project_hooks("codex", workspace, **dict(options, project_id="wrong-project"))
    with pytest.raises(OSError, match="重复"):
        configure_project_hooks("codex", workspace, **options)
    assert config.read_bytes() == malformed
    monkeypatch.setenv("CODEX_HOME", str(config_dir))
    with pytest.raises(OSError, match="CODEX_HOME"):
        configure_project_hooks("codex", workspace, **options)
    with pytest.raises(OSError, match="独立的项目工作目录"):
        configure_project_hooks("codex", home_dir, **options)
    assert not (home_dir / ".codex").exists()


def test_stop_warns_with_latest_scoped_receipts_without_continuing(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("当前试点")
    other = store.create_project("另一个试点")
    written = store.save_handoff(project["id"], project["version"], "saved", {"done": "完成交付"})
    pending = store.save_handoff(project["id"], written["version"], "pending", {
        "next_step": "选定演示版本", "assets": [{"role": "continue", "name": "Demo.html"}],
    })
    unrelated = store.save_handoff(other["id"], other["version"], "outsider", {"done": "不相关"})
    info = vault_info(tmp_path, include_location=True)
    payload = {"hook_event_name": "Stop", "cwd": str(tmp_path.resolve()), "stop_hook_active": False,
               "last_assistant_message": "请勿转发本轮文本", "transcript_path": "/missing/never_open.jsonl"}
    reply = lifecycle_hint(payload, workspace=tmp_path.resolve(), vault=tmp_path, project_id=project["id"],
                           vault_id=info["vault_id"], vault_location=info["vault_location"])
    assert set(reply) == {"systemMessage"}
    assert written["id"] in reply["systemMessage"] and pending["id"] in reply["systemMessage"]
    assert unrelated["id"] not in reply["systemMessage"] and "请勿转发" not in reply["systemMessage"]
    stale = lifecycle_hint(dict(payload, hook_event_name="SessionStart"), workspace=tmp_path.resolve(), vault=tmp_path,
                           project_id="missing-project", vault_id=info["vault_id"], vault_location=info["vault_location"])
    assert set(stale) == {"systemMessage"}


def test_stop_reports_known_changed_delivery_without_scanning_workspace(tmp_path):
    store = Store(tmp_path / "ledger")
    project = store.create_project("匿名试点")
    project_id = project["id"]
    record = store.save_record(project_id, project["version"], "pending-customer", {
        "title": "财务待确认", "kind": "open", "body": "范围尚未明确",
    })
    blueprint = store.save_asset(project_id, record["version"], "blueprint", "蓝图.md", b"approved", [])
    demo = store.save_asset(project_id, blueprint["version"], "demo", "Demo.html", b"approved demo", [])
    receipt = store.save_handoff(project_id, demo["version"], "done", {
        "done": "已交接", "assets": [
            {"role": "continue", "asset_id": blueprint["id"]}, {"role": "continue", "asset_id": demo["id"]},
        ],
    })
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "蓝图.md").write_bytes(b"revised, not registered")
    unnamed = tmp_path / "other.html"
    unnamed.write_bytes(b"outside the bound workspace")
    (workspace / "Demo.html").symlink_to(unnamed)
    (workspace / "未跟踪的新文档.md").write_bytes(b"undiscovered")
    info = vault_info(store.data_dir, include_location=True)
    result = lifecycle_hint({"hook_event_name": "Stop", "cwd": str(workspace.resolve())},
                            workspace=workspace.resolve(), vault=store.data_dir, project_id=project_id,
                            vault_id=info["vault_id"], vault_location=info["vault_location"])
    message = result["systemMessage"]
    assert "财务待确认" in message
    assert f"上次选定续改《蓝图.md》 · 文件登记版本 v{blueprint['version']}" in message
    assert "工作区可能有未登记的交付《蓝图.md》" in message
    assert "工作区可能有未登记的交付《Demo.html》" not in message
    assert "未跟踪的新文档.md" not in message
    assert store.context(project_id)["project"]["version"] == receipt["version"]
