# -*- coding: utf-8 -*-
"""billing.py — LLM 积分与订阅计费（demo）。

实施依据（唯一）：architecture/17-裁决与统一接口契约.md §3.2；
设计细节参考 architecture/14-积分与订阅计费方案.md。

硬约束：
  * 纯 Python 3 标准库 + sqlite3；不自建数据库连接。
  * 所有函数接收 conn（sqlite3.Connection，row_factory=sqlite3.Row）与 ctx（dict）。
  * 只按 ctx 记账，不做角色 403 拦截；所有 SQL 都带 tenant_id 过滤。
  * 换算公式（整数运算、合并后一次性向上取整、不对分项取整）逐字实现：
        raw_milli = in_tokens * p_in + out_tokens * p_out
        points    = min(max((raw_milli + 999) // 1000, min_charge), max_charge)

与方案 14 的差异（以契约 17 为准，均在文末回报中显式说明）：
  * 7 张表全部带 tenant_id（含 model_price / 套餐模板行），不采用方案 14 的「平台级表不带 tenant_id」例外。
  * 价目随版本演进（单一真值源 = _DEFAULT_PRICE 常量，数值属商务拍板项）：
    v4.28~v4.49 按契约 §3.2 示例取 deepseek-chat: p_in=50, p_out=200, min_charge=1,
    max_charge=200；v4.72 起 C 端会员积分制拍板改为 p_in=4, p_out=16（DeepSeek 成本
    ¥2/¥8 每百万 token 按 20 倍加价，锚定 1 积分 = ¥0.01，与 payment.py 目录、
    会员套餐 period_points 配套自洽）；换算公式与 min/max 兜底契约口径不变。
    契约 §3.2 文中的 50/200 为算式示例，不构成价目数值锁定。
  * 套餐定义不另建表，plans() 为纯函数返回模块级种子，并把同样的种子灌入
    billing_subscription 的 template 保留行，满足「灌入默认套餐种子」。
"""

import contextlib
import json
import os
import sqlite3
import uuid
import warnings
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# 常量 / 单一真值源
# ---------------------------------------------------------------------------

DEFAULT_MODEL = "deepseek-chat"

# 价目（v4.72 会员积分制定价）：DeepSeek 成本 ¥2/¥8 每百万 token，按 20 倍加价。
# 锚定 1 积分 = ¥0.01；单次典型问答(500入+1500出)≈26 积分 ≈ ¥0.26，月卡 2900 分 ≈ 110 次。
_DEFAULT_PRICE = {
    "p_in": 4,
    "p_out": 16,
    "min_charge": 1,
    "max_charge": 200,
    "unit": "points/1k",
}
# price_of() 是纯函数（不接收 conn）：价目从模块级常量取，未知模型回退默认价目，
# 绝不因为模型名不匹配而拦截（「该放行的被拦更危险」）。
_MODEL_PRICES = {"deepseek-chat": dict(_DEFAULT_PRICE)}


def register_model_price(model, *, p_in, p_out, min_charge=1, max_charge=200, unit="points/1k"):
    """显式登记一个模型的价目（护栏 #2 · 架构 27）。

    新增 / 更换 LLM 模型时**必须**调用本函数登记价目，而不是依赖 price_of 的
    静默回退——否则会出现「usage_log 记了新模型名、却按 deepseek-chat 默认价计费」
    的错价。返回登记后的价目 dict。"""
    if not model:
        raise ValueError("register_model_price: model 不能为空")
    if not (isinstance(p_in, int) and isinstance(p_out, int)):
        raise ValueError("register_model_price: p_in/p_out 必须为整数")
    _MODEL_PRICES[str(model)] = {
        "p_in": int(p_in), "p_out": int(p_out),
        "min_charge": int(min_charge), "max_charge": int(max_charge), "unit": unit,
    }
    return dict(_MODEL_PRICES[str(model)])


def is_model_priced(model) -> bool:
    """模型是否已登记价目（启动校验 / 结算回落判断用）。"""
    return str(model) in _MODEL_PRICES


def assert_models_priced(model_list):
    """启动 fail-fast（护栏 #2）：model_list 中任一模型未登记价目则抛 ValueError。

    用来锁死「改了 LLM_MODEL 却忘了登记价目」这个根因——部署时改模型名就会在
    启动阶段直接报错，而不是上线后静默错价。"""
    missing = [str(m) for m in model_list if str(m) not in _MODEL_PRICES]
    if missing:
        raise ValueError(
            "计费价目未覆盖以下模型（请先 register_model_price 或修正 LLM_MODEL）："
            + ", ".join(missing))

def _resolve_free_total() -> int:
    """免费赠送积分的唯一解析入口（单一真值源）。

    默认 20（v4.28 商务口径，标注「建议，待商务拍板」，本轮不擅自改）。
    v4.29 全能力接入后一次调用约扣 5~10 分，20 分只够 2~4 次；试用款可用
    BILLING_FREE_POINTS 环境变量调到体验够用的值，仅影响本机初始额度，
    不代表定价，也不改动价目 / 套餐 / 换算公式。
    """
    raw = os.environ.get("BILLING_FREE_POINTS", "").strip()
    if raw:
        try:
            n = int(raw)
            if 0 <= n <= 1000000:
                return n
        except ValueError:
            pass
    return 20


_FREE_TOTAL = _resolve_free_total()
_POINTS_BALANCE = 10000
_ORG_POOL_POINTS = 1000000

_PLATFORM = "__platform__"      # 平台级种子行 tenant_id
_ORG_POOL = "__org_pool__"      # 机构池账户保留 user_id
_PLAN_USER = "__plan__"         # 套餐模板行保留 user_id
_VALID_CHANNELS = {"personal", "grant", "member"}

