"""Veda MCP server over stdio or loopback Streamable HTTP.

The module deliberately contains only the MCP adapter.  Storage, file
decoding and line pagination live in :mod:`veda_store` and :mod:`veda_content`
so the same rules are used by the browser and by an MCP client.

Run it with::

    uv run python veda_mcp.py

Use ``--transport streamable-http`` to listen on ``127.0.0.1:8767/mcp``.
Set ``VEDA_MCP_BEARER_TOKEN`` to require that token on HTTP requests.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations
from pydantic import StrictInt
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from veda_auth import (
    AuthError, authenticate, principal, require_capture, require_project, require_unrestricted,
    require_write, require_writer_type, use_principal,
)
from veda_content import MAX_FILE_BYTES, load_local_file, read_page
from veda_core import (
    apply_proposal,
    get_policy,
    get_proposal,
    list_proposals,
    propose_memory_update,
    reject_proposal,
    revert_proposal,
)
from veda_providers import ProviderError
from veda_store import Store, StoreError
from veda_tasks import build_task_context
from veda_workflow import export_handoff_markdown
from veda_vault import APP_VERSION, VaultError, vault_info


DEFAULT_PAGE_LINES = 80
MAX_PAGE_LINES = 200
DEFAULT_PAGE_BYTES = 64 * 1024
MAX_PAGE_BYTES = 256 * 1024
MAX_BASE64_LENGTH = 4 * ((MAX_FILE_BYTES + 2) // 3)
# The SDK limit includes the JSON-RPC envelope, encoded bytes and asset metadata.
MAX_HTTP_BODY_BYTES = 24 * 1024 * 1024
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8767
HTTP_PATH = "/mcp"
LOCAL_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

SERVER_INSTRUCTIONS = """Veda stores project records, evidence and handoffs.

Use veda_vault_info to check the selected vault and available file operations.
When copies share a vault_id, compare vault_location with the local CLI's
info result to identify the selected folder.
Select the project with veda_list_projects, then call veda_task_context with
the actual task and purpose (meeting, delivery, handoff or pending). Use
purpose="pending" to enumerate all unconfirmed items and unchecked deliveries
without the 6-item cap. Use its brief to resume work. For a project-wide view
use veda_get_context, and request include_history=true when earlier revisions
are relevant.

Verify excerpts with veda_read_asset (supports text, Markdown, DOCX, PPTX and
XLSX) and cite the fixed filename and line, paragraph, slide, sheet or table
location. For complete originals use veda_read_asset_bytes
with the same project_id and asset_id. Start at offset 0, decode each base64
page independently and continue with next_offset until it is null. Use a smaller
limit when the client has a lower tool output cap. Verify the
assembled byte count and full SHA-256 against the returned size and sha256.

Use veda_save_record for judgments with source, scope and confirmation. Keep
firsthand evidence, reported statements, inferences and outstanding decisions
identifiable. Preserve an existing record ID when correcting its judgment.
Use veda_save_method for explicitly generalized methods. A veda_reuse_method
result is a draft for rechecking against the receiving project's evidence.

