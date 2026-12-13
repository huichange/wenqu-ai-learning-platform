#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨软件接入层（architecture/26 是唯一契约，doc#27 §6 锁定代码映射）。

纯 Python 标准库 + cryptography（凭据加密）。零外网请求、零额外服务；直接复用
``importer`` 流水线落库（store_blob / 表结构 / 并发锁），tenant_id 只从 _auth
注入的 ctx 取（红线，与 importer 一致）。

本模块做四件事：
  1. 三张新表（external_identity / tenant_integration / integration_sync_job），
     全部 tenant_id 隔离，作为 Identity Federation 与 Connector Adapter 的底座。
  2. Canvas（标杆，LTI 1.3 + OAuth2 PKCE + NRPS + REST）接入适配器：
     JWKS 生成/发布、OIDC 登录握手、id_token 验签、花名册归一化、资料归一化、
     复用 importer 落库。Google Classroom / MS Education 仅登记为「二期跨境」，
     且 fail-closed（一期调用即拒绝，见 assert_domestic）。
  3. 合规（26 §11）：consent_record 表 + DAL（grant/revoke/list/active 闸门）
     + consent_terms() PIPL 告知模板；同步前由 server 层 has_active_consent 闸门把关。
  4. 数据访问函数（DAL）：外部身份 UPSERT、集成配置（凭据加密落库）、同步任务。

★ 红线（26 §3 / §11）：
  - tenant_id / user_id 只来自 ctx；所有 SQL 带 tenant_id=?（部分带 user_id=?）。
  - 凭据（client_secret / refresh_token / 私钥 JWK）一律 AES-256-GCM 加密落库，
    公钥 JWK 明文（供外部 LMS 拉取）。
  - 跨境 connector 必须 cross_border=true 且 fail-closed，一期全 false。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, BASE_DIR)
import importer          # 同目录、无循环依赖；复用 store_blob / 表结构 / 并发锁
import kms_crypto        # 同目录；AES-256-GCM + RS256 JWKS

SERVER = {}


def bind_server(module_globals: dict) -> None:
    global SERVER
    SERVER = module_globals


# ---------------------------------------------------------------------------
# Connector 注册表（26 §4 / §11.4）：一期只做国内机构 LMS
# ---------------------------------------------------------------------------
CONNECTORS = {
    "canvas": {
        "label": "Canvas LMS",
        "standard": "LTI 1.3 / OAuth2 / NRPS / OneRoster",
        "modes": ["org", "personal"],
        "cross_border": False,
        "note": "标杆实现；机构级 client_credentials + 个人级 OAuth PKCE 双轨。",
    },
    "moodle": {
        "label": "Moodle",
        "standard": "LTI 1.3 / OAuth2 / Web Services",
        "modes": ["org", "personal"],
        "cross_border": False,
        "note": "同 Canvas 标准族，一期仅登记，未实现专属适配器。",
    },
    "google_classroom": {
        "label": "Google Classroom",
        "standard": "Google API / OAuth2",
        "modes": ["personal"],
        "cross_border": True,
        "note": "二期跨境；需数据出境安全评估（26 §11.4）。一期 fail-closed。",
    },
    "ms_education": {
        "label": "Microsoft Education",
        "standard": "Microsoft Graph / OAuth2",
        "modes": ["personal"],
        "cross_border": True,
        "note": "二期跨境；需数据出境安全评估（26 §11.4）。一期 fail-closed。",
    },
    # ---- 一期国内 LMS / IM 连接器（cross_border=false，无需数据出境评估）----
    # 框架已就绪（register/assert_domestic/同步骨架同构 canvas），仅登记未实现专属适配器；
    # is_connector_implemented() 返回 False，server 路由对未实现者返回 501 NOT_IMPLEMENTED。
    "chaoxing": {
        "label": "超星学习通",
        "standard": "超星开放平台 OAuth2 / REST",
        "modes": ["org", "personal"],
        "cross_border": False,
        "note": "国内 LMS；一期仅登记，未实现专属适配器（同 moodle 路线）。",
    },
    "yuketang": {
        "label": "雨课堂",
        "standard": "雨课堂开放接口 OAuth2 / REST",
        "modes": ["org", "personal"],
        "cross_border": False,
        "note": "国内 LMS；一期仅登记，未实现专属适配器。",
    },
    "dingtalk": {
        "label": "钉钉",
        "standard": "钉钉开放平台 OAuth2 / 工作通知",
        "modes": ["org"],
        "cross_border": False,
        "note": "国内 IM/组织；一期仅登记，未实现专属适配器。",
    },
    "wecom": {
        "label": "企业微信",
        "standard": "企业微信 API OAuth2 / 通讯录",
        "modes": ["org"],
        "cross_border": False,
        "note": "国内 IM/组织；一期仅登记，未实现专属适配器。",
    },
}