# 默认套餐种子（建议值，待商务拍板；契约未规定数值）。
_PLANS = [
    {"plan_code": "free", "channel": "personal", "title": "免费档",
     "price_fen": 0, "period": "day", "period_points": 0,
     "free_daily_points": 20, "bonus_points": 10000, "bonus_ttl_days": 14,
     "rollover": 0, "features": ["ai_chat"], "status": "active",
     "note": "默认档；额度为演示初值"},
    {"plan_code": "member_7day", "channel": "member", "title": "会员7日卡",
     "price_fen": 690, "period": "week", "period_points": 690,
     "free_daily_points": 0, "bonus_points": 0, "bonus_ttl_days": 0,
     "rollover": 0, "features": ["ai_chat", "export", "download", "cross_term", "template", "mock_exam"],
     "status": "active", "note": "¥6.9/7日（体验档）"},
    {"plan_code": "member_monthly", "channel": "member", "title": "会员月付",
     "price_fen": 2900, "period": "month", "period_points": 2900,
     "free_daily_points": 0, "bonus_points": 0, "bonus_ttl_days": 0,
     "rollover": 0, "features": ["ai_chat", "export", "download", "cross_term", "template", "mock_exam"],
     "status": "active", "note": "¥29/月"},
    {"plan_code": "member_yearly", "channel": "member", "title": "会员年付",
     "price_fen": 29900, "period": "year", "period_points": 34800,
     "free_daily_points": 0, "bonus_points": 0, "bonus_ttl_days": 0,
     "rollover": 0, "features": ["ai_chat", "export", "download", "cross_term", "template", "mock_exam"],
     "status": "active", "note": "¥299/年（足12月量，8.6折）"},
    {"plan_code": "org_seat", "channel": "grant", "title": "机构席位",
     "price_fen": 2000, "period": "month", "period_points": 2000,
     "free_daily_points": 0, "bonus_points": 0, "bonus_ttl_days": 0,
     "rollover": 0, "features": ["ai_chat", "export"], "status": "active",
     "note": "¥20/席位/月（建议值）"},
    {"plan_code": "trial_org", "channel": "grant", "title": "机构试用",
     "price_fen": 0, "period": "day", "period_points": 100,
     "free_daily_points": 0, "bonus_points": 0, "bonus_ttl_days": 0,
     "rollover": 0, "features": ["ai_chat"], "status": "active",
     "note": "0 元试用，记机构账"},
]

# ---------------------------------------------------------------------------
# BILLING_DDL：全部 CREATE TABLE IF NOT EXISTS，7 张表全部带 tenant_id
# ---------------------------------------------------------------------------

BILLING_DDL = """
-- ① 模型价目表（契约要求带 tenant_id；平台级种子用 tenant_id='__platform__'）
CREATE TABLE IF NOT EXISTS model_price (
  tenant_id      TEXT    NOT NULL,
  model          TEXT    NOT NULL,
  p_in           INTEGER NOT NULL,
  p_out          INTEGER NOT NULL,
  min_charge     INTEGER NOT NULL DEFAULT 1,
  max_charge     INTEGER NOT NULL,
  unit           TEXT    NOT NULL DEFAULT 'points/1k',
  effective_from TEXT    NOT NULL,
  status         TEXT    NOT NULL DEFAULT 'active',
  note           TEXT,
  PRIMARY KEY (tenant_id, model, effective_from)
);
-- ② 计费账户（免费额度 + 积分桶，余额唯一真值源；机构池用 user_id='__org_pool__'）
CREATE TABLE IF NOT EXISTS billing_account (
  tenant_id          TEXT    NOT NULL,
  user_id            TEXT    NOT NULL,
  channel            TEXT    NOT NULL DEFAULT 'personal',
  plan               TEXT    NOT NULL DEFAULT 'free',
  free_left          INTEGER NOT NULL DEFAULT 0,
  free_total         INTEGER NOT NULL DEFAULT 0,
  points_balance     INTEGER NOT NULL DEFAULT 0,
  cycle_used_tokens  INTEGER NOT NULL DEFAULT 0,
  cycle_used_points  INTEGER NOT NULL DEFAULT 0,
  current_period     TEXT,
  created_at         TEXT    NOT NULL,
  updated_at         TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, user_id)
);
-- ③ 订阅实例 / 套餐模板（status: active|expired|downgraded|cancelled|template）
CREATE TABLE IF NOT EXISTS billing_subscription (
  tenant_id       TEXT    NOT NULL,
  sub_id          TEXT    NOT NULL,
  user_id         TEXT    NOT NULL,
  plan_code       TEXT    NOT NULL,
  channel         TEXT    NOT NULL,
  status          TEXT    NOT NULL,
  start_at        TEXT    NOT NULL,
  end_at          TEXT,
  current_period  TEXT,
  opened_by       TEXT,
  order_id        TEXT,
  mock            INTEGER NOT NULL DEFAULT 0,
  remark          TEXT,
  created_at      TEXT    NOT NULL,
  updated_at      TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, sub_id)
);
-- ④ 原子预扣 hold（held|settled|compensated）
CREATE TABLE IF NOT EXISTS billing_hold (
  tenant_id        TEXT    NOT NULL,
  hold_id          TEXT    NOT NULL,
  user_id          TEXT    NOT NULL,
  target_user      TEXT    NOT NULL,
  idempotency_key  TEXT    NOT NULL,
  channel          TEXT    NOT NULL,
  model            TEXT    NOT NULL,
  est_tokens       INTEGER NOT NULL DEFAULT 0,
  reserved_free    INTEGER NOT NULL DEFAULT 0,
  reserved_points  INTEGER NOT NULL DEFAULT 0,
  free_before      INTEGER NOT NULL DEFAULT 0,
  points_before    INTEGER NOT NULL DEFAULT 0,
  status           TEXT    NOT NULL DEFAULT 'held',
  reason           TEXT,
  created_at       TEXT    NOT NULL,
  updated_at       TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, hold_id)
);
-- ⑤ 幂等唯一键（复合主键：跨租户同字面 key 不互相污染）
CREATE TABLE IF NOT EXISTS billing_idempotency (
  tenant_id        TEXT    NOT NULL,
  idempotency_key  TEXT    NOT NULL,
  user_id          TEXT    NOT NULL,
  hold_id          TEXT,
  status           TEXT    NOT NULL,
  result_json      TEXT,
  created_at       TEXT    NOT NULL,
  updated_at       TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, idempotency_key)
);
-- ⑥ 用量/扣减流水（每条可解释账单；同 key 同 event_type 只记 1 条）
CREATE TABLE IF NOT EXISTS usage_log (
  tenant_id          TEXT    NOT NULL,
  id                 TEXT    NOT NULL,
  user_id            TEXT    NOT NULL,
  created_at         TEXT    NOT NULL,
  event_type         TEXT    NOT NULL,
  model              TEXT    NOT NULL,
  prompt_tokens      INTEGER NOT NULL DEFAULT 0,
  completion_tokens  INTEGER NOT NULL DEFAULT 0,
  total_tokens       INTEGER NOT NULL DEFAULT 0,
  p_in               INTEGER NOT NULL DEFAULT 0,
  p_out              INTEGER NOT NULL DEFAULT 0,
  min_charge         INTEGER NOT NULL DEFAULT 0,
  max_charge         INTEGER NOT NULL DEFAULT 0,
  unit               TEXT,
  points             INTEGER NOT NULL DEFAULT 0,
  refunded_points    INTEGER NOT NULL DEFAULT 0,
  free_before        INTEGER NOT NULL DEFAULT 0,
  free_after         INTEGER NOT NULL DEFAULT 0,
  points_before      INTEGER NOT NULL DEFAULT 0,
  points_after       INTEGER NOT NULL DEFAULT 0,
  channel            TEXT    NOT NULL,
  idempotency_key    TEXT    NOT NULL,
  hold_id            TEXT,
  is_mock            INTEGER NOT NULL DEFAULT 0,
  status             TEXT    NOT NULL,
  note               TEXT,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, idempotency_key, event_type)
);
-- ⑦ 积分流水账（每次余额变动一条，可对账）
CREATE TABLE IF NOT EXISTS billing_point_ledger (
  tenant_id     TEXT    NOT NULL,
  id            TEXT    NOT NULL,
  user_id       TEXT    NOT NULL,
  created_at    TEXT    NOT NULL,
  event_type    TEXT    NOT NULL,
  delta_free    INTEGER NOT NULL DEFAULT 0,
  delta_points  INTEGER NOT NULL DEFAULT 0,
  free_after    INTEGER NOT NULL DEFAULT 0,
  points_after  INTEGER NOT NULL DEFAULT 0,
  ref_id        TEXT,
  note          TEXT,
  PRIMARY KEY (tenant_id, id)
);
-- ⑧ AI 请求号绑定（v4.75 GPT 阶段1·C1）：同一 client_request_id 首次出现时
-- 原子绑定能力、输入摘要与计费键。之后异文/换能力必须 409，不得再次调用模型、
-- 不得再建 hold 或产生第二条扣费。历史重复请求仍可安全重放。
CREATE TABLE IF NOT EXISTS ai_request_binding (
  tenant_id     TEXT    NOT NULL,
  user_id       TEXT    NOT NULL,
  crid          TEXT    NOT NULL,
  capability    TEXT    NOT NULL,
  input_hash    TEXT    NOT NULL,
  idem_key      TEXT    NOT NULL,
  created_at    TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, user_id, crid)
);
"""

