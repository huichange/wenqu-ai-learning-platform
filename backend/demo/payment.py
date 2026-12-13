# -*- coding: utf-8 -*-
"""payment.py — 本地可插拔支付层（mock 闭环 + v4.73 支付宝真实通道）。

实施依据（唯一）：architecture/22-支付通道成本对比与接入决策.md
  §4 边界 / §5 统一接口契约 / §6 七坑判据 / §8 验收；
  architecture/21-支付接入视频与截图学习笔记.md §5 八条硬规范。

硬约束（逐条对齐契约，不另发明一套）：
  * provider 由环境变量 PAY_PROVIDER 显式切换：mock（默认，零外网）/ alipay（真实）。
  * alipay 分支：电脑网站支付 alipay.trade.page.pay 下单跳转收银台；异步通知
    POST /api/pay/notify/alipay 匿名表单，RSA2（支付宝公钥）验签后才信；
    私钥只存服务端环境变量，绝不入前端 / 仓库 / 日志；cryptography 仅本分支懒加载。
  * mock 分支：纯 Python 3 标准库 + sqlite3，零第三方依赖、零外网请求。
  * 金额一律【整数分】(amount_fen)，禁浮点；价格只在服务端 CATALOG 常量，
    前端 body 传来的任何金额字段一律忽略；出网关时才换算成元字符串（整数运算）。
  * tenant_id 只由 server 层 _auth() 从验签 token 的 payload.tenant 解析后经 ctx 注入；
    本模块绝不从 body / query / header 读取 tenant_id。所有 SQL 带 tenant_id 过滤。
    （例外：alipay 匿名回调无会话，先 RSA2 验签、再用 out_trade_no 反查订单定租户。）
  * 状态机持久化在 pay_order，不用内存 Map；PAID 与 FULFILLED 是两个状态。
  * 履约只经 billing 账务函数入账（积分 grant / 订阅 subscribe），绝不直接 UPDATE 余额。
  * POST 处理函数签名 (self, body)：body 由 server._dispatch 读取一次并传入，
    本层绝不二次读取请求体（HTTP/1.1 keep-alive 下重复 read 会阻塞卡死）。

★ 契约口径的两处张力（按更具体的 §6 判据执行，见文末汇报）：
  1) confirm 的 action="pay"：§5 表格写「触发状态流转」，但 §6 坑4 / 21§5-4
     明确「同步回跳不得改写订单」「真实态只能由 notify 或查单占位推进」——
     故 mock 下 pay 仅留痕、订单保持 CREATED；cancel/timeout 才流转到 CLOSED。
  2) notify 的 total_amount：21§5-1 写「单位元、2 位小数」，与「金额一律整数分、
     禁浮点」存在单位张力。本轮 mock 通知约定 total_amount 为【整数分字符串】，
     _parse_amount_fen() 同时兼容「元.分」口径且全程整数运算；TODO(P2) 真实接入
     再按官方文档换算核对。字段名 total_amount 不变。
  3) 真实回调是匿名 POST，与「沿用 _auth()、tenant 只从 token 解析」冲突。
     本轮 mock 仍走 _auth；TODO(P2) 真实回调改为验签 + out_trade_no 反查租户。

★ v4.30 主 Agent 拍板（三条张力按上执行，另补闭环）：
  pay 仅留痕不改订单；新增 action=notify，由服务端内部生成可信模拟通知并复用
  notify() 全链路，前端零密钥零签名，避免「点了模拟支付订单永远停在 CREATED」。
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone

import billing   # 履约唯一账务入口：billing.grant_points

# ---------------------------------------------------------------------------
# 服务端单一真值源：商品目录 / provider / 运行时配置
#   （目录常量绝不下发到前端由前端定价；前端只传 sku + quantity）
# ---------------------------------------------------------------------------

CURRENCY = "CNY"
SCALE = 100                 # 1 元 = 100 分
# v4.73：provider 由环境变量显式切换。mock=本地模拟闭环（零外网）；
# alipay=真实支付宝（电脑网站支付 alipay.trade.page.pay + RSA2 异步验签回调）。
PROVIDER = (os.environ.get("PAY_PROVIDER", "mock").strip() or "mock")
MOCK_ONLY = PROVIDER == "mock"
PAYMENT_CALLED = PROVIDER == "alipay"

# v4.72 会员积分制定价（1 积分 = ¥0.01；DeepSeek 成本 20 倍加价）。
CATALOG = {
    # —— 积分加油包：会员积分不足时单独充，即时到账、不过期 ——
    "points_500": {
        "sku": "points_500", "name": "积分加油包·500", "kind": "points",
        "points": 500, "amount_fen": 500, "period_days": 0,
        "enabled": True, "notice": "¥5 = 500 积分",
    },
    # —— 会员订阅卡：开通即建订阅实例 + 解锁会员功能 + 入账整期积分 ——
    "sub_7day": {
        "sku": "sub_7day", "name": "会员7日卡", "kind": "subscription",
        "plan_code": "member_7day",
        "points": 690, "amount_fen": 690, "period_days": 7,
        "enabled": True, "notice": "¥6.9 体验档",
    },
    "sub_month": {
        "sku": "sub_month", "name": "会员月卡", "kind": "subscription",
        "plan_code": "member_monthly",
        "points": 2900, "amount_fen": 2900, "period_days": 30,
        "enabled": True, "notice": "¥29/月",
    },
    "sub_year": {
        "sku": "sub_year", "name": "会员年卡", "kind": "subscription",
        "plan_code": "member_yearly",
        "points": 34800, "amount_fen": 29900, "period_days": 365,
        "enabled": True, "notice": "¥299/年 足12月量·8.6折",
    },
}

# 服务端运行时配置。v4.73：从环境变量读取真实支付宝配置；密钥绝不入前端 / 仓库 / 日志。
# PAY_PROVIDER=mock 时以下 alipay 配置全部留空，真实分支不可达。
PAY_CONFIG = {
    "app_id": os.environ.get("ALIPAY_APP_ID", "").strip(),
    "seller_id": os.environ.get("ALIPAY_SELLER_ID", "").strip(),   # 可选核对项
    "gateway": os.environ.get("ALIPAY_GATEWAY", "").strip(),
    "notify_url": os.environ.get("ALIPAY_NOTIFY_URL", "").strip(),
    "return_url": os.environ.get("ALIPAY_RETURN_URL", "").strip(),
}
# RSA2 密钥（纯 base64 主体或完整 PEM 均可；环境变量单行存放，\n 转义会被还原）
_ALIPAY_PRIVATE_KEY = os.environ.get("ALIPAY_PRIVATE_KEY", "").replace("\\n", "\n").strip()
_ALIPAY_PUBLIC_KEY = os.environ.get("ALIPAY_PUBLIC_KEY", "").replace("\\n", "\n").strip()

# 仅用于本地模拟回签可复现，非真实密钥；真实 RSA2 验签见 _verify_sign 的 TODO(P2)。
_MOCK_SIGN_KEY = "mock-notify-sign-placeholder-v1"

# 只有这两个状态认付款成功；code=10000 / WAIT_BUYER_PAY / 未知一律不算。
SUCCESS_STATES = {"TRADE_SUCCESS", "TRADE_FINISHED"}
# 视为「已发生过真实收款」的状态（用于对账 paid_fen）。
PAID_STATES = ("PAID", "FULFILLED", "REFUNDING", "REFUNDED")
TERMINAL_STATES = ("FULFILLED", "REFUNDING", "REFUNDED")
ORDER_TTL_MINUTES = 15

# ---------------------------------------------------------------------------
# DDL：全部 CREATE TABLE IF NOT EXISTS，全部带 tenant_id，绝不用 DROP。
#   server.init_db() 的新库路径与旧库路径都会调用 ensure_tables(CONN)，
#   保证老库启动后不缺表（22 数据库硬规矩）。
# ---------------------------------------------------------------------------

PAY_DDL = """
CREATE TABLE IF NOT EXISTS pay_order (
  tenant_id         TEXT    NOT NULL,
  out_trade_no      TEXT    NOT NULL,
  user_id           TEXT    NOT NULL,
  sku               TEXT    NOT NULL,
  name              TEXT    NOT NULL,
  kind              TEXT    NOT NULL,
  points            INTEGER NOT NULL,
  amount_fen        INTEGER NOT NULL,
  quantity          INTEGER NOT NULL DEFAULT 1,
  period_days       INTEGER NOT NULL DEFAULT 0,
  status            TEXT    NOT NULL,
  provider          TEXT    NOT NULL DEFAULT 'mock',
  mock_only         INTEGER NOT NULL DEFAULT 1,
  payment_called    INTEGER NOT NULL DEFAULT 0,
  currency          TEXT    NOT NULL DEFAULT 'CNY',
  refunded_fen      INTEGER NOT NULL DEFAULT 0,
  refund_request_no TEXT,
  pay_before        TEXT,
  created_at        TEXT    NOT NULL,
  updated_at        TEXT    NOT NULL,
  paid_at           TEXT,
  fulfilled_at      TEXT,
  closed_at         TEXT,
  refunded_at       TEXT,
  note              TEXT,
  PRIMARY KEY (tenant_id, out_trade_no)
);
-- 通知去重：notify_id 幂等（同一租户内全局唯一）
CREATE TABLE IF NOT EXISTS pay_notify (
  tenant_id      TEXT    NOT NULL,
  notify_id      TEXT    NOT NULL,
  out_trade_no   TEXT    NOT NULL,
  trade_status   TEXT,
  total_amount   TEXT,
  sign           TEXT,
  result         TEXT    NOT NULL,
  detail         TEXT,
  created_at     TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, notify_id)
);
-- 补偿队列：履约失败 / 超时到账 / 查单占位 / 权益回收失败
CREATE TABLE IF NOT EXISTS pay_compensation (
  tenant_id      TEXT    NOT NULL,
  id             TEXT    NOT NULL,
  out_trade_no   TEXT    NOT NULL,
  reason         TEXT    NOT NULL,
  status         TEXT    NOT NULL DEFAULT 'pending',
  detail         TEXT,
  created_at     TEXT    NOT NULL,
  updated_at     TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, id)
);
-- 积分发放幂等：同一订单 grant 只发一次；clawback 只回收一次
CREATE TABLE IF NOT EXISTS point_grant (
  tenant_id        TEXT    NOT NULL,
  id               TEXT    NOT NULL,
  out_trade_no     TEXT    NOT NULL,
  user_id          TEXT    NOT NULL,
  idempotency_key  TEXT    NOT NULL,
  event_type       TEXT    NOT NULL,
  points           INTEGER NOT NULL,
  created_at       TEXT    NOT NULL,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, out_trade_no, event_type)
);
-- 订单事件轨迹（持久化，供 GET /api/pay/orders/<no> 的 events[]）
CREATE TABLE IF NOT EXISTS pay_event (
  tenant_id      TEXT    NOT NULL,
  id             TEXT    NOT NULL,
  out_trade_no   TEXT    NOT NULL,
  seq            INTEGER NOT NULL,
  event          TEXT    NOT NULL,
  at             TEXT    NOT NULL,
  detail         TEXT,
  PRIMARY KEY (tenant_id, id)
);
"""


def ensure_tables(conn):
    """幂等建表（CREATE TABLE IF NOT EXISTS），新库 / 旧库两条路径都安全。"""
    conn.executescript(PAY_DDL)   # 隐式提交；初始化阶段调用
    conn.commit()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _later(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()


def _uid(prefix):
    return prefix + "_" + secrets.token_hex(10)


def _new_trade_no():
    # out_trade_no：≤64 字符，仅字母数字下划线（21 §5-3）
    return "PAY" + datetime.now().strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(8)


def _as_dict(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    return dict(row)              # sqlite3.Row


def _one(conn, sql, params=()):
    return _as_dict(conn.execute(sql, params).fetchone())


def _all(conn, sql, params=()):
    return [_as_dict(r) for r in conn.execute(sql, params).fetchall()]


def _err(status, code, message):
    """错误响应沿用 {ok:false,error,message} / HttpError 口径（不带异常跨模块）。"""
    return status, {"ok": False, "error": code, "message": message,
                    "provider": PROVIDER, "mock_only": MOCK_ONLY,
                    "payment_called": PAYMENT_CALLED}


def _meta():
    return {"provider": PROVIDER, "mock_only": MOCK_ONLY,
            "payment_called": PAYMENT_CALLED}


def _public(order):
    """订单对外视图（契约 §5 字段为准，附 mock 元信息）。"""
    o = _as_dict(order) or {}
    return {
        "out_trade_no": o.get("out_trade_no"),
        "sku": o.get("sku"), "name": o.get("name"), "kind": o.get("kind"),
        "amount_fen": int(o.get("amount_fen") or 0),
        "points": int(o.get("points") or 0),
        "quantity": int(o.get("quantity") or 1),
        "period_days": int(o.get("period_days") or 0),
        "status": o.get("status"), "provider": o.get("provider", PROVIDER),
        "currency": o.get("currency", CURRENCY),
        "created_at": o.get("created_at"), "pay_before": o.get("pay_before"),
        "paid_at": o.get("paid_at"), "fulfilled_at": o.get("fulfilled_at"),
        "closed_at": o.get("closed_at"), "refunded_at": o.get("refunded_at"),
        "refunded_fen": int(o.get("refunded_fen") or 0),
        "mock_only": bool(o.get("mock_only", 1)),
        "payment_called": bool(o.get("payment_called", 0)),
        "notice": (CATALOG.get(o.get("sku")) or {}).get("notice", ""),
    }


def _events(conn, tenant_id, no):
    rows = _all(conn, "SELECT event,at,detail FROM pay_event "
                      "WHERE tenant_id=? AND out_trade_no=? ORDER BY seq, rowid",
                (tenant_id, no))
    return [{"event": r["event"], "at": r["at"], "detail": r["detail"] or ""} for r in rows]


def _event(conn, tenant_id, no, event, detail=""):
    row = _one(conn, "SELECT COALESCE(MAX(seq),0) AS m FROM pay_event "
                     "WHERE tenant_id=? AND out_trade_no=?", (tenant_id, no))
    seq = (int(row["m"]) if row else 0) + 1
    conn.execute(
        "INSERT INTO pay_event(tenant_id,id,out_trade_no,seq,event,at,detail) "
        "VALUES (?,?,?,?,?,?,?)",
        (tenant_id, _uid("evt"), no, seq, event, _now(), detail))


def _compensate(conn, tenant_id, no, reason, detail=""):
    """补偿队列去重：同订单同 reason 只留一条 pending。"""
    exists = _one(conn, "SELECT id FROM pay_compensation WHERE tenant_id=? "
                        "AND out_trade_no=? AND reason=? AND status='pending'",
                  (tenant_id, no, reason))
    if exists:
        return
    now = _now()
    conn.execute(
        "INSERT INTO pay_compensation(tenant_id,id,out_trade_no,reason,status,detail,created_at,updated_at) "
        "VALUES (?,?,?,?,'pending',?,?,?)",
        (tenant_id, _uid("cmp"), no, reason, detail, now, now))


def _query_placeholder(conn, tenant_id, no, why):
    """超时 / 未知状态必须走查单占位，绝不推断成功。

    # TODO(P2): 真实 provider 在此调用 alipay.trade.query 主动查单，以网关结果为准
    #           推进状态；查单前不得因同步回跳 / 超时 / 未知状态推断支付成功。
    """
    _event(conn, tenant_id, no, "QUERY_REQUIRED", why)
    _compensate(conn, tenant_id, no, "QUERY_REQUIRED", why)


def _parse_amount_fen(v):
    """把通知金额解析成整数分，禁浮点。

    本轮 mock 通知约定 total_amount 为整数分字符串（与 amount_fen 对齐）；
    兼容「元.分」口径（如 '5.00' → 500 分），全程整数运算。
    # TODO(P2): 真实 provider total_amount 为元/2位小数，按官方口径换算核对。
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return None                       # 禁浮点
    s = str(v if v is not None else "").strip()
    if not s:
        return None
    if "." in s:
        a, _, b = s.partition(".")
        if not a.isdigit() or not b.isdigit() or len(b) > 2:
            return None
        return int(a) * SCALE + int(b.ljust(2, "0"))
    return int(s) if s.isdigit() else None