def is_connector_implemented(connector_type: str) -> bool:
    """一期仅 canvas 有专属适配器实现；其余（含同标准族的 moodle / 国内 LMS / 跨境）均 False。"""
    return connector_type == "canvas"


def assert_domestic(connector_type: str) -> None:
    """跨境 connector 在一期必须 fail-closed（26 §11.4 D5 拍板）。"""
    meta = CONNECTORS.get(connector_type)
    if meta is None:
        raise ValueError("未知 connector 类型：%s" % connector_type)
    if meta.get("cross_border"):
        raise RuntimeError(
            "connector %s 为跨境类型，一期未开放（需数据出境安全评估，见 26 §11.4）；"
            "调用被拒绝（fail-closed）。" % connector_type)


def list_connectors() -> list:
    return [dict(type=k, **v) for k, v in CONNECTORS.items()]


# ---------------------------------------------------------------------------
# 三张新表 DDL（全部 tenant_id 隔离）
# ---------------------------------------------------------------------------
DDL = """
CREATE TABLE IF NOT EXISTS external_identity (
  link_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  external_user_id TEXT NOT NULL,
  external_email TEXT,
  external_name TEXT,
  external_login_id TEXT,
  role TEXT,
  raw_json TEXT,
  linked_at TEXT,
  last_seen_at TEXT,
  UNIQUE(tenant_id, provider, external_user_id)
);
CREATE TABLE IF NOT EXISTS tenant_integration (
  integration_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  connector_type TEXT NOT NULL,
  display_name TEXT,
  mode TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  base_url TEXT,
  client_id TEXT,
  encrypted_secret TEXT,
  encrypted_private_key TEXT,
  public_jwk TEXT,
  kid TEXT,
  scopes TEXT,
  cross_border INTEGER NOT NULL DEFAULT 0,
  config_json TEXT,
  created_at TEXT,
  updated_at TEXT,
  UNIQUE(tenant_id, connector_type, mode)
);
CREATE TABLE IF NOT EXISTS integration_sync_job (
  job_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  integration_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  cursor TEXT,
  total INTEGER, imported INTEGER, skipped INTEGER, failed INTEGER,
  errors_json TEXT,
  started_at TEXT, finished_at TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS consent_record (
  consent_id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  integration_id TEXT NOT NULL,
  connector_type TEXT NOT NULL,
  external_org TEXT,
  scope TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  granted_at TEXT,
  revoked_at TEXT,
  terms_version TEXT,
  UNIQUE(tenant_id, integration_id, user_id, scope)
);
CREATE TABLE IF NOT EXISTS oidc_login_state (
  state TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  integration_id TEXT NOT NULL,
  nonce TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  consumed_at INTEGER,
  created_at INTEGER NOT NULL
);
"""


def ensure_tables(conn) -> None:
    """幂等建表；init_db 旧库 / 新库两条路径都会调用（仿 importer.ensure_tables）。"""
    conn.executescript(DDL)
    conn.commit()


# ---------------------------------------------------------------------------
# 复用 importer 的并发语义（SERVER 绑定后才可用）
# ---------------------------------------------------------------------------
def _conn():
    return SERVER.get("CONN") or importer._conn()


def _lock():
    return SERVER.get("DB_LOCK") or importer._lock()


def _uid(prefix: str) -> str:
    return SERVER.get("_uid", importer._uid)(prefix)


def _now() -> str:
    return SERVER.get("_now", importer._now)()


def _q(sql: str, args=()):
    with _lock():
        return _conn().execute(sql, args).fetchall()


def _q1(sql: str, args=()):
    rows = _q(sql, args)
    return rows[0] if rows else None


def _x(sql: str, args=()):
    with _lock():
        with _conn():
            return _conn().execute(sql, args)


def _http_err(status: int, code: str, message: str, extra=None, constraints=None):
    """构造既有 HttpError（server 或 importer 命名空间皆可）。"""
    if SERVER and "HttpError" in SERVER:
        return SERVER["HttpError"](status, code, message, constraints=constraints, extra=extra)
    return importer._err(status, code, message, extra=extra, constraints=constraints)


