"""Local Gateway identities, bearer credentials and project authorization."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone


ACTOR_TYPES = frozenset({"human", "agent", "capture"})
ROLES = frozenset({"read", "write", "admin"})
_BEARER = re.compile(r"Bearer ([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE | re.ASCII)


class AuthError(Exception):
    def __init__(self, message: str, status: int = 403):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class Principal:
    actor_id: str
    actor_type: str
    role: str
    allowed_projects: frozenset[str]
    token_id: str | None = None

    @property
    def unrestricted(self) -> bool:
        return "*" in self.allowed_projects

    def permits(self, project_id: str | None) -> bool:
        return self.unrestricted or (isinstance(project_id, str) and project_id in self.allowed_projects)


OWNER = Principal("local_owner", "human", "admin", frozenset({"*"}))
_current: ContextVar[Principal] = ContextVar("veda_principal", default=OWNER)


def principal() -> Principal:
    return _current.get()


@contextmanager
def use_principal(identity: Principal):
    marker = _current.set(identity)
    try:
        yield
    finally:
        _current.reset(marker)


def require_project(project_id: str | None) -> None:
    if not principal().permits(project_id):
        raise AuthError("当前令牌无权访问该项目。")


def require_unrestricted() -> None:
    if not principal().unrestricted:
        raise AuthError("此操作需要全库权限。")


def require_writer_type() -> None:
    if principal().actor_type == "capture":
        raise AuthError("采集主体仅可提交采集片段。")


def require_write() -> None:
    require_writer_type()
    if principal().role not in ("write", "admin"):
        raise AuthError("当前令牌只有读取权限。")


def require_admin() -> None:
    require_writer_type()
    if principal().role != "admin":
        raise AuthError("此操作需要管理员权限。")


def require_capture(project_id: str | None) -> None:
    require_project(project_id)
    if principal().role not in ("write", "admin"):
        raise AuthError("当前令牌只有读取权限。")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _expiration(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        if not isinstance(value, str):
            raise ValueError
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.utcoffset() is None:
            raise ValueError
        return date.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError) as error:
        raise AuthError("expires_at 需使用带时区的 ISO 8601 日期时间。", 400) from error


def ensure_auth_schema(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS actors (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            actor_type TEXT NOT NULL CHECK (actor_type IN ('human', 'agent', 'capture')),
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS api_tokens (
            id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            actor_id TEXT NOT NULL REFERENCES actors(id),
            role TEXT NOT NULL CHECK (role IN ('read', 'write', 'admin')),
            allowed_projects_json TEXT NOT NULL,
            revoked_at TEXT,
            expires_at TEXT,
            last_used_at TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gateway_policy (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            require_auth INTEGER NOT NULL CHECK (require_auth IN (0, 1))
        )
    """)
    conn.execute(
        "INSERT OR IGNORE INTO actors(id, name, actor_type, created_at) VALUES (?, ?, ?, ?)",
        (OWNER.actor_id, "Local owner", OWNER.actor_type, _utc_now()),
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    if "actor_id" not in columns:
        conn.execute("ALTER TABLE history ADD COLUMN actor_id TEXT NOT NULL DEFAULT 'local_owner'")


def _token_receipt(row):
    return {
        "id": row["id"],
        "actor_id": row["actor_id"],
        "name": row["name"],
        "actor_type": row["actor_type"],
        "role": row["role"],
        "allowed_projects": json.loads(row["allowed_projects_json"]),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "revoked_at": row["revoked_at"],
        "last_used_at": row["last_used_at"],
    }


_TOKEN_DETAIL = """
    SELECT t.id, t.actor_id, a.name, a.actor_type, t.role, t.allowed_projects_json,
           t.created_at, t.expires_at, t.revoked_at, t.last_used_at
      FROM api_tokens AS t JOIN actors AS a ON a.id = t.actor_id
"""


def create_token(
    store, *, name: str | None = None, actor_id: str | None = None, actor_type: str,
    role: str, allowed_projects: Iterable[str], expires_at: str | None = None,
) -> dict:
    require_admin()
    require_unrestricted()
    if not isinstance(actor_type, str) or actor_type not in ACTOR_TYPES:
        raise AuthError("actor_type 必须是 human、agent 或 capture。", 400)
    if actor_type == "human" and principal().actor_type != "human":
        raise AuthError("只能由真人管理员签发真人令牌。")
    if not isinstance(role, str) or role not in ROLES:
        raise AuthError("role 必须是 read、write 或 admin。", 400)
    if not isinstance(allowed_projects, (list, tuple)) or not allowed_projects or any(
        not isinstance(value, str) or not value or len(value) > 256 for value in allowed_projects
    ):
        raise AuthError("请提供项目 ID 列表，或仅填 '*' 以允许访问全库。", 400)
    projects = sorted(set(allowed_projects))
    if "*" in projects and projects != ["*"]:
        raise AuthError("全库权限 '*' 不能与项目 ID 混用。", 400)
    if actor_id is not None and (
        not isinstance(actor_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", actor_id)
        or actor_id == OWNER.actor_id
    ):
        raise AuthError("actor_id 无效或为本机保留身份。", 400)
    name = name if name is not None else actor_id
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise AuthError("主体名称需要为 1–120 个字符。", 400)
    name = name.strip()
    actor_id = actor_id or uuid.uuid4().hex
    expires_at = _expiration(expires_at)
    now = _utc_now()
    if expires_at is not None and expires_at <= now:
        raise AuthError("令牌到期时间需要晚于当前时间。", 400)
    token_id = uuid.uuid4().hex
    token = "veda_" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with store._transaction(write=True) as conn:
        if projects != ["*"]:
            for project in projects:
                if store._project_row(conn, project) is None:
                    raise AuthError("作用范围内存在无效的项目 ID。", 400)
        existing = conn.execute("SELECT actor_type, name FROM actors WHERE id = ?", (actor_id,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO actors(id, name, actor_type, created_at) VALUES (?, ?, ?, ?)",
                (actor_id, name, actor_type, now),
            )
        elif (existing["actor_type"], existing["name"]) != (actor_type, name):
            raise AuthError("已有主体的名称或类型不同。", 409)
        conn.execute(
            """INSERT INTO api_tokens(id, token_hash, actor_id, role, allowed_projects_json, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (token_id, digest, actor_id, role, json.dumps(projects), expires_at, now),
        )
        row = conn.execute(_TOKEN_DETAIL + " WHERE t.id = ?", (token_id,)).fetchone()
    return {**_token_receipt(row), "token": token}


def list_tokens(store) -> list[dict]:
    require_admin()
    require_unrestricted()
    with store._read_transaction() as conn:
        return [_token_receipt(row) for row in conn.execute(_TOKEN_DETAIL + " ORDER BY t.created_at DESC, t.id")]


def revoke_token(store, token_id: str) -> dict:
    require_admin()
    require_unrestricted()
    if not isinstance(token_id, str):
        raise AuthError("令牌 ID 无效。", 400)
    with store._transaction(write=True) as conn:
        conn.execute(
            "UPDATE api_tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
            (_utc_now(), token_id),
        )
        row = conn.execute(_TOKEN_DETAIL + " WHERE t.id = ?", (token_id,)).fetchone()
        if row is None:
            raise AuthError("令牌不存在。", 404)
        return _token_receipt(row)


def auth_policy(store, require_auth: bool | None = None) -> dict:
    """Set persistent strict authentication or report the effective policy."""
    require_admin()
    require_unrestricted()
    if require_auth is not None and type(require_auth) is not bool:
        raise AuthError("require_auth 必须是布尔值。", 400)
    with store._transaction(write=require_auth is not None) as conn:
        if require_auth is not None:
            if require_auth:
                candidates = conn.execute(
                    _TOKEN_DETAIL + " WHERE t.role = 'admin' AND a.actor_type != 'capture' AND t.revoked_at IS NULL"
                )
                if not any("*" in json.loads(row["allowed_projects_json"]) and
                           (row["expires_at"] is None or row["expires_at"] > _utc_now()) for row in candidates):
                    raise AuthError("启用强制鉴权前须先签发一个可用的全库管理员令牌。", 409)
            conn.execute(
                "INSERT INTO gateway_policy(id, require_auth) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET require_auth = excluded.require_auth",
                (int(require_auth),),
            )
        row = conn.execute("SELECT require_auth FROM gateway_policy WHERE id = 1").fetchone()
    return {"require_auth": _env_requires_auth() or bool(row and row[0]), "stored": bool(row and row[0])}


def _env_requires_auth() -> bool:
    return os.environ.get("VEDA_REQUIRE_AUTH") == "1"


def authenticate(store, authorization_header: str | None, *, loopback: bool = True,
                 legacy_token: str | None = None) -> Principal:
    """Resolve a credential once for this request and update its activity time."""
    if authorization_header is None:
        if loopback and legacy_token is None and not _env_requires_auth():
            with store._read_transaction() as conn:
                row = conn.execute("SELECT require_auth FROM gateway_policy WHERE id = 1").fetchone()
            if row is None or not row[0]:
                return OWNER
        raise AuthError("此连接需要 Bearer 令牌。", 401)
    match = _BEARER.fullmatch(authorization_header) if len(authorization_header) <= 4096 else None
    if not match:
        raise AuthError("Bearer 令牌无效。", 401)
    credential = match[1]
    if legacy_token is not None and hmac.compare_digest(credential, legacy_token):
        return Principal(OWNER.actor_id, OWNER.actor_type, OWNER.role, OWNER.allowed_projects, "legacy_mcp_bearer")
    digest = hashlib.sha256(credential.encode("ascii")).hexdigest()
    with store._transaction(write=True) as conn:
        now = _utc_now()
        row = conn.execute(
            _TOKEN_DETAIL + " WHERE t.token_hash = ? AND t.revoked_at IS NULL "
            "AND (t.expires_at IS NULL OR t.expires_at > ?)",
            (digest, now),
        ).fetchone()
        if row is None:
            raise AuthError("Bearer 令牌无效、已过期或已吊销。", 401)
        conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    return Principal(row["actor_id"], row["actor_type"], row["role"],
                     frozenset(json.loads(row["allowed_projects_json"])), row["id"])