# INSERT 语句模板（列与占位符数量固定，避免逐处手数出错）
_ACCT_COLS = ("tenant_id,user_id,channel,plan,free_left,free_total,points_balance,"
              "cycle_used_tokens,cycle_used_points,current_period,created_at,updated_at")
_ACCT_INS = "INSERT OR IGNORE INTO billing_account (" + _ACCT_COLS + ") VALUES (" + ",".join(["?"] * 12) + ")"

_SUB_COLS = ("tenant_id,sub_id,user_id,plan_code,channel,status,start_at,end_at,current_period,"
             "opened_by,order_id,mock,remark,created_at,updated_at")
_SUB_INS = "INSERT OR IGNORE INTO billing_subscription (" + _SUB_COLS + ") VALUES (" + ",".join(["?"] * 15) + ")"

_HOLD_COLS = ("tenant_id,hold_id,user_id,target_user,idempotency_key,channel,model,est_tokens,"
              "reserved_free,reserved_points,free_before,points_before,status,reason,created_at,updated_at")
_HOLD_INS = "INSERT INTO billing_hold (" + _HOLD_COLS + ") VALUES (" + ",".join(["?"] * 16) + ")"

_IDEM_COLS = "tenant_id,idempotency_key,user_id,hold_id,status,result_json,created_at,updated_at"
_IDEM_INS = "INSERT OR IGNORE INTO billing_idempotency (" + _IDEM_COLS + ") VALUES (" + ",".join(["?"] * 8) + ")"

_USAGE_COLS = ("tenant_id,id,user_id,created_at,event_type,model,prompt_tokens,completion_tokens,"
               "total_tokens,p_in,p_out,min_charge,max_charge,unit,points,refunded_points,"
               "free_before,free_after,points_before,points_after,channel,idempotency_key,hold_id,"
               "is_mock,status,note")
_USAGE_INS = "INSERT INTO usage_log (" + _USAGE_COLS + ") VALUES (" + ",".join(["?"] * 26) + ")"

_LEDGER_COLS = ("tenant_id,id,user_id,created_at,event_type,delta_free,delta_points,"
                "free_after,points_after,ref_id,note")
_LEDGER_INS = "INSERT INTO billing_point_ledger (" + _LEDGER_COLS + ") VALUES (" + ",".join(["?"] * 11) + ")"

_BIND_COLS = "tenant_id,user_id,crid,capability,input_hash,idem_key,created_at"
_BIND_INS = "INSERT OR IGNORE INTO ai_request_binding (" + _BIND_COLS + ") VALUES (" + ",".join(["?"] * 7) + ")"

_PRICE_COLS = ("tenant_id,model,p_in,p_out,min_charge,max_charge,unit,effective_from,status,note")
_PRICE_INS = "INSERT OR IGNORE INTO model_price (" + _PRICE_COLS + ") VALUES (" + ",".join(["?"] * 10) + ")"


# ---------------------------------------------------------------------------
# 内部工具（不对外）
# ---------------------------------------------------------------------------

def _now():
    return datetime.now().replace(microsecond=0).isoformat()


def _uid(prefix):
    return prefix + "_" + uuid.uuid4().hex


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _loads(text, default=None):
    if not text:
        return {} if default is None else default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return {} if default is None else default


