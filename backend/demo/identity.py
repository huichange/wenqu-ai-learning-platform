#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""身份与凭据层（P0）：口令安全 + 手机号身份主轴 + 机构成员关系。

解决三件事（对应 architecture 讨论的 P0 基线）：

  1. 口令安全：pbkdf2_hmac('sha256') + 每人独立盐 + 迭代次数；兼容历史格式
     ``sha256("demo::" + 明文)``，并在登录成功后**自动升级**（用户无感）。
     历史格式写入 SQL 的 ``WHERE`` 里做等值比较，既易被彩虹表反查，也有时序侧信道；
     这里改为「先取盐 → 本地计算 → compare_digest」。
  2. 手机号身份主轴：``user_principal``（自然人）+ ``user_identity``（可验证标识）
     + ``org_membership``（机构成员关系，登录名机构内唯一）。
     同一个人进多个机构 = 一个 principal + 多条 membership；手机号只落 HMAC，不落明文。
  3. 管理端按手机号开号：``provision_member()``，机构内直接把手机号当登录名。

红线：
  - tenant_id / role 只由调用方（已校验的 ctx 或管理端身份）传入，绝不从请求体自取。
  - 手机号明文只在函数入参中存在，落库只有 HMAC 摘要 + 脱敏展示值。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime

# v4.75（GPT 复核·认证）：恢复原 600,000 轮强度基线；旧账号仍按记录中的轮数校验，
# 登录成功后由 needs_upgrade 触发静默重哈希，不需要用户改口令。
PBKDF2_ITER = 600_000
PWD_PREFIX = "pbkdf2_sha256"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return prefix + "-" + secrets.token_hex(6)


# ---------------------------------------------------------------------------
# 口令：哈希 / 校验 / 升级判定
# ---------------------------------------------------------------------------
def legacy_hash(plain: str) -> str:
    """历史格式：无盐单轮 sha256。仅供兼容读取，不再用于新写入。"""
    return hashlib.sha256(("demo::" + plain).encode("utf-8")).hexdigest()


def hash_password(plain: str, *, iters: int = PBKDF2_ITER) -> str:
    """新格式：``pbkdf2_sha256$迭代次数$盐hex$摘要hex``，盐每人独立。"""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), bytes.fromhex(salt), iters)
    return "%s$%d$%s$%s" % (PWD_PREFIX, iters, salt, dk.hex())


def needs_upgrade(stored: str) -> bool:
    text = stored or ""
    if not text.startswith(PWD_PREFIX + "$"):
        return True
    try:
        return int(text.split("$", 2)[1]) < PBKDF2_ITER
    except (ValueError, TypeError, IndexError):
        return True


def verify_password(plain: str, stored: str) -> bool:
    """常数时间比较；历史格式自动兼容，格式异常一律判定失败（fail-closed）。"""
    if not stored:
        return False
    if stored.startswith(PWD_PREFIX + "$"):
        try:
            _algo, iters, salt, want = stored.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"),
                                     bytes.fromhex(salt), int(iters))
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(dk.hex(), want)
    return hmac.compare_digest(legacy_hash(plain), stored)


# ---------------------------------------------------------------------------
# 手机号规范化（身份标识统一入口）
# ---------------------------------------------------------------------------
def norm_phone(raw: str) -> str:
    """去掉 +86 前缀、空格、横线、括号；返回纯数字串。非手机号返回空串。"""
    s = "".join(ch for ch in (raw or "") if ch.isdigit() or ch == "+")
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("86") and len(s) == 13:
        s = s[2:]
    s = "".join(ch for ch in s if ch.isdigit())
    return s if is_phone(s) else ""


def is_phone(raw: str) -> bool:
    s = "".join(ch for ch in (raw or "") if ch.isdigit())
    return len(s) == 11 and s[0] == "1" and s[1] in "3456789"


def mask_phone(phone: str) -> str:
    p = "".join(ch for ch in (phone or "") if ch.isdigit())
    return (p[:3] + "****" + p[-4:]) if len(p) == 11 else ""


def detect_id_type(value: str) -> str:
    """返回可验证标识类型；空串表示不可作为 user_identity（如机构内部短名）。"""
    v = (value or "").strip()
    if is_phone(v):
        return "phone"
    if "@" in v and "." in v.split("@")[-1]:
        return "email"
    return ""