Save the actual delivered bytes with veda_save_asset, or use veda_register_file
on local stdio for a file on the same machine. At handoff, use veda_preview_handoff
and veda_save_handoff. Identify the exact assets to continue versus reference.
Read veda_get_handoff for the progress receipt. Only published is a final handoff.
To review a particular page or scene, use veda_save_delivery_impact and
veda_save_delivery_review, then confirm its status with veda_delivery_reviews.
Use veda_export_handoff to give a person or a new assistant a Markdown copy.
Use the current project version as expected_version. Retry the same payload with
the same request_id. After a version conflict, reread the project and decide
whether to resubmit. Report a write as saved when its receipt returns.
"""


_HTTP_AUTH_SCOPE: ContextVar[Scope | None] = ContextVar("veda_http_auth_scope", default=None)

_READ_TOOLS = {
    "veda_vault_info", "veda_list_projects", "veda_get_context", "veda_list_knowledge",
    "veda_task_context", "veda_read_asset", "veda_read_asset_bytes", "veda_preview_handoff",
    "veda_get_handoff", "veda_delivery_reviews", "veda_record_revisions", "veda_export_handoff",
    "veda_search", "veda_check_conflict",
}


def _authorize_tool(params):
    name = params.get("name")
    raw_arguments = params.get("arguments")
    arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
    if name == "veda_capture":
        require_capture(arguments.get("project_id"))
        return
    require_writer_type()
    if "project_id" in arguments and not (name == "veda_search" and arguments["project_id"] is None):
        require_project(arguments["project_id"])
    if name == "veda_task_context" and arguments.get("include_profile") is True:
        require_unrestricted()
    if name == "veda_reuse_method":
        require_project(arguments.get("source_project_id"))
    if name == "veda_create_project":
        require_unrestricted()
    if name == "veda_manage_proposal":
        if arguments.get("action", "list") in ("list", "get", "policy"):
            return
    if not isinstance(name, str) or name not in _READ_TOOLS:
        require_write()


async def _gateway_tool_context(ctx, call_next):
    if ctx.request is None:
        return await call_next(ctx)  # stdio inherits local shell authority
    identity = ctx.request.scope.get("veda.identity")
    if identity is None:  # Fail closed on an HTTP adapter without the Gateway wrapper.
        raise MCPError(code=401, message="此连接需要 Bearer 令牌。")
    with use_principal(identity):
        if ctx.method == "tools/call":
            try:
                _authorize_tool(ctx.params or {})
            except AuthError as error:
                ctx.request.scope["veda.auth_status"] = error.status
                raise MCPError(code=error.status, message=str(error)) from None
        marker = _HTTP_AUTH_SCOPE.set(ctx.request.scope)
        try:
            return await call_next(ctx)
        finally:
            _HTTP_AUTH_SCOPE.reset(marker)


server = MCPServer(
    name="veda",
    title="Veda local project memory",
    description=(
        "Local project memory, evidence snapshots and checkpoints for Veda. "
        "All tools use the veda_ prefix."
    ),
    instructions=SERVER_INSTRUCTIONS,
    version=APP_VERSION,
    middleware=[_gateway_tool_context],
)


def _nonempty(value: str, field: str) -> str:
    """Validate an identifier-like string without changing the caller's value."""

    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field} 不能为空")
    return value


def _version(value: int) -> int:
    # bool is an int subclass, but accepting true/false as a project version is
    # almost certainly an MCP caller mistake.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ToolError("expected_version 必须是非负整数")
    return value


def _request_id(value: str) -> str:
    return _nonempty(value, "request_id")


def _store_error(exc: StoreError) -> ToolError:
    """Keep StoreError's user-facing Chinese message/status in MCP errors."""

    message = str(exc)
    status = getattr(exc, "status", None)
    if status is not None and f"status={status}" not in message:
        message = f"{message}（status={status}）"
    return ToolError(message)


def _call_store(fn: Any) -> Any:
    try:
        return fn()
    except AuthError as exc:
        scope = _HTTP_AUTH_SCOPE.get()
        if scope is not None and exc.status in (401, 403):
            scope["veda.auth_status"] = exc.status
        raise _store_error(exc) from exc
    except (StoreError, ProviderError) as exc:
        raise _store_error(exc) from exc
    except VaultError as exc:
        raise ToolError("无法打开所选 Veda 库，请在服务端检查库目录和清单。") from exc


@server.tool(
    name="veda_vault_info",
    annotations=LOCAL_READ,
    title="Identify the selected Veda vault",
    description=(
        "读取当前 Veda 库的稳定 ID、位置标识 vault_location、库格式和当前连接可用的文件操作。"
        "同机可对照 veda.py info，区分共享库 ID 的不同副本。旧库未建立身份时，库 ID 和格式为 null。"
    ),
)
def veda_vault_info(*, ctx: Context) -> dict[str, Any]:
    local_stdio = ctx.request_context.request is None
    return {
        **_call_store(lambda: vault_info(include_location=True)),
        "transport": "stdio" if local_stdio else "streamable-http",
        "capabilities": {
            "read_asset_text": True,
            "read_asset_bytes": True,
            "save_asset_bytes": principal().role in ("write", "admin"),
            "register_local_file": local_stdio,
            "handoff_receipts": True,
            "delivery_position_reviews": True,
            "markdown_handoff": True,
            "max_asset_bytes": MAX_FILE_BYTES,
            "max_download_page_bytes": MAX_PAGE_BYTES,
        },
    }