# ---------------------------------------------------------------------------
# DAL：external_identity（UPSERT）
# ---------------------------------------------------------------------------
def upsert_external_identity(ctx, *, provider, external_user_id,
                             external_email=None, external_name=None,
                             external_login_id=None, role=None, raw=None) -> dict:
    """按 (tenant_id, provider, external_user_id) UPSERT；返回落库行 dict。"""
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    existing = _q1(
        "SELECT * FROM external_identity WHERE tenant_id=? AND provider=? AND external_user_id=?",
        (tenant, provider, external_user_id))
    now = _now()
    if existing:
        _x("UPDATE external_identity SET external_email=?, external_name=?, "
           "external_login_id=?, role=?, raw_json=?, last_seen_at=? "
           "WHERE tenant_id=? AND provider=? AND external_user_id=?",
           (external_email, external_name, external_login_id, role,
            _j(raw), now, tenant, provider, external_user_id))
        link_id = existing["link_id"]
    else:
        link_id = _uid("ext")
        _x("INSERT INTO external_identity VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
           (link_id, tenant, user, provider, external_user_id, external_email,
            external_name, external_login_id, role, _j(raw), now, now))
    return get_external_identity(link_id)


def get_external_identity(link_id: str) -> dict | None:
    return _q1("SELECT * FROM external_identity WHERE link_id=?", (link_id,))


def list_external_identities(ctx, provider: str | None = None) -> list:
    tenant = ctx["tenant_id"]
    if provider:
        return [dict(r) for r in _q(
            "SELECT * FROM external_identity WHERE tenant_id=? AND provider=? "
            "ORDER BY linked_at DESC", (tenant, provider))]
    return [dict(r) for r in _q(
        "SELECT * FROM external_identity WHERE tenant_id=? ORDER BY linked_at DESC",
        (tenant,))]


def resolve_user_for_external(ctx, provider: str, external_user_id: str) -> dict | None:
    """外部身份 → 本平台身份（用于「按账号定位学员/老师」）。"""
    return _q1(
        "SELECT * FROM external_identity WHERE tenant_id=? AND provider=? AND external_user_id=?",
        (ctx["tenant_id"], provider, external_user_id))


# ---------------------------------------------------------------------------
# DAL：tenant_integration（凭据加密落库）
# ---------------------------------------------------------------------------
def register_integration(ctx, *, connector_type, mode, display_name=None,
                         base_url=None, client_id=None, secret=None,
                         scopes=None, config=None) -> dict:
    """新建集成配置；secret（client_secret / 初始口令）加密落库。"""
    assert_domestic(connector_type)
    if mode not in ("org", "personal"):
        raise ValueError("mode 必须为 org 或 personal")
    tenant = ctx["tenant_id"]
    existing = _q1(
        "SELECT * FROM tenant_integration WHERE tenant_id=? AND connector_type=? AND mode=?",
        (tenant, connector_type, mode))
    if existing:
        raise _http_err(409, "INTEGRATION_EXISTS",
                       "该租户已存在同类型同模式的集成",
                       constraints=[{"field": "connector_type+mode",
                                     "rule": "unique per tenant"}])
    encrypted_secret = kms_crypto.encrypt_secret(secret) if secret else None
    integration_id = _uid("int")
    now = _now()
    cross_border = 1 if CONNECTORS[connector_type].get("cross_border") else 0
    _x("INSERT INTO tenant_integration VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (integration_id, tenant, connector_type, display_name, mode, "active",
        base_url, client_id, encrypted_secret, None, None, None, scopes,
        cross_border, _j(config), now, now))
    return get_integration(integration_id)


def _patch_integration(integration_id, *, display_name=None, base_url=None,
                       client_id=None, secret=None, scopes=None, status=None,
                       config=None, public_jwk=None, kid=None,
                       encrypted_private_key=None) -> dict:
    """按 integration_id 直接更新（内部用，不做租户归属校验）。"""
    if not get_integration(integration_id):
        raise _http_err(404, "NOT_FOUND", "集成配置不存在")
    sets, args = [], []
    if display_name is not None:
        sets.append("display_name=?"); args.append(display_name)
    if base_url is not None:
        sets.append("base_url=?"); args.append(base_url)
    if client_id is not None:
        sets.append("client_id=?"); args.append(client_id)
    if secret is not None:
        sets.append("encrypted_secret=?"); args.append(kms_crypto.encrypt_secret(secret))
    if scopes is not None:
        sets.append("scopes=?"); args.append(scopes)
    if status is not None:
        sets.append("status=?"); args.append(status)
    if config is not None:
        sets.append("config_json=?"); args.append(_j(config))
    if public_jwk is not None:
        sets.append("public_jwk=?"); args.append(_j(public_jwk))
    if kid is not None:
        sets.append("kid=?"); args.append(kid)
    if encrypted_private_key is not None:
        sets.append("encrypted_private_key=?"); args.append(encrypted_private_key)
    sets.append("updated_at=?"); args.append(_now())
    args.append(integration_id)
    _x("UPDATE tenant_integration SET " + ", ".join(sets) + " WHERE integration_id=?",
       tuple(args))
    return get_integration(integration_id)