def _as_dict(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    try:
        return dict(row)          # sqlite3.Row
    except (TypeError, ValueError):
        try:
            return {k: row[k] for k in row.keys()}
        except Exception:
            return None


def _one(conn, sql, params=()):
    return _as_dict(conn.execute(sql, params).fetchone())


def _all(conn, sql, params=()):
    return [_as_dict(r) for r in conn.execute(sql, params).fetchall()]


def _period_key(now, period):
    if period == "month":
        return now[:7]
    if period == "year":
        return now[:4]
    if period == "week":
        return now[:10]
    if period == "day":
        return now[:10]
    return "-"


def _period_end(now, period):
    try:
        dt = datetime.fromisoformat(now)
    except (ValueError, TypeError):
        dt = datetime.now()
    if period == "month":
        dt = dt + timedelta(days=30)
    elif period == "year":
        dt = dt + timedelta(days=365)
    elif period == "week":
        dt = dt + timedelta(days=7)
    elif period == "day":
        dt = dt + timedelta(days=1)
    else:
        dt = dt + timedelta(days=3650)
    return dt.replace(microsecond=0).isoformat()


def _usage_tokens(usage):
    """兼容 llm_gateway 的 {prompt_tokens,completion_tokens,total_tokens} 与
    方案 14 的 {in_tokens,out_tokens} / {in,out} 键名。"""
    if not isinstance(usage, dict):
        return 0, 0
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    if pt is None:
        pt = usage.get("in_tokens", usage.get("in", 0))
    if ct is None:
        ct = usage.get("out_tokens", usage.get("out", 0))
    pt = int(pt or 0)
    ct = int(ct or 0)
    if pt == 0 and ct == 0 and usage.get("total_tokens"):
        pt = int(usage["total_tokens"])
    return max(0, pt), max(0, ct)


def _plan(plan_code):
    for p in _PLANS:
        if p["plan_code"] == plan_code:
            return p
    return None


def _upsert_idem(conn, tenant_id, user_id, key, hold_id, status, result, now):
    conn.execute(_IDEM_INS, (tenant_id, key, user_id, hold_id, "pending", None, now, now))
    conn.execute(
        "UPDATE billing_idempotency SET status=?, result_json=?, hold_id=?, updated_at=? "
        "WHERE tenant_id=? AND idempotency_key=? AND user_id=?",
        (status, _json(result), hold_id, now, tenant_id, key, user_id))


def _idem_owner_ok(idem, ctx) -> bool:
    """v4.74（GPT 阶段1·C1）：幂等记录必须绑定发起用户，同租户也不能代读/代删。"""
    return idem is not None and str(idem["user_id"]) == str(ctx.get("user_id"))


def find_idem(conn, ctx, key):
    """只读查询幂等记录；供跨版本旧键冲突检测与计费链统一归属校验使用。"""
    return _one(conn, "SELECT * FROM billing_idempotency WHERE tenant_id=? AND idempotency_key=?",
                (ctx["tenant_id"], key))


def _hold_matches(hold, ctx, key) -> bool:
    """hold 必须同时匹配发起用户与幂等键，不能只靠 hold_id。"""
    if hold is None:
        return False
    return (str(hold["user_id"]) == str(ctx.get("user_id"))
            and str(hold["idempotency_key"] or "") == str(key or ""))


def bind_request(conn, ctx, *, crid, capability, input_hash, idem_key):
    """在调用方持有 DB_LOCK 时绑定请求；本函数负责结束本次事务。"""
    if getattr(conn, "_billing_untrusted", False):
        raise RuntimeError("billing connection is untrusted")

    def rollback_or_quarantine():
        try:
            conn.rollback()
        except BaseException:
            try:
                conn._billing_untrusted = True
            except (AttributeError, TypeError):
                # 原生 sqlite3.Connection 不能挂属性；关闭后所有调用方都无法复用。
                conn.close()
            raise

    try:
        t, u = ctx["tenant_id"], ctx["user_id"]
        crid, capability = str(crid), str(capability)
        input_hash, idem_key = str(input_hash), str(idem_key)
        conn.execute(_BIND_INS, (t, u, crid, capability, input_hash, idem_key, _now()))
        row = _one(conn,
                   "SELECT * FROM ai_request_binding WHERE tenant_id=? AND user_id=? AND crid=?",
                   (t, u, crid))
        if row is None:
            reason = "REQUEST_BINDING_STORE_FAILED"
        elif (str(row["capability"]), str(row["input_hash"]), str(row["idem_key"])) != (
                capability, input_hash, idem_key):
            reason = "REQUEST_BINDING_CONFLICT"
        else:
            result = {"ok": True, "bound": True, "idem_key": row["idem_key"]}
            conn.commit()
            return result
    except BaseException as original:
        try:
            rollback_or_quarantine()
        except BaseException as cleanup_error:
            raise original from cleanup_error
        raise

    # 放在 try 外：业务失败出口若回滚失败，不重复回滚，也不返回普通业务结果。
    rollback_or_quarantine()
    return {"ok": False, "reason": reason}

def _hold_idem_matches(idem, hold_id, ctx) -> bool:
    """幂等记录必须明确指向本次 hold：缺 hold 指向的历史异常行一律拒绝回放。"""
    if idem is None:
        return True      # 尚无幂等行时由 hold 自身配对校验负责
    if not _idem_owner_ok(idem, ctx):
        return False
    stored = idem.get("hold_id")
    return stored is not None and str(stored) == str(hold_id)


def _write_ledger(conn, tenant_id, user_id, now, event_type, delta_free, delta_points,
                  free_after, points_after, ref_id, note=""):
    conn.execute(_LEDGER_INS, (tenant_id, _uid("led"), user_id, now, event_type,
                               delta_free, delta_points, free_after, points_after, ref_id, note))


def _ensure_org_pool(conn, tenant_id, now):
    """机构池账户：channel=grant 时所有扣减只作用于此行，绝不碰个人积分桶。"""
    conn.execute(_ACCT_INS, (tenant_id, _ORG_POOL, "grant", "org_seat", 0, 0,
                             _ORG_POOL_POINTS, 0, 0, _period_key(now, "month"), now, now))


def _billing_target(conn, ctx):
    """返回 (待扣减账户 dict, target_user, channel)。
    channel 取自 ctx 对应账户的归属；grant → 操作机构池行 __org_pool__。
    不 commit，由调用方统一提交事务。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()
    personal = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    if personal is None:
        # 宽松初始化：账户不存在则补建，绝不因缺行拦截（「该放行的被拦更危险」）
        conn.execute(_ACCT_INS, (t, u, "personal", "free", _FREE_TOTAL, _FREE_TOTAL,
                                 _POINTS_BALANCE, 0, 0, _period_key(now, "day"), now, now))
        personal = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    channel = personal["channel"]
    if channel not in _VALID_CHANNELS:
        channel = "personal"
    target_user = _ORG_POOL if channel == "grant" else u
    if target_user == _ORG_POOL:
        _ensure_org_pool(conn, t, now)
    acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, target_user))
    return acct, target_user, channel


def _lazy_downgrade(conn, ctx, now):
    """惰性降级：active → expired → downgraded → free。
    到期的 active 订阅在 quota_view / precheck / subscribe 里被推进；
    不删除 usage_log / ledger / 已采纳资产，不回滚历史流水。
    不 commit，由调用方统一提交。返回是否发生了降级。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    rows = _all(
        conn,
        "SELECT * FROM billing_subscription WHERE tenant_id=? AND user_id=? "
        "AND status='active' AND end_at IS NOT NULL AND end_at<=?",
        (t, u, now))
    downgraded = False
    for r in rows:
        remark = r.get("remark") or ""
        # 两步留痕：active → expired → downgraded
        conn.execute(
            "UPDATE billing_subscription SET status='expired', remark=?, updated_at=? "
            "WHERE tenant_id=? AND sub_id=?",
            (remark + " | expired@" + now, now, t, r["sub_id"]))
        conn.execute(
            "UPDATE billing_subscription SET status='downgraded', remark=?, updated_at=? "
            "WHERE tenant_id=? AND sub_id=?",
            (remark + " | expired@" + now + " -> downgraded@" + now + " -> free", now, t, r["sub_id"]))
        # plan / channel 回落 free（free 是最终档位状态，不删任何资产/流水）
        conn.execute(
            "UPDATE billing_account SET plan='free', channel='personal', updated_at=? "
            "WHERE tenant_id=? AND user_id=?", (now, t, u))
        acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
        _write_ledger(conn, t, u, now, "downgrade", 0, 0,
                      int(acct["free_left"]) if acct else 0,
                      int(acct["points_balance"]) if acct else 0,
                      r["sub_id"], "active->expired->downgraded->free")
        downgraded = True
    return downgraded


# ---------------------------------------------------------------------------
# 公开符号（契约 §3.2 逐字对齐）
# ---------------------------------------------------------------------------

def ensure_tables(conn):
    """幂等建表 + 灌入默认价目与默认套餐种子。
    新库 / 已有旧库两条路径都安全：CREATE TABLE IF NOT EXISTS + INSERT OR IGNORE，
    不破坏已有数据；旧库若存在同名异构表导致灌种子失败，静默跳过（表结构不动）。"""
    conn.executescript(BILLING_DDL)   # 隐式提交；放在初始化阶段调用是安全的
    now = _now()
    try:
        p = _DEFAULT_PRICE
        conn.execute(_PRICE_INS, (_PLATFORM, DEFAULT_MODEL, p["p_in"], p["p_out"],
                                  p["min_charge"], p["max_charge"], p["unit"],
                                  "2026-01-01T00:00:00", "active", "契约§3.2 默认价目"))
        for pl in _PLANS:
            conn.execute(_SUB_INS, (
                _PLATFORM, "tpl_" + pl["plan_code"], _PLAN_USER, pl["plan_code"],
                pl["channel"], "template", "2026-01-01T00:00:00", None, None,
                "system", None, 0, _json(pl), now, now))
        conn.commit()
    except sqlite3.Error:
        # 旧库可能已有同名但缺列的 billing_* 表：不破坏它，回滚本次种子写入。
        conn.rollback()


def init_for_user(conn, user_id, tenant_id, channel, now=None):
    """初始化账户 + 默认 free 套餐订阅。幂等（INSERT OR IGNORE）。"""
    t = tenant_id
    u = user_id
    now = now or _now()
    ch = channel if channel in _VALID_CHANNELS else "personal"
    conn.execute(_ACCT_INS, (t, u, ch, "free", _FREE_TOTAL, _FREE_TOTAL,
                             _POINTS_BALANCE, 0, 0, _period_key(now, "day"), now, now))
    if ch == "grant":
        _ensure_org_pool(conn, t, now)
    # 默认 free 套餐种子：end_at=NULL，永不触发惰性降级
    conn.execute(_SUB_INS, (t, "sub_default_" + str(u), u, "free", ch, "active",
                            now, None, _period_key(now, "day"), "system", None, 0,
                            "默认 free 套餐种子", now, now))
    conn.commit()


def price_of(model, *, strict=False):
    """纯函数：返回当前价目 dict。价目只在模块级常量，业务无价目字面量散落。

    strict=True（启动校验用）：未登记价目的模型直接抛 ValueError，fail-fast，
      杜绝「换模型名后流水记了新名却按默认价错价」（护栏 #2 · 架构 27）。
    strict=False（运行时结算用）：未登记时回退默认价目但发 warnings，
      绝不静默错价——把隐患显形到日志，而不是悄悄按错价扣。"""
    p = _MODEL_PRICES.get(model)
    if p is None:
        if strict:
            raise ValueError("price_of(strict): 未登记价目的模型 %r；"
                             "请先 register_model_price 或修正 LLM_MODEL" % (model,))
        warnings.warn(
            "UNVERIFIED_MODEL_PRICE: 模型 %r 未登记价目，按默认价目计费（可能错价）；"
            "请在启动时 register_model_price" % (model,), stacklevel=3)
        p = _DEFAULT_PRICE
    return {
        "p_in": int(p["p_in"]),
        "p_out": int(p["p_out"]),
        "min_charge": int(p["min_charge"]),
        "max_charge": int(p["max_charge"]),
        "unit": p.get("unit", "points/1k"),
    }


def points_for(usage, model):
    """契约 §3.2 换算（整数运算、合并后一次性向上取整、不对分项取整）：
        raw_milli = in_tokens * p_in + out_tokens * p_out
        points    = min(max((raw_milli + 999) // 1000, min_charge), max_charge)
    """
    price = price_of(model)
    in_tokens, out_tokens = _usage_tokens(usage)
    raw_milli = in_tokens * price["p_in"] + out_tokens * price["p_out"]
    return min(max((raw_milli + 999) // 1000, price["min_charge"]), price["max_charge"])


def quota_view(conn, ctx):
    """额度 / 积分 / 套餐 / 本周期消耗视图；顺带做订阅到期惰性降级。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()
    downgraded = _lazy_downgrade(conn, ctx, now)
    acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    if acct is None:
        init_for_user(conn, u, t, "personal", now)
        acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    sub = _one(
        conn,
        "SELECT * FROM billing_subscription WHERE tenant_id=? AND user_id=? "
        "AND status!='template' ORDER BY created_at DESC LIMIT 1", (t, u))
    if downgraded:
        conn.commit()
    return {
        "plan": acct["plan"],
        "channel": acct["channel"],
        "free_left": int(acct["free_left"]),
        "free_total": int(acct["free_total"]),
        "points_balance": int(acct["points_balance"]),
        "cycle_used_tokens": int(acct["cycle_used_tokens"]),
        "cycle_used_points": int(acct["cycle_used_points"]),
        "subscription": sub,
        "price": price_of(DEFAULT_MODEL),
        "downgraded": downgraded,
        "tenant_id": t,
        "user_id": u,
    }


def precheck(conn, ctx, *, est_tokens, idempotency_key):
    """原子预扣建 hold：先扣免费额度，再扣积分；都不够返回 allowed=False / QUOTA_EXHAUSTED。
    幂等：同一 idempotency_key 已存在则直接短路回放，不二次预扣。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()
    _lazy_downgrade(conn, ctx, now)

    # 幂等短路（任何已存在的 key 都不再新建 hold、不再预扣）
    idem = find_idem(conn, ctx, idempotency_key)
    if idem is not None:
        if not _idem_owner_ok(idem, ctx):
            conn.commit()   # 持久化可能的惰性降级，但不触碰他人幂等记录
            return {"allowed": False, "reason": "IDEMPOTENCY_OWNER_MISMATCH",
                    "hold_id": None, "replay": False}
        # v4.76（GPT 复核 C1）：缺 hold 指向的异常幂等行不得回放任何正文。
        if not idem.get("hold_id"):
            conn.commit()
            return {"allowed": False, "reason": "IDEMPOTENCY_HOLD_MISSING",
                    "hold_id": None, "replay": False}
        paired_hold = _one(
            conn, "SELECT * FROM billing_hold WHERE tenant_id=? AND hold_id=?",
            (t, idem["hold_id"]))
        if not _hold_matches(paired_hold, ctx, idempotency_key):
            conn.commit()
            return {"allowed": False, "reason": "IDEMPOTENCY_HOLD_MISMATCH",
                    "hold_id": None, "replay": False}
        # compensated（LLM 失败已全额回补）：客户没拿到内容，重试是安全且应当的。
        # 旧实现无条件 replay——失败后的同一 key 请求永远拿回无 _ai_text 的补偿结果，
        # 上游恢复后也无法自愈（server 侧表现为 200 + 空 text，前端空白覆盖）。
        # 这里删掉幂等行放行重试（账务痕迹保留在 hold / usage_log / ledger 中）。
        if idem["status"] == "compensated":
            conn.execute(
                "DELETE FROM billing_idempotency WHERE tenant_id=? AND idempotency_key=?",
                (t, idempotency_key))
            conn.commit()
        else:
            conn.commit()   # 持久化可能的惰性降级
            # 仅 committed 才有可回放正文；pending 不能冒充成功结果。
            result = _loads(idem.get("result_json")) if idem["status"] == "committed" else None
            return {"allowed": True, "reason": "OK", "hold_id": idem.get("hold_id"),
                    "replay": True, "status": idem["status"], "result": result}

    acct, target_user, channel = _billing_target(conn, ctx)
    price = price_of(DEFAULT_MODEL)
    estimate = points_for({"prompt_tokens": int(est_tokens or 0), "completion_tokens": 0},
                          DEFAULT_MODEL)
    free_left = int(acct["free_left"])
    points_balance = int(acct["points_balance"])
    available = free_left + points_balance
    if available < price["min_charge"]:
        conn.commit()   # 持久化可能的惰性降级
        return {"allowed": False, "reason": "QUOTA_EXHAUSTED", "hold_id": None,
                "available": available, "required": price["min_charge"], "channel": channel}

    reserve = min(estimate, available)
    res_free = min(free_left, reserve)
    res_points = min(points_balance, reserve - res_free)

    # 原子预扣（rowcount==1 才算扣到；并发下被占用则零扣减返回额度不足）
    cur = conn.execute(
        "UPDATE billing_account SET free_left=free_left-?, points_balance=points_balance-?, "
        "updated_at=? WHERE tenant_id=? AND user_id=? AND free_left>=? AND points_balance>=?",
        (res_free, res_points, now, t, target_user, res_free, res_points))
    if cur.rowcount != 1:
        conn.commit()
        return {"allowed": False, "reason": "QUOTA_EXHAUSTED", "hold_id": None,
                "available": available, "channel": channel, "note": "并发下额度被占用，请重试"}

    hold_id = _uid("hold")
    new_free = free_left - res_free
    new_points = points_balance - res_points
    conn.execute(_HOLD_INS, (
        t, hold_id, u, target_user, idempotency_key, channel, DEFAULT_MODEL,
        int(est_tokens or 0), res_free, res_points, free_left, points_balance,
        "held", None, now, now))
    conn.execute(_IDEM_INS, (t, idempotency_key, u, hold_id, "pending", None, now, now))
    _write_ledger(conn, t, target_user, now, "precheck", -res_free, -res_points,
                  new_free, new_points, hold_id, "原子预扣")
    conn.commit()
    return {"allowed": True, "reason": "OK", "hold_id": hold_id, "replay": False,
            "estimate": estimate, "reserved_free": res_free, "reserved_points": res_points,
            "reserved": reserve, "available_before": available,
            "available_after": available - reserve, "channel": channel, "model": DEFAULT_MODEL}


def settle(conn, ctx, *, hold_id, usage, model, idempotency_key, success,
           extra_fields=None):
    """成功：按真实 usage 补扣/回补到精确积分，写 1 条 usage_log(charge)，hold→settled，idem→committed。
    失败(success=False)：全额回补（委托 _refund）。
    幂等：idem 已 committed 或 hold 已非 held，直接返回首次结果，不二次扣、不重复写流水。

    extra_fields（v4.35）：调用方可附带的不透明附加字段（如 AI 生成文本缓存键
    _ai_text），随结算结果一并写入幂等表，replay 时原样回传；billing 层只透传、
    不解释其内容——账务字段语义不受影响，既有断言零改动。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()

    # v4.75（GPT 复核 C1）：先校验当前 hold，再回放或变更账务。
    # 旧实现在 committed 分支直接回放，拿错 hold 也能取走正文；现在任何回放
    # 都必须先证明 hold 的租户、用户、key 与幂等行指向都一致。
    hold = _one(conn, "SELECT * FROM billing_hold WHERE tenant_id=? AND hold_id=?", (t, hold_id))
    if hold is None:
        return {"ok": False, "reason": "HOLD_NOT_FOUND", "replay": False, "status": "error"}
    if not _hold_matches(hold, ctx, idempotency_key):
        return {"ok": False, "reason": "HOLD_KEY_MISMATCH", "replay": False, "status": "error"}

    idem = find_idem(conn, ctx, idempotency_key)
    if idem is not None and not _idem_owner_ok(idem, ctx):
        return {"ok": False, "reason": "IDEMPOTENCY_OWNER_MISMATCH", "replay": False}
    if idem is not None and not _hold_idem_matches(idem, hold_id, ctx):
        return {"ok": False, "reason": "HOLD_IDEM_MISMATCH", "replay": False, "status": "error"}
    if idem is not None and idem["status"] == "committed":
        return dict(_loads(idem.get("result_json")), replay=True)

    if not success:
        return _refund(conn, ctx, hold_id, idempotency_key, "LLM_FAILED", "refund")

    if hold["status"] != "held":
        return dict(_loads(idem.get("result_json")) if idem else {},
                    replay=True, status=hold["status"])

    target_user = hold["target_user"]
    channel = hold["channel"]
    mdl = model or hold["model"] or DEFAULT_MODEL
    price = price_of(mdl)
    pt, ct = _usage_tokens(usage)
    precise = points_for(usage, mdl)
    reserved = int(hold["reserved_free"]) + int(hold["reserved_points"])
    delta = precise - reserved

    acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, target_user))
    cur_free = int(acct["free_left"])
    cur_points = int(acct["points_balance"])
    flag = None
    if delta > 0:
        # 真实产出超过预扣：补扣（先免费桶后积分桶；补不足标 under_charged，绝不拒绝已产出内容）
        got_free = min(cur_free, delta)
        got_points = min(cur_points, delta - got_free)
        got = got_free + got_points
        conn.execute(
            "UPDATE billing_account SET free_left=free_left-?, points_balance=points_balance-?, "
            "updated_at=? WHERE tenant_id=? AND user_id=?",
            (got_free, got_points, now, t, target_user))
        charged = reserved + got
        if got < delta:
            flag = "under_charged"
    elif delta < 0:
        # 真实产出小于预扣：逆序回补（先积分桶，后免费桶）
        back = -delta
        bp = min(back, int(hold["reserved_points"]))
        bf = min(back - bp, int(hold["reserved_free"]))
        rest = back - bp - bf
        conn.execute(
            "UPDATE billing_account SET points_balance=points_balance+?, free_left=free_left+?, "
            "updated_at=? WHERE tenant_id=? AND user_id=?",
            (bp + rest, bf, now, t, target_user))
        charged = precise
    else:
        charged = precise

    # 本周期消耗累计
    conn.execute(
        "UPDATE billing_account SET cycle_used_tokens=cycle_used_tokens+?, "
        "cycle_used_points=cycle_used_points+?, updated_at=? WHERE tenant_id=? AND user_id=?",
        (pt + ct, charged, now, t, target_user))
    after = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, target_user))
    free_after = int(after["free_left"])
    points_after = int(after["points_balance"])

    usage_id = _uid("usage")
    is_mock = 1 if ((isinstance(usage, dict) and usage.get("mock")) or ctx.get("mock")) else 0
    note = _json({"precise_points": precise, "reserved": reserved, "delta": delta,
                  "flag": flag, "model": mdl, "username": ctx.get("username")})
    conn.execute(_USAGE_INS, (
        t, usage_id, u, now, "charge", mdl, pt, ct, pt + ct,
        price["p_in"], price["p_out"], price["min_charge"], price["max_charge"], price["unit"],
        charged, max(0, -delta), int(hold["free_before"]), free_after,
        int(hold["points_before"]), points_after, channel, idempotency_key, hold_id,
        is_mock, "committed", note))
    _write_ledger(conn, t, target_user, now, "settle",
                  free_after - int(hold["free_before"]),
                  points_after - int(hold["points_before"]),
                  free_after, points_after, usage_id, "按真实 usage 结算")
    conn.execute("UPDATE billing_hold SET status='settled', updated_at=? WHERE tenant_id=? AND hold_id=?",
                 (now, t, hold_id))

    result = {"ok": True, "points": charged, "precise_points": precise, "reserved": reserved,
              "refunded_points": max(0, -delta), "delta": delta, "flag": flag,
              "usage_id": usage_id, "model": mdl, "channel": channel,
              "free_before": int(hold["free_before"]), "free_after": free_after,
              "points_before": int(hold["points_before"]), "points_after": points_after,
              "prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
              "is_mock": bool(is_mock), "status": "committed", "replay": False}
    if extra_fields:
        result.update(extra_fields)
    _upsert_idem(conn, t, u, idempotency_key, hold_id, "committed", result, now)
    conn.commit()
    return result


def _refund(conn, ctx, hold_id, idempotency_key, reason, event_type):
    """内部：失败/超时/补偿的全额回补。settle(success=False) 与 compensate() 共用。
    幂等：hold 已非 held 或 idem 已 committed 直接回放，不重复回补。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()

    hold = _one(conn, "SELECT * FROM billing_hold WHERE tenant_id=? AND hold_id=?", (t, hold_id))
    if hold is None:
        return {"ok": False, "reason": "HOLD_NOT_FOUND", "replay": False}
    key = idempotency_key or hold["idempotency_key"]
    if not _hold_matches(hold, ctx, key):
        return {"ok": False, "reason": "HOLD_KEY_MISMATCH", "replay": False}
    idem = find_idem(conn, ctx, key)
    if idem is not None and not _idem_owner_ok(idem, ctx):
        return {"ok": False, "reason": "IDEMPOTENCY_OWNER_MISMATCH", "replay": False}
    # v4.75（GPT 复核 C1）：传入的 hold 与幂等行指向必须一致。
    # 补偿重试会生成新 hold，旧 hold 迟到的退款/结算不得回读新结果或二次回补。
    if idem is not None and not _hold_idem_matches(idem, hold_id, ctx):
        return {"ok": False, "reason": "HOLD_IDEM_MISMATCH", "replay": False}
    if idem is not None and idem["status"] == "committed":
        return dict(_loads(idem.get("result_json")), replay=True)
    if hold["status"] != "held":
        return dict(_loads(idem.get("result_json")) if idem else {},
                    replay=True, status=hold["status"])

    target_user = hold["target_user"]
    channel = hold["channel"]
    rf = int(hold["reserved_free"])
    rp = int(hold["reserved_points"])
    acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, target_user))
    free_before = int(acct["free_left"])
    points_before = int(acct["points_balance"])
    conn.execute(
        "UPDATE billing_account SET free_left=free_left+?, points_balance=points_balance+?, "
        "updated_at=? WHERE tenant_id=? AND user_id=?", (rf, rp, now, t, target_user))
    after = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, target_user))
    free_after = int(after["free_left"])
    points_after = int(after["points_balance"])

    usage_id = _uid("usage")
    note = _json({"reason": reason, "event_type": event_type,
                  "reserved_free": rf, "reserved_points": rp, "username": ctx.get("username")})
    conn.execute(_USAGE_INS, (
        t, usage_id, u, now, event_type, hold["model"], 0, 0, 0,
        0, 0, 0, 0, None, 0, rf + rp, free_before, free_after,
        points_before, points_after, channel, key, hold_id, 0, "reverted", note))
    _write_ledger(conn, t, target_user, now, event_type, rf, rp,
                  free_after, points_after, usage_id, "全额回补")
    conn.execute(
        "UPDATE billing_hold SET status='compensated', reason=?, updated_at=? "
        "WHERE tenant_id=? AND hold_id=?", (reason, now, t, hold_id))

    result = {"ok": True, "points": 0, "refunded_points": rf + rp, "reason": reason,
              "event_type": event_type, "status": "compensated", "channel": channel,
              "usage_id": usage_id, "free_before": free_before, "free_after": free_after,
              "points_before": points_before, "points_after": points_after, "replay": False}
    _upsert_idem(conn, t, u, key, hold_id, "compensated", result, now)
    conn.commit()
    return result