@server.tool(
    name="veda_list_projects",
    annotations=LOCAL_READ,
    title="List Veda projects",
    description="列出本机 Veda 项目及其当前 version；写入前先用它选择 project_id。",
)
def veda_list_projects() -> list[dict[str, Any]]:
    """List projects through the Store API."""

    result = _call_store(lambda: Store().projects())
    if not isinstance(result, list):
        raise ToolError("Store.projects() 未返回项目列表")
    return result


@server.tool(
    name="veda_create_project",
    title="Create a Veda project",
    description="创建项目。为本次建项提供唯一 request_id，重试时沿用即可取回同一回执。创建后读取 veda_get_context 获取 version。",
)
def veda_create_project(name: str, goal: str = "", request_id: str | None = None) -> dict[str, Any]:
    """Create and return a project receipt."""

    _nonempty(name, "name")
    if not isinstance(goal, str):
        raise ToolError("goal 必须是字符串")
    result = _call_store(lambda: Store().create_project(name, goal=goal, request_id=request_id))
    if not isinstance(result, Mapping):
        raise ToolError("Store.create_project() 未返回项目回执")
    return dict(result)


@server.tool(
    name="veda_get_context",
    annotations=LOCAL_READ,
    title="Get compact Veda context",
    description=(
        "取得项目当前口径、文件元信息和停点。默认省略全部 history；"
        "写入前必须读取其中的 project.version。明确需要历史时才传 include_history=true。"
    ),
)
def veda_get_context(project_id: str, include_history: bool = False) -> dict[str, Any]:
    """Return current context, omitting history unless explicitly requested."""

    _nonempty(project_id, "project_id")
    if not isinstance(include_history, bool):
        raise ToolError("include_history 必须是布尔值")
    result = _call_store(lambda: Store().context(project_id, include_history=include_history))
    if not include_history:
        result.pop("history", None)
    return result


@server.tool(
    name="veda_list_knowledge",
    annotations=LOCAL_READ,
    title="List Veda project knowledge",
    description="读取当前业务记录、其固定文件关联及已明确提炼的通用方法。method_current 表示可按当前修订复用。",
)
def veda_list_knowledge(project_id: str) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    return _call_store(lambda: Store().knowledge(project_id))


@server.tool(
    name="veda_task_context",
    annotations=LOCAL_READ,
    title="Prepare a brief for a Veda task",
    description=(
        "为一项具体任务生成可复制的 brief，按会议准备（meeting）、交付核对（delivery）、"
        "项目交接（handoff）或全量待确认清单（pending，不受 6 条上限限制）组织。"
        "可传 record_ids 限定记录；可选传 as_of（YYYY-MM-DD）区分已生效与未来生效（effective_from）的判断。"
        "返回项目版本、覆盖范围、适用边界和固定来源，可按资产 ID 继续读取原文。"
    ),
)
def veda_task_context(
    project_id: str,
    task: str,
    purpose: Literal["meeting", "delivery", "handoff", "pending"] = "handoff",
    record_ids: list[str] | None = None,
    as_of: str | None = None,
    max_tokens: StrictInt | None = None,
    include_profile: bool = False,
) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    return _call_store(lambda: build_task_context(
        Store(), project_id, task, purpose, record_ids, as_of=as_of,
        max_tokens=max_tokens, include_profile=include_profile,
    ))


@server.tool(
    name="veda_read_asset",
    annotations=LOCAL_READ,
    title="Read a fixed asset page",
    description=(
        "读取项目原件固定快照的一页真实正文（支持纯文本、Markdown、DOCX、PPTX 幻灯片与备注、XLSX 工作表）。"
        "可选传 query 按关键词直接定位命中行（含所属幻灯片/工作表标题）及总命中数，无需逐页翻找。"
        "返回 asset_id、sha256、总行数、带 L 行号的 text、end_line 和 next_line；"
        "start_line 从 1 开始，limit 默认 80，最大 200。"
    ),
)
def veda_read_asset(
    project_id: str,
    asset_id: str,
    start_line: int = 1,
    limit: int = DEFAULT_PAGE_LINES,
    query: str | None = None,
) -> dict[str, Any]:
    """Read one deterministic page or keyword matches from an asset snapshot."""

    _nonempty(project_id, "project_id")
    _nonempty(asset_id, "asset_id")
    if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
        raise ToolError("start_line 必须是正整数")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_LINES:
        raise ToolError(f"limit 必须是 1 到 {MAX_PAGE_LINES} 的整数")
    if query is not None and not isinstance(query, str):
        raise ToolError("query 必须是字符串")

    meta, content = _call_store(lambda: Store().asset(project_id, asset_id))
    return _call_store(lambda: read_page(meta, content, start_line=start_line, limit=limit, query=query))