def update_integration(ctx, integration_id, *, display_name=None, base_url=None,
                       client_id=None, secret=None, scopes=None, status=None,
                       config=None, public_jwk=None, kid=None,
                       encrypted_private_key=None) -> dict:
    """部分更新；secret / private_key 走加密字段。tenant_id 只来自 ctx。"""
    row = _q1("SELECT * FROM tenant_integration WHERE integration_id=? AND tenant_id=?",
              (integration_id, ctx["tenant_id"]))
    if not row:
        raise _http_err(404, "NOT_FOUND", "集成配置不存在")
    return _patch_integration(integration_id, display_name=display_name, base_url=base_url,
                             client_id=client_id, secret=secret, scopes=scopes,
                             status=status, config=config, public_jwk=public_jwk,
                             kid=kid, encrypted_private_key=encrypted_private_key)


def get_integration(integration_id: str) -> dict | None:
    return _q1("SELECT * FROM tenant_integration WHERE integration_id=?", (integration_id,))


def list_integrations(ctx) -> list:
    return [dict(r) for r in _q(
        "SELECT * FROM tenant_integration WHERE tenant_id=? ORDER BY created_at DESC",
        (ctx["tenant_id"],))]


def get_integration_secret(integration_id: str) -> str | None:
    """解密读取 secret（调用方须已鉴权，且只用于服务端调外部 LMS）。"""
    row = get_integration(integration_id)
    if not row or not row["encrypted_secret"]:
        return None
    return kms_crypto.decrypt_secret(row["encrypted_secret"])


def get_integration_private_key_jwk(integration_id: str) -> dict | None:
    """解密读取 LTI 工具私钥 JWK。"""
    row = get_integration(integration_id)
    if not row or not row["encrypted_private_key"]:
        return None
    return json.loads(kms_crypto.decrypt_secret(row["encrypted_private_key"]))


def get_oidc_trust(integration_row) -> tuple[str, dict | list]:
    """读取机构预先登记的平台 issuer/JWKS，绝不使用工具自身 public_jwk。

    标准配置为 config_json={"oidc_issuer": ..., "oidc_jwks": ...}；兼容
    config_json 内嵌 oidc={issuer,jwks}。缺配置必须 fail-closed。
    """
    row = dict(integration_row)
    raw = row.get("config_json")
    try:
        config = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    oidc = config.get("oidc") if isinstance(config.get("oidc"), dict) else {}
    issuer = (oidc.get("issuer") or config.get("oidc_issuer")
              or config.get("issuer") or row.get("base_url") or "")
    trusted = (oidc.get("jwks") or config.get("oidc_jwks")
               or config.get("platform_jwks") or config.get("jwks"))
    if not isinstance(issuer, str) or not issuer.strip():
        raise ValueError("tenant_integration 未登记 OIDC issuer")
    if not isinstance(trusted, (dict, list)) or not trusted:
        raise ValueError("tenant_integration 未登记 LMS 平台 JWKS")
    return issuer.strip(), trusted


# ---------------------------------------------------------------------------
# OIDC 登录 state：服务端持久化、绑定租户/用户/集成/nonce、十分钟一次性消费
# ---------------------------------------------------------------------------
OIDC_STATE_TTL_SECONDS = 600


def create_oidc_state(ctx, integration_id: str, state: str, nonce: str) -> dict:
    now = int(time.time())
    _x("INSERT INTO oidc_login_state VALUES (?,?,?,?,?,?,?,?)",
       (state, ctx["tenant_id"], ctx["user_id"], integration_id, nonce,
        now + OIDC_STATE_TTL_SECONDS, None, now))
    return _q1("SELECT * FROM oidc_login_state WHERE state=?", (state,))