def compensate(conn, ctx, *, hold_id, reason):
    """全额回补一个未结算的 hold（网关异常 / 超时 / 人工补偿）。"""
    return _refund(conn, ctx, hold_id, None, reason or "COMPENSATE", "compensate")


def usage_list(conn, ctx, limit=50):
    """流水（最近 limit 条）。跨租户/跨用户隔离：强制 tenant_id + user_id 过滤。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    try:
        lim = max(0, int(limit))
    except (TypeError, ValueError):
        lim = 50
    return _all(
        conn,
        "SELECT * FROM usage_log WHERE tenant_id=? AND user_id=? "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?", (t, u, lim))


def plans():
    """套餐定义（纯函数，深拷贝返回，防外部改动模块级种子）。"""
    return [json.loads(_json(p)) for p in _PLANS]


def subscribe(conn, ctx, plan_code, *, mock=True):
    """模拟开通订阅：显式留痕 mock、绝不产生任何真实支付语义（payment_called 恒 False）。
    到期由 _lazy_downgrade 惰性降级，不删除已采纳资产/流水。"""
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()
    pl = _plan(plan_code)
    if pl is None:
        return {"ok": False, "reason": "INVALID_PLAN", "plan_code": plan_code,
                "mock": bool(mock), "payment_called": False}

    _lazy_downgrade(conn, ctx, now)
    active = _one(
        conn,
        "SELECT * FROM billing_subscription WHERE tenant_id=? AND user_id=? "
        "AND status='active' AND plan_code!='free' AND end_at IS NOT NULL", (t, u))
    if active is not None:
        conn.commit()
        return {"ok": False, "reason": "SUB_ALREADY_ACTIVE", "sub_id": active["sub_id"],
                "mock": bool(mock), "payment_called": False}

    _billing_target(conn, ctx)   # 确保账户存在（不 commit）
    ch = pl["channel"] if pl["channel"] in _VALID_CHANNELS else "personal"
    credit_user = _ORG_POOL if ch == "grant" else u   # 机构套餐额度进机构池，不落个人桶
    if ch == "grant":
        _ensure_org_pool(conn, t, now)

    seq = _one(conn, "SELECT COUNT(*) AS c FROM billing_subscription "
                     "WHERE tenant_id=? AND opened_by='manual_billing'", (t,))
    n = (int(seq["c"]) if seq else 0) + 1
    order_id = "MB-" + now[:10].replace("-", "") + "-" + ("%03d" % (n % 1000))
    sub_id = _uid("sub")
    end_at = _period_end(now, pl["period"])
    period = _period_key(now, pl["period"])
    mock_flag = 1 if mock else 0
    remark = _json({"mock": bool(mock), "payment_called": False,
                    "opened_by": "manual_billing", "plan_code": plan_code,
                    "order_id": order_id, "price_fen": pl["price_fen"],
                    "hint": "一期模拟开通，未发生任何真实支付"})
    conn.execute(_SUB_INS, (t, sub_id, u, plan_code, ch, "active", now, end_at, period,
                            "manual_billing", order_id, mock_flag, remark, now, now))
    conn.execute(
        "UPDATE billing_account SET plan=?, channel=?, updated_at=? "
        "WHERE tenant_id=? AND user_id=?", (plan_code, ch, now, t, u))
    conn.execute(
        "UPDATE billing_account SET points_balance=points_balance+?, updated_at=? "
        "WHERE tenant_id=? AND user_id=?", (int(pl["period_points"]), now, t, credit_user))
    after = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, credit_user))
    _write_ledger(conn, t, credit_user, now, "subscribe", 0, int(pl["period_points"]),
                  int(after["free_left"]), int(after["points_balance"]), sub_id,
                  "mock=" + str(bool(mock)) + " payment_called=False")
    conn.commit()
    return {"ok": True, "sub_id": sub_id, "plan_code": plan_code, "status": "active",
            "channel": ch, "start_at": now, "end_at": end_at, "current_period": period,
            "price_fen": pl["price_fen"], "period_points": pl["period_points"],
            "order_id": order_id, "opened_by": "manual_billing",
            "mock": bool(mock), "mock_only": True, "payment_called": False,
            "hint": "一期模拟开通，未发生任何真实支付；生产接支付后由回调置 opened_by='payment_callback'"}


def grant_points(conn, ctx, *, points, order_no, idempotency_key):
    """支付履约：按订单发放（points<0 时为退款权益回收）积分，幂等、走账务流水。

    22 §5 要求「履约通过 billing.py 的账务函数入账，不得直接 UPDATE 余额」——
    本函数是 payment 层唯一的积分入账入口：
      * 幂等：billing_idempotency 复合主键 (tenant_id, idempotency_key) 已
        committed 则直接回放，不二次入账（同一订单积分只发一次的第二道保险）；
      * 余额变动写 billing_point_ledger（event_type=grant / clawback），可对账；
      * 宽松初始化：账户不存在则补建，绝不因缺行拦截。
    向后兼容：仅新增函数，不改任何既有函数签名、表结构与既有逻辑；
    既有 subscribe() mock 入口、precheck/settle/compensate 全部保持不变。
    """
    t = ctx["tenant_id"]
    u = ctx["user_id"]
    now = _now()
    try:
        p = int(points)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "INVALID_POINTS", "replay": False}
    key = str(idempotency_key or "")
    if not key:
        return {"ok": False, "reason": "MISSING_IDEMPOTENCY_KEY", "replay": False}

    idem = _one(conn, "SELECT * FROM billing_idempotency WHERE tenant_id=? AND idempotency_key=?",
                (t, key))
    if idem is not None and idem["status"] == "committed":
        return dict(_loads(idem.get("result_json")) or {}, replay=True, status="committed")

    acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    if acct is None:
        conn.execute(_ACCT_INS, (t, u, "personal", "free", _FREE_TOTAL, _FREE_TOTAL,
                                 0, 0, 0, _period_key(now, "day"), now, now))
        acct = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    points_before = int(acct["points_balance"])

    conn.execute(
        "UPDATE billing_account SET points_balance=points_balance+?, updated_at=? "
        "WHERE tenant_id=? AND user_id=?", (p, now, t, u))
    after = _one(conn, "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (t, u))
    points_after = int(after["points_balance"])
    free_after = int(after["free_left"])
    event = "grant" if p >= 0 else "clawback"
    _write_ledger(conn, t, u, now, event, 0, p, free_after, points_after,
                  str(order_no), "支付履约入账 order_no=%s" % str(order_no))

    result = {"ok": True, "points": p, "event": event, "order_no": str(order_no),
              "idempotency_key": key, "points_before": points_before,
              "points_after": points_after, "replay": False, "status": "committed"}
    _upsert_idem(conn, t, u, key, None, "committed", result, now)
    conn.commit()
    return result