@server.tool(
    name="veda_read_asset_bytes",
    annotations=LOCAL_READ,
    title="Download a page of a fixed original",
    description=(
        "通过 project_id 与 asset_id 读取固定原件字节。offset 从 0 开始，limit 默认 65536，最大 262144 字节。"
        "如果客户端限制工具输出长度，可以缩小 limit。每页单独解码 content_base64，"
        "依 next_offset 取后续页直到 null，然后核对全件 size 和 sha256。"
    ),
)
def veda_read_asset_bytes(
    project_id: str,
    asset_id: str,
    offset: StrictInt = 0,
    limit: StrictInt = DEFAULT_PAGE_BYTES,
) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_BYTES:
        raise ToolError(f"limit 必须是 1 到 {MAX_PAGE_BYTES} 的整数")

    meta, content = _call_store(lambda: Store().asset_slice(project_id, asset_id, offset, limit))
    size = meta["size"]
    end = offset + len(content)
    return {
        "asset_id": meta["id"],
        "name": meta["name"],
        "sha256": meta["sha256"],
        "size": size,
        "offset": offset,
        "end_offset": end,
        "next_offset": end if end < size else None,
        "content_base64": base64.b64encode(content).decode("ascii"),
    }


@server.tool(
    name="veda_save_asset",
    title="Save delivered bytes as a fixed Veda asset",
    description=(
        "把客户端持有的交付文件字节登记为固定原件，name 填文件名，content_base64 填完整文件的标准 Base64，最大 16 MiB。"
        "可填 record_ids 和文本出处 location。使用当前 expected_version，同一提交重试沿用 request_id。"
        "回执包含固定 asset ID、版本、字节数与 SHA-256。"
    ),
)
def veda_save_asset(
    project_id: str,
    expected_version: StrictInt,
    request_id: str,
    name: str,
    content_base64: str,
    record_ids: list[str] | None = None,
    location: str = "",
) -> dict[str, Any]:
    if len(content_base64) > MAX_BASE64_LENGTH:
        raise ToolError("快照内容最多 16 MiB（status=413）")
    try:
        content = base64.b64decode(content_base64, validate=True)
    except ValueError as exc:
        raise ToolError("content_base64 必须是完整文件的标准 Base64") from exc
    if len(content) > MAX_FILE_BYTES:
        raise ToolError("快照内容最多 16 MiB（status=413）")

    receipt = _call_store(lambda: Store().save_asset(
        project_id, expected_version, request_id, name, content,
        record_ids if record_ids is not None else [], location=location,
    ))
    return {field: receipt[field] for field in ("id", "name", "sha256", "size", "version")}


def _load_strict_local_file(path: str) -> tuple[str, bytes]:
    """Load one absolute regular file through the shared content loader."""

    _nonempty(path, "path")
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ToolError("path 必须是本地绝对路径")

    return _call_store(lambda: load_local_file(path))


@server.tool(
    name="veda_register_file",
    title="Register a local file",
    description=(
        "仅限本机 stdio。登记一个绝对路径的普通文件为固定原件快照（最大 16 MiB）。HTTP 请用 veda_save_asset。"
        "先取得 project.version；成功响应即为持久化回执，包含新 version。"
    ),
)
def veda_register_file(
    project_id: str,
    expected_version: int,
    request_id: str,
    path: str,
    record_ids: list[str] | None = None,
    location: str = "",
    *,
    ctx: Context,
) -> dict[str, Any]:
    """Read and persist a local file as a Store asset."""

    if ctx.request_context.request is not None:
        raise ToolError("仅本机 stdio 支持登记服务器文件；请通过 veda_save_asset 发送客户端文件字节。")
    _nonempty(project_id, "project_id")
    version = _version(expected_version)
    stable_request_id = _request_id(request_id)
    if record_ids is not None:
        if not isinstance(record_ids, list) or any(not isinstance(item, str) or not item for item in record_ids):
            raise ToolError("record_ids 必须是字符串列表")
    if not isinstance(location, str):
        raise ToolError("location 必须是字符串")

    filename, content = _load_strict_local_file(path)
    save_location = location or path
    result = _call_store(
        lambda: Store().save_asset(
            project_id,
            version,
            stable_request_id,
            filename,
            content,
            list(record_ids or []),
            location=save_location,
        )
    )
    if not isinstance(result, Mapping):
        raise ToolError("Store.save_asset() 未返回持久化回执")
    return dict(result)