def consume_oidc_state(ctx, integration_id: str, state: str) -> dict:
    """原子消费 state；重放、过期、跨租户/用户/集成都以同一错误拒绝。"""
    now = int(time.time())
    with _lock():
        conn = _conn()
        row = conn.execute(
            "SELECT * FROM oidc_login_state WHERE state=?", (state,)).fetchone()
        valid = bool(
            row and row["tenant_id"] == ctx["tenant_id"]
            and row["user_id"] == ctx["user_id"]
            and row["integration_id"] == integration_id
            and row["consumed_at"] is None and row["expires_at"] >= now)
        if not valid:
            raise _http_err(400, "OIDC_STATE_INVALID",
                            "OIDC state 无效、已使用、已过期或与当前身份不匹配")
        cur = conn.execute(
            "UPDATE oidc_login_state SET consumed_at=? WHERE state=? "
            "AND tenant_id=? AND user_id=? AND integration_id=? "
            "AND consumed_at IS NULL AND expires_at>=?",
            (now, state, ctx["tenant_id"], ctx["user_id"], integration_id, now))
        if cur.rowcount != 1:
            conn.rollback()
            raise _http_err(400, "OIDC_STATE_INVALID",
                            "OIDC state 无效、已使用、已过期或与当前身份不匹配")
        conn.commit()
    return row


# ---------------------------------------------------------------------------
# DAL：integration_sync_job
# ---------------------------------------------------------------------------
def create_sync_job(ctx, integration_id, kind, *, cursor=None) -> dict:
    if kind not in ("roster", "materials"):
        raise ValueError("kind 必须为 roster 或 materials")
    job_id = _uid("sync")
    now = _now()
    _x("INSERT INTO integration_sync_job VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (job_id, ctx["tenant_id"], integration_id, ctx["user_id"], kind, "pending",
        cursor, 0, 0, 0, 0, None, now, None, now))
    return get_sync_job(job_id)


def update_sync_job(job_id, *, status=None, cursor=None, total=None, imported=None,
                    skipped=None, failed=None, errors=None) -> dict:
    sets, args = [], []
    if status is not None:
        sets.append("status=?"); args.append(status)
    if cursor is not None:
        sets.append("cursor=?"); args.append(cursor)
    for f, v in (("total", total), ("imported", imported), ("skipped", skipped),
                 ("failed", failed)):
        if v is not None:
            sets.append("%s=?" % f); args.append(v)
    if errors is not None:
        sets.append("errors_json=?"); args.append(_j(errors))
    if status in ("success", "partial", "failed"):
        sets.append("finished_at=?"); args.append(_now())
    if status == "running" and not sets:
        sets.append("started_at=?"); args.append(_now())
    args.append(job_id)
    _x("UPDATE integration_sync_job SET " + ", ".join(sets) + " WHERE job_id=?",
       tuple(args))
    return get_sync_job(job_id)


def get_sync_job(job_id: str) -> dict | None:
    return _q1("SELECT * FROM integration_sync_job WHERE job_id=?", (job_id,))


def list_sync_jobs(ctx, integration_id: str | None = None) -> list:
    # created_at 秒级精度，同秒多个 job 时需 rowid DESC 作稳定 tiebreaker，
    # 保证「最新插入排最前」，否则 DESC 同值顺序不稳定（flaky）。
    if integration_id:
        return [dict(r) for r in _q(
            "SELECT * FROM integration_sync_job WHERE tenant_id=? AND integration_id=? "
            "ORDER BY created_at DESC, rowid DESC", (ctx["tenant_id"], integration_id))]
    return [dict(r) for r in _q(
        "SELECT * FROM integration_sync_job WHERE tenant_id=? "
        "ORDER BY created_at DESC, rowid DESC",
        (ctx["tenant_id"],))]


# ---------------------------------------------------------------------------
# DAL：consent_record（PIPL 告知-同意，第三方数据授权 gate，26 §11）
# ---------------------------------------------------------------------------
# 告知模板版本：凡改 PIPL 告知文案/范围，升版并对齐前端同意页（26 §11.2）。
CONSENT_TERMS_VERSION = "2026-11-15"

# scope 取值（与同步 kind 对齐）：roster=花名册，course_materials=课程资料。
CONSENT_SCOPES = ("roster", "course_materials")


def consent_terms(connector_type: str) -> dict:
    """返回 PIPL §13/§14 最小必要告知模板（前端同意页逐项展示，26 §11.2）。

    不含任何动态 PII；external_org 由调用方按 connector 注入展示层。
    """
    meta = CONNECTORS.get(connector_type) or {"label": connector_type}
    return {
        "version": CONSENT_TERMS_VERSION,
        "connector_type": connector_type,
        "connector_label": meta.get("label", connector_type),
        "cross_border": bool(meta.get("cross_border")),
        "purposes": "仅用于在本平台生成学习内容与首屏展示，不作他用、不向任何第三方再传输"
                    "（除非机构另行签署 DPA）。",
        "storage": "授权期间持续存储；撤回授权后进入保留期（doc 01 §5.3），其后清理。",
        "withdraw": "可随时在「设置→第三方授权」撤销；撤销即停止同步并触发清理。",
        "scopes": {
            "roster": {
                "title": "账号与花名册",
                "fields": "姓名/学号/角色（手机号与实名脱敏，沿用 doc 01 §3.2）",
                "required": True,
            },
            "course_materials": {
                "title": "课程资料",
                "fields": "课件/视频/作业等教学必需内容（仅教学必需）",
                "required": False,
            },
        },
    }


