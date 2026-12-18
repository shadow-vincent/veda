"""Local, versioned cross-project preferences for optional task context."""
from __future__ import annotations

import json
import re
import unicodedata
import uuid

from veda_auth import AuthError, principal, require_admin, require_unrestricted, require_write, require_writer_type
from veda_store import StoreError


_FIELDS = ("position", "preferences", "methodology")
CATEGORIES = ("communication", "deliverables", "evidence", "review", "collaboration", "method_preferences")
SOURCES = ("user_statement", "user_correction", "working_observation")
_PREFIX = "working-model-"
_SENSITIVE = re.compile(
    r"(?ix)"
    r"-----BEGIN\b|\b(?:veda_|gh[oprsu]_|github_pat_|sk[-_]|AKIA|ASIA|xox[bpars]-)[A-Z0-9_-]{8,}\b"
    r"|\beyJ[A-Z0-9_-]+\.[A-Z0-9_-]+\.[A-Z0-9_-]+\b"
    r"|\b(?:api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|client[-_ ]?secret|password|passwd|secret|token)\s*[:=：]"
    r"|\b(?:password|passwd|secret|token)\s+(?:is|was)\s+\S"
    r"|\bBearer\s+\S{8,}|(?:密码|口令|令牌|密钥)\s*(?:是|为|[:=：])"
    r"|[\w.+-]+@[\w.-]+\.[A-Z]{2,}|https?://[^\s/]+@"
    r"|(?<!\d)(?:\+?86[ -]?)?1[3-9]\d{9}(?!\d)|(?<!\d)\d{15,18}[0-9X]?(?!\d)"
    r"|(?:客户(?:全称|名称|姓名|联系人)|联系人|姓名|身份证(?:号)?|银行卡(?:号)?|税号|开户行|手机号)\s*(?:是|为|[:=：])"
    r"|(?:client|customer|contact|legal[-_ ]?name|account[-_ ]?number)\s*[:=：]"
    r"|[¥￥$€£]\s*\d|\d[\d.,]*\s*(?:万|亿)?\s*(?:元|人民币|美元|欧元|英镑|USD\b|RMB\b|CNY\b)"
    r"|(?:金额|价格|费用|预算|报价|合同额|付款额|应收|应付)\s*(?:是|为|[:=：])?\s*[-+]?\d"
    r"|[一二三四五六七八九十百千万亿元零壹贰叁肆伍陆柒捌玖拾佰仟]+(?:万元|亿元|人民币)"
    r"|(?:联系人|负责人|签字人|经办人)\s*[:：=]\s*\S"
    r"|(?:签认|签批|签字|客户确认)(?:状态)?\s*[:：=]\s*\S"
)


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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS profile_proposals (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL CHECK(category IN
                ('communication','deliverables','evidence','review','collaboration','method_preferences')),
            text TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('user_statement','user_correction','working_observation')),
            basis TEXT NOT NULL,
            expected_version INTEGER NOT NULL CHECK(expected_version >= 0),
            status TEXT NOT NULL CHECK(status IN ('proposed','confirmed','discarded')),
            actor_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            decided_by TEXT,
            decided_at TEXT,
            active_version INTEGER
        )
    """)


def generalized_text(value, field, limit, *, multiline=False):
    if not isinstance(value, str) or len(value) > limit:
        raise StoreError(f"{field} 需填写不超过 {limit} 字的文本。")
    value = unicodedata.normalize("NFKC", value)
    if any((char in "\r\n" and not multiline) or
           (unicodedata.category(char).startswith("C") and char not in ("\r\n" if multiline else "")) or
           unicodedata.category(char) in ("Zl", "Zp") for char in value):
        raise StoreError(f"{field} 含不可用的换行或控制字符。")
    value = value.strip()
    if not value or len(value) > limit:
        raise StoreError(f"{field} 需填写不超过 {limit} 字的文本。")
    # Check as one stream too so calendar line breaks cannot hide explicit sensitive labels.
    if _SENSITIVE.search(re.sub(r"\s+", " ", value)):
        raise StoreError(f"{field} 含凭据、客户敏感信息或金额。请先改写为通用表述。")
    return value


def _project_names(conn):
    names = (unicodedata.normalize("NFKC", row["name"]).strip().casefold() for row in
             conn.execute("SELECT name FROM projects"))
    return tuple(name for name in names if len(name) >= 4)


def _includes_project_name(names, *values):
    combined = " ".join(values).casefold()
    return any(name in combined for name in names)


def reject_project_names(conn, *values):
    """Reject exact customer-project names while leaving generic examples usable."""
    if _includes_project_name(_project_names(conn), *values):
        raise StoreError("包含现有项目名称。请先改写为通用表述。")


def require_profile_human():
    require_admin()
    require_unrestricted()
    if principal().actor_type != "human":
        raise AuthError("个人工作模型只能由真人在核查窗或本地 CLI 确认。")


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
    require_profile_human()
    profile_id = store._entity_id(profile_id, "profile_id")
    if profile_id.startswith(_PREFIX):
        raise StoreError("工作模型必须由本人确认提案后生效。", 403)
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
            fields.update({key: "" if value == "" else generalized_text(value, key, 160)
                           for key, value in data.items()})
            reject_project_names(conn, *fields.values())
            if not any(fields.values()):
                raise StoreError("请填写至少一项个人资料。")
        changed = {"id": profile_id, "version": current + 1, "data_json": store._json(fields),
                   "deleted": int(delete), "actor_id": principal().actor_id, "created_at": store._now()}
        conn.execute(
            "INSERT INTO profiles(id,version,data_json,deleted,actor_id,created_at) "
            "VALUES (:id,:version,:data_json,:deleted,:actor_id,:created_at)", changed,
        )
    return _profile(changed)


def _active_version(conn, category):
    return conn.execute("SELECT COALESCE(MAX(version),0) FROM profiles WHERE id=?",
                        (_PREFIX + category,)).fetchone()[0]


def propose_profile(store, category, text, source, basis, expected_version=None):
    require_write()
    require_unrestricted()
    if category not in CATEGORIES or source not in SOURCES:
        raise StoreError("请选择有效的工作模型类别和提案来源。")
    text = generalized_text(text, "偏好", 160)
    basis = generalized_text(basis, "提案依据", 240)
    with store._transaction(write=True) as conn:
        reject_project_names(conn, text, basis)
        current = _active_version(conn, category)
        if expected_version is not None and (type(expected_version) is not int or expected_version != current):
            raise StoreError(f"工作模型当前版本为 {current}，请重新读取后提议。", 409)
        values = {"id": uuid.uuid4().hex, "category": category, "text": text, "source": source,
                  "basis": basis, "expected_version": current, "status": "proposed",
                  "actor_id": principal().actor_id, "created_at": store._now()}
        conn.execute(
            """INSERT INTO profile_proposals
               (id,category,text,source,basis,expected_version,status,actor_id,created_at)
               VALUES (:id,:category,:text,:source,:basis,:expected_version,:status,:actor_id,:created_at)""", values,
        )
        return values


def working_context(store):
    """Expose only safe text from live profiles. Preserve legacy rows unchanged."""
    output = []
    with store._read_transaction() as conn:
        names = _project_names(conn)
    for row in list_profiles(store):
        fields = ("text",) if row.get("category") in CATEGORIES else _FIELDS
        reviewed = {
            "id": row["id"], "version": row["version"],
            **({"category": row["category"]} if fields == ("text",) else {}),
        }
        for field in fields:
            try:
                value = generalized_text(row.get(field), field, 160)
                reviewed[field] = "" if _includes_project_name(names, value) else value
            except StoreError:
                reviewed[field] = ""
        if any(reviewed[field] for field in fields):
            output.append(reviewed)
    return output


def working_model(store):
    """Return active preferences and the human review queue."""
    require_writer_type()
    require_unrestricted()
    profiles = working_context(store)
    with store._read_transaction() as conn:
        proposals = [dict(row) for row in conn.execute(
            "SELECT * FROM profile_proposals ORDER BY (status='proposed') DESC, created_at DESC LIMIT 200",
        )]
    return {"categories": list(CATEGORIES), "profiles": profiles, "proposals": proposals}


def decide_profile(store, proposal_id, action):
    require_profile_human()
    proposal_id = store._entity_id(proposal_id, "proposal_id")
    if action not in ("confirm", "discard"):
        raise StoreError("请选择 confirm 或 discard。")
    new_status = "confirmed" if action == "confirm" else "discarded"
    with store._transaction(write=True) as conn:
        row = conn.execute("SELECT * FROM profile_proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise StoreError("工作模型提案不存在。", 404)
        if row["status"] == new_status:
            return dict(row)
        if row["status"] != "proposed":
            raise StoreError("工作模型提案已处理。", 409)
        owner, now = principal().actor_id, store._now()
        active_version = None
        if action == "confirm":
            current = _active_version(conn, row["category"])
            if row["expected_version"] != current:
                raise StoreError("该类别已更新，请重新提议或驳回这条旧提案。", 409)
            text = generalized_text(row["text"], "偏好", 160)
            reject_project_names(conn, text)
            active_version = current + 1
            conn.execute("""
                INSERT INTO profiles(id,version,data_json,deleted,actor_id,created_at)
                VALUES (?,?,?,0,?,?)
            """, (_PREFIX + row["category"], active_version,
                  store._json({"category": row["category"], "text": text, "proposal_id": proposal_id}), owner, now))
        conn.execute("""UPDATE profile_proposals
                        SET status=?, decided_by=?, decided_at=?, active_version=? WHERE id=?""",
                     (new_status, owner, now, active_version, proposal_id))
        return {**dict(row), "status": new_status, "decided_by": owner, "decided_at": now,
                "active_version": active_version}