@server.tool(
    name="veda_save_record",
    title="Save a Veda record",
    description=(
        "保存一条带来源/判断边界的项目记录。先从 veda_get_context 取得 version，"
        "再传 expected_version 和稳定 request_id；返回 Store 持久化回执后才能报告保存成功。"
        "record 支持 id/title/body/kind(note|trial|draft|adopted|rejected|open)/scope/"
        "source_type(user_direct|user_reported|original|inferred)/source/quote/reason/"
        "alternative/counterevidence/revisit/confirmation(none|reported|original)/source_asset_id/"
        "effective_from(可选 YYYY-MM-DD 业务生效日)。"
        "更新已有记录时传 id。仅改变某一项时用 scope_decisions，以稳定的范围键映射到改动字段；"
        "可填写 scope、body、kind、confirmation、source_type、source、quote、source_asset_id、confirmed_by 等。"
    ),
)
def veda_save_record(
    project_id: str,
    expected_version: int,
    request_id: str,
    record: dict[str, Any],
) -> dict[str, Any]:
    """Persist a record and return the Store receipt unchanged."""

    _nonempty(project_id, "project_id")
    version = _version(expected_version)
    stable_request_id = _request_id(request_id)
    if not isinstance(record, dict):
        raise ToolError("record 必须是对象")
    result = _call_store(lambda: Store().save_record(project_id, version, stable_request_id, dict(record)))
    if not isinstance(result, Mapping):
        raise ToolError("Store.save_record() 未返回持久化回执")
    return dict(result)


@server.tool(
    name="veda_save_method",
    title="Save or withdraw a Veda method",
    description=(
        "将明确提炼的通用方法登记到当前记录修订。method 填 title、steps、applies_when、recheck 四项文本。"
        "传 method=null 撤回，并保留历史。需要当前项目版本和稳定 request_id，保存成功会返回回执。"
    ),
)
def veda_save_method(
    project_id: str,
    expected_version: int,
    request_id: str,
    record_id: str,
    record_revision: int,
    method: dict[str, str] | None,
) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    _nonempty(record_id, "record_id")
    version = _version(expected_version)
    stable_request_id = _request_id(request_id)
    return _call_store(lambda: Store().save_method(project_id, version, stable_request_id, record_id, record_revision, method))


@server.tool(
    name="veda_reuse_method",
    title="Bring a Veda method into another project",
    description=(
        "按来源项目、记录修订及方法版本，将通用方法带入目标项目作为草案候选。task 写明目标项目的使用任务。"
        "后续在目标项目核对适用范围和依据，保存成功会返回回执。"
    ),
)
def veda_reuse_method(
    project_id: str,
    expected_version: int,
    request_id: str,
    source_project_id: str,
    source_record_id: str,
    source_revision: int,
    method_version: int,
    task: str,
) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    _nonempty(source_project_id, "source_project_id")
    _nonempty(source_record_id, "source_record_id")
    version = _version(expected_version)
    stable_request_id = _request_id(request_id)
    return _call_store(lambda: Store().reuse_method(
        project_id, version, stable_request_id, source_project_id, source_record_id, source_revision, method_version, task,
    ))