def grant_consent(ctx, integration_id, scope, *, connector_type,
                  external_org=None, terms_version=None) -> dict:
    """授予（或重新授予）第三方数据授权；同一 (tenant, integration, user, scope) UPSERT。

    revoked_at 清空、status 回 active。返回落库行 dict。scope 仅限 CONSENT_SCOPES。
    connector_type 必填（落库为 NOT NULL），通常由调用方从集成行取。
    """
    if scope not in CONSENT_SCOPES:
        raise ValueError("scope 必须为 roster 或 course_materials")
    if not connector_type:
        raise ValueError("connector_type 必填")
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    existing = _q1(
        "SELECT * FROM consent_record WHERE tenant_id=? AND integration_id=? "
        "AND user_id=? AND scope=?", (tenant, integration_id, user, scope))
    now = _now()
    ver = terms_version or CONSENT_TERMS_VERSION
    if existing:
        _x("UPDATE consent_record SET status='active', connector_type=?, "
           "external_org=?, granted_at=?, revoked_at=NULL, terms_version=? "
           "WHERE tenant_id=? AND integration_id=? AND user_id=? AND scope=?",
           (connector_type, external_org, now, ver, tenant, integration_id,
            user, scope))
        cid = existing["consent_id"]
    else:
        cid = _uid("cst")
        _x("INSERT INTO consent_record VALUES (?,?,?,?,?,?,?,?,?,?,?)",
           (cid, tenant, user, integration_id, connector_type, external_org,
            scope, "active", now, None, ver))
    return get_consent(cid)


def revoke_consent(ctx, integration_id, scope) -> dict | None:
    """撤回授权：status='revoked' + revoked_at=now。撤回后同步闸门关闭（26 §11/§6）。"""
    if scope not in CONSENT_SCOPES:
        raise ValueError("scope 必须为 roster 或 course_materials")
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    row = _q1(
        "SELECT * FROM consent_record WHERE tenant_id=? AND integration_id=? "
        "AND user_id=? AND scope=?", (tenant, integration_id, user, scope))
    if not row:
        return None
    _x("UPDATE consent_record SET status='revoked', revoked_at=? "
       "WHERE tenant_id=? AND integration_id=? AND user_id=? AND scope=?",
       (_now(), tenant, integration_id, user, scope))
    return get_consent(row["consent_id"])


def get_consent(consent_id: str) -> dict | None:
    return _q1("SELECT * FROM consent_record WHERE consent_id=?", (consent_id,))


def list_consents(ctx, integration_id: str | None = None) -> list:
    if integration_id:
        return [dict(r) for r in _q(
            "SELECT * FROM consent_record WHERE tenant_id=? AND user_id=? "
            "AND integration_id=? ORDER BY granted_at DESC",
            (ctx["tenant_id"], ctx["user_id"], integration_id))]
    return [dict(r) for r in _q(
        "SELECT * FROM consent_record WHERE tenant_id=? AND user_id=? "
        "ORDER BY granted_at DESC", (ctx["tenant_id"], ctx["user_id"]))]


def has_active_consent(ctx, integration_id, scope) -> bool:
    """同步闸门核心：该 (tenant, integration, user, scope) 是否存在 active 授权。"""
    row = _q1(
        "SELECT 1 FROM consent_record WHERE tenant_id=? AND integration_id=? "
        "AND user_id=? AND scope=? AND status='active'",
        (ctx["tenant_id"], integration_id, ctx["user_id"], scope))
    return row is not None