def build_mock_sign(params):
    """本地模拟回签：对 sign 之外的字段按 key 排序拼接后做 HMAC-SHA256。

    仅供 mock 通知与单测使用；不是真实密钥算法。
    # TODO(P2): 真实 provider 用 RSA2 + 支付宝公钥验回签，验签前不丢/改字段。
    """
    base = "&".join("%s=%s" % (k, str(params[k])) for k in sorted(params) if k != "sign")
    return hmac.new(_MOCK_SIGN_KEY.encode("utf-8"), base.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _verify_sign(params):
    """验签占位（21 §5-2：先验签再信）。

    # TODO(P2): 真实 provider 用 RSA2 + 支付宝公钥验回签（验签前不丢/改字段），
    #   并按环境显式切换沙箱/生产配置；禁止 Mock 开关触达真实分支的验签旁路或固定成功。
    provider 恒为 mock，真实分支骨架本轮不可达；mock 分支也要求 sign 非空且匹配，
    绝不因为 mock 就固定成功 / 跳过后续字段核对。
    """
    if PROVIDER != "mock":
        return False   # 真实分支骨架：本轮不可达，P2 在此实现 RSA2 验签，绝不旁路
    sign = str(params.get("sign") or "")
    if not sign:
        return False
    return hmac.compare_digest(sign, build_mock_sign(params))


def _check_expected(params):
    """核对 app_id / seller_id 预期值——预期值取服务端配置 PAY_CONFIG，
    绝不拿客户端传值当真值（21 §5-2）。可选字段：带了就必须与配置一致。

    # TODO(P2): 真实 provider 还要核 sign_type / 网关 app_id / seller_id 等。
    """
    if "app_id" in params and str(params.get("app_id")) != PAY_CONFIG["app_id"]:
        return False
    if "seller_id" in params and str(params.get("seller_id")) != PAY_CONFIG["seller_id"]:
        return False
    return True


# ---------------------------------------------------------------------------
# v4.73 支付宝真实通道（PROVIDER=alipay 时启用）
#   · 下单：alipay.trade.page.pay，构造带 RSA2 签名的收银台 URL 交前端跳转
#   · 回调：POST /api/pay/notify/alipay 匿名表单，RSA2（支付宝公钥）验签后
#     走与 mock 完全相同的「核字段→幂等→状态流转→履约」链
#   · cryptography 仅在本分支被调用时才 import，mock 模式保持零第三方依赖
# ---------------------------------------------------------------------------

def _pem(label, body):
    body = (body or "").strip()
    if not body:
        return ""
    if "-----BEGIN" in body:
        return body
    return ("-----BEGIN %s-----\n" % label
            + "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
            + "\n-----END %s-----\n" % label)


def _alipay_keys():
    """懒加载 RSA2 密钥对；缺配置 / 缺库立即报错（alipay 分支不许静默降级）。"""
    if not _ALIPAY_PRIVATE_KEY or not _ALIPAY_PUBLIC_KEY:
        raise RuntimeError("ALIPAY_PRIVATE_KEY / ALIPAY_PUBLIC_KEY 未配置")
    from cryptography.hazmat.primitives import serialization
    priv = serialization.load_pem_private_key(
        _pem("PRIVATE KEY", _ALIPAY_PRIVATE_KEY).encode("utf-8"), password=None)
    pub = serialization.load_pem_public_key(
        _pem("PUBLIC KEY", _ALIPAY_PUBLIC_KEY).encode("utf-8"))
    return priv, pub


def _sign_content(params, exclude_sign_type=False):
    """支付宝待签名字符串：剔空值，按 key 排序 k=v 拼接。

    官方规则：【请求签名】只剔 sign（sign_type 必须参与签名）；
    【异步通知验签】同时剔 sign 与 sign_type。两处规则不同，勿混用。
    """
    skip = ("sign", "sign_type") if exclude_sign_type else ("sign",)
    return "&".join("%s=%s" % (k, params[k]) for k in sorted(params)
                    if k not in skip
                    and params[k] is not None and str(params[k]) != "")


def alipay_sign(params):
    """RSA2（SHA256withRSA）签名，返回 base64。sign_type 参与签名（官方规则）。"""
    import base64 as _b64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    priv, _ = _alipay_keys()
    sig = priv.sign(_sign_content(params).encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return _b64.b64encode(sig).decode("ascii")


def _alipay_verify(params):
    """用支付宝公钥验异步通知签名；通知验签需同时剔除 sign 与 sign_type。"""
    import base64 as _b64
    sign = str(params.get("sign") or "")
    if not sign:
        return False
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        _, pub = _alipay_keys()
        pub.verify(_b64.b64decode(sign),
                   _sign_content(params, exclude_sign_type=True).encode("utf-8"),
                   padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:
        return False


def _yuan(fen):
    """整数分 → 支付宝元字符串（'29.00'），全程整数运算，禁浮点。"""
    fen = int(fen)
    return "%d.%02d" % (fen // SCALE, fen % SCALE)


def page_pay_url(order):
    """电脑网站支付收银台 URL（GET 跳转，参数全签名）。金额取订单快照，不信前端。"""
    biz = json.dumps({
        "out_trade_no": order["out_trade_no"],
        "product_code": "FAST_INSTANT_TRADE_PAY",
        "total_amount": _yuan(order["amount_fen"]),
        "subject": order["name"],
    }, ensure_ascii=False, separators=(",", ":"))
    params = {
        "app_id": PAY_CONFIG["app_id"],
        "method": "alipay.trade.page.pay",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "biz_content": biz,
    }
    if PAY_CONFIG["notify_url"]:
        params["notify_url"] = PAY_CONFIG["notify_url"]
    if PAY_CONFIG["return_url"]:
        params["return_url"] = PAY_CONFIG["return_url"]
    params["sign"] = alipay_sign(params)
    qs = "&".join("%s=%s" % (k, urllib.parse.quote(str(params[k]), safe=""))
                  for k in params)
    return PAY_CONFIG["gateway"] + "?" + qs


def alipay_notify_anonymous(conn, params):
    """POST /api/pay/notify/alipay 入口：匿名表单，返回纯文本 success / fail。

    无会话 token：先验签，再用 out_trade_no 反查订单确定租户，
    之后复用 _notify_core 全链路（核字段/幂等/状态机/履约不变）。
    """
    params = dict(params or {})
    no = str(params.get("out_trade_no") or "")
    order = _one(conn, "SELECT * FROM pay_order WHERE out_trade_no=?", (no,)) if no else None
    tenant = order["tenant_id"] if order else "__unknown__"
    uid = order["user_id"] if order else "-"
    if not _alipay_verify(params):
        _event(conn, tenant, no or "-", "NOTIFY_REJECTED", "alipay RSA2 验签未通过")
        conn.commit()
        return "fail"
    if not order:
        return "fail"
    # 核字段预期值：app_id 必须匹配；seller_id 配了就必核
    if str(params.get("app_id") or "") != PAY_CONFIG["app_id"]:
        _event(conn, tenant, no, "NOTIFY_REJECTED", "app_id 与服务端配置不符")
        conn.commit()
        return "fail"
    if PAY_CONFIG["seller_id"] and str(params.get("seller_id") or "") != PAY_CONFIG["seller_id"]:
        _event(conn, tenant, no, "NOTIFY_REJECTED", "seller_id 与服务端配置不符")
        conn.commit()
        return "fail"
    api = PaymentAPI(conn, {"tenant_id": tenant, "user_id": uid}, "", {})
    return api._notify_core(params)


def return_page_html(query):
    """GET /api/pay/return —— 同步回跳落地页（同步参数不可信，状态以后端查单为准）。"""
    no = ""
    try:
        no = (query.get("out_trade_no") or [""])[0]
    except (AttributeError, IndexError, TypeError):
        no = ""
    safe_no = ("".join(c for c in no if c.isalnum() or c in "_-"))[:64]
    return ("<!DOCTYPE html><html lang=zh-CN><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>支付结果确认中</title></head><body style='font-family:system-ui;"
            "text-align:center;padding:64px 16px'>"
            "<h2>支付结果确认中…</h2>"
            "<p>订单号 %s 已收到支付宝回跳，实际到账以异步通知为准，请稍候在页面查看会员状态。</p>"
            "<p><a href='/'>返回首页</a></p>"
            "<script>setTimeout(function(){location.href='/?paid=%s'},2500)</script>"
            "</body></html>" % (safe_no or "(未知)", safe_no))


# ---------------------------------------------------------------------------
# PaymentAPI：一次请求的处理上下文。conn / ctx / path 由 server 注入。
#   POST 方法签名统一 (self, body)；body 已由 server 读取一次，本层绝不二次读取。
#   所有方法返回 (status, dict)，notify() 例外，返回纯文本 "success" / "fail"。
# ---------------------------------------------------------------------------

class PaymentAPI:
    def __init__(self, conn, ctx, path="", query=None):
        self.conn = conn
        self.ctx = ctx
        self.path = path or ""
        self.query = query or {}
        parts = self.path.strip("/").split("/")
        self.parts = parts
        self.order_no = (parts[3] if len(parts) >= 4
                         and parts[:3] == ["api", "pay", "orders"] else "")

    @property
    def t(self):
        # 租户唯一事实源：只取 _auth() 注入的 ctx，忽略 body/query/header 传值
        return self.ctx["tenant_id"]

    @property
    def u(self):
        return self.ctx["user_id"]

    def _order(self, no, *, scoped=True):
        if scoped:
            return _one(self.conn, "SELECT * FROM pay_order WHERE tenant_id=? "
                        "AND out_trade_no=? AND user_id=?", (self.t, no, self.u))
        return _one(self.conn, "SELECT * FROM pay_order WHERE tenant_id=? "
                    "AND out_trade_no=?", (self.t, no))

    def _view(self, no):
        order = self._order(no)
        if not order:
            return _err(404, "NOT_FOUND", "订单不存在")
        return 200, dict(_meta(), ok=True, order=_public(order),
                         events=_events(self.conn, self.t, no))

    # ------------------------------------------------------------------ GET
    def catalog(self):
        """GET /api/pay/catalog —— 服务端商品目录（价格只在服务端）。"""
        items = [dict(it) for it in CATALOG.values()]
        return 200, dict(_meta(), ok=True, currency=CURRENCY, scale=SCALE,
                         items=items, notice="体验定价占位，商业化前重定价（22 §1.4）")

    def order_detail(self):
        """GET /api/pay/orders/<no> —— 只能查本人本租户订单，附事件轨迹。"""
        if not self.order_no:
            return _err(404, "NOT_FOUND", "订单不存在")
        return self._view(self.order_no)

    def ledger(self):
        """GET /api/pay/ledger —— 订单 + 积分发放流水 + 对账结果。"""
        orders = _all(self.conn, "SELECT * FROM pay_order WHERE tenant_id=? AND user_id=? "
                      "ORDER BY created_at DESC, rowid DESC", (self.t, self.u))
        grants = _all(self.conn, "SELECT * FROM point_grant WHERE tenant_id=? AND user_id=? "
                      "ORDER BY created_at, rowid", (self.t, self.u))
        paid_fen = sum(int(o["amount_fen"]) - int(o["refunded_fen"] or 0)
                       for o in orders if o["status"] in PAID_STATES)
        granted_points = sum(int(g["points"]) for g in grants)
        mismatch = []
        for o in orders:
            if o["status"] not in PAID_STATES:
                continue
            gs = [g for g in grants if g["out_trade_no"] == o["out_trade_no"]
                  and g["event_type"] == "grant"]
            no = o["out_trade_no"]
            if o["status"] == "PAID" and not gs:
                mismatch.append({"out_trade_no": no, "reason": "FULFILL_PENDING"})
            elif len(gs) != 1:
                mismatch.append({"out_trade_no": no, "reason": "GRANT_COUNT_%d" % len(gs)})
            elif int(gs[0]["points"]) != int(o["points"]):
                mismatch.append({"out_trade_no": no, "reason": "POINTS_MISMATCH"})
        if paid_fen != granted_points:
            mismatch.append({"reason": "TOTAL_MISMATCH", "paid_fen": paid_fen,
                             "granted_points": granted_points})
        return 200, dict(_meta(), ok=True,
                         orders=[_public(o) for o in orders], point_grants=grants,
                         reconciliation={"paid_fen": paid_fen,
                                         "granted_points": granted_points,
                                         "mismatch": mismatch})

    # ----------------------------------------------------------------- POST
    def create_order(self, body):
        """POST /api/pay/orders —— body 只读 sku / quantity。

        ★ 前端传来的任何金额字段（amount / amount_fen / total_amount / price / total_fee ...）
          一律忽略，价格只从服务端 CATALOG 取（§6 坑1/坑2）。
        """
        b = dict(body or {})
        sku = str(b.get("sku") or "").strip()
        item = CATALOG.get(sku)
        if not item or not item["enabled"]:
            return _err(400, "INVALID_SKU", "未知或已下架的 sku")
        try:
            qty = int(b.get("quantity", 1))
        except (TypeError, ValueError):
            qty = 1
        if qty < 1 or qty > 99:
            return _err(400, "INVALID_QUANTITY", "quantity 需在 1–99 之间")
        amount_fen = int(item["amount_fen"]) * qty      # 服务端定价，整数分
        points = int(item["points"]) * qty

        # 重复下单幂等：同 sku+qty 且尚未超时的 CREATED 订单复用，不新建
        existing = _one(self.conn,
                        "SELECT * FROM pay_order WHERE tenant_id=? AND user_id=? AND sku=? "
                        "AND quantity=? AND status='CREATED' AND pay_before>? "
                        "ORDER BY created_at DESC LIMIT 1",
                        (self.t, self.u, sku, qty, _now()))
        if existing:
            resp = dict(_meta(), ok=True, order=_public(existing), replay=True)
            if PROVIDER == "alipay":
                resp["order"]["pay_url"] = page_pay_url(existing)
            return 200, resp

        no = _new_trade_no()
        now = _now()
        pay_before = _later(ORDER_TTL_MINUTES)
        self.conn.execute(
            "INSERT INTO pay_order(tenant_id,out_trade_no,user_id,sku,name,kind,points,"
            "amount_fen,quantity,period_days,status,provider,mock_only,payment_called,"
            "currency,refunded_fen,pay_before,created_at,updated_at,note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.t, no, self.u, sku, item["name"], item["kind"], points,
             amount_fen, qty, int(item["period_days"]), "CREATED", PROVIDER,
             1 if MOCK_ONLY else 0, 1 if PAYMENT_CALLED else 0, CURRENCY, 0,
             pay_before, now, now,
             json.dumps({"notice": item["notice"], "pricing": "体验定价占位"},
                        ensure_ascii=False)))
        _event(self.conn, self.t, no, "CREATED", "sku=%s amount_fen=%d" % (sku, amount_fen))
        self.conn.commit()
        order = self._order(no)
        resp = dict(_meta(), ok=True, order=_public(order))
        if PROVIDER == "alipay":
            resp["order"]["pay_url"] = page_pay_url(order)
        return 200, resp

    def confirm(self, body):
        """POST /api/pay/orders/<no>/confirm —— 仅 mock 可用。

        action=cancel/timeout：CREATED → CLOSED（超时附查单占位）。
        action=pay：同步回跳，【不改写订单】状态仍 CREATED，只留痕；
                    真实态只能由 notify/mock 或查单占位推进（§6 坑4）。
        action=notify：v4.30 主 Agent 拍板新增。服务端内部构造可信模拟通知
                    （签名只在服务端生成，前端零密钥），复用 notify() 全链路，
                    使 UI 可演示 CREATED → PAID → FULFILLED 两段式闭环。
        """
        if PROVIDER != "mock":
            return _err(403, "MOCK_ONLY", "confirm 仅在 mock provider 可用")
        no = self.order_no
        order = self._order(no)
        if not order:
            return _err(404, "NOT_FOUND", "订单不存在")
        action = str((body or {}).get("action") or "").strip()
        if action == "pay":
            _event(self.conn, self.t, no, "CONFIRM_PAY",
                   "同步回跳：不改写订单，等待 notify/mock 或查单")
            self.conn.commit()
            return self._view(no)
        if action == "notify":
            # v4.30 主 Agent 拍板：前端零密钥零签名，由服务端内部构造一条模拟异步通知，
            # 走与 POST /api/pay/notify/mock 完全相同的「验签→核字段→幂等→状态流转→履约」链。
            # 同步回跳仍不改写订单：推进状态的是服务端可信通知事件，不是前端回跳参数
            # （22 §6 坑4）。这样 UI 能完整演示 CREATED → PAID → FULFILLED 两段式闭环。
            if order["status"] not in ("CREATED", "PAID"):
                return _err(409, "ORDER_STATE",
                            "订单状态 %s 不可再模拟通知" % order["status"])
            params = {
                "out_trade_no": no,
                "notify_id": "mock-notify-" + secrets.token_hex(12),
                "trade_status": "TRADE_SUCCESS",
                "total_amount": str(int(order["amount_fen"])),
                "app_id": PAY_CONFIG["app_id"],
                "seller_id": PAY_CONFIG["seller_id"],
            }
            params["sign"] = build_mock_sign(params)
            if self.notify(params) != "success":
                return _err(409, "NOTIFY_REJECTED",
                            "模拟异步通知未通过校验，订单状态未变更")
            return self._view(no)
        if action in ("cancel", "timeout"):
            if order["status"] != "CREATED":
                return _err(409, "ORDER_STATE",
                            "订单状态 %s 不可取消/超时" % order["status"])
            now = _now()
            self.conn.execute(
                "UPDATE pay_order SET status='CLOSED', closed_at=?, updated_at=? "
                "WHERE tenant_id=? AND out_trade_no=? AND status='CREATED'",
                (now, now, self.t, no))
            _event(self.conn, self.t, no, "CLOSED", "action=" + action)
            if action == "timeout":
                _query_placeholder(self.conn, self.t, no, "超时关闭，需主动查单确认")
            self.conn.commit()
            return self._view(no)
        return _err(400, "BAD_ACTION", "action 需为 pay|notify|cancel|timeout")

    def notify(self, body):
        """POST /api/pay/notify/mock —— 返回纯文本 success / fail（非 JSON）。

        流程（21 §5 / 22 §5）：验签占位 → 核字段预期值 → 幂等 → 状态流转 → 履约。
        ★ body 已由 server 读取一次并传入，本方法绝不二次读取请求体。
        ★ 所有 SQL 带 tenant_id=?；订单按 tenant + out_trade_no 反查，
          跨租户的同号订单查不到 → fail。
        # TODO(P2): 真实回调为匿名 POST（无会话 token），靠验签 + out_trade_no 反查租户；
        #   本轮 mock 仍沿用 _auth，tenant_id 只来自验签 token 的 payload.tenant。
        """
        params = dict(body or {})
        # ① 验签占位
        if not _verify_sign(params):
            _event(self.conn, self.t, str(params.get("out_trade_no") or "-"),
                   "NOTIFY_REJECTED", "验签未通过")
            self.conn.commit()
            return "fail"
        # ② 核字段预期值（app_id / seller_id 预期取服务端配置，绝不拿客户端传值当真值）
        if not _check_expected(params):
            _event(self.conn, self.t, str(params.get("out_trade_no") or "-"),
                   "NOTIFY_REJECTED", "app_id/seller_id 与服务端配置不符")
            self.conn.commit()
            return "fail"
        return self._notify_core(params)

    def _notify_core(self, params):
        """验签之后的公共链：核字段预期值 → 幂等 → 核金额 → 状态流转 → 履约。

        mock notify 与 alipay 匿名回调（alipay_notify_anonymous）共用；
        调用方必须先完成各自通道的验签与 app_id/seller_id 核对。
        """
        no = str(params.get("out_trade_no") or "")
        notify_id = str(params.get("notify_id") or "")
        if not no or not notify_id:
            return "fail"
        # ③ 幂等：notify_id 全局去重（重复通知已接收，不重复处理、不重复履约）
        dup = _one(self.conn, "SELECT * FROM pay_notify WHERE tenant_id=? AND notify_id=?",
                   (self.t, notify_id))
        if dup:
            return "success"
        order = self._order(no, scoped=False)
        if not order:
            _event(self.conn, self.t, no, "NOTIFY_REJECTED", "订单不存在或跨租户")
            self.conn.commit()
            return "fail"
        # 金额核对：整数分，禁浮点；与订单预期不符必须拒
        amt = _parse_amount_fen(params.get("total_amount"))
        if amt is None or amt != int(order["amount_fen"]):
            _event(self.conn, self.t, no, "NOTIFY_REJECTED",
                   "通知金额与订单不符：total_amount=%r 期望 amount_fen=%d"
                   % (params.get("total_amount"), int(order["amount_fen"])))
            self.conn.commit()
            return "fail"
        # ④ 状态流转 + ⑤ 履约
        trade_status = str(params.get("trade_status") or "")
        try:
            detail = self._transition(order, trade_status)
        except Exception as exc:       # 不泄露堆栈到回调方
            _event(self.conn, self.t, no, "NOTIFY_REJECTED",
                   "内部异常 " + type(exc).__name__)
            _compensate(self.conn, self.t, no, "NOTIFY_EXCEPTION", type(exc).__name__)
            self.conn.commit()
            return "fail"
        self.conn.execute(
            "INSERT INTO pay_notify(tenant_id,notify_id,out_trade_no,trade_status,"
            "total_amount,sign,result,detail,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.t, notify_id, no, trade_status, str(params.get("total_amount") or ""),
             str(params.get("sign") or ""), "success", detail, _now()))
        self.conn.commit()
        return "success"

    def _transition(self, order, trade_status):
        """持久化状态机：CREATED→PAID→FULFILLED / CREATED→CLOSED / FULFILLED→REFUNDING→REFUNDED。"""
        no = order["out_trade_no"]
        st = order["status"]
        if trade_status in SUCCESS_STATES:
            if st == "CREATED":
                # 支付超时：pay_before 已过 → 查单占位，不推断成功、不改 PAID
                if order["pay_before"] and str(order["pay_before"]) < _now():
                    now = _now()
                    self.conn.execute(
                        "UPDATE pay_order SET status='CLOSED', closed_at=?, updated_at=? "
                        "WHERE tenant_id=? AND out_trade_no=? AND status='CREATED'",
                        (now, now, self.t, no))
                    _event(self.conn, self.t, no, "CLOSED", "支付超时，未确认收款")
                    _query_placeholder(self.conn, self.t, no, "超时到账，需主动查单")
                    return "timeout_closed"
                now = _now()
                self.conn.execute(
                    "UPDATE pay_order SET status='PAID', paid_at=?, updated_at=? "
                    "WHERE tenant_id=? AND out_trade_no=? AND status='CREATED'",
                    (now, now, self.t, no))
                _event(self.conn, self.t, no, "PAID", "可信通知 trade_status=" + trade_status)
                st = "PAID"
            elif st in TERMINAL_STATES:
                _event(self.conn, self.t, no, "NOTIFY_AFTER_TERMINAL",
                       "已终态 %s，忽略重复履约" % st)
                return "already_terminal"
            elif st == "CLOSED":
                # 取消/超时后才到账：不得凭通知复活订单、不得发权益，进补偿 + 查单
                _event(self.conn, self.t, no, "CONFLICT_CLOSED",
                       "已关闭订单收到成功通知，不推断成功")
                _compensate(self.conn, self.t, no, "PAID_AFTER_CLOSE", "关闭后到账")
                _query_placeholder(self.conn, self.t, no, "关闭后到账，需主动查单")
                return "paid_after_close"
            if st == "PAID":
                ok = self._fulfill(order)
                return "fulfilled" if ok else "fulfill_failed"
            return st
        # 只认 TRADE_SUCCESS / TRADE_FINISHED；code=10000 / WAIT_BUYER_PAY / 未知一律不认
        _event(self.conn, self.t, no, "QUERY_REQUIRED",
               "trade_status=%r 不认成功" % trade_status)
        _query_placeholder(self.conn, self.t, no,
                           "非成功/未知状态 trade_status=%r，需主动查单" % trade_status)
        return "query_required"

    def _fulfill(self, order):
        """履约：仅经 billing.grant_points 账务函数入账，绝不直接 UPDATE 余额。

        失败 → 订单停在 PAID、写补偿队列、积分未发、point_grant 无记录（§6 坑3）。
        """
        no = order["out_trade_no"]
        grant = _one(self.conn, "SELECT * FROM point_grant WHERE tenant_id=? "
                     "AND out_trade_no=? AND event_type='grant'", (self.t, no))
        if grant:
            # 已发放过：幂等收敛，不重复入账
            self.conn.execute(
                "UPDATE pay_order SET status='FULFILLED', fulfilled_at=?, updated_at=? "
                "WHERE tenant_id=? AND out_trade_no=? AND status='PAID'",
                (_now(), _now(), self.t, no))
            _event(self.conn, self.t, no, "FULFILLED", "幂等：积分此前已发放")
            return True
        try:
            if (order.get("kind") or "points") == "subscription":
                # 会员订阅：建订阅实例 + 解锁会员功能 + 入账整期积分（经 billing.subscribe）
                plan_code = (CATALOG.get(order.get("sku")) or {}).get("plan_code")
                if not plan_code:
                    r = {"ok": False, "reason": "MISSING_PLAN_CODE"}
                else:
                    r = billing.subscribe(self.conn, self.ctx, plan_code,
                                          mock=bool(order.get("mock_only", 1)))
            else:
                # 积分加油包：直接入账积分（经 billing.grant_points）
                r = billing.grant_points(self.conn, self.ctx, points=int(order["points"]),
                                         order_no=no, idempotency_key="pay_grant:" + no)
        except Exception as exc:
            r = {"ok": False, "reason": "GRANT_EXCEPTION", "detail": type(exc).__name__}
        if not r.get("ok"):
            _event(self.conn, self.t, no, "FULFILL_FAILED",
                   "履约失败 reason=%s，订单停在 PAID" % r.get("reason"))
            _compensate(self.conn, self.t, no, "FULFILL_FAILED",
                        "履约失败：%s" % r.get("reason"))
            return False
        try:
            self.conn.execute(
                "INSERT INTO point_grant(tenant_id,id,out_trade_no,user_id,idempotency_key,"
                "event_type,points,created_at) VALUES (?,?,?,?,?,'grant',?,?)",
                (self.t, _uid("pg"), no, self.u, "pay_grant:" + no,
                 int(order["points"]), _now()))
        except sqlite3.IntegrityError:
            pass   # 并发下已有 grant 记录，UNIQUE 保护「同一订单只发一次」
        self.conn.execute(
            "UPDATE pay_order SET status='FULFILLED', fulfilled_at=?, updated_at=? "
            "WHERE tenant_id=? AND out_trade_no=? AND status='PAID'",
            (_now(), _now(), self.t, no))
        if (order.get("kind") or "points") == "subscription":
            _event(self.conn, self.t, no, "FULFILLED",
                   "会员开通 %s（经 billing.subscribe）" % r.get("plan_code", ""))
        else:
            _event(self.conn, self.t, no, "FULFILLED",
                   "积分入账 %d（经 billing.grant_points）" % int(order["points"]))
        return True

    def refund(self, body):
        """POST /api/pay/refunds —— 退款 + 权益回收。

        out_request_no 幂等；累计退款不超实付（整单全额退一次）。
        权益回收同样经 billing.grant_points（负 points）入账，不直接 UPDATE 余额。
        """
        b = dict(body or {})
        no = str(b.get("out_trade_no") or "")
        out_request_no = str(b.get("out_request_no") or "").strip() or _uid("RF")
        order = self._order(no)
        if not order:
            return _err(404, "NOT_FOUND", "订单不存在")
        # v4.74（GPT 阶段1·C2）：只有明确标记为本机模拟的订单允许自动退款闭环。
        # 真实/未知渠道没有可核验的网关退款凭据时，禁止把本地回收积分当作资金已退。
        # 守卫放在幂等回放、状态变更与积分回收之前，避免历史可疑终态被再次回放。
        provider = str(order.get("provider") or "").strip().lower()
        # v4.75（GPT 复核 C2）：不得用 int() 判定——1.5/1.9 会被截断成 1，
        # 把异常渠道订单误当本机模拟订单放行。只认整数 1 或字面 "1"。
        raw_mock = order.get("mock_only")
        mock_only_ok = (
            raw_mock is True
            or (type(raw_mock) is int and raw_mock == 1)
            or (isinstance(raw_mock, str) and raw_mock.strip() == "1")
        )
        is_mock_order = provider == "mock" and mock_only_ok
        if not is_mock_order:
            _event(self.conn, self.t, no, "REFUND_BLOCKED",
                   "缺少可核验的渠道退款凭据，未变更权益")
            self.conn.commit()
            return _err(409, "REFUND_REQUIRES_GATEWAY_CONFIRMATION",
                        "暂时无法自动退款，请联系服务人员核对支付渠道状态")
        # out_request_no 幂等：相同请求号回放首次结果
        if order["refund_request_no"] and order["refund_request_no"] == out_request_no:
            return 200, dict(_meta(), ok=True, replay=True, order=_public(order),
                             refund={"out_trade_no": no, "out_request_no": out_request_no,
                                     "refunded_fen": int(order["refunded_fen"] or 0)})
        # 累计退款不超实付：非 FULFILLED / 已退满一律拒
        if order["status"] != "FULFILLED" or int(order["refunded_fen"] or 0) >= int(order["amount_fen"]):
            return _err(409, "REFUND_EXCEEDS_PAID",
                        "订单状态 %s 不可再退；累计退款不得超过实付 %d 分"
                        % (order["status"], int(order["amount_fen"])))
        now = _now()
        self.conn.execute(
            "UPDATE pay_order SET status='REFUNDING', updated_at=? "
            "WHERE tenant_id=? AND out_trade_no=? AND status='FULFILLED'",
            (now, self.t, no))
        _event(self.conn, self.t, no, "REFUNDING", "退款开始 out_request_no=" + out_request_no)

        grant = _one(self.conn, "SELECT * FROM point_grant WHERE tenant_id=? "
                     "AND out_trade_no=? AND event_type='grant'", (self.t, no))
        granted = int(grant["points"]) if grant else int(order["points"])
        try:
            r = billing.grant_points(self.conn, self.ctx, points=-granted, order_no=no,
                                     idempotency_key="pay_clawback:" + out_request_no)
            claw_ok = bool(r.get("ok")) or bool(r.get("replay"))
        except Exception as exc:
            r, claw_ok = {}, False
            _event(self.conn, self.t, no, "CLAWBACK_FAILED", type(exc).__name__)
        if not claw_ok:
            _compensate(self.conn, self.t, no, "CLAWBACK_FAILED", "权益回收失败，停在 REFUNDING")
            self.conn.commit()
            return _err(500, "CLAWBACK_FAILED", "权益回收失败，订单停在 REFUNDING 待补偿")
        try:
            self.conn.execute(
                "INSERT INTO point_grant(tenant_id,id,out_trade_no,user_id,idempotency_key,"
                "event_type,points,created_at) VALUES (?,?,?,?,?,'clawback',?,?)",
                (self.t, _uid("pg"), no, self.u, "pay_clawback:" + out_request_no,
                 -granted, _now()))
        except sqlite3.IntegrityError:
            pass
        self.conn.execute(
            "UPDATE pay_order SET status='REFUNDED', refunded_fen=?, refund_request_no=?, "
            "refunded_at=?, updated_at=? WHERE tenant_id=? AND out_trade_no=? AND status='REFUNDING'",
            (int(order["amount_fen"]), out_request_no, now, now, self.t, no))
        _event(self.conn, self.t, no, "REFUNDED",
               "权益回收 %d 积分，实退 %d 分" % (granted, int(order["amount_fen"])))
        self.conn.commit()
        return 200, dict(_meta(), ok=True, order=_public(self._order(no)),
                         refund={"out_trade_no": no, "out_request_no": out_request_no,
                                 "refunded_fen": int(order["amount_fen"]),
                                 "clawback_points": -granted})