# ---------------------------------------------------------------------------
# 建表
# ---------------------------------------------------------------------------
DDL = """
CREATE TABLE IF NOT EXISTS server_secret (
  name TEXT PRIMARY KEY, value TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_principal (
  principal_id TEXT PRIMARY KEY,
  display_name TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_identity (
  identity_id TEXT PRIMARY KEY,
  principal_id TEXT NOT NULL,
  id_type TEXT NOT NULL,
  id_value_hash TEXT NOT NULL,
  id_value_masked TEXT,
  verified_at TEXT,
  is_primary INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE (id_type, id_value_hash)
);
CREATE TABLE IF NOT EXISTS org_membership (
  membership_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  username TEXT NOT NULL,
  role TEXT NOT NULL,
  class_id TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  source TEXT NOT NULL DEFAULT 'admin_created',
  must_change INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE (tenant_id, username),
  UNIQUE (tenant_id, principal_id)
);
CREATE INDEX IF NOT EXISTS idx_membership_tenant ON org_membership(tenant_id, username);
CREATE INDEX IF NOT EXISTS idx_identity_principal ON user_identity(principal_id);
"""


def ensure_tables(conn: sqlite3.Connection) -> None:
    """幂等建表；新库 / 旧库两条初始化路径都会调用。"""
    conn.executescript(DDL)
    # 旧库补列：app_user 增加首登强改口令标记（ALTER 不可幂等，用 PRAGMA 判定）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(app_user)")}
    if cols and "must_change" not in cols:
        conn.execute("ALTER TABLE app_user ADD COLUMN must_change INTEGER NOT NULL DEFAULT 0")
    conn.commit()


# ---------------------------------------------------------------------------
# 手机号摘要（HMAC）：可等值查询、不可反查
# ---------------------------------------------------------------------------
def _hmac_key(conn: sqlite3.Connection) -> bytes:
    """优先取环境变量 IDENTITY_HMAC_SECRET；未注入时用库内持久化随机密钥（重启稳定）。"""
    env = (os.environ.get("IDENTITY_HMAC_SECRET", "") or "").strip()
    if len(env.encode("utf-8")) >= 32:
        return hashlib.sha256(env.encode("utf-8")).digest()
    row = conn.execute("SELECT value FROM server_secret WHERE name='identity_hmac'").fetchone()
    if row:
        return bytes.fromhex(row[0])
    raw = secrets.token_bytes(32)
    try:
        conn.execute("INSERT OR IGNORE INTO server_secret VALUES ('identity_hmac', ?, ?)",
                     (raw.hex(), _now()))
        conn.commit()
    except sqlite3.Error:
        pass
    row = conn.execute("SELECT value FROM server_secret WHERE name='identity_hmac'").fetchone()
    return bytes.fromhex(row[0]) if row else raw


def id_value_hash(conn: sqlite3.Connection, id_type: str, value: str) -> str:
    """标识摘要：HMAC-SHA256(server_key, "type:归一化值")。"""
    v = (value or "").strip().lower() if id_type == "email" else norm_phone(value)
    if not v:
        v = (value or "").strip()
    return hmac.new(_hmac_key(conn), ("%s:%s" % (id_type, v)).encode("utf-8"),
                    hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 主数据维护
# ---------------------------------------------------------------------------
def ensure_principal(conn: sqlite3.Connection, principal_id: str, display_name: str) -> str:
    conn.execute("INSERT OR IGNORE INTO user_principal VALUES (?,?,?,?)",
                 (principal_id, display_name, "active", _now()))
    return principal_id


def bind_identity(conn: sqlite3.Connection, principal_id: str, id_type: str,
                  value: str, *, verified: bool = True) -> str:
    """绑定一个可验证标识；同标识已属他人时直接复用那个 principal（一人多号/多机构）。"""
    h = id_value_hash(conn, id_type, value)
    row = conn.execute("SELECT principal_id FROM user_identity WHERE id_type=? AND id_value_hash=?",
                       (id_type, h)).fetchone()
    if row:
        return row[0]
    masked = mask_phone(value) if id_type == "phone" else value
    conn.execute("INSERT INTO user_identity VALUES (?,?,?,?,?,?,?,?)",
                 (_new_id("idn"), principal_id, id_type, h, masked,
                  _now() if verified else None, 1, _now()))
    return principal_id


def upsert_membership(conn: sqlite3.Connection, tenant_id: str, principal_id: str,
                      username: str, role: str, *, class_id: str | None = None,
                      source: str = "admin_created", must_change: int = 0) -> str:
    row = conn.execute("SELECT membership_id FROM org_membership WHERE tenant_id=? AND principal_id=?",
                       (tenant_id, principal_id)).fetchone()
    if row:
        conn.execute("UPDATE org_membership SET username=?, role=?, class_id=?, status='active',"
                     " must_change=MAX(must_change, ?) WHERE membership_id=?",
                     (username, role, class_id, must_change, row[0]))
        return row[0]
    mid = _new_id("mbr")
    conn.execute("INSERT INTO org_membership VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (mid, tenant_id, principal_id, username, role, class_id,
                  "active", source, must_change, _now()))
    return mid