# ---------------------------------------------------------------------------
# Canvas 适配器（标杆）：LTI 1.3 / OAuth2 PKCE / NRPS / REST
# ---------------------------------------------------------------------------
class CanvasConnector:
    """Canvas 接入适配器。所有「调外部 LMS」的函数都接受已拉取的数据（或 token），
    不做隐式网络；网络调用由 server 路由层以可测方式注入（见 test_integration）。"""

    @staticmethod
    def generate_lti_keypair(integration_id: str) -> tuple[dict, dict]:
        """生成 LTI 工具 RSA 密钥对；私钥加密、公钥明文，回写集成表。"""
        priv, pub = kms_crypto.generate_rsa_keypair()
        enc_priv = kms_crypto.encrypt_secret(json.dumps(priv))
        _patch_integration(integration_id, public_jwk=pub, kid=pub["kid"],
                           encrypted_private_key=enc_priv)
        return priv, pub

    @staticmethod
    def jwks(integration_row) -> dict:
        """供外部 LMS 拉取的 JWKS 文档（工具公钥）。"""
        row = dict(integration_row)  # 兼容 sqlite3.Row 与 dict
        pub = row.get("public_jwk")
        if not pub:
            return {"keys": []}
        return kms_crypto.jwks_doc(json.loads(pub) if isinstance(pub, str) else pub)

    @staticmethod
    def build_oidc_login_url(integration_row, *, login_hint, target_link_uri,
                             state, nonce, lti_message_hint=None) -> str:
        """拼出 LMS 的 OIDC 授权端点 URL（LTI 1.3 登录握手第一步）。"""
        row = dict(integration_row)  # 兼容 sqlite3.Row 与 dict
        base = (row.get("base_url") or "").rstrip("/")
        client_id = row.get("client_id") or ""
        redirect_uri = target_link_uri
        qs = _urlencode({
            "client_id": client_id,
            "login_hint": login_hint,
            "lti_message_hint": lti_message_hint or "",
            "target_link_uri": target_link_uri,
            "redirect_uri": redirect_uri,
            "response_type": "id_token",
            "response_mode": "form_post",
            "scope": "openid",
            "state": state,
            "nonce": nonce,
            "prompt": "none",
        })
        # Canvas 授权端点约定 /api/lti/authorize_redirect
        return "%s/api/lti/authorize_redirect?%s" % (base, qs)

    @staticmethod
    def validate_id_token(id_token: str, trusted_keys, *, client_id: str,
                          issuer: str, expected_nonce: str) -> dict:
        """验签 LMS 回传的 id_token（RS256 JWS），返回归一化用户身份 dict。

        trusted_keys：tenant_integration 登记的平台公钥 JWK/JWKS（非请求体）。
        校验：签名 + 时效 + aud=client_id + iss=issuer + 强制 nonce + LTI 必含声明。
        """
        if not expected_nonce:
            raise ValueError("缺少服务端 OIDC nonce")
        payload = kms_crypto.verify_jws(id_token, trusted_keys)
        if str(payload.get("aud")) != str(client_id):
            raise ValueError("id_token aud 不匹配 client_id")
        if str(payload.get("iss")) != str(issuer):
            raise ValueError("id_token iss 不匹配 issuer")
        if str(payload.get("nonce")) != str(expected_nonce):
            raise ValueError("id_token nonce 不匹配")
        claims = payload.get("https://purl.imsglobal.org/spec/lti/claim/") or {}
        msg_type = payload.get("https://purl.imsglobal.org/spec/lti/claim/message_type")
        if msg_type not in ("LtiResourceLinkRequest", "LtiDeepLinkingRequest"):
            raise ValueError("id_token 非 LTI 登录断言（message_type=%r）" % msg_type)
        sub = payload.get("sub")
        if not sub:
            raise ValueError("id_token 缺少 sub（外部用户标识）")
        name = payload.get("name") or (claims.get("person_name") if isinstance(claims, dict) else "")
        email = payload.get("email") or (claims.get("person_email") if isinstance(claims, dict) else "")
        return {
            "external_user_id": str(sub),
            "external_name": name or None,
            "external_email": email or None,
            "external_login_id": payload.get("https://purl.imsglobal.org/spec/lti/claim/"
                                            "lti11_legacy_user_id") or None,
            "role": _canvas_role(payload),
            "raw": payload,
        }

    @staticmethod
    def norm_roster(nrps_json: dict) -> list:
        """NRPS 花名册响应 → 归一化身份列表（26 §4 身份联邦）。"""
        members = (nrps_json or {}).get("members") or []
        out = []
        for m in members:
            if not isinstance(m, dict) or not m.get("user_id"):
                continue
            out.append({
                "external_user_id": str(m["user_id"]),
                "external_name": m.get("name"),
                "external_email": m.get("email"),
                "external_login_id": m.get("login_id") or m.get("sis_user_id"),
                "role": _canvas_role(m),
                "raw": m,
            })
        return out

    @staticmethod
    def norm_materials(files_json: dict, base_url: str) -> list:
        """Canvas Files/Folders API 响应 → 归一化资料列表。

        每项：{title, ext, kind, content_url, size}；content_url 用于服务端二次拉取，
        归一化本身不联网（测试直接传 content）。
        """
        files = (files_json or {}).get("files") or []
        out = []
        for f in files:
            if not isinstance(f, dict) or not f.get("filename"):
                continue
            fn = f["filename"]
            ext = os.path.splitext(fn)[1].lower()
            kind = importer.EXT_KIND.get(ext, "doc")
            url = f.get("url") or ""
            if url and base_url:
                url = url if url.startswith("http") else (base_url.rstrip("/") + url)
            out.append({
                "title": fn,
                "ext": ext,
                "kind": kind,
                "content_url": url,
                "size": int(f.get("size", 0) or 0),
            })
        return out

    @staticmethod
    def import_materials(ctx, integration_row, materials, *, content_for,
                         dry_run: bool = False) -> dict:
        """把归一化资料落库（复用 importer 的 store_blob + 表结构）。

        content_for(material) -> bytes|None：调用方按 content_url 拉取正文（不在此联网）。
        落库：每个 material → user_asset（含 text_preview）；整体 → user_course + items。
        只有导入（0 额度）；AI 解析仍由用户经 /api/import/parse 触发（27 §6 护栏 #5）。
        返回 {course_id, imported, skipped, failed, errors}。
        """
        tenant, user = ctx["tenant_id"], ctx["user_id"]
        course_id = _uid("ic")
        now = _now()
        imported = skipped = failed = 0
        errors = []
        title = integration_row["display_name"] or integration_row["base_url"] or "外部资料"
        course_title = "【%s】%s" % (CONNECTORS.get(integration_row["connector_type"], {}).get(
            "label", integration_row["connector_type"]), title)
        if dry_run:
            for m in materials:
                if content_for(m) is not None:
                    imported += 1
                else:
                    skipped += 1
            return {"course_id": course_id, "imported": imported,
                    "skipped": skipped, "failed": failed, "errors": errors, "dry_run": True}
        _x("INSERT INTO user_course VALUES (?,?,?,?,?,?,?,?)",
           (course_id, tenant, user, course_title, integration_row["connector_type"],
            None, "READY", now))
        for idx, m in enumerate(materials, 1):
            try:
                data = content_for(m)
                if data is None:
                    skipped += 1
                    continue
                if m["ext"] not in importer.EXT_KIND:
                    errors.append({"title": m["title"], "reason": "扩展名不在白名单"})
                    skipped += 1
                    continue
                sha1 = hashlib.sha1(data).hexdigest()
                tmp = os.path.join(importer.CHUNKS_DIR, course_id + "_" + secrets.token_hex(6))
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(tmp, "wb") as fo:
                    fo.write(data)
                storage = importer.store_blob(tmp, tenant, sha1)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                preview, _ = importer.extract_text(storage, m["ext"])
                _x("INSERT INTO user_asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (_uid("as"), tenant, user, sha1, m["title"], m["ext"],
                    importer.MIME.get(m["ext"], "application/octet-stream"),
                    len(data), m["kind"], storage, "READY", preview, None,
                    None, course_id, now))
                _x("INSERT INTO user_course_item VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (_uid("ci"), course_id, tenant, user, 1, "外部资料", idx,
                    m["title"], m["kind"], None, 0, now))
                imported += 1
            except Exception as e:  # 单项失败不掀翻整批
                failed += 1
                errors.append({"title": m.get("title"), "reason": str(e)})
        return {"course_id": course_id, "imported": imported,
                "skipped": skipped, "failed": failed, "errors": errors}


def _canvas_role(claimish) -> str | None:
    """从 LTI claim 或 NRPS member 抽取角色（学员/老师）。"""
    if isinstance(claimish, dict):
        roles = claimish.get("roles") or claimish.get("role") or []
        if isinstance(roles, str):
            roles = [roles]
        for r in roles:
            rs = str(r).lower()
            if "instructor" in rs or "teacher" in rs or "staff" in rs:
                return "teacher"
            if "learner" in rs or "student" in rs:
                return "student"
        return "member"
    return None


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _j(obj) -> str | None:
    if obj is None:
        return None
    return json.dumps(obj, ensure_ascii=False)


def _urlencode(params: dict) -> str:
    from urllib.parse import urlencode
    return urlencode({k: v for k, v in params.items() if v != ""})


def get_connector(connector_type: str) -> CanvasConnector | None:
    """按类型返回适配器实例（一期仅 canvas 有实现）。"""
    assert_domestic(connector_type)
    if connector_type == "canvas":
        return CanvasConnector
    return None
