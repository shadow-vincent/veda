"""Local, versioned cross-project preferences for optional task context."""
from __future__ import annotations

import json

from veda_auth import principal, require_admin, require_unrestricted, require_writer_type
from veda_store import StoreError


_FIELDS = ("position", "preferences", "methodology")


def ensure_profile_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS profiles (
            id TEXT NOT NULL,
            version INTEGER NOT NULL,
            data_json TEXT NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0,1)),
            actor_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (id, version)
        )
    """)


def _profile(row):
    return {"id": row["id"], "version": row["version"], **json.loads(row["data_json"]),
            "deleted": bool(row["deleted"]), "actor_id": row["actor_id"], "created_at": row["created_at"]}


def list_profiles(store, *, profile_id=None, history=False):
    require_writer_type()
    require_unrestricted()
    if profile_id is None:
        if history:
            raise StoreError("读取版本历史需要 profile_id。")
        sql = """SELECT p.* FROM profiles p
                 JOIN (SELECT id, max(version) AS version FROM profiles GROUP BY id) latest
                 ON latest.id=p.id AND latest.version=p.version
                 WHERE p.deleted=0 ORDER BY p.id"""
        params = ()
    else:
        profile_id = store._entity_id(profile_id, "profile_id")
        sql = "SELECT * FROM profiles WHERE id=? ORDER BY version DESC" + ("" if history else " LIMIT 1")
        params = (profile_id,)
    with store._read_transaction() as conn:
        rows = conn.execute(sql, params).fetchall()
    if profile_id is not None and (not rows or (rows[0]["deleted"] and not history)):
        raise StoreError("个人资料不存在。", 404)
    return [_profile(row) for row in rows]


def save_profile(store, profile_id, expected_version, data=None, *, delete=False):
    require_admin()
    require_unrestricted()
    profile_id = store._entity_id(profile_id, "profile_id")
    if type(expected_version) is not int or expected_version < 0:
        raise StoreError("expected_version 必须为非负整数；0 表示新建。")
    if not delete and (not isinstance(data, dict) or not data or set(data) - set(_FIELDS)):
        raise StoreError("个人资料可包含 position、preferences 和 methodology 字段。")
    with store._transaction(write=True) as conn:
        row = conn.execute("SELECT * FROM profiles WHERE id=? ORDER BY version DESC LIMIT 1", (profile_id,)).fetchone()
        current = row["version"] if row is not None else 0
        if expected_version != current:
            raise StoreError(f"个人资料的当前版本为 {current}。", 409)
        if delete and (row is None or row["deleted"]):
            raise StoreError("个人资料不存在。", 404)
        fields = json.loads(row["data_json"]) if row is not None else {field: "" for field in _FIELDS}
        if delete:
            fields = {field: "" for field in _FIELDS}
        else:
            fields.update({key: store._text(value, key, 5000).strip() for key, value in data.items()})
            if not any(fields.values()):
                raise StoreError("请填写至少一项个人资料。")
        changed = {"id": profile_id, "version": current + 1, "data_json": store._json(fields),
                   "deleted": int(delete), "actor_id": principal().actor_id, "created_at": store._now()}
        conn.execute(
            "INSERT INTO profiles(id,version,data_json,deleted,actor_id,created_at) "
            "VALUES (:id,:version,:data_json,:deleted,:actor_id,:created_at)", changed,
        )
    return _profile(changed)