@server.tool(
    name="veda_save_checkpoint",
    title="Save a Veda checkpoint",
    description=(
        "保存项目停点 done/next_step 及检查范围。先取得当前 version；成功响应是"
        "带新 version 的持久化回执，不要凭工具调用开始就报告已保存。"
    ),
)
def veda_save_checkpoint(
    project_id: str,
    expected_version: int,
    request_id: str,
    done: str,
    next_step: str,
    checked: str = "",
    unchecked: str = "",
    asset_ids: list[str] | None = None,
    record_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Persist a checkpoint and return the Store receipt unchanged."""

    _nonempty(project_id, "project_id")
    version = _version(expected_version)
    stable_request_id = _request_id(request_id)
    for field, value in (("done", done), ("next_step", next_step), ("checked", checked), ("unchecked", unchecked)):
        if not isinstance(value, str):
            raise ToolError(f"{field} 必须是字符串")
    for field, value in (("asset_ids", asset_ids), ("record_ids", record_ids)):
        if value is not None and (
            not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value)
        ):
            raise ToolError(f"{field} 必须是字符串列表")

    result = _call_store(
        lambda: Store().save_checkpoint(
            project_id,
            version,
            stable_request_id,
            done,
            next_step,
            checked=checked,
            unchecked=unchecked,
            asset_ids=list(asset_ids or []),
            record_ids=list(record_ids or []),
        )
    )
    if not isinstance(result, Mapping):
        raise ToolError("Store.save_checkpoint() 未返回持久化回执")
    return dict(result)


_HANDOFF_FIELDS = (
    "handoff 含 done、next_step、checked、unchecked、pending_items（文本列表）、record_ids。"
    "assets 每项含 role=continue（下次续改）或 reference（参考），并传固定 asset_id 或已登记文件的 request_id；"
    "可带 sha256，也可用 name 与 content_base64 保存新文件。records 每项含 record、mode=save|candidate，"
    "可选 workspace_changes 列出本轮已知改稿，每项含 name、可选 sha256，用于提示漏登。"
    "主张客户确认时填写 confirmed_by 和 record 的适用范围、出处、原话。"
)


@server.tool(annotations=LOCAL_READ, description="预览任务交接、判断修订前后变化及选定的版本。只读。" + _HANDOFF_FIELDS)
def veda_preview_handoff(project_id: str, expected_version: StrictInt, handoff: dict[str, Any]) -> dict[str, Any]:
    return _call_store(lambda: Store().preview_handoff(project_id, expected_version, handoff))


@server.tool(description="完成交接。用稳定 request_id，原样重试。恢复已有计划时可省略 handoff，传原 expected_version。"
             "读 status 和 issues，published 后才能报告正式停点。" + _HANDOFF_FIELDS)
def veda_save_handoff(project_id: str, expected_version: StrictInt, request_id: str,
                      handoff: dict[str, Any] | None = None) -> dict[str, Any]:
    return _call_store(lambda: Store().save_handoff(project_id, expected_version, request_id, handoff))


@server.tool(annotations=LOCAL_READ, description="按 handoff_id 或 request_id 查具体交接的进度、选定原件、待办与回执。两者均省略时列出项目交接。")
def veda_get_handoff(project_id: str, handoff_id: str | None = None,
                     request_id: str | None = None) -> dict[str, Any]:
    store = _call_store(Store)
    if handoff_id is None and request_id is None:
        return {"handoffs": _call_store(lambda: store.list_handoffs(project_id))}
    return _call_store(lambda: store.get_handoff(project_id, handoff_id=handoff_id, request_id=request_id))


@server.tool(description="把判断具体修订关联到固定交付的位置。impact 含 asset_id、record_id、record_revision、"
             "location={kind:page|section|scene|file,value:文本}，可带 scope_key 指明受影响的一项。")
def veda_save_delivery_impact(project_id: str, expected_version: StrictInt, request_id: str,
                              impact: dict[str, Any]) -> dict[str, Any]:
    return _call_store(lambda: Store().save_delivery_impact(project_id, expected_version, request_id, impact))


@server.tool(description="核对实际文件及位置后登记结果。review 含 impact_id、record_revision（取 required_revision）、"
             "result=passed|needs_changes、evidence_asset_id、evidence_location、conclusion、reviewer。")
def veda_save_delivery_review(project_id: str, expected_version: StrictInt, request_id: str,
                              review: dict[str, Any]) -> dict[str, Any]:
    return _call_store(lambda: Store().save_delivery_review(project_id, expected_version, request_id, review))


@server.tool(annotations=LOCAL_READ, description="查询交付中待复核或已检查的具体位置、所用判断修订及原件指纹。需要以往结果时传 include_history。")
def veda_delivery_reviews(project_id: str, asset_id: str | None = None, record_id: str | None = None,
                          include_history: bool = False) -> dict[str, Any]:
    return _call_store(lambda: Store().delivery_reviews(
        project_id, asset_id=asset_id, record_id=record_id, include_history=include_history,
    ))


@server.tool(annotations=LOCAL_READ, description="按判断 ID 查看各次修订，核对整条判断及各个适用范围的前后变化。")
def veda_record_revisions(project_id: str, record_id: str) -> dict[str, Any]:
    return _call_store(lambda: Store().record_revisions(project_id, record_id))


@server.tool(annotations=LOCAL_READ, description="导出带固定原件 ID、SHA-256、判断出处、待确认和下一步的 Markdown 交接稿。")
def veda_export_handoff(project_id: str, task: str | None = None) -> dict[str, Any]:
    return {"filename": "HANDOFF.md", "markdown": _call_store(lambda: export_handoff_markdown(Store(), project_id, task))}


@server.tool(
    name="veda_propose_update",
    title="Propose a structured Veda Core update",
    description=(
        "使用 Veda Core（遵循项目外发策略，已授权时可使用 ChatGPT 订阅或本地模型）分析新增材料或固定原件，"
        "生成结构化候选变更提议（proposal），不直接改写底账，需通过 veda_manage_proposal 审核后原子采用。"
    ),
)
def veda_propose_update(
    project_id: str,
    text: str = "",
    asset_id: str | None = None,
    task: str = "",
    model: str | None = None,
    request_id: str | None = None,
    candidate_plan: dict[str, Any] | None = None,
    source_event_id: str | None = None,
    sensitivity: Literal["public", "internal", "confidential"] = "internal",
) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    return _call_store(lambda: propose_memory_update(
        Store(),
        project_id,
        text=text,
        asset_id=asset_id,
        task=task,
        model=model,
        request_id=request_id,
        candidate_plan=candidate_plan, source_event_id=source_event_id, sensitivity=sensitivity,
    ))


@server.tool(
    name="veda_manage_proposal",
    title="Inspect, apply, revert, or reject Veda Core proposals",
    description=(
        "管理项目的 Veda Core 候选变更提议：action=policy 查看项目外发策略；"
        "action=list 列出提议；action=get 查看详情；action=apply 原子采用全部或 selected_indices 选定项；"
        "action=revert 在无后续新修订时整组撤销；action=reject 驳回未采用的提议。"
        "apply 和 revert 必须提供当前项目 expected_version 与稳定 request_id。"
    ),
)
def veda_manage_proposal(
    project_id: str,
    action: Literal["policy", "list", "get", "apply", "revert", "reject"] = "list",
    proposal_id: str | None = None,
    expected_version: StrictInt | None = None,
    request_id: str | None = None,
    selected_indices: list[int] | None = None,
    confirmation: Literal["none", "reported", "original"] | None = None,
) -> dict[str, Any]:
    _nonempty(project_id, "project_id")
    if action == "policy":
        return _call_store(lambda: get_policy(Store(), project_id))
    if action == "list":
        return {"proposals": _call_store(lambda: list_proposals(Store(), project_id))}
    if proposal_id is None or not proposal_id.strip():
        raise ToolError("该操作需要提供 proposal_id")
    if action == "get":
        return _call_store(lambda: get_proposal(Store(), project_id, proposal_id))
    if action == "reject":
        return _call_store(lambda: reject_proposal(Store(), project_id, proposal_id))
    if expected_version is None or request_id is None:
        raise ToolError("apply 和 revert 必须提供 expected_version 和 request_id")
    version = _version(expected_version)
    stable_req = _request_id(request_id)
    if action == "apply":
        return _call_store(lambda: apply_proposal(
            Store(), project_id, proposal_id, version, stable_req, selected_indices=selected_indices,
            confirmation=confirmation,
        ))
    return _call_store(lambda: revert_proposal(Store(), project_id, proposal_id, version, stable_req))


@server.tool(description="采集用户选中的原始片段。使用 source 与稳定 idempotency_key 重试。project_id 省略时进入全局认知收件箱。"
             "归属和保密等级相同的相同原文复用已有 event_id，保留新出处并返回 duplicate_reason=same_content。")
def veda_capture(
    source: Literal["chatgpt_capture", "chatgpt_export", "grok", "manual", "agent"],
    text: str,
    idempotency_key: str,
    project_id: str | None = None,
    source_ref: str = "",
    sensitivity: Literal["public", "internal", "confidential"] = "internal",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from veda_capture import capture

    return _call_store(lambda: capture(
        Store(), source=source, text=text, idempotency_key=idempotency_key, project_id=project_id,
        source_ref=source_ref, sensitivity=sensitivity, metadata=metadata,
    ))


@server.tool(annotations=LOCAL_READ, description="在当前授权项目中混合检索判断与固定出处。省略项目时只跨已授权项目，向量不可用时使用 FTS5。")
def veda_search(query: str, project_id: str | None = None, limit: StrictInt = 20) -> dict[str, Any]:
    from veda_memory import search

    return _call_store(lambda: search(Store(), query, project_id, limit=limit))


@server.tool(annotations=LOCAL_READ, description="把候选判断与目标项目现行有效判断对比，返回潜在冲突与原文出处。候选含 body，可带 id、title、scope。")
def veda_check_conflict(
    project_id: str, candidate: dict[str, Any], limit: StrictInt = 10, as_of: str | None = None,
) -> dict[str, Any]:
    from veda_memory import check_conflict

    return _call_store(lambda: check_conflict(Store(), project_id, candidate, limit=limit, as_of=as_of))


@server.tool(description="登记任务成果及对既有判断修订的核验反馈。artifact_refs 为固定原件 ID；feedback 含 record_id、record_revision、verdict 与 note。")
def veda_submit_outcome(
    project_id: str, expected_version: StrictInt, request_id: str, summary: str,
    artifact_refs: list[str] | None = None, feedback: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from veda_memory import submit_outcome

    return _call_store(lambda: submit_outcome(
        Store(), project_id, expected_version, request_id, summary, artifact_refs, feedback,
    ))


def _gateway(app: ASGIApp, legacy_token: str | None) -> ASGIApp:
    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        values = Headers(scope=scope).getlist("authorization")
        peer = scope.get("client")
        loopback = bool(peer and peer[0] in ("127.0.0.1", "::1"))
        try:
            if len(values) > 1:
                raise AuthError("请提供单一 Bearer 令牌。", 401)
            identity = await run_in_threadpool(
                lambda: authenticate(Store(), values[0] if values else None,
                                     loopback=loopback, legacy_token=legacy_token)
            )
        except AuthError as error:
            response = Response(str(error), status_code=error.status, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        scope["veda.identity"] = identity
        if identity.token_id is not None:
            # Bind SDK sessions to the credential identifier, never the bearer string.
            scope["user"] = AuthenticatedUser(AccessToken(
                token=identity.token_id, client_id=identity.token_id, subject=identity.actor_id, scopes=[],
            ))

        async def send_authorized(message):
            if message["type"] == "http.response.start" and "veda.auth_status" in scope:
                message = {**message, "status": scope["veda.auth_status"]}
            await send(message)

        await app(scope, receive, send_authorized)

    return authenticated


def http_app(token: str | None = None) -> ASGIApp:
    # Keep the SDK's localhost Host and Origin checks enabled.
    app = server.streamable_http_app(
        host=HTTP_HOST,
        streamable_http_path=HTTP_PATH,
        json_response=True,
        max_request_body_size=MAX_HTTP_BODY_BYTES,
    )
    return _gateway(app, token)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Connect to Veda over stdio or loopback Streamable HTTP.")
    parser.add_argument("--vault", help="Use the exact vault selected by the launcher")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, help=f"loopback HTTP port (default {HTTP_PORT})")
    args = parser.parse_args(argv)
    if args.vault is not None:
        from veda_vault import bind_process_vault

        bind_process_vault(args.vault)
    if args.port is not None:
        if args.transport != "streamable-http":
            parser.error("--port requires --transport streamable-http")
        if not 1 <= args.port <= 65535:
            parser.error("--port must be between 1 and 65535")

    token = os.environ.get("VEDA_MCP_BEARER_TOKEN") if args.transport == "streamable-http" else None
    if token is not None and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) is None:
        parser.error("VEDA_MCP_BEARER_TOKEN must be a nonempty bearer token")
    try:
        vault_info()
    except VaultError as exc:
        parser.error(str(exc))

    if args.transport == "stdio":
        server.run("stdio")
        return

    import uvicorn

    uvicorn.run(http_app(token), host=HTTP_HOST, port=args.port or HTTP_PORT, proxy_headers=False)


if __name__ == "__main__":
    main()
