"""MCP protocol tests against subprocesses with isolated temporary vaults."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
from mcp import Client, ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from veda_content import MAX_FILE_BYTES
from veda_auth import create_token
from veda_store import Store
from veda_vault import bootstrap_vault, vault_info


ROOT = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, str(ROOT / "veda_mcp.py")]
EXPECTED_TOOLS = {
    "veda_vault_info",
    "veda_list_projects",
    "veda_create_project",
    "veda_get_context",
    "veda_read_asset",
    "veda_read_asset_bytes",
    "veda_save_record",
    "veda_save_asset",
    "veda_register_file",
    "veda_save_checkpoint",
    "veda_list_knowledge",
    "veda_task_context",
    "veda_save_method",
    "veda_reuse_method",
    "veda_preview_handoff",
    "veda_save_handoff",
    "veda_get_handoff",
    "veda_save_delivery_impact",
    "veda_save_delivery_review",
    "veda_delivery_reviews",
    "veda_record_revisions",
    "veda_export_handoff",
    "veda_export_context_pack",
    "veda_propose_update",
    "veda_prepare_packet",
    "veda_manage_proposal",
    "veda_capture",
    "veda_search",
    "veda_propose_profile",
    "veda_search_foundation",
    "veda_save_foundation",
    "veda_reuse_foundation",
    "veda_check_conflict",
    "veda_submit_outcome",
}


def _test_environment(data_dir):
    return dict(get_default_environment(), VEDA_DATA_DIR=str(data_dir))


@asynccontextmanager
async def _http_server(env):
    with socket.socket() as port_finder:
        port_finder.bind(("127.0.0.1", 0))
        port = port_finder.getsockname()[1]

    with tempfile.TemporaryFile() as log, subprocess.Popen(
        [*COMMAND, "--transport", "streamable-http", "--port", str(port)], cwd=ROOT, env=env,
        stdout=log, stderr=log,
    ) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    break
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.05)
                else:
                    writer.close()
                    await writer.wait_closed()
                    break
            else:
                raise AssertionError("HTTP server never became ready")
            if process.poll() is not None:
                log.seek(0)
                raise AssertionError(log.read().decode(errors="replace"))
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


class McpStdioSmokeTest(unittest.TestCase):
    def test_initialize_list_and_call(self) -> None:
        with tempfile.TemporaryDirectory(prefix="veda-mcp-test-") as data_dir:
            asyncio.run(self._exercise(data_dir))

    def test_recheck_superseded_evidence_requires_identified_human(self) -> None:
        async def validate(data_dir):
            store = Store(data_dir)
            project = store.create_project("Test evidence review")
            pid = project["id"]
            old = store.save_asset(pid, project["version"], "old", "source.md", b"rule one", [])
            record = store.save_record(pid, old["version"], "initial", {
                "title": "Rule", "body": "rule one", "source_type": "original",
                "confirmation": "original", "source_asset_id": old["id"], "source": "L1", "quote": "rule one",
            })
            new = store.save_asset(pid, record["version"], "new", "source.md", b"rule two", [],
                                   replaces_asset_id=old["id"])
            patch = {"id": record["id"], "body": "rule two", "confirmation": "original",
                     "source_asset_id": new["id"], "source": "L1", "quote": "rule two"}
            call = {"project_id": pid, "expected_version": new["version"], "request_id": "recheck", "record": patch}

            parameters = StdioServerParameters(
                command=COMMAND[0], args=COMMAND[1:], cwd=ROOT, env=_test_environment(data_dir),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    denied = await session.call_tool("veda_save_record", call)
                    self.assertTrue(denied.is_error)
                    self.assertIn("人工复核确认", denied.content[0].text)
            token = create_token(store, name="Test reviewer", actor_type="human",
                                 role="write", allowed_projects=[pid])["token"]
            async with _http_server(_test_environment(data_dir)) as url:
                async with (
                    httpx2.AsyncClient() as http,
                    Client(streamable_http_client(url, http_client=http), mode="auto") as anonymous,
                ):
                    denied = await anonymous.call_tool("veda_save_record", call)
                    self.assertTrue(denied.is_error)
                async with (
                    httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
                    Client(streamable_http_client(url, http_client=http), mode="auto") as human,
                ):
                    approved = await human.call_tool("veda_save_record", call)
                    self.assertFalse(approved.is_error, approved.content)
            self.assertFalse(store.context(pid)["records"][0].get("evidence_stale"))

        with tempfile.TemporaryDirectory(prefix="veda-mcp-review-test-") as data_dir:
            asyncio.run(validate(data_dir))

    async def _exercise(self, data_dir: str) -> None:
        parameters = StdioServerParameters(
            command=COMMAND[0],
            args=COMMAND[1:],
            cwd=ROOT,
            env=_test_environment(data_dir),
        )
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialized = await session.initialize()
                self.assertIn("veda_read_asset_bytes", initialized.instructions)
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                self.assertEqual(EXPECTED_TOOLS, names)
                read_only = {t.name for t in listed.tools if t.annotations and t.annotations.read_only_hint}
                self.assertIn("veda_task_context", read_only)
                self.assertIn("veda_preview_handoff", read_only)
                self.assertNotIn("veda_save_handoff", read_only)
                info = (await session.call_tool("veda_vault_info", {})).structured_content
                self.assertEqual(info["transport"], "stdio")
                self.assertIsNone(info["vault_id"])
                self.assertTrue(info["capabilities"]["register_local_file"])

                called = await session.call_tool("veda_list_projects", {})
                self.assertFalse(called.is_error)

                created = await session.call_tool(
                    "veda_create_project", {"name": "MCP smoke", "goal": "protocol"}
                )
                self.assertFalse(created.is_error)
                project_id = created.structured_content["id"]
                compact = await session.call_tool("veda_get_context", {"project_id": project_id})
                self.assertFalse(compact.is_error)
                self.assertNotIn("history", compact.structured_content)
                historical = await session.call_tool(
                    "veda_get_context", {"project_id": project_id, "include_history": True}
                )
                self.assertFalse(historical.is_error)
                self.assertIn("history", historical.structured_content)

                draft = Path(data_dir) / "审稿.md"
                fixed = "范围\r\n先核对本机交接\r\n验收\r\n".encode()
                draft.write_bytes(fixed)
                record = await session.call_tool("veda_save_record", {
                    "project_id": project_id, "expected_version": compact.structured_content["project"]["version"],
                    "request_id": "scope", "record": {"title": "范围", "kind": "adopted", "body": "先核对本机交接"},
                })
                self.assertFalse(record.is_error)
                receipt = record.structured_content
                registered = await session.call_tool("veda_register_file", {
                    "project_id": project_id, "expected_version": receipt["version"], "request_id": "draft",
                    "path": str(draft), "record_ids": [receipt["id"]],
                })
                self.assertFalse(registered.is_error)
                asset = registered.structured_content
                draft.write_text("编辑中的工作副本", encoding="utf-8")
                page = await session.call_tool("veda_read_asset", {
                    "project_id": project_id, "asset_id": asset["id"], "start_line": 2, "limit": 1,
                })
                self.assertFalse(page.is_error)
                self.assertEqual(page.structured_content["text"], "L2  先核对本机交接")
                self.assertEqual(page.structured_content["sha256"], hashlib.sha256(fixed).hexdigest())
                self.assertEqual(page.structured_content["next_line"], 3)
                searched = await session.call_tool("veda_read_asset", {
                    "project_id": project_id, "asset_id": asset["id"], "query": "本机交接",
                })
                self.assertFalse(searched.is_error)
                self.assertEqual(searched.structured_content["match_count"], 1)
                self.assertEqual(searched.structured_content["matched_lines"], [2])
                checkpoint = await session.call_tool("veda_save_checkpoint", {
                    "project_id": project_id, "expected_version": asset["version"], "request_id": "handoff",
                    "done": "检查了范围", "next_step": "核对验收段落", "checked": "第二行",
                    "asset_ids": [asset["id"]], "record_ids": [receipt["id"]],
                })
                self.assertFalse(checkpoint.is_error)

                extract = {
                    "project_id": project_id, "expected_version": checkpoint.structured_content["version"],
                    "request_id": "extract", "record_id": receipt["id"], "record_revision": receipt["revision"],
                }
                omitted_method = await session.call_tool("veda_save_method", extract)
                self.assertTrue(omitted_method.is_error)
                method = {"title": "项目交付的核对次序", "steps": "固定版本，核对引用", "applies_when": "跨会话交付", "recheck": "有新修订时"}
                saved_method = await session.call_tool("veda_save_method", {**extract, "method": method})
                self.assertFalse(saved_method.is_error)
                source_version = saved_method.structured_content["version"]

                knowledge = await session.call_tool("veda_list_knowledge", {"project_id": project_id})
                self.assertFalse(knowledge.is_error)
                self.assertTrue(knowledge.structured_content["items"][0]["method_current"])
                self.assertEqual(knowledge.structured_content["items"][0]["assets"][0]["id"], asset["id"])
                target = (await session.call_tool("veda_create_project", {"name": "新项目"})).structured_content
                reused = await session.call_tool("veda_reuse_method", {
                    "project_id": target["id"], "expected_version": target["version"], "request_id": "bring-method",
                    "source_project_id": project_id, "source_record_id": receipt["id"],
                    "source_revision": receipt["revision"], "method_version": source_version,
                    "task": "接手续签交付",
                })
                self.assertFalse(reused.is_error)
                candidate_context = await session.call_tool("veda_task_context", {
                    "project_id": target["id"], "task": "接手续签交付", "record_ids": [reused.structured_content["id"]],
                })
                self.assertFalse(candidate_context.is_error)
                candidate = candidate_context.structured_content["items"][0]
                self.assertEqual(candidate["record"]["kind"], "draft")
                self.assertEqual(candidate["record"]["body"], method["steps"])
                self.assertEqual(candidate["sources"], [])

                withdrawn = await session.call_tool("veda_save_method", {
                    **extract, "expected_version": source_version, "request_id": "withdraw", "method": None,
                })
                self.assertFalse(withdrawn.is_error)
                source_version = withdrawn.structured_content["version"]

        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as fresh:
                await fresh.initialize()
                resumed = await fresh.call_tool("veda_get_context", {"project_id": project_id})
                self.assertFalse(resumed.is_error)
                context = resumed.structured_content
                self.assertEqual(context["project"]["version"], source_version)
                self.assertEqual(context["checkpoint"]["version"], checkpoint.structured_content["version"])
                self.assertEqual(context["checkpoint"]["asset_ids"], [asset["id"]])
                self.assertEqual(context["checkpoint"]["next_step"], "核对验收段落")
                task_context = await fresh.call_tool("veda_task_context", {"project_id": project_id, "task": "继续项目"})
                self.assertFalse(task_context.is_error)
                task = task_context.structured_content
                self.assertIn("核对验收段落", task["brief"])
                self.assertIsNone(task["items"][0]["method"])
                self.assertEqual(task["items"][0]["sources"][0]["sha256"], hashlib.sha256(fixed).hexdigest())
                pending_audit = await fresh.call_tool("veda_task_context", {
                    "project_id": project_id, "task": "列全待确认事项", "purpose": "pending",
                })
                self.assertFalse(pending_audit.is_error)
                self.assertEqual(pending_audit.structured_content["coverage"]["selection"], "pending_all")
                self.assertEqual(len(pending_audit.structured_content["items"]), 1)


class McpHttpTest(unittest.TestCase):
    def test_delivery_handoff_across_stdio_http_and_markdown(self):
        with tempfile.TemporaryDirectory(prefix="veda-handoff-clients-") as folder:
            asyncio.run(self._handoff_clients(_test_environment(folder)))

    async def _handoff_clients(self, env):
        parameters = StdioServerParameters(command=COMMAND[0], args=COMMAND[1:], cwd=ROOT, env=env)
        async with stdio_client(parameters) as streams, ClientSession(*streams) as first:
            await first.initialize()
            project = await self._call(first, "veda_create_project", {"name": "匿名交接"})
            project_id = project["id"]
            base = {"project_id": project_id, "expected_version": project["version"]}
            decision = await self._call(first, "veda_save_record", {**base, "request_id": "question", "record": {
                "title": "费用范围", "kind": "open", "body": "课题仍待书面确认",
            }})
            base["expected_version"] = decision["version"]
            files = []
            for key, data in [("accepted", b"reviewed baseline"), ("later", b"discarded experiment")]:
                files.append(await self._call(first, "veda_save_asset", {
                    **base, "request_id": key, "name": "蓝图.md", "content_base64": base64.b64encode(data).decode(),
                }))
                base["expected_version"] = files[-1]["version"]
            hit = await self._call(first, "veda_save_delivery_impact", {**base, "request_id": "impact", "impact": {
                "asset_id": files[0]["id"], "record_id": decision["id"], "record_revision": decision["revision"],
                "location": {"kind": "section", "value": "待确认科目"},
            }})
            base["expected_version"] = hit["version"]
            review = await self._call(first, "veda_save_delivery_review", {**base, "request_id": "review", "review": {
                "impact_id": hit["id"], "record_revision": hit["required_revision"], "result": "needs_changes",
                "evidence_asset_id": files[0]["id"], "evidence_location": "待确认科目段", "conclusion": "等待财务签回",
                "reviewer": "试点复核人",
            }})
            base["expected_version"] = review["version"]
            payload = {"done": "登记蓝图", "next_step": "复查财务回函", "pending_items": ["财务未确认"],
                       "record_ids": [decision["id"]], "assets": [
                           {"asset_id": files[0]["id"], "sha256": files[0]["sha256"], "role": "continue"},
                           {"asset_id": files[1]["id"], "role": "reference"}]}
            preview = await self._call(first, "veda_preview_handoff", {**base, "handoff": payload})
            self.assertEqual(preview["status"], "ready")
            receipt = await self._call(first, "veda_save_handoff", {**base, "request_id": "finish", "handoff": payload})
            self.assertEqual(receipt["status"], "published")
        async with _http_server(env) as url, httpx2.AsyncClient(trust_env=False) as http, \
                Client(streamable_http_client(url, http_client=http), mode="auto") as reader:
            run = await self._call(reader, "veda_get_handoff", {"project_id": project_id, "request_id": "finish"})
            self.assertEqual(run["checkpoint"]["id"], receipt["checkpoint"]["id"])
            brief = await self._call(reader, "veda_task_context", {"project_id": project_id, "task": "继续项目"})
            self.assertEqual(brief["project"]["version"], receipt["version"])
            pins = await self._call(reader, "veda_delivery_reviews", {"project_id": project_id, "include_history": True})
            self.assertEqual([(p["asset_id"], p["status"], p["location"]["value"]) for p in pins["impacts"]],
                             [(files[0]["id"], "needs_changes", "待确认科目")])
            exports = await self._call(reader, "veda_export_handoff", {"project_id": project_id})
            for value in (receipt["checkpoint"]["id"], files[0]["sha256"], files[1]["sha256"], "财务未确认", "待确认科目段"):
                self.assertIn(value, exports["markdown"])

    async def _call(self, session, name, args=None):
        result = await session.call_tool(name, args or {})
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    def test_default_loopback_host_and_origin_checks(self):
        with tempfile.TemporaryDirectory(prefix="veda-mcp-http-") as folder:
            asyncio.run(self._local_http(folder))

    async def _local_http(self, folder):
        async with _http_server(_test_environment(folder)) as url, httpx2.AsyncClient(trust_env=False) as http:
            async with Client(streamable_http_client(url, http_client=http), mode="auto") as client:
                self.assertIn(client.protocol_version, MODERN_PROTOCOL_VERSIONS)
                info = await self._call(client, "veda_vault_info")
                self.assertEqual(info["transport"], "streamable-http")
                self.assertFalse(info["capabilities"]["register_local_file"])
                project = await self._call(client, "veda_create_project", {"name": "现代 URL 客户端"})
                file = Path(folder) / "仅服务器可见.txt"
                file.write_text("server-only", encoding="utf-8")
                denied = await client.call_tool("veda_register_file", {
                    "project_id": project["id"], "expected_version": project["version"],
                    "request_id": "denied-modern", "path": str(file),
                })
                self.assertTrue(denied.is_error)

            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            bad_host = await http.post(url, json=message, headers={"Host": "invalid.example"})
            self.assertEqual(bad_host.status_code, 421)
            bad_origin = await http.post(url, json=message, headers={"Origin": "https://invalid.example"})
            self.assertEqual(bad_origin.status_code, 403)

    def test_bearer_http_roundtrip_full_size(self):
        with tempfile.TemporaryDirectory(prefix="veda-mcp-http-") as folder:
            asyncio.run(self._authenticated_http(Path(folder)))

    async def _authenticated_http(self, folder):
        selected = bootstrap_vault(folder / "Portable vault", ROOT)
        marker = vault_info(selected)
        token = secrets.token_urlsafe(32)
        env = dict(_test_environment(folder / "unused-fallback"), VEDA_VAULT=str(selected), VEDA_MCP_BEARER_TOKEN=token)
        local_info = json.loads(subprocess.check_output(
            [sys.executable, str(selected / "veda.py"), "info"], cwd=folder, env=env, text=True, timeout=5,
        ))
        private_file = folder / "本机文件.txt"
        private_file.write_text("server-only", encoding="utf-8")

        async with _http_server(env) as url, httpx2.AsyncClient(trust_env=False, timeout=20) as http:
            unauthorized = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(unauthorized.status_code, 401)
            self.assertEqual(unauthorized.headers.get("www-authenticate"), "Bearer")
            wrong = await http.get(url, headers={"Authorization": "Bearer wrong"})
            self.assertEqual(wrong.status_code, 401)
            http.headers["Authorization"] = f"Bearer {token}"

            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=20) as session:
                    initialized = await session.initialize()
                    self.assertEqual(initialized.server_info.name, "veda")
                    self.assertEqual(EXPECTED_TOOLS, {tool.name for tool in (await session.list_tools()).tools})
                    info = await self._call(session, "veda_vault_info")
                    self.assertEqual(info["vault_id"], marker["vault_id"])
                    self.assertEqual(info["format_version"], marker["format_version"])
                    self.assertEqual(info["vault_location"], local_info["vault_location"])
                    self.assertRegex(info["vault_location"], r"^[0-9a-f]{64}$")
                    self.assertFalse(info["capabilities"]["register_local_file"])
                    self.assertNotIn("path", info)
                    self.assertNotIn(str(selected), json.dumps(info))
                    self.assertNotIn(token, json.dumps(info))

                    project = await self._call(session, "veda_create_project", {"name": "HTTP evidence"})
                    project_args = {"project_id": project["id"], "expected_version": project["version"]}
                    denied = await session.call_tool("veda_register_file", {
                        **project_args, "request_id": "denied", "path": str(private_file),
                    })
                    self.assertTrue(denied.is_error)
                    self.assertIn("stdio", denied.content[0].text)

                    record = await self._call(session, "veda_save_record", {
                        **project_args, "request_id": "review", "record": {"title": "二进制验收表"},
                    })
                    original = bytes(range(256)) * (MAX_FILE_BYTES // 256)
                    digest = hashlib.sha256(original).hexdigest()
                    args = {
                        **project_args, "expected_version": record["version"], "request_id": "deliver",
                        "name": "二进制验收表.bin", "record_ids": [record["id"]],
                        "content_base64": base64.b64encode(original).decode("ascii"),
                    }
                    asset = await self._call(session, "veda_save_asset", args)
                    self.assertEqual(asset["sha256"], digest)
                    self.assertEqual(asset["size"], MAX_FILE_BYTES)
                    self.assertEqual(asset["version"], record["version"] + 1)
                    self.assertLess(len(json.dumps(asset)), 1024)
                    self.assertEqual(await self._call(session, "veda_save_asset", args), asset)

                    changed = await session.call_tool("veda_save_asset", {**args, "content_base64": "eA=="})
                    stale = await session.call_tool("veda_save_asset", {
                        **args, "request_id": "stale", "content_base64": "eA==",
                    })
                    self.assertTrue(changed.is_error)
                    self.assertIn("status=409", stale.content[0].text)
                    oversized = await session.call_tool("veda_save_asset", {
                        **args, "expected_version": asset["version"], "request_id": "too-big",
                        "content_base64": base64.b64encode(original + b"x").decode("ascii"),
                    })
                    self.assertIn("status=413", oversized.content[0].text)
                    context = await self._call(session, "veda_get_context", {"project_id": project["id"]})
                    self.assertEqual(context["project"]["version"], asset["version"])
                    self.assertEqual([item["id"] for item in context["assets"]], [asset["id"]])

                    task = await self._call(session, "veda_task_context", {
                        "project_id": project["id"], "task": "二进制验收表", "purpose": "delivery",
                        "record_ids": [record["id"]],
                    })
                    source = task["items"][0]["sources"][0]
                    self.assertEqual(source["id"], asset["id"])
                    self.assertEqual(source["sha256"], digest)
                    source_args = {"project_id": project["id"], "asset_id": source["id"]}
                    outside = await session.call_tool("veda_read_asset_bytes", {
                        **source_args, "offset": MAX_FILE_BYTES + 1,
                    })
                    self.assertIn("status=416", outside.content[0].text)
                    invalid_offset = await session.call_tool("veda_read_asset_bytes", {**source_args, "offset": True})
                    self.assertTrue(invalid_offset.is_error)

                    downloaded = bytearray()
                    offset = 0
                    limit = info["capabilities"]["max_download_page_bytes"] - 2
                    while offset is not None:
                        page = await self._call(session, "veda_read_asset_bytes", {
                            **source_args, "offset": offset, "limit": limit,
                        })
                        self.assertEqual((page["asset_id"], page["offset"], page["size"], page["sha256"]),
                                         (asset["id"], offset, MAX_FILE_BYTES, digest))
                        chunk = base64.b64decode(page["content_base64"], validate=True)
                        self.assertEqual(len(chunk), min(limit, MAX_FILE_BYTES - offset))
                        self.assertEqual(page["end_offset"], offset + len(chunk))
                        self.assertEqual(page["next_offset"], page["end_offset"] if page["end_offset"] < MAX_FILE_BYTES else None)
                        downloaded.extend(chunk)
                        offset = page["next_offset"]
                    self.assertTrue(downloaded == original, "Original bytes changed in transport")

        self.assertFalse((folder / "unused-fallback").exists())

    def test_rejects_invalid_transport_parameters(self):
        with tempfile.TemporaryDirectory(prefix="veda-mcp-cli-") as folder:
            env = _test_environment(folder)
            for args, message, extra_env in (
                (["--transport", "sse"], "invalid choice", {}),
                (["--port", "8767"], "requires --transport streamable-http", {}),
                (["--transport", "streamable-http", "--port", "0"], "between 1 and 65535", {}),
                (["--transport", "streamable-http"], "must be a nonempty bearer token", {"VEDA_MCP_BEARER_TOKEN": ""}),
            ):
                with self.subTest(args=args):
                    result = subprocess.run(
                        [*COMMAND, *args], cwd=ROOT, env=env | extra_env, capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(message, result.stderr)
                    self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