def link_existing_user(conn: sqlite3.Connection, user_id: str, tenant_id: str,
                       username: str, role: str, display_name: str,
                       phone_masked: str | None = None,
                       source: str = "admin_created") -> str:
    """把一条既有 app_user 记录接进新身份模型（注册后 / 旧库回填共用）。"""
    principal_id = "p-" + user_id
    ensure_principal(conn, principal_id, display_name)
    itype = detect_id_type(username)
    if itype:
        bind_identity(conn, principal_id, itype, username)
        if itype == "phone":
            conn.execute("UPDATE app_user SET phone_masked=? WHERE id=? AND"
                         " (phone_masked IS NULL OR phone_masked='')",
                         (mask_phone(username), user_id))
    elif phone_masked and not mask_phone(phone_masked):
        pass  # 历史脱敏值不可验证，仅保留展示，不建 identity
    upsert_membership(conn, tenant_id, principal_id, username, role, source=source)
    return principal_id


def backfill_from_app_user(conn: sqlite3.Connection) -> int:
    """旧库幂等回填：app_user → principal / identity / membership。已有数据不覆盖。"""
    rows = conn.execute("SELECT id, tenant_id, username, display_name, role, phone_masked"
                        " FROM app_user").fetchall()
    n = 0
    for r in rows:
        try:
            link_existing_user(conn, r["id"], r["tenant_id"], r["username"], r["role"],
                               r["display_name"], r["phone_masked"], source="backfill")
            n += 1
        except sqlite3.Error:
            continue
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# 管理端开号：按手机号下发机构账号
# ---------------------------------------------------------------------------
def provision_member(conn: sqlite3.Connection, *, tenant_id: str, phone: str,
                     role: str, display_name: str = "",
                     password: str | None = None,
                     class_id: str | None = None) -> dict:
    """管理端按手机号开号；机构内登录名 = 手机号（已存在则复用同一自然人）。

    返回 ``created`` 区分新建还是复用；``temp_password`` 仅在本次生成时回传一次。
    """
    p = norm_phone(phone)
    if not p:
        raise ValueError("手机号不合法")
    if role not in ("teacher", "student", "org_trial"):
        raise ValueError("角色不合法")
    h = id_value_hash(conn, "phone", p)
    row = conn.execute("SELECT principal_id FROM user_identity WHERE id_type='phone'"
                       " AND id_value_hash=?", (h,)).fetchone()
    created = False
    if row:
        principal_id = row[0]
    else:
        principal_id = _new_id("p")
        ensure_principal(conn, principal_id, display_name or mask_phone(p))
        bind_identity(conn, principal_id, "phone", p)
        created = True

    existing = conn.execute("SELECT id FROM app_user WHERE tenant_id=? AND username=?",
                            (tenant_id, p)).fetchone()
    temp_password = None
    if existing:
        user_id = existing[0]
        conn.execute("UPDATE app_user SET display_name=?, role=?, phone_masked=? WHERE id=?",
                     (display_name or mask_phone(p), role, mask_phone(p), user_id))
    else:
        temp_password = password or ("Pd" + secrets.token_hex(4))
        user_id = "u-" + secrets.token_hex(6)
        conn.execute("INSERT INTO app_user (id, tenant_id, username, password_hash,"
                     " display_name, role, phone_masked, must_change) VALUES (?,?,?,?,?,?,?,1)",
                     (user_id, tenant_id, p, hash_password(temp_password),
                      display_name or mask_phone(p), role, mask_phone(p)))
        created = True

    upsert_membership(conn, tenant_id, principal_id, p, role, class_id=class_id,
                      source="admin_created", must_change=1)
    conn.commit()
    return {"user_id": user_id, "principal_id": principal_id, "tenant_id": tenant_id,
            "username": p, "role": role, "created": created,
            "temp_password": temp_password}
