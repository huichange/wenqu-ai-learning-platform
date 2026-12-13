#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 学习平台 · 师生关联与教学闭环 · 零依赖演示后端

技术栈：Python 3 标准库（http.server + sqlite3 + json），不安装任何第三方包。
平台：Windows / macOS / Linux 均可直接运行。

★ 安全语义（对齐《软件架构方案 v1.5》§3 / §14.4）：
  1. 每个请求从 Authorization: Bearer <token>（或 X-Token）解析会话，
     由【自签名 token 的 payload.tenant】得到 tenant_id —— 这是租户的【唯一事实源】。
     （发布沙箱多副本 / 按请求冷启动时，进程内 auth_session 表不跨请求存活，
       故会话改为「自包含 payload + HMAC-SHA256」无状态 token；auth_session 表
       仅保留 schema 兼容，鉴权不再依赖它。）
  2. 请求体 / 查询串里传来的 tenant_id 一律【忽略】，绝不参与鉴权与过滤。
  3. 所有数据查询强制带 tenant_id（等价 PostgreSQL RLS）；个人数据再叠 user_id。
  4. 跨租户访问一律 403，并返回可解释 constraints[]（reason / action_hint 非空）。
  5. 日志脱敏：不打印 token 全文、不打印笔记正文、手机号/姓名掩码。

★ 并发一致性：ThreadingHTTPServer 多线程 + 单个 sqlite3 连接
  (check_same_thread=False) + 全局 RLock 串行化所有 DB 操作；
  写操作集中在 `with CONN:` 事务内，保证并发请求下状态一致。

★ 数据存放：backend/demo/demo.db（sqlite 文件）。本地（无 PORT 环境变量）每次
  启动重置为干净种子，服务停止后重启即重置（演示性质）。发布环境（注入 PORT）
  改为幂等初始化：仅首次建表灌种子，绝不删库，保证多副本 / 冷启动下写入可跨请求保留。

启动：python server.py --port 8899
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# v4.69（GPT F5·启动归属判定）：项目根指纹，随响应头 X-Trial-Project 下发，
# 供启动器判断占用端口是否本项目旧实例；只读不接管。
# 项目根 = BASE_DIR(backend/demo) 再向上两级，与 scripts/start_trial.py 的 ROOT 推导一致。
_PROJECT_FP = hashlib.sha256(os.path.normpath(os.path.dirname(os.path.dirname(BASE_DIR))).encode("utf-8")).hexdigest()[:12]
# 可用环境变量 DEMO_DB 覆盖数据文件路径：e2e 测试指向临时库即可重复运行且不污染开发库 demo.db
DB_PATH = os.environ.get("DEMO_DB", os.path.join(BASE_DIR, "demo.db"))
TRIAL_PASSWORD = "trial2026"
# v4.71.5：DEMO_SEED=0 时禁用演示数据种子（清空虚拟数据后保持空库，仅建表结构 + 计费框架默认价目/套餐）
DEMO_SEED = os.environ.get("DEMO_SEED", "1").strip() != "0"

# v4.28：LLM 网关与积分计费模块与 server.py 同目录。
# runpy.run_path（scripts/start_trial.py 一键启动）不会自动把脚本目录加进 sys.path，
# 故显式补一次，否则 `import llm_gateway` 会 ModuleNotFoundError。
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import llm_gateway
import billing
import ai_capabilities   # v4.29：AI 能力注册表（唯一提示词真值源）
import payment            # v4.30：本地可插拔支付层（mock 闭环），零外网请求
import importer           # v4.31：C 端多格式导入（architecture/23）
import study_reader        # 材料精读闭环（任务二）：/api/study/* 分析/归档/追问
import integration         # 跨软件接入层（architecture/26）：身份联邦 + Connector 适配器
import identity            # P0 身份与凭据层：口令安全 / 手机号身份主轴 / 机构成员关系
import assistant           # AI 助手：库内检索 → 声明式跳转动作 + 可选联网补充
import study_methods       # T12：解析方法规则库（角度/依据/要点汇记，fail-closed 判据）
import reading_vision      # T13：Gemini 图片处理提示词库（OCR/解题/批注三模式）
import reading_rules_seed  # 重点标注种子：运用场景/对象/规则/易错四类（幂等写入）
import video_gateway       # T10/T11：视频定位问答 + 全网补充 / 讲稿转文本入库
# 把本模块命名空间 dict 交给 importer / integration，运行时按需取 CONN / _ai_run /
# HttpError 等，兼容 __main__ / import server / runpy.run_path 三种启动方式，且无循环 import。
importer.bind_server(globals())
integration.bind_server(globals())

# ---------------------------------------------------------------------------
# 试用款身份矩阵：登录身份不同 → 首屏落地页 / 可见导航 / 可用功能链路都不同。
# 唯一事实源在服务端；前端只消费 capabilities，不自行推导权限（前端可否决但不授权）。
#   self       个人自学：自助注册，无机构、无老师、无班级，走「自学 → 沉淀 → AI 规划」
#   org_trial  机构试用：平台发放账号，管机构资料 + 发放老师/学生邀请码
#   teacher    机构老师：发重点 → 班级学情看板（脱敏），不进入学生学习链路
#   student    机构学生：收提醒 → 纳入学习计划，不能发重点 / 不看学情看板
# ---------------------------------------------------------------------------
ROLE_MATRIX = {
    "self": {
        "label": "个人自学", "account_source": "self_register", "landing": "L1",
        "tabs": ["learn", "sink", "course", "mine"],
        "features": ["抽题练习", "知识沉淀台", "AI 规划", "学习档案"],
        "hidden": ["机构课程包", "老师重点", "班级学情", "账号发放"],
        "apis": ["/api/bootstrap", "/api/materials", "/api/mine"],
        "home_title": "我的自学空间", "home_desc": "自己定目标、自己攒笔记、自己排计划",
    },
    "org_trial": {
        "label": "机构试用", "account_source": "platform_granted", "landing": "M1",
        "tabs": ["course", "mine"],
        "features": ["机构课程树", "机构资料", "发放老师/学生账号", "试用信息"],
        "hidden": ["抽题练习", "知识沉淀台", "老师发重点", "学生收件箱"],
        "apis": ["/api/bootstrap", "/api/materials", "/api/org/invites"],
        "home_title": "机构试用工作台", "home_desc": "先发账号，让老师和学生用自己的身份进来",
    },
    "teacher": {
        "label": "机构老师", "account_source": "platform_granted", "landing": "M1",
        "tabs": ["course", "mine"],
        "features": ["发教学重点", "班级学情看板", "机构资料", "学生名单（脱敏）"],
        "hidden": ["学生收件箱", "纳入学习计划", "账号发放"],
        "apis": ["/api/bootstrap", "/api/materials", "/api/teacher/instructions",
                 "/api/teacher/dashboard"],
        "home_title": "教学工作台", "home_desc": "发一条重点，按班级扇出给每个学生",
    },
    "student": {
        "label": "机构学员", "account_source": "platform_granted", "landing": "L1",
        "tabs": ["learn", "sink", "course", "mine"],
        "features": ["今日学习", "老师重点提醒", "纳入学习计划", "知识沉淀台"],
        "hidden": ["发教学重点", "班级学情看板", "账号发放", "机构策略配置"],
        "apis": ["/api/bootstrap", "/api/materials", "/api/student/inbox",
                 "/api/student/plan"],
        "home_title": "今天先学这个", "home_desc": "老师刚发的重点已进收件箱，逐条决定要不要纳入计划",
    },
}

# 接口级闸门：路径前缀 → 允许的角色。未列出的接口登录即可用。
ROLE_GATES = {
    "/api/teacher/": {"teacher"},
    "/api/student/": {"student"},
    "/api/org/": {"org_trial"},
}

# 机构发放码种子：格式 前缀-角色-批次，quota 为可注册人数。
INVITE_SEEDS = [
    ("QIHANG-TEACHER-2027", "t-qihang", "teacher", 20, "platform"),
    ("QIHANG-STUDENT-2027", "t-qihang", "student", 200, "platform"),
    ("WENDU-TEACHER-2027", "t-wendu", "teacher", 20, "platform"),
    ("WENDU-STUDENT-2027", "t-wendu", "student", 200, "platform"),
]
INVITE_TTL_DAYS = 30

# 来源 chip 四色（本轮硬口径 H7：机构资料砖红 / 老师辅导暗金 / 你的资料灰紫 / AI 生成灰蓝）
SRC_CHIPS = {
    "org":     {"label": "机构资料", "color": "#A24B2B"},
    "teacher": {"label": "老师辅导", "color": "#B8935A"},
    "mine":    {"label": "你的资料", "color": "#6B5B8A"},
    "ai":      {"label": "AI 生成", "color": "#4A6B8A"},
}
MAIN_ACCENT = "#A24B2B"

# 无状态会话签名密钥：发布沙箱多副本 / 按请求冷启动，进程内 auth_session 表无法跨请求存活，
# 故登录 token 改为「自包含 payload + HMAC-SHA256 签名」，校验只验签、不查会话表。
# payload 内含 tenant_id（租户唯一事实源）/ user_id / role / exp；请求体与查询串的 tenant_id 仍一律忽略。
#
# 密钥来源优先级（Gemini4 复核修复）：
#   1) 显式注入的 SESSION_SECRET（≥32 字节）——正式部署必须走这条，token 不可伪造；
#   2) 未提供时回退固定演示常量——发布沙箱多副本会给不同副本注入不同 JWT_SECRET，
#      环境变量不可靠，演示站需要一个跨副本一致的密钥。此常量【仅演示语义】，密钥公开、
#      token 可伪造，绝不可上生产；正式实现见 backend/nestjs 的 JWT_SECRET + KMS + 服务端会话。
# 同时把来源暴露到 /api/health.secret_source，便于线上审计「当前是否处于可伪造 token 的演示态」。
def _acquire_init_lock(path: str):
    """v4.75（GPT 复核·A）：跨进程初始化互斥，改由操作系统持有文件锁。

    旧实现用「文件存在 + 300 秒过期」判断，进程仍活着但初始化慢就会被误判过期，
    后来者删锁后两个进程同时建表；原持有者退出还会删掉后来者的锁。现在：
      - 锁文件只创建一次、永不按年龄删除；
      - Windows 用 msvcrt 字节范围锁，POSIX 用 flock；
      - 进程退出（含崩溃）时 OS 自动释放句柄锁，不会留下永久死锁。
    """
    lock_path = path + ".init.lock"
    # 只由创建者写入一个占位字节（msvcrt 需要锁范围存在）；之后谁都不再改写，
    # 避免并发进程写同一个文件互相 PermissionError。所有权由 OS 句柄锁表达。
    try:
        owner_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            os.write(owner_fd, b" ")
        finally:
            os.close(owner_fd)
    fd = os.open(lock_path, os.O_RDWR, 0o600)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        deadline = time.monotonic() + 60
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock_path, fd
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("数据库正在被另一进程初始化，请稍后重试：" + lock_path)
                time.sleep(0.05)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _release_init_lock(lock_path: str, fd: int) -> None:
    """只解锁并关闭句柄；绝不删除锁文件，避免删掉他人刚拿到的同名锁。"""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


_DEMO_SECRET = "study-app-demo-public-token-key-v1"
_env_secret = os.environ.get("SESSION_SECRET", "").strip()
# 已在代码/文档中公开的值永远不能当作部署密钥，即使长度达标。
_KNOWN_PUBLIC_SECRETS = {_DEMO_SECRET.lower()}  # 公开演示值不得作为部署密钥。


def _read_secret_file(path: str):
    """不存在时返回 None；权限或内容不可信时拒绝使用。"""
    if ".session_secret.tmp." in os.fsdecode(path):
        raise RuntimeError("拒绝使用临时会话密钥文件")
    try:
        fh = open(path, "rb")
    except FileNotFoundError:
        return None

    with fh:
        if os.name != "nt" and os.fstat(fh.fileno()).st_mode & 0o077:
            raise RuntimeError("会话密钥文件权限过宽，请设为仅所有者可读写")
        raw = fh.read()

    if not raw.isascii():
        raise RuntimeError("会话密钥文件内容无效")
    saved = raw.decode("ascii").strip()
    if len(saved) < 32 or saved.lower() in _KNOWN_PUBLIC_SECRETS:
        raise RuntimeError("会话密钥文件内容无效")
    return saved


# 仅供测试：临时文件已写满、fsync 并关闭，仍持有锁且尚未 replace。
_SECRET_PUBLISH_HOOK = None


def _session_secret_from_file(publish_hook=None) -> str:
    """在同一把跨进程锁下读取已有密钥，或原子发布新密钥。"""
    import tempfile

    path = DB_PATH + ".session_secret"
    lock_path, lock_fd = _acquire_init_lock(path)
    try:
        saved = _read_secret_file(path)
        if saved is not None:
            return saved

        candidate = secrets.token_urlsafe(48)
        fd, tmp_path = tempfile.mkstemp(
            prefix=os.path.basename(path) + ".tmp.",
            dir=os.path.dirname(os.path.abspath(path)),
        )
        try:
            try:
                remaining = memoryview(candidate.encode("ascii"))
                while remaining:
                    written = os.write(fd, remaining)
                    if written <= 0:
                        raise OSError("会话密钥文件写入未取得进展")
                    remaining = remaining[written:]
                os.fsync(fd)
            finally:
                os.close(fd)

            hook = publish_hook if publish_hook is not None else _SECRET_PUBLISH_HOOK
            if hook is not None:
                hook(tmp_path)
            os.replace(tmp_path, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_path)

        saved = _read_secret_file(path)
        if saved != candidate:
            raise RuntimeError("会话密钥发布后校验失败")
        return saved
    finally:
        _release_init_lock(lock_path, lock_fd)


import ipaddress


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # 未知主机名不通过 DNS 推断为本地地址；空串也不是回环监听。
        return False


def _effective_external(host: str, port: str) -> bool:
    return (
        bool(port.strip())
        or os.environ.get("DEMO_MODE") == "0"
        or not _is_loopback_host(host)
    )


_startup_port_env = os.environ.get("PORT", "").strip()
_default_bind_host = os.environ.get("HOST", "").strip() or (
    "0.0.0.0" if _startup_port_env else "127.0.0.1"
)
_startup_external = _effective_external(_default_bind_host, _startup_port_env)
_secret_required = "对外监听或非演示实例必须配置合规的 SESSION_SECRET（至少 32 字节且非公开值）"

if len(_env_secret.encode("utf-8")) >= 32 and _env_secret.lower() not in _KNOWN_PUBLIC_SECRETS:
    SESSION_SECRET = _env_secret
    SESSION_SECRET_SOURCE = "env"
elif _startup_external:
    raise SystemExit(_secret_required)
elif os.environ.get("TRIAL_PERSIST", "").strip():
    SESSION_SECRET = _session_secret_from_file()
    SESSION_SECRET_SOURCE = "local-persisted"
else:
    SESSION_SECRET = _DEMO_SECRET
    SESSION_SECRET_SOURCE = "demo-public-constant"

SESSION_TTL_SECONDS = 7 * 24 * 3600

_instance_lock_fd = None  # 成功后保留描述符，由操作系统在进程退出时释放锁。


def _acquire_instance_lock(db_path=None) -> None:
    """非阻塞地获取数据库实例锁；锁文件永久保留，不以文件是否存在判断占用。"""
    global _instance_lock_fd

    if _instance_lock_fd is not None:
        return

    lock_path = os.path.realpath(DB_PATH if db_path is None else db_path) + ".instance.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt

                # Windows 允许锁区间超出文件末尾，空锁文件也可锁定首字节。
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise SystemExit("数据库已被另一进程占用，无法重复启动：" + lock_path) from exc

        _instance_lock_fd = fd
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


DB_LOCK = threading.RLock()
# v4.74（GPT 阶段1·A）：同一路径的首次初始化串行化，避免双启动者都按「新库」处理。
INIT_LOCK = threading.RLock()
CONN: sqlite3.Connection | None = None
# 旧库判定只认这些不可再生的核心业务表；缺任一张都不得走重建出口。
CORE_TABLES = {"org", "app_user", "class", "enrollment", "course", "material", "question"}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _later(days: int = 7) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()


def _due(days: int = 2) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _pw(plain: str) -> str:
    """历史口令摘要（无盐 sha256），仅用于兼容读取旧库；新写入一律走 identity.hash_password。"""
    return identity.legacy_hash(plain)


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint_token(u: sqlite3.Row) -> str:
    """签发无状态会话 token：payload 自包含租户与用户，HMAC-SHA256 防篡改。"""
    payload = {
        "uid": u["id"], "tenant": u["tenant_id"], "role": u["role"],
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
        "nonce": secrets.token_hex(6),
    }
    body = _b64u(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = _b64u(hmac.new(SESSION_SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return body + "." + sig


def verify_token(token: str) -> dict | None:
    """验签 + 过期校验；失败返回 None。租户仍只从 token 解析，绝不读请求参数。"""
    try:
        body, sig = token.split(".", 1)
        expect = _b64u(hmac.new(SESSION_SECRET.encode("utf-8"), body.encode("ascii"),
                                hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expect):
            return None
        payload = json.loads(_b64u_dec(body).decode("utf-8"))
        if not isinstance(payload.get("exp"), int) or payload["exp"] < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _uid(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


def _idem(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _mask(name: str) -> str:
    """姓名脱敏：李同学 → 李*（§3.2）。"""
    return (name[:1] + "*") if name else "*"


def _log(action: str, ctx: dict | None = None, extra: str = "") -> None:
    """结构化日志，token 与笔记正文均不落盘；租户/用户只记标识。"""
    t = ctx["tenant_id"] if ctx else "-"
    u = ctx["username"] if ctx else "-"
    print(f"[demo] {_now()} tenant={t} user={u} action={action} {extra}", flush=True)


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# DDL（SQLite 版，语义对齐 architecture/02 §8 的 PostgreSQL DDL）
# ---------------------------------------------------------------------------

DDL = """
DROP TABLE IF EXISTS personal_card_history;
DROP TABLE IF EXISTS personal_card;
DROP TABLE IF EXISTS trial_invite;
DROP TABLE IF EXISTS account_profile;
DROP TABLE IF EXISTS org;
DROP TABLE IF EXISTS app_user;
DROP TABLE IF EXISTS auth_session;
DROP TABLE IF EXISTS class;
DROP TABLE IF EXISTS teacher_class;
DROP TABLE IF EXISTS enrollment;
DROP TABLE IF EXISTS grant_license;
DROP TABLE IF EXISTS course;
DROP TABLE IF EXISTS course_chapter;
DROP TABLE IF EXISTS knowledge_point;
DROP TABLE IF EXISTS material;
DROP TABLE IF EXISTS question;
DROP TABLE IF EXISTS teacher_note;
DROP TABLE IF EXISTS teacher_instruction;
DROP TABLE IF EXISTS instruction_delivery;
DROP TABLE IF EXISTS teacher_note_delivery;
DROP TABLE IF EXISTS notification;
DROP TABLE IF EXISTS daily_digest;
DROP TABLE IF EXISTS plan_suggestion;
DROP TABLE IF EXISTS plan_item;
DROP TABLE IF EXISTS study_plan;
DROP TABLE IF EXISTS plan_change_log;
DROP TABLE IF EXISTS learning_metric_daily;
DROP TABLE IF EXISTS user_preference;
DROP TABLE IF EXISTS org_policy;
DROP TABLE IF EXISTS platform_baseline;
DROP TABLE IF EXISTS effective_config;
DROP TABLE IF EXISTS private_note;
DROP TABLE IF EXISTS audit_log;

CREATE TABLE org (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL, brand_json TEXT NOT NULL);
CREATE TABLE app_user (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, username TEXT NOT NULL,
  password_hash TEXT NOT NULL, display_name TEXT NOT NULL, role TEXT NOT NULL,
  phone_masked TEXT, UNIQUE (tenant_id, username)
);
CREATE TABLE auth_session (
  token TEXT PRIMARY KEY, user_id TEXT NOT NULL, tenant_id TEXT NOT NULL, expire_at TEXT NOT NULL
);
CREATE TABLE class (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, org_id TEXT NOT NULL,
  name TEXT NOT NULL, term TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE teacher_class (
  tenant_id TEXT NOT NULL, class_id TEXT NOT NULL, teacher_id TEXT NOT NULL,
  scope TEXT NOT NULL, status TEXT NOT NULL,
  PRIMARY KEY (tenant_id, class_id, teacher_id)
);
CREATE TABLE enrollment (
  tenant_id TEXT NOT NULL, class_id TEXT NOT NULL, user_id TEXT NOT NULL,
  status TEXT NOT NULL, end_at TEXT,
  PRIMARY KEY (tenant_id, class_id, user_id)
);
CREATE TABLE grant_license (
  tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, status TEXT NOT NULL, end_at TEXT,
  PRIMARY KEY (tenant_id, user_id)
);
CREATE TABLE course (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, title TEXT NOT NULL,
  subject TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE course_chapter (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, course_id TEXT NOT NULL,
  title TEXT NOT NULL, order_no INTEGER NOT NULL
);
CREATE TABLE knowledge_point (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, course_id TEXT NOT NULL, name TEXT NOT NULL
);
CREATE TABLE material (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, course_id TEXT, chapter_id TEXT,
  kp_id TEXT, title TEXT NOT NULL, type TEXT NOT NULL, body TEXT NOT NULL,
  source_type TEXT NOT NULL DEFAULT 'org', status TEXT NOT NULL DEFAULT 'published'
);
CREATE TABLE question (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kp_id TEXT, stem TEXT NOT NULL,
  options_json TEXT NOT NULL, answer TEXT NOT NULL, analysis TEXT NOT NULL, difficulty TEXT
);
CREATE TABLE teacher_note (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, teacher_id TEXT NOT NULL,
  class_id TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
  status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, published_at TEXT
);
CREATE TABLE teacher_instruction (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, teacher_id TEXT NOT NULL,
  class_id TEXT NOT NULL, note_id TEXT, type TEXT NOT NULL, scope_type TEXT NOT NULL,
  scope_ref_id TEXT, priority TEXT NOT NULL, content TEXT NOT NULL,
  source_ref TEXT NOT NULL, source_chip TEXT NOT NULL DEFAULT 'teacher',
  expire_at TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE instruction_delivery (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, instruction_id TEXT NOT NULL,
  student_user_id TEXT NOT NULL, class_id TEXT NOT NULL,
  idempotent_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'sent',
  ack_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE teacher_note_delivery (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, note_id TEXT NOT NULL,
  note_version INTEGER NOT NULL, student_user_id TEXT NOT NULL, class_id TEXT NOT NULL,
  idempotent_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'sent',
  channel_mask INTEGER NOT NULL DEFAULT 1, read_at TEXT, ack_at TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (tenant_id, note_id, note_version, student_user_id)
);
CREATE TABLE notification (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  type TEXT NOT NULL, ref_id TEXT, title TEXT NOT NULL, digest TEXT,
  channel TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'sent', created_at TEXT NOT NULL
);
CREATE TABLE daily_digest (
  tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, digest_date TEXT NOT NULL,
  items_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  PRIMARY KEY (tenant_id, user_id, digest_date)
);
CREATE TABLE plan_suggestion (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  instruction_id TEXT NOT NULL, config_version INTEGER NOT NULL,
  layers_json TEXT NOT NULL, constraints_json TEXT NOT NULL, diff_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft', decision_at TEXT,
  plan_item_ids_json TEXT, expires_at TEXT NOT NULL,
  idempotent_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE plan_item (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  title TEXT NOT NULL, kp_id TEXT, task_type TEXT, due_at TEXT, minutes INTEGER,
  source TEXT NOT NULL, source_ref TEXT, instruction_id TEXT,
  suggestion_id TEXT, diff_index INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  review_at TEXT, adopted_at TEXT NOT NULL,
  UNIQUE (tenant_id, suggestion_id, diff_index)
);
CREATE TABLE study_plan (
  tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, status TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (tenant_id, user_id, status)
);
CREATE TABLE plan_change_log (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, plan_id TEXT,
  diff_json TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT, at TEXT NOT NULL
);
CREATE TABLE learning_metric_daily (
  tenant_id TEXT NOT NULL, class_id TEXT NOT NULL, user_id TEXT NOT NULL,
  metric_date TEXT NOT NULL, mastery_avg REAL, task_done_rate REAL,
  weak_kp_json TEXT, active_minutes INTEGER, metric_version TEXT NOT NULL,
  PRIMARY KEY (tenant_id, class_id, user_id, metric_date)
);
CREATE TABLE user_preference (
  tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
  PRIMARY KEY (tenant_id, user_id, key)
);
CREATE TABLE org_policy (
  tenant_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
  PRIMARY KEY (tenant_id, key)
);
CREATE TABLE platform_baseline (
  key TEXT PRIMARY KEY, value_json TEXT NOT NULL
);
CREATE TABLE effective_config (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  version INTEGER NOT NULL, effective_json TEXT NOT NULL,
  layers_json TEXT NOT NULL, constraints_json TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE (tenant_id, user_id, version)
);
CREATE TABLE private_note (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, content TEXT NOT NULL
);
CREATE TABLE audit_log (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, actor_hash TEXT,
  action TEXT NOT NULL, target TEXT, detail_json TEXT, at TEXT NOT NULL
);
-- 试用款：机构账号由平台/机构发放，不开放自助注册。发放码决定 tenant_id + role，
-- 注册者只能凭码选择「接受哪种身份」，绝不能在请求体里声明 tenant_id / role（红线）。
CREATE TABLE trial_invite (
  code TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, role TEXT NOT NULL,
  quota INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active', created_by TEXT,
  created_at TEXT NOT NULL, expire_at TEXT
);
CREATE TABLE account_profile (
  user_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, source TEXT NOT NULL,
  invite_code TEXT, created_at TEXT NOT NULL
);
-- v4.40 知识卡个人版（D6）：正文唯一真值源，合并/编辑/撤销都真实落库。
-- 按 (tenant_id, user_id, topic) 隔离；history 保留每次写入的前后内容与版本。
CREATE TABLE personal_card (
  tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, topic TEXT NOT NULL,
  content TEXT NOT NULL, source TEXT NOT NULL, version INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, user_id, topic)
);
CREATE TABLE personal_card_history (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  topic TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL,
  action TEXT NOT NULL, before_content TEXT, before_source TEXT,
  request_id TEXT, at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_personal_card_req
  ON personal_card_history (tenant_id, user_id, request_id)
  WHERE request_id IS NOT NULL AND request_id <> '';
"""


# ---------------------------------------------------------------------------
# 种子数据（3 家机构，课程/讲义/知识点/题目各不相同；全部考研政治·马原口径）
# ---------------------------------------------------------------------------

ORGS = [
    ("t-qihang", "启航考研·马原", {"slogan": "马原不玄，实践为先", "subject": "考研政治·马原",
                                 "primary": MAIN_ACCENT, "term": "2027"}),
    ("t-wendu", "文都教育·政治", {"slogan": "体系化政治，稳扎稳打", "subject": "考研政治·马原",
                                 "primary": MAIN_ACCENT, "term": "2027"}),
    ("t-self", "个人自学", {"slogan": "我的自学空间", "subject": "考研政治·马原",
                              "primary": MAIN_ACCENT, "term": "自学"}),
]

# (id, tenant_id, username, 口令明文(仅用于生成 hash), 显示名, 角色, 脱敏手机号)
USERS = [
    ("u-qihang-demo",      "t-qihang", "qihang-demo",     TRIAL_PASSWORD, "启航体验账号", "org_trial", "138****0001"),
    ("u-wendu-demo",       "t-wendu",  "wendu-demo",      TRIAL_PASSWORD, "文都体验账号", "org_trial", "138****0002"),
    ("u-self-demo",        "t-self",   "self-demo",       TRIAL_PASSWORD, "自学体验账号", "org_trial", "138****0003"),
    ("u-teacher-qihang",   "t-qihang", "teacher-qihang",  TRIAL_PASSWORD, "张启明老师", "teacher",   "138****1001"),
    ("u-teacher-wendu",    "t-wendu",  "teacher-wendu",   TRIAL_PASSWORD, "李文都老师", "teacher",   "138****1002"),
    ("u-stu-qihang-01",    "t-qihang", "stu-qihang-01",   TRIAL_PASSWORD, "李同学",     "student",   "138****2001"),
    ("u-stu-wendu-01",     "t-wendu",  "stu-wendu-01",    TRIAL_PASSWORD, "王同学",     "student",   "138****2002"),
]

CLASSES = [
    ("qh-class-01", "t-qihang", "t-qihang", "2027 马原强化 A 班", "2027", "active"),
    ("wd-class-01", "t-wendu",  "t-wendu",  "2027 政治全程班",   "2027", "active"),
]
TEACHER_CLASS = [
    ("t-qihang", "qh-class-01", "u-teacher-qihang", "note_publish", "active"),
    ("t-wendu",  "wd-class-01", "u-teacher-wendu",  "note_publish", "active"),
]
ENROLLMENT = [
    ("t-qihang", "qh-class-01", "u-stu-qihang-01", "active", _later(365)),
    ("t-wendu",  "wd-class-01", "u-stu-wendu-01",  "active", _later(365)),
]

COURSES = [
    ("qh-c1", "t-qihang", "马原精讲·实践与认识", "考研政治·马原", "ready"),
    ("qh-c2", "t-qihang", "唯物辩证法专题",       "考研政治·马原", "ready"),
    ("wd-c1", "t-wendu",  "政治大纲解析·马原部分", "考研政治·马原", "ready"),
    ("wd-c2", "t-wendu",  "政经核心考点",           "考研政治·马原", "ready"),
    ("sf-c1", "t-self",   "我的马原自学路径",       "考研政治·马原", "ready"),
]
CHAPTERS = [
    ("qh-ch1", "t-qihang", "qh-c1", "第1讲 实践是认识的来源",       1),
    ("qh-ch2", "t-qihang", "qh-c1", "第2讲 真理与检验标准",         2),
    ("qh-ch3", "t-qihang", "qh-c2", "第3讲 矛盾的对立统一",         1),
    ("wd-ch1", "t-wendu",  "wd-c1", "第1讲 社会存在与社会意识",     1),
    ("wd-ch2", "t-wendu",  "wd-c2", "第2讲 商品二因素与劳动二重性", 1),
    ("sf-ch1", "t-self",   "sf-c1", "自学第1讲 实践的三种基本形式", 1),
]
KPS = [
    ("kp-qh-01", "t-qihang", "qh-c1", "实践与认识"),
    ("kp-qh-02", "t-qihang", "qh-c1", "真理的绝对性与相对性"),
    ("kp-qh-03", "t-qihang", "qh-c2", "矛盾的同一性与斗争性"),
    ("kp-qh-04", "t-qihang", "qh-c2", "质量互变规律"),
    ("kp-wd-01", "t-wendu",  "wd-c1", "社会存在与社会意识"),
    ("kp-wd-02", "t-wendu",  "wd-c1", "生产力与生产关系"),
    ("kp-wd-03", "t-wendu",  "wd-c2", "商品二因素与劳动二重性"),
    ("kp-wd-04", "t-wendu",  "wd-c2", "剩余价值与资本积累"),
    ("kp-sf-01", "t-self",   "sf-c1", "实践的三种基本形式"),
    ("kp-sf-02", "t-self",   "sf-c1", "感性认识与理性认识"),
    ("kp-sf-03", "t-self",   "sf-c1", "认识运动的反复性"),
]
MATERIALS = [
    ("qh-m01", "t-qihang", "qh-c1", "qh-ch1", "kp-qh-01", "启航·第1讲 实践是认识的来源", "讲义",
     "实践决定认识：实践是认识的来源、发展动力、目的和检验标准。认识对实践具有反作用，正确认识促进实践发展。", "org"),
    ("qh-m02", "t-qihang", "qh-c1", "qh-ch2", "kp-qh-02", "启航·第2讲 真理的绝对性与相对性", "讲义",
     "真理是绝对的又是相对的：任何真理都包含不依赖人的客观内容，同时又是一定条件下对客观世界近似的、不完全的反映。", "org"),
    ("qh-m03", "t-qihang", "qh-c2", "qh-ch3", "kp-qh-03", "启航·第3讲 矛盾的对立统一", "讲义",
     "同一性与斗争性是矛盾的两种基本属性；同一性寓于斗争性之中，矛盾双方既统一又斗争推动事物发展。", "org"),
    ("qh-m04", "t-qihang", "qh-c1", "qh-ch1", "kp-qh-01", "启航·认识论易错点清单", "考点笔记",
     "易错：把『实践是认识的来源』与『实践是检验真理的唯一标准』混用——前者讲认识的产生，后者讲认识的检验。", "org"),
    ("wd-m01", "t-wendu", "wd-c1", "wd-ch1", "kp-wd-01", "文都·社会存在与社会意识", "讲义",
     "社会存在决定社会意识，社会意识是社会存在的反映并反作用于社会存在；社会意识具有相对独立性。", "org"),
    ("wd-m02", "t-wendu", "wd-c1", "wd-ch1", "kp-wd-02", "文都·生产力与生产关系", "讲义",
     "生产力决定生产关系，生产关系一定要适合生产力状况，这是人类社会发展的基本规律。", "org"),
    ("wd-m03", "t-wendu", "wd-c2", "wd-ch2", "kp-wd-03", "文都·商品二因素与劳动二重性", "讲义",
     "商品具有使用价值与价值二因素；生产商品的劳动具有具体劳动与抽象劳动二重性，抽象劳动形成价值。", "org"),
    ("wd-m04", "t-wendu", "wd-c2", "wd-ch2", "kp-wd-04", "文都·政经主线串讲", "考点笔记",
     "剩余价值由雇佣工人创造的、被资本家无偿占有的超过劳动力价值的价值；资本积累的源泉是剩余价值。", "org"),
    ("sf-m01", "t-self", "sf-c1", "sf-ch1", "kp-sf-01", "自学笔记·实践的三种基本形式", "个人笔记",
     "物质生产实践、社会政治实践、科学文化实践；其中物质生产实践是最基本的实践活动。", "mine"),
    ("sf-m02", "t-self", "sf-c1", "sf-ch1", "kp-sf-02", "自学笔记·感性认识与理性认识", "个人笔记",
     "感性认识是认识的初级阶段（感觉、知觉、表象），理性认识是高级阶段（概念、判断、推理）；二者辩证统一于实践。", "mine"),
]
QUESTIONS = [
    ("qh-q01", "t-qihang", "kp-qh-01", "下列各项完整概括『实践对认识的决定作用』的是：",
     ["认识先于实践，是实践的前提", "实践是认识的来源、动力、目的和检验标准", "感性认识是认识的终点", "认识对实践没有反作用"],
     "B", "实践决定认识，是认识的来源、发展动力、检验标准和最终目的；正确认识又反作用于实践。B 项完整概括这四点。", "中等"),
    ("qh-q02", "t-qihang", "kp-qh-02", "『真理的绝对性』是指：",
     ["真理可以脱离条件而永恒不变", "任何真理都包含不依赖于人的客观内容", "真理与谬误没有界限", "真理不需要实践检验"],
     "B", "真理的绝对性指真理包含不依赖人的客观内容；相对性指一定条件下对客观世界近似的反映。", "中等"),
    ("wd-q01", "t-wendu", "kp-wd-01", "社会存在与社会意识的关系是：",
     ["社会意识决定社会存在", "社会存在决定社会意识，社会意识反作用于社会存在", "二者互不相干", "社会意识始终同步于社会存在"],
     "B", "社会存在决定社会意识；社会意识具有相对独立性并反作用于社会存在。", "中等"),
    ("wd-q02", "t-wendu", "kp-wd-03", "形成商品价值的劳动是：",
     ["具体劳动", "抽象劳动", "个别劳动", "简单劳动"],
     "B", "具体劳动创造使用价值，抽象劳动形成价值，这就是劳动二重性。", "中等"),
    ("sf-q01", "t-self", "kp-sf-02", "感性认识上升到理性认识的条件不包括：",
     ["占有十分丰富和合乎实际的感性材料", "运用科学思维方法加工制作", "脱离实践闭门推演", "去粗取精、去伪存真"],
     "C", "由感性到理性必须立足实践并占有丰富材料，经过科学抽象；脱离实践的闭门推演不能实现飞跃。", "基础"),
]

PRIVATE_NOTES = [
    ("pn-1", "t-qihang", "u-stu-qihang-01",
     "【私人笔记·老师不可见】我总把『实践是认识的来源』和『实践是检验真理的唯一标准』搞混，周三晚再刷一遍认识论。"),
    ("pn-2", "t-wendu", "u-stu-wendu-01",
     "【私人笔记·老师不可见】具体劳动创造使用价值、抽象劳动形成价值，明天早上再背一次。"),
]

# L1 用户偏好
USER_PREF = [
    ("t-qihang", "u-stu-qihang-01", "allow_teacher_plan", True),
    ("t-qihang", "u-stu-qihang-01", "daily_cap_minutes", 60),
    ("t-qihang", "u-stu-qihang-01", "allow_push", True),
    ("t-qihang", "u-stu-qihang-01", "review_interval_days", 1),
    ("t-qihang", "u-stu-qihang-01", "knowledge_scope", ["kp-qh-01", "kp-qh-02", "kp-qh-03", "kp-qh-04"]),
    ("t-wendu", "u-stu-wendu-01", "allow_teacher_plan", True),
    ("t-wendu", "u-stu-wendu-01", "daily_cap_minutes", 90),
    ("t-wendu", "u-stu-wendu-01", "allow_push", True),
    ("t-wendu", "u-stu-wendu-01", "review_interval_days", 2),
    ("t-wendu", "u-stu-wendu-01", "knowledge_scope", ["kp-wd-01", "kp-wd-02", "kp-wd-03", "kp-wd-04"]),
]
# L2 机构策略（启航配置「必做重点」，将被 L3 平台底线收紧为 suggest_only）
ORG_POLICY = [
    ("t-qihang", "must_do_instruction", True),
    ("t-qihang", "max_daily_minutes", 45),
    ("t-qihang", "allow_push", False),
    ("t-qihang", "knowledge_scope", ["kp-qh-01", "kp-qh-02"]),
    ("t-wendu", "must_do_instruction", False),
    ("t-wendu", "max_daily_minutes", 60),
    ("t-wendu", "allow_push", True),
    ("t-self", "must_do_instruction", False),
    ("t-self", "max_daily_minutes", 90),
]
# L3 平台底线（G1~G8，不提供用户开关，接口层二次校验）
BASELINE = [
    ("tenant_isolation", True),
    ("teacher_cannot_force_plan", True),
    ("no_auto_apply", True),
    ("min_review_interval_days", 2),
    ("no_pii_to_teacher", True),
    ("audit_required", True),
]
METRICS = [
    ("t-qihang", "qh-class-01", "u-stu-qihang-01", "0.52", "0.71",
     ["实践与认识", "真理的绝对性与相对性"], 38, "mv1"),
    ("t-wendu", "wd-class-01", "u-stu-wendu-01", "0.68", "0.83",
     ["商品二因素与劳动二重性"], 52, "mv1"),
]


def _ensure_addon_tables() -> None:
    """已存在的旧库平滑补表（试用款新增 trial_invite / account_profile）。

    绝不使用「版本号 / 标志位」判断历史事件；直接查 sqlite_master 看当前状态，
    缺什么补什么，补完即刻自愈。已有数据一行不动。
    """
    with DB_LOCK:
        names = {r[0] for r in CONN.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "trial_invite" not in names:
            CONN.execute(
                "CREATE TABLE trial_invite (code TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, "
                "role TEXT NOT NULL, quota INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, "
                "status TEXT NOT NULL DEFAULT 'active', created_by TEXT, "
                "created_at TEXT NOT NULL, expire_at TEXT)")
        if "account_profile" not in names:
            CONN.execute(
                "CREATE TABLE account_profile (user_id TEXT PRIMARY KEY, "
                "tenant_id TEXT NOT NULL, source TEXT NOT NULL, invite_code TEXT, "
                "created_at TEXT NOT NULL)")
        # v4.40：旧库平滑补知识卡两张表 + 幂等索引，已有数据一行不动
        if "personal_card" not in names:
            CONN.execute(
                "CREATE TABLE personal_card ("
                "tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, topic TEXT NOT NULL, "
                "content TEXT NOT NULL, source TEXT NOT NULL, version INTEGER NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY (tenant_id,user_id,topic))")
        if "personal_card_history" not in names:
            CONN.execute(
                "CREATE TABLE personal_card_history ("
                "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, "
                "topic TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL, "
                "action TEXT NOT NULL, before_content TEXT, before_source TEXT, "
                "request_id TEXT, at TEXT NOT NULL)")
            CONN.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_personal_card_req "
                "ON personal_card_history (tenant_id,user_id,request_id) "
                "WHERE request_id IS NOT NULL AND request_id <> ''")
        else:
            # 老库补列：撤销时要把「写入前的来源标签」一并还原，不能一律标成 edit
            cols = {r[1] for r in CONN.execute("PRAGMA table_info(personal_card_history)")}
            if "before_source" not in cols:
                CONN.execute("ALTER TABLE personal_card_history ADD COLUMN before_source TEXT")
        # 老库没有发放码种子时补种，保证机构登录即可发账号。
        # 仅当该库本身就是「有账号的演示库」时才补：用户主动清空的空库必须保持空，
        # 否则删除演示数据的动作会在下次启动时被静默撤销。
        cnt = CONN.execute("SELECT COUNT(*) FROM trial_invite").fetchone()[0]
        has_users = CONN.execute("SELECT COUNT(*) FROM app_user").fetchone()[0] > 0
        if cnt == 0 and DEMO_SEED and has_users:
            CONN.executemany("INSERT INTO trial_invite VALUES (?,?,?,?,?,?,?,?,?)",
                             [(code, t, role, quota, 0, "active", by, _now(),
                               _later(INVITE_TTL_DAYS))
                              for code, t, role, quota, by in INVITE_SEEDS])
        CONN.commit()


# ---------------------------------------------------------------------------
# v4.66（GPT 阶段1 A1/A2/A3）：提交幂等账本 + 种子口令自愈 + QA 账本查询
# ---------------------------------------------------------------------------
SUBMIT_DDL = """
CREATE TABLE IF NOT EXISTS submit_record (
    submit_id       TEXT PRIMARY KEY NOT NULL,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    qid             TEXT NOT NULL,
    answer          TEXT NOT NULL,
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
    attempt_id      TEXT,
    request_payload TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_submit_record_key
    ON submit_record (tenant_id, user_id, idempotency_key);
CREATE INDEX IF NOT EXISTS ix_submit_record_ledger
    ON submit_record (tenant_id, user_id, qid, created_at, submit_id);
"""


SCTC_EDU_DDL = """
CREATE TABLE IF NOT EXISTS sctc_edu_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    username TEXT,
    courses_json TEXT,
    progress_json TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
"""


def migrate_submit_attempt() -> None:
    """v4.67（GPT D9）：submit_record 补 attempt_id 列 + 部分唯一索引（旧库幂等迁移）。

    旧库按 PRAGMA table_info 检查缺列才 ALTER；attempt_id 仅从可解析的
    practice:<qid>:<attemptId> 幂等键回填（attemptId 取末段，容忍 qid 含冒号）；
    同一 (tenant_id,user_id,attempt_id) 历史重复时只回填最早落库一行，冲突行
    保持 NULL 供核查；无法解析的旧行同样保持 NULL，不猜测。整组可重跑。
    """
    cols = [r["name"] for r in CONN.execute("PRAGMA table_info(submit_record)").fetchall()]
    if "attempt_id" not in cols:
        CONN.execute("ALTER TABLE submit_record ADD COLUMN attempt_id TEXT")
        CONN.commit()
    rows = CONN.execute(
        "SELECT submit_id, tenant_id, user_id, idempotency_key FROM submit_record "
        "WHERE attempt_id IS NULL ORDER BY created_at, submit_id").fetchall()
    seen: dict = {}
    # v4.69（GPT F6·可重入修复）：先从已回填行重建 attempt 归属——重跑时历史冲突行不再被
    # 当作首次出现重复回填（否则撞 ux_submit_attempt 唯一索引），迁移幂等收敛
    for r0 in CONN.execute(
            "SELECT DISTINCT tenant_id, user_id, attempt_id FROM submit_record "
            "WHERE attempt_id IS NOT NULL").fetchall():
        seen[(r0["tenant_id"], r0["user_id"], r0["attempt_id"])] = True
    updates: list = []
    conflicts = 0
    for r in rows:
        key = r["idempotency_key"] or ""
        if not key.startswith("practice:"):
            continue
        parts = key[len("practice:"):].rsplit(":", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        att = parts[1]
        k = (r["tenant_id"], r["user_id"], att)
        if k in seen:
            conflicts += 1          # 历史重复：保留最早一行，其余不回填
            continue
        seen[k] = True
        updates.append((att, r["submit_id"]))
    if updates:
        CONN.executemany(
            "UPDATE submit_record SET attempt_id=? WHERE submit_id=? AND attempt_id IS NULL",
            updates)
    CONN.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_submit_attempt "
        "ON submit_record (tenant_id, user_id, attempt_id) WHERE attempt_id IS NOT NULL")
    CONN.commit()
    if conflicts:
        _log("submit_attempt_backfill_conflicts", extra=f"rows={conflicts}")


def repair_demo_seed_passwords() -> int:
    """持久化旧库的种子账号口令自愈（仅 trial/demo 语境，不改非种子账号与业务数据）。

    旧库 app_user 的口令哈希可能来自历史种子/演示改动，导致统一口令 trial2026 登录被拒。
    仅按 (tenant_id, username) 精确匹配 USERS 种子行、且哈希与 _pw(TRIAL_PASSWORD) 不符时更新。
    """
    fixed = 0
    with DB_LOCK:
        for _id, t, u, p, d, r, ph in USERS:
            row = CONN.execute(
                "SELECT id, password_hash FROM app_user WHERE tenant_id=? AND username=?",
                (t, u)).fetchone()
            if row and not identity.verify_password(TRIAL_PASSWORD, row["password_hash"]):
                CONN.execute("UPDATE app_user SET password_hash=? WHERE id=?",
                             (identity.hash_password(TRIAL_PASSWORD), row["id"]))
                fixed += 1
        if fixed:
            CONN.commit()
    if fixed:
        _log("seed_pw_repair", extra=f"rows={fixed}")
    return fixed


def _canonical_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def api_practice_submit(ctx: dict, body: dict, handler) -> tuple[int, dict]:
    """POST /api/practice/submit —— 幂等落库（GPT 阶段1 A2）。

    规则：Idempotency-Key 头必填（1-128 字符）；同键同载荷返回原 submitId（duplicate=true）
    不重复入账；同键不同载荷 409；入账与幂等记录同一行、同一事务（submit_record 即账本）。
    身份只取认证上下文 ctx，不信任请求体。
    """
    import uuid as _uuid
    try:
        key = (handler.headers.get("Idempotency-Key") or "").strip()
    except Exception:
        key = ""
    if not key or len(key) > 128:
        raise HttpError(400, "BAD_REQUEST", "缺少或非法 Idempotency-Key（1-128 字符）")
    if not isinstance(body, dict):
        raise HttpError(400, "BAD_REQUEST", "请求体须为 JSON 对象")
    qid = str(body.get("qid") or "").strip()
    if not qid:
        raise HttpError(400, "BAD_REQUEST", "缺少 qid")
    if "answer" not in body:
        raise HttpError(400, "BAD_REQUEST", "缺少 answer")
    payload = _canonical_json({"qid": qid, "answer": body.get("answer")})
    # v4.67（GPT D9）：同一作答尝试只记一账——body 可带 attemptId（旧客户端可缺省）。
    attempt_id = str(body.get("attemptId") or "").strip()
    if len(attempt_id) > 128:
        raise HttpError(400, "BAD_REQUEST", "attemptId 过长（≤128 字符）")
    if attempt_id and key.startswith("practice:"):
        parts = key[len("practice:"):].rsplit(":", 1)
        if len(parts) == 2 and parts[1] and parts[1] != attempt_id:
            raise HttpError(400, "BAD_REQUEST", "attemptId 与 Idempotency-Key 不一致")
    with DB_LOCK:
        old = CONN.execute(
            "SELECT submit_id, request_payload FROM submit_record "
            "WHERE tenant_id=? AND user_id=? AND idempotency_key=?",
            (ctx["tenant_id"], ctx["user_id"], key)).fetchone()
        if old is not None:
            if old["request_payload"] == payload:
                return 200, {"ok": True, "submitId": old["submit_id"], "duplicate": True}
            raise HttpError(409, "IDEMPOTENCY_CONFLICT", "同一幂等键的载荷不一致")
        if attempt_id:
            # 同一 attempt 换幂等键重发：语义载荷一致回放原回执，不一致 409——只记一账
            by_att = CONN.execute(
                "SELECT submit_id, request_payload FROM submit_record "
                "WHERE tenant_id=? AND user_id=? AND attempt_id=?",
                (ctx["tenant_id"], ctx["user_id"], attempt_id)).fetchone()
            if by_att is not None:
                if by_att["request_payload"] == payload:
                    return 200, {"ok": True, "submitId": by_att["submit_id"], "duplicate": True}
                raise HttpError(409, "ATTEMPT_CONFLICT", "同一作答尝试提交了不同内容")
        sid = "sub_" + _uuid.uuid4().hex
        CONN.execute(
            "INSERT INTO submit_record (submit_id,tenant_id,user_id,qid,answer,"
            "idempotency_key,attempt_id,request_payload) VALUES (?,?,?,?,?,?,?,?)",
            (sid, ctx["tenant_id"], ctx["user_id"], qid,
             _canonical_json(body.get("answer")), key, attempt_id or None, payload))
        CONN.commit()
    _log("practice_submit", ctx, f"qid={qid} submit_id={sid}")
    return 200, {"ok": True, "submitId": sid}


def api_practice_ledger(ctx: dict, query: dict) -> tuple[int, dict]:
    """GET /api/practice/ledger —— QA 只读账本（GPT 阶段1 A3）。

    按认证用户（可选 qid 过滤）返回提交数与 submit_id 列表；不接受幂等键过滤，
    防止换键重复入账被漏算。跨用户/租户不可见。
    """
    qid = ""
    if isinstance(query, dict):
        v = query.get("qid")
        if isinstance(v, list) and v:
            v = v[0]           # parse_qs 返回列表，取首值
        qid = str(v or "").strip()
    sql = ("SELECT submit_id FROM submit_record WHERE tenant_id=? AND user_id=?")
    args: list = [ctx["tenant_id"], ctx["user_id"]]
    if qid:
        sql += " AND qid=?"
        args.append(qid)
    sql += " ORDER BY created_at, submit_id"
    with DB_LOCK:
        rows = CONN.execute(sql, args).fetchall()
    return 200, {"ok": True, "count": len(rows), "submitIds": [r["submit_id"] for r in rows]}


def api_sctc_edu_sync(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/integration/sctc_edu/sync —— 触发审创天成网校抓取（课程目录 + 学习进度）。

    subprocess 用 sys.executable（server.py 同一解释器）调用 scripts/sctc_edu_sync.py：
    脚本把结果 JSON 打到 stdout、debug 日志打到 stderr；--out 只支持写文件路径，故传临时
    文件再清理，实际以 stdout 为准解析。快照只落 username / 结果；密码绝不落库、不写日志、
    不回传；tenant_id / user_id 只取认证上下文 ctx，绝不读 body/query。
    """
    if not isinstance(body, dict):
        raise HttpError(400, "BAD_REQUEST", "请求体须为 JSON 对象")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "").strip()
    if not username:
        raise HttpError(400, "BAD_REQUEST", "缺少网校用户名 username")
    if not password:
        raise HttpError(400, "BAD_REQUEST", "缺少网校密码 password")

    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "..", "scripts", "sctc_edu_sync.py")
    fd, out_path = tempfile.mkstemp(prefix="sctc_edu_", suffix=".json")
    os.close(fd)

    status = "success"
    error = None
    courses = None
    progress = None
    try:
        try:
            proc = subprocess.run(
                [sys.executable, script_path, "--username", username,
                 "--password", password, "--out", out_path],
                capture_output=True, text=True, timeout=150,
                stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            error = "网校同步超时（150s）"
        except OSError as exc:
            error = f"网校同步脚本启动失败: {exc}"
        else:
            if proc.returncode != 0:
                error = ((proc.stderr or "").strip()
                         or f"exit code {proc.returncode}")[-500:]
            else:
                try:
                    data = json.loads((proc.stdout or "").strip())
                except ValueError:
                    error = "网校同步脚本未输出有效 JSON"
                else:
                    if not isinstance(data, dict):
                        error = "网校同步脚本输出格式异常"
                    else:
                        courses = data.get("courses")
                        progress = data.get("progress_lines")
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass

    if error is not None:
        status = "error"
        with DB_LOCK:
            CONN.execute(
                "INSERT INTO sctc_edu_snapshot "
                "(tenant_id,user_id,username,courses_json,progress_json,status,error,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ctx["tenant_id"], ctx["user_id"], username,
                 None, None, status, error, _now()))
            CONN.commit()
        raise HttpError(502, "SCTC_EDU_SYNC_FAILED", "网校同步失败，请稍后重试")

    courses_json = json.dumps(courses, ensure_ascii=False)
    progress_json = json.dumps(progress, ensure_ascii=False)
    with DB_LOCK:
        cur = CONN.execute(
            "INSERT INTO sctc_edu_snapshot "
            "(tenant_id,user_id,username,courses_json,progress_json,status,error,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (ctx["tenant_id"], ctx["user_id"], username,
             courses_json, progress_json, "success", None, _now()))
        CONN.commit()
        snapshot_id = cur.lastrowid
    _log("sctc_edu_sync", ctx,
         f"edu_user={_mask(username)} snapshot_id={snapshot_id}")
    return 200, {"ok": True, "snapshot_id": snapshot_id,
                 "courses": courses, "progress": progress}


def _seed_reading_rules() -> None:
    """幂等写入重点标注种子（运用场景/对象/规则/易错四类）。

    只写 reading_rules 表已有的四列，to_seed_rows() 的 source 仅为内存标记、不落库；
    keyword 唯一约束 + INSERT OR IGNORE 保证重跑/老库补齐都不产生重复行。
    """
    with DB_LOCK:
        CONN.executemany(
            "INSERT OR IGNORE INTO reading_rules(keyword,tag,note,enabled) VALUES(?,?,?,?)",
            [(r["keyword"], r["tag"], r["note"], r["enabled"])
             for r in reading_rules_seed.to_seed_rows()])
        CONN.commit()


def _backup_database(path: str) -> str | None:
    """迁移前创建 SQLite 一致性备份；复制或权限设置失败即中止。"""
    from contextlib import closing

    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-%d" % os.getpid()
    backup = "%s.migration-backup-%s" % (path, stamp)
    # 独占创建，从写入第一页起就限制访问，不覆盖同名备份。
    os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(sqlite3.connect(path, timeout=10)) as src:
            with closing(sqlite3.connect(backup, timeout=10)) as dst:
                src.backup(dst)
        # Windows 的访问隔离依赖备份目录 ACL，但仍须尝试 chmod。
        os.chmod(backup, 0o600)
    except Exception:
        os.remove(backup)
        raise
    return backup


def _init_db_impl() -> None:
    """本地默认：重置为干净种子；PORT 或 TRIAL_PERSIST：幂等初始化，绝不删表重建。

    v4.74（GPT 阶段1·A，P0）：旧库路径先备份，再迁移；核心表缺失或任一迁移步骤
    失败即中止启动、保留备份，不再落到含 DROP TABLE 的重建出口。空用户库（表齐
    但无演示数据）仍按旧库复用，清理动作不会被静默撤销。

    ★ TRIAL_PERSIST 是给【本地试用款启动器】用的：要持久化用户注册的自学账号、
    机构发出的发放码，但【不能】像 PORT 那样把监听地址改成 0.0.0.0（本地试用
    只应监听 127.0.0.1）。两个开关的语义必须分开，别合并成一个。
    """
    global CONN
    with INIT_LOCK:
        _ensure_gemini_price()  # T10–T13：Gemini 网关配置时登记价目（幂等，仅 gemini provider 生效）
        # v4.76（GPT 复核 A）：正式模式（DEMO_MODE=0）即使没注入 PORT 也必须保数，
        # 否则合法密钥 + 无 PORT 的组合会在检查核心表前删掉现有业务库。
        in_sandbox = _startup_external or bool(os.environ.get("TRIAL_PERSIST", "").strip())
        new_db = not os.path.exists(DB_PATH)
        backup_path = None if new_db else _backup_database(DB_PATH)
        if not in_sandbox and not new_db:
            try:
                os.remove(DB_PATH)
            except OSError as exc:
                raise SystemExit(
                    f"本地演示库重置失败，已中止启动，不复用旧库：{DB_PATH}（{exc}）"
                ) from exc
            new_db = True

        CONN = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
        CONN.row_factory = sqlite3.Row
        if not new_db:
            # GPT 复核 A：核心表判定必须早于任何写入，缺表库不得被「补表」掩盖。
            tables = {r[0] for r in CONN.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            missing = sorted(CORE_TABLES - tables)
            if missing:
                message = ("旧库缺少核心表(%s)，已停止启动并保留备份：%s；不得重建以免丢失学习记录"
                           % (",".join(missing), backup_path or "无备份"))
                CONN.close()
                CONN = None
                raise RuntimeError(message)
        try:
            # v4.66（GPT 阶段1 A2）：提交幂等账本——新旧库路径都在连接后幂等建表
            CONN.executescript(SUBMIT_DDL)
            CONN.executescript(SCTC_EDU_DDL)  # 网校抓取快照表：新旧库路径都幂等建表
            study_reader.ensure_tables(CONN)
            _seed_reading_rules()     # 重点标注四类种子（幂等，老库同样补齐）
            _ensure_feature_tables()  # 归档/背诵/试卷/幂等新表；material 老库补 archived+created 列
            CONN.commit()
            migrate_submit_attempt()  # v4.67（GPT D9）：attempt_id 列 + 部分唯一索引（幂等迁移）

            if not new_db:
                try:
                    repair_demo_seed_passwords()  # 种子口令自愈
                    _ensure_addon_tables()  # 旧库补表 + 补发放码种子，已有数据不动
                    billing.ensure_tables(CONN)
                    payment.ensure_tables(CONN)
                    importer.ensure_tables(CONN)
                    integration.ensure_tables(CONN)
                    identity.ensure_tables(CONN)
                    identity.backfill_from_app_user(CONN)
                    _migrate_material_cols()
                except Exception as exc:
                    raise RuntimeError(
                        "旧库升级失败，已停止启动并保留备份：%s（%s）"
                        % (backup_path or "无备份", type(exc).__name__)) from exc
                return  # 发布环境：已有种子与业务数据，直接复用，绝不重建

            with DB_LOCK:
                CONN.executescript(DDL)
                if DEMO_SEED:
                    seed_db()
                billing.ensure_tables(CONN)
                payment.ensure_tables(CONN)
                importer.ensure_tables(CONN)
                integration.ensure_tables(CONN)
                identity.ensure_tables(CONN)
                identity.backfill_from_app_user(CONN)
                _migrate_material_cols()
                _ensure_feature_tables()  # DDL 之后补 archived/created
                CONN.commit()
        except Exception:
            try:
                CONN.rollback()
            except Exception:
                pass
            try:
                CONN.close()
            except Exception:
                pass
            CONN = None
            raise


def init_db() -> None:
    """进程内 + 跨进程双锁；所有新旧库判定都发生在拿到文件锁之后。"""
    lock_path, fd = _acquire_init_lock(DB_PATH)
    try:
        _init_db_impl()
    finally:
        _release_init_lock(lock_path, fd)


def seed_db() -> None:
    c = CONN
    c.executemany("INSERT INTO org VALUES (?,?,?)",
                  [(t, n, _json_dumps(b)) for t, n, b in ORGS])
    c.executemany("INSERT INTO app_user VALUES (?,?,?,?,?,?,?)",
                  [(i, t, u, identity.hash_password(p), d, r, ph) for i, t, u, p, d, r, ph in USERS])
    c.executemany("INSERT INTO class VALUES (?,?,?,?,?,?)", CLASSES)
    c.executemany("INSERT INTO teacher_class VALUES (?,?,?,?,?)", TEACHER_CLASS)
    c.executemany("INSERT INTO enrollment VALUES (?,?,?,?,?)", ENROLLMENT)
    c.executemany("INSERT INTO grant_license VALUES (?,?,?,?)",
                  [(t, u, "active", _later(365)) for t, _, u, _, _ in ENROLLMENT])
    c.executemany("INSERT INTO course VALUES (?,?,?,?,?)", COURSES)
    c.executemany("INSERT INTO course_chapter VALUES (?,?,?,?,?)", CHAPTERS)
    c.executemany("INSERT INTO knowledge_point VALUES (?,?,?,?)", KPS)
    c.executemany("INSERT INTO material (id,tenant_id,course_id,chapter_id,kp_id,"
                  "title,type,body,source_type,status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  [(i, t, co, ch, kp, ti, ty, bo, src, "published")
                   for i, t, co, ch, kp, ti, ty, bo, src in MATERIALS])
    c.executemany("INSERT INTO question VALUES (?,?,?,?,?,?,?,?)",
                  [(i, t, kp, s, _json_dumps(o), a, an, d)
                   for i, t, kp, s, o, a, an, d in QUESTIONS])
    c.executemany("INSERT INTO private_note VALUES (?,?,?,?)", PRIVATE_NOTES)
    c.executemany("INSERT INTO user_preference VALUES (?,?,?,?)",
                  [(t, u, k, _json_dumps(v)) for t, u, k, v in USER_PREF])
    c.executemany("INSERT INTO org_policy VALUES (?,?,?)",
                  [(t, k, _json_dumps(v)) for t, k, v in ORG_POLICY])
    c.executemany("INSERT INTO platform_baseline VALUES (?,?)",
                  [(k, _json_dumps(v)) for k, v in BASELINE])
    c.executemany("INSERT INTO learning_metric_daily VALUES (?,?,?,?,?,?,?,?,?)",
                  [(t, cl, u, date.today().isoformat(), float(ma), float(td),
                    _json_dumps(wk), am, mv)
                   for t, cl, u, ma, td, wk, am, mv in METRICS])
    # 试用款：平台预置的机构发放码（老师 / 学员），种子账号标记为平台发放
    c.executemany("INSERT INTO trial_invite VALUES (?,?,?,?,?,?,?,?,?)",
                  [(code, t, role, quota, 0, "active", by, _now(), _later(INVITE_TTL_DAYS))
                   for code, t, role, quota, by in INVITE_SEEDS])
    c.executemany("INSERT INTO account_profile VALUES (?,?,?,?,?)",
                  [(i, t, "platform_granted", None, _now())
                   for i, t, _, _, _, _, _ in USERS])
    for t, _, u, _, _ in ENROLLMENT:
        c.execute("INSERT INTO study_plan(tenant_id,user_id,status,version) VALUES (?,?,'active',1)",
                  (t, u))
    # 每个学生预置一条 AI 生成的计划任务（蓝 chip），用于对比 source 四色
    for t, u, kp, title in [
        ("t-qihang", "u-stu-qihang-01", "kp-qh-02", "AI 规划·今日：真理的绝对性与相对性 基础题 2 道"),
        ("t-wendu", "u-stu-wendu-01", "kp-wd-01", "AI 规划·今日：社会存在与社会意识 基础题 2 道"),
    ]:
        c.execute(
            "INSERT INTO plan_item(tenant_id,user_id,title,kp_id,task_type,due_at,minutes,"
            "source,source_ref,instruction_id,suggestion_id,diff_index,status,review_at,adopted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t, u, title, kp, "ai_plan", _due(0), 20, "ai", _json_dumps({"chain_code": "M-PLAN"}),
             None, None, None, "pending", _due(2), _now()))


# ---------------------------------------------------------------------------
# HTTP 基础
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 constraints: list | None = None, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.payload = {"ok": False, "error": code, "message": message}
        if constraints is not None:
            self.payload["constraints"] = constraints
        if extra:
            self.payload.update(extra)


def _cors(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers",
                        "Authorization, X-Token, X-Demo-Session, X-Session-Token, "
                        "Content-Type, Range")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Cache-Control", "no-store")


def _send(handler: BaseHTTPRequestHandler, status: int, obj) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("X-Trial-Project", _PROJECT_FP)   # v4.69（GPT F5）：启动归属指纹
    handler.send_header("X-Trial-Pid", str(os.getpid()))
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _send_html(handler: BaseHTTPRequestHandler, filename: str) -> None:
    path = os.path.join(BASE_DIR, filename)
    if not os.path.isfile(path):
        _send(handler, 404, {"ok": False, "error": "NOT_FOUND", "message": f"{filename} 不存在"})
        return
    with open(path, "rb") as f:
        body = f.read()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _send_static(handler: BaseHTTPRequestHandler, relpath: str) -> None:
    """v4.33 · 静态资源托管（仅限 BASE_DIR/web-src/ 白名单目录）。

    用于对外提供 VibePay ES Module（app-sdk.js / vibepay.js 等），必须正确返回
    JS MIME（text/javascript），否则浏览器因严格 MIME 检查拒绝执行 module 脚本。
    不接受任何用户可控的目录穿越：归一化后必须仍落在 BASE_DIR/web-src 之内。
    仅 GET、无鉴权（公开 JS）；绝不读取 web-src 之外的任何文件。
    """
    base = os.path.normpath(os.path.join(BASE_DIR, "web-src"))
    rel = (relpath or "").strip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    full = os.path.normpath(os.path.join(base, *parts)) if parts else base
    if full != base and not full.startswith(base + os.sep):
        _send(handler, 400, {"ok": False, "error": "BAD_PATH",
                             "message": "非法路径，已阻断目录穿越"})
        return
    if not os.path.isfile(full):
        _send(handler, 404, {"ok": False, "error": "NOT_FOUND",
                             "message": relpath + " 不存在"})
        return
    _mime = {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".woff2": "font/woff2",
    }.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
    try:
        with open(full, "rb") as f:
            body = f.read()
    except OSError:
        _send(handler, 500, {"ok": False, "error": "READ_ERROR",
                             "message": "读取失败"})
        return
    handler.send_response(200)
    handler.send_header("Content-Type", _mime)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


# ---------------------------------------------------------------------------
# 主原型联调静态路由（v4.25 本轮新增，只读）
#   GET /prototype 或 /index.html → 返回项目根 index.html，供「HTTP 模式」端到端验收。
#   ★ 只读、不写盘；不改动任何 /api/* 路由、handler 与 seed；
#     9/9 冒烟依赖现有 route() 表，本函数与那条 GET 分支均不进入 route()。
#   路径固定为 BASE_DIR 上两级的 index.html（BASE_DIR = backend/demo → 项目根），
#   不接受任何用户可控的路径片段，因此不存在目录穿越。
# ---------------------------------------------------------------------------
def _trial_config_script() -> bytes:
    """试用款运行时配置：仅在【HTTP 交付】时注入，不写回源文件。

    单文件直接双击（file://）与自动化验收页仍用源码里的默认离线快照配置，
    因此既有 212 条浏览器断言零回归；只有从本服务访问才启用首屏登录/注册门
    与真实后端探测。配置前置在 app-config 之前，后者用 `||` 不会覆盖。
    """
    return (b'<script id="trial-config">window.__APP_CONFIG__={'
            b'API_BASE:"/api",AI_BASE:"/ai",ENV:"trial",'
            b'BOOTSTRAP_FROM_SNAPSHOT:false,AUTH_GATE:true,'
            b'VIBEPAY_PUBLIC_ID:"ztzyqghviqchlgesx",VIBEPAY_REAL_ENABLED:false};</script>')


def _send_prototype(handler: BaseHTTPRequestHandler) -> None:
    # 发布包自包含：若 server.py 与 index.html 同目录则优先用同目录副本；
    # 本地开发目录没有该副本，仍回退到项目根 ../../index.html（行为不变）。
    _local = os.path.join(BASE_DIR, "index.html")
    _root = os.path.normpath(os.path.join(BASE_DIR, "..", "..", "index.html"))
    path = _local if os.path.isfile(_local) else _root
    if not os.path.isfile(path):
        _send(handler, 404, {"ok": False, "error": "NOT_FOUND",
                             "message": "项目根 index.html 不存在"})
        return
    with open(path, "rb") as f:
        body = f.read()
    head = b"<head>"
    if head in body and b'id="trial-config"' not in body:
        body = body.replace(head, head + _trial_config_script(), 1)
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


# ★ 发布平台反代会覆盖 Authorization / X-Token 等常见鉴权头（线上实测：客户端发出的
#   180 字符 token 到服务端变成 379 字符的平台固定凭证）。若只认单一头，鉴权必然 401。
#   故改为「多通道候选 + 逐个验签择优」：同一 session token 由前端冗余放在自定义头、
#   标准头、query、Cookie 中，服务端把候选全部收齐，取第一个 HMAC 验签通过者。
#   ★ 红线不变：tenant_id 只取自【验签通过】的 payload，绝不读 body/query/header 的
#     tenant_id；被平台注入的假凭证验签失败即跳过，不会提升权限、不会被当作身份。
#   ★ 正式实现（backend/nestjs）仍只用 Authorization + HttpOnly Cookie，见 architecture/01。
TOKEN_HEADERS = ("X-Demo-Session", "X-Session-Token", "X-Token")
TOKEN_QUERY_KEYS = ("_tk", "session_token")
SESSION_COOKIE = "demo_session"


def _token_candidates(handler: BaseHTTPRequestHandler,
                      query: dict | None = None,
                      body: dict | None = None) -> list[str]:
    """收集所有可能的 session token 候选，去重且保持顺序。"""
    out: list[str] = []

    def push(v) -> None:
        if isinstance(v, str) and v.strip() and v.strip() not in out:
            out.append(v.strip())

    for name in TOKEN_HEADERS:
        push(handler.headers.get(name, ""))
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        push(auth[7:])
    # Cookie 同源自动携带；平台自身也依赖 Cookie 鉴权，通常不会整体替换该头。
    for part in handler.headers.get("Cookie", "").split(";"):
        key, _, val = part.strip().partition("=")
        if key == SESSION_COOKIE:
            push(urllib.parse.unquote(val))
    if query:
        for key in TOKEN_QUERY_KEYS:
            for v in query.get(key) or []:
                push(v)
    if body:
        push(body.get("session_token"))
    return out


def _auth(handler: BaseHTTPRequestHandler,
          query: dict | None = None,
          body: dict | None = None) -> dict:
    """★ 租户唯一事实源：验签通过的 token.payload.tenant。忽略 body/query 的 tenant_id。

    发布沙箱多副本 / 按请求冷启动时，进程内 auth_session 表不跨请求存活，故鉴权改为验签，
    再用 user_id 回查 app_user 核对租户，保证 token 与账号仍一致。
    多通道择优选出合法 token；全部失败才 401，并回显候选特征便于线上排障。
    """
    candidates = _token_candidates(handler, query, body)
    if not candidates:
        raise HttpError(401, "UNAUTHORIZED", "缺少会话 token，请先登录")
    payload, token = None, ""
    for cand in candidates:
        p = verify_token(cand)
        if p:
            payload, token = p, cand
            break
    if payload is None:
        # 只回显长度/通道数/密钥指纹，绝不回显 token 或密钥明文
        _lens = ",".join(str(len(c)) for c in candidates[:6])
        _diag = ("[diag channels=%d lens=%s fp=%s]" %
                 (len(candidates), _lens,
                  hashlib.sha256(SESSION_SECRET.encode("utf-8")).hexdigest()[:8]))
        raise HttpError(401, "UNAUTHORIZED", "token 无效或已过期，请重新登录 " + _diag)
    with DB_LOCK:
        u = CONN.execute(
            "SELECT id, tenant_id, username, display_name, role FROM app_user WHERE id=?",
            (payload.get("uid"),),
        ).fetchone()
    if not u or u["tenant_id"] != payload.get("tenant"):
        raise HttpError(401, "UNAUTHORIZED", "会话与账号不一致")
    return {
        "user_id": u["id"], "tenant_id": u["tenant_id"], "username": u["username"],
        "display_name": u["display_name"], "role": u["role"],
        "token_prefix": token[:6],
    }


def _kv(table: str, tenant_id: str, user_id: str | None = None) -> dict:
    with DB_LOCK:
        if table == "user_preference":
            rows = CONN.execute(
                "SELECT key,value_json FROM user_preference WHERE tenant_id=? AND user_id=?",
                (tenant_id, user_id)).fetchall()
        elif table == "org_policy":
            rows = CONN.execute(
                "SELECT key,value_json FROM org_policy WHERE tenant_id=?", (tenant_id,)).fetchall()
        else:
            rows = CONN.execute("SELECT key,value_json FROM platform_baseline").fetchall()
    return {r["key"]: json.loads(r["value_json"]) for r in rows}


def _audit(tenant_id: str, ctx: dict, action: str, target: str, detail: dict) -> None:
    # v4.69 加固：审计写必须加锁并立即提交，否则与其他线程共享连接时处于未提交事务，
    # 可能被后续无关请求的 commit 顺带提交、或被 rollback 回滚，导致审计轨迹丢失。
    with DB_LOCK:
        CONN.execute(
            "INSERT INTO audit_log VALUES (?,?,?,?,?,?,?)",
            (_uid("audit"), tenant_id, hashlib.sha1(ctx["user_id"].encode()).hexdigest()[:12],
             action, target, _json_dumps(detail), _now()))
        CONN.commit()


def _org_of(tenant_id: str) -> dict:
    with DB_LOCK:
        r = CONN.execute("SELECT * FROM org WHERE tenant_id=?", (tenant_id,)).fetchone()
    if not r:
        raise HttpError(404, "NOT_FOUND", "机构不存在")
    # brand_json 为空串/NULL/脏 JSON 时降级为空对象：
    # 否则新建机构会在登录、bootstrap 阶段整体 500，机构完全无法使用。
    brand = {}
    if r["brand_json"]:
        try:
            parsed = json.loads(r["brand_json"])
            brand = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            brand = {}
    return {"tenant_id": r["tenant_id"], "name": r["name"], **brand}


def _kp_name(tenant_id: str, kp_id: str | None) -> str:
    if not kp_id:
        return "本讲知识点"
    with DB_LOCK:
        r = CONN.execute(
            "SELECT name FROM knowledge_point WHERE tenant_id=? AND id=?", (tenant_id, kp_id)
        ).fetchone()
    return r["name"] if r else "本讲知识点"


# ---------------------------------------------------------------------------
# ★ 三层裁决：用户偏好 ∩ 机构策略 ∩ 平台底线
# ---------------------------------------------------------------------------

def _build_diff(inst: dict, effective: dict, kp_name: str) -> tuple[list, list]:
    """生成 plan diff（新增/提前/加练/替换），按每日时长上限裁剪越界片段。"""
    cap = int(effective["max_daily_minutes"])
    kp = inst["scope_ref_id"] or "kp-qh-01"
    label = {"must_read": "必看", "error_prone": "易错",
             "forbidden": "禁做", "plan_adjust": "调整计划"}.get(inst["type"], "重点")
    brief = inst["content"][:34]
    candidates = [
        {"op": "add", "kp_id": kp, "title": f"回看《{kp_name}》+ 2 道基础题",
         "task_type": "review", "minutes": 25,
         "reason": f"张老师标记「{label}」：{brief}…；该考点掌握度低于班级阈值 0.6，建议新增回看任务。"},
        {"op": "drill", "kp_id": kp, "title": f"「{kp_name}」辨析加练 3 题",
         "task_type": "drill", "minutes": 20,
         "reason": "老师指出易错点，按 error_prone 型加练同考点辨析题，不引入超纲内容。"},
        {"op": "advance", "kp_id": kp, "title": "提前复习「真理与检验标准」",
         "task_type": "review", "minutes": 15,
         "reason": f"priority={inst['priority']}，机构策略要求本周先补认识论，建议把该任务提前到期。"},
    ]
    if inst["type"] == "forbidden":
        candidates.append(
            {"op": "replace", "kp_id": kp, "title": "替换为「感性认识与理性认识」基础题 2 道",
             "task_type": "replace", "minutes": 15,
             "reason": "老师标记『禁做』，原任务仅在学生采纳后被替换；替换不得越过平台底线。"})
    diff, dropped, used = [], [], 0
    for item in candidates:
        if used + item["minutes"] <= cap:
            diff.append(item)
            used += item["minutes"]
        else:
            dropped.append({"op": item["op"], "minutes": item["minutes"]})
    return diff, dropped


def _adjudicate(tenant_id: str, user_id: str, inst: dict) -> dict:
    """返回 effective / layers / constraints[] / diff / config_version。

    硬门槛 H6：constraints[] 每项 reason 与 action_hint 非空。
    """
    pref = _kv("user_preference", tenant_id, user_id)
    policy = _kv("org_policy", tenant_id)
    baseline = _kv("platform_baseline", tenant_id)

    layers = {"user_preference": pref, "org_policy": policy, "platform_baseline": baseline}
    effective: dict = {}
    constraints: list = []

    def add_c(key, requested, eff, by, reason, hint):
        assert reason and hint, "constraints[].reason / action_hint 不得为空（H6）"
        constraints.append({"key": key, "requested": requested, "effective": eff,
                            "constrained_by": by, "reason": reason, "action_hint": hint})

    # ① apply_mode：机构「必做重点」被平台底线收紧为 suggest_only（R1 / R2）
    req = "auto_apply" if policy.get("must_do_instruction") else "suggest_only"
    eff = "suggest_only"  # baseline: no_auto_apply + teacher_cannot_force_plan
    effective["apply_mode"] = eff
    if req != eff:
        add_c("instruction.apply_mode", req, eff, "platform",
              "平台底线 G-U06：老师与机构均不得强制改写学生计划，任何重点只能进建议池，"
              "AI 产出默认 draft，仅学生显式采纳后才写入正式资产。",
              "请在收件箱逐条点『纳入计划』后才会写进计划表；如不认同可『忽略』或『稍后』，"
              "也可联系机构老师调整策略。")

    # ② 数值上限取 min（§14.4.1）
    p = int(pref.get("daily_cap_minutes", 60))
    o = int(policy.get("max_daily_minutes", 45))
    eff = min(p, o)
    effective["max_daily_minutes"] = eff
    if eff < p:
        add_c("plan.max_daily_minutes", p, eff, "org",
              f"机构策略将每日学习时长上限设为 {o} 分钟（你设置 {p} 分钟），按三层裁决数值上限取 min 收紧。",
              "可在『我的偏好』调低预期，或联系机构老师申请放宽上限；平台底线项不可调整。")

    # ③ 布尔开关 AND
    p = bool(pref.get("allow_push", True))
    o = bool(policy.get("allow_push", True))
    eff = p and o
    effective["allow_push"] = eff
    if p and not eff:
        add_c("reminder.allow_push", True, False, "org",
              "机构策略关闭了推送（布尔开关按 AND 裁决），避免打扰；站内信与每日摘要仍可用。",
              "请到收件箱查看站内提醒，或联系机构老师开启推送。")

    # ④ 数值下限取 max
    p = int(pref.get("review_interval_days", 1))
    b = int(baseline.get("min_review_interval_days", 2))
    eff = max(p, b)
    effective["review_interval_days"] = eff
    if eff > p:
        add_c("review.interval_days", p, eff, "platform",
              f"平台底线规定最小复习间隔 {b} 天（数值下限取 max），防止过度密集推送。",
              "复习节奏会在采纳后按 1/2/4/7/15 天自动排期，无需手动改。")

    # ⑤ 集合取交集（知识范围白名单）
    p_scope = set(pref.get("knowledge_scope", []))
    o_scope = set(policy.get("knowledge_scope", [])) or p_scope
    inter = sorted(p_scope & o_scope)
    effective["knowledge_scope"] = inter or sorted(p_scope)
    if o_scope and inter != sorted(p_scope):
        add_c("knowledge.scope", sorted(p_scope), inter or sorted(p_scope), "org",
              "机构策略把可用知识范围收紧到马原认识论部分，按三层裁决集合取交集；越界片段全部丢弃。",
              "如需练习其他考点，请联系机构老师调整资料白名单。")

    # ⑥ diff 越界裁剪（E13 / S-18）
    diff, dropped = _build_diff(inst, effective, _kp_name(tenant_id, inst["scope_ref_id"]))
    if dropped:
        add_c("plan.diff.duration", {"dropped": dropped},
              {"cap_minutes": eff, "kept": len(diff)}, "org",
              f"候选 plan diff 累计时长超过每日上限 {effective['max_daily_minutes']} 分钟，"
              f"越界的 {len(dropped)} 条片段已全部丢弃。",
              "采纳后只会写入保留的条目；如需更多练习，请调整每日时长上限或分多天安排。")

    # 生效配置版本（历史不删，§14.10）
    with DB_LOCK:
        row = CONN.execute(
            "SELECT COALESCE(MAX(version),0) AS v FROM effective_config WHERE tenant_id=? AND user_id=?",
            (tenant_id, user_id)).fetchone()
        version = int(row["v"]) + 1
        CONN.execute("INSERT INTO effective_config VALUES (?,?,?,?,?,?,?,?)",
                     (_uid("cfg"), tenant_id, user_id, version,
                      _json_dumps(effective), _json_dumps(layers),
                      _json_dumps(constraints), _now()))

    return {"config_version": version, "layers": layers, "effective": effective,
            "constraints": constraints, "diff": diff}


# ---------------------------------------------------------------------------
# 业务 API
# ---------------------------------------------------------------------------

def _tree(tenant_id: str) -> list:
    with DB_LOCK:
        courses = CONN.execute(
            "SELECT * FROM course WHERE tenant_id=? ORDER BY id", (tenant_id,)).fetchall()
        out = []
        for c in courses:
            chapters = CONN.execute(
                "SELECT * FROM course_chapter WHERE tenant_id=? AND course_id=? ORDER BY order_no",
                (tenant_id, c["id"])).fetchall()
            out.append({
                "id": c["id"], "title": c["title"], "subject": c["subject"], "status": c["status"],
                "chapters": [{"id": ch["id"], "title": ch["title"], "order_no": ch["order_no"]}
                             for ch in chapters],
            })
        return out


def _migrate_material_cols() -> None:
    """资料可见性迁移（幂等）。

    - visibility: 'org' 全机构可见（默认，兼容历史数据） / 'private' 仅上传者可见
    - owner_user_id: 私有资料的归属人；历史数据为 NULL，故历史资料不会被误判为私有
    加列后所有按位置插入的语句已改为显式列名，不受列数变化影响。
    """
    with DB_LOCK:
        cols = {r[1] for r in CONN.execute("PRAGMA table_info(material)")}
        if not cols:
            return
        if "visibility" not in cols:
            CONN.execute("ALTER TABLE material ADD COLUMN visibility TEXT NOT NULL DEFAULT 'org'")
        if "owner_user_id" not in cols:
            CONN.execute("ALTER TABLE material ADD COLUMN owner_user_id TEXT")
        CONN.commit()


def _materials(tenant_id: str, user_id: str | None = None) -> list:
    """本租户内当前用户可见的资料：公开资料 + 自己上传的私有资料。"""
    with DB_LOCK:
        rows = CONN.execute(
            "SELECT * FROM material WHERE tenant_id=? AND status='published' "
            "AND (visibility='org' OR owner_user_id=?) ORDER BY id",
            (tenant_id, user_id)).fetchall()
    return [{"id": r["id"], "title": r["title"], "type": r["type"], "kp_id": r["kp_id"],
             "course_id": r["course_id"], "chapter_id": r["chapter_id"],
             "source_type": r["source_type"], "source_chip": "org",
             "body": r["body"]} for r in rows]


# ---------------------------------------------------------------------------
# 试用款：注册 / 机构发放码 / 身份能力矩阵
# ---------------------------------------------------------------------------

USERNAME_RE = __import__("re").compile(r"^[A-Za-z][A-Za-z0-9_-]{2,23}$")


def _capabilities(role: str) -> dict:
    m = ROLE_MATRIX.get(role, ROLE_MATRIX["self"])
    return {"role": role, "label": m["label"], "landing": m["landing"],
            "tabs": list(m["tabs"]), "features": list(m["features"]),
            "hidden": list(m["hidden"]), "home_title": m["home_title"],
            "home_desc": m["home_desc"], "account_source": m["account_source"]}


def _login_payload(u) -> dict:
    """登录 / 注册成功后统一返回体（前端只认这一种形状）。"""
    return {
        "ok": True, "token": mint_token(u),
        "user": {"id": u["id"], "username": u["username"],
                 "display_name": u["display_name"], "role": u["role"]},
        "tenant": _org_of(u["tenant_id"]),
        "capabilities": _capabilities(u["role"]),
        "hint": "tenant_id 由 token 解析，请求体/查询串里的 tenant_id 一律忽略",
    }


def _provision_personal_tenant(tenant_id: str, display_name: str) -> None:
    """自助注册的个人自学用户：独立租户 + 从「个人自学」模板复制一套可学内容。

    不能给空壳租户——否则注册完 bootstrap 没有课程/讲义/题目，学习链路直接不可用。
    模板只复制只读内容（课程/章节/知识点/讲义/题目），不复制他人笔记与计划。
    """
    with DB_LOCK:
        CONN.execute("INSERT INTO org VALUES (?,?,?)",
                     (tenant_id, display_name + "的自学空间",
                      _json_dumps({"slogan": "我的自学空间", "subject": "考研政治·马原",
                                   "primary": MAIN_ACCENT, "term": "自学"})))
        for row in CONN.execute(
                "SELECT * FROM course WHERE tenant_id='t-self'").fetchall():
            CONN.execute("INSERT INTO course VALUES (?,?,?,?,?)",
                         (tenant_id + "-" + row["id"], tenant_id, row["title"],
                          row["subject"], row["status"]))
        for row in CONN.execute(
                "SELECT * FROM course_chapter WHERE tenant_id='t-self'").fetchall():
            CONN.execute("INSERT INTO course_chapter VALUES (?,?,?,?,?)",
                         (tenant_id + "-" + row["id"], tenant_id,
                          tenant_id + "-" + row["course_id"], row["title"], row["order_no"]))
        for row in CONN.execute(
                "SELECT * FROM knowledge_point WHERE tenant_id='t-self'").fetchall():
            CONN.execute("INSERT INTO knowledge_point VALUES (?,?,?,?)",
                         (tenant_id + "-" + row["id"], tenant_id,
                          tenant_id + "-" + row["course_id"], row["name"]))
        for row in CONN.execute(
                "SELECT * FROM material WHERE tenant_id='t-self'").fetchall():
            def pref(v):
                return tenant_id + "-" + v if v else None
            CONN.execute("INSERT INTO material (id,tenant_id,course_id,chapter_id,kp_id,"
                         "title,type,body,source_type,status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (pref(row["id"]), tenant_id, pref(row["course_id"]),
                          pref(row["chapter_id"]), pref(row["kp_id"]),
                          row["title"], row["type"], row["body"], row["source_type"],
                          row["status"]))
        for row in CONN.execute(
                "SELECT * FROM question WHERE tenant_id='t-self'").fetchall():
            CONN.execute("INSERT INTO question VALUES (?,?,?,?,?,?,?,?)",
                         (tenant_id + "-" + row["id"], tenant_id,
                          tenant_id + "-" + row["kp_id"] if row["kp_id"] else None,
                          row["stem"], row["options_json"], row["answer"],
                          row["analysis"], row["difficulty"]))


def api_register(body: dict, handler) -> tuple[int, dict]:
    """注册试用账号。

    两条路径：
      1) 不带发放码 → 个人自学（自助注册，独立租户 + 自学模板内容）；
      2) 带机构发放码 → 身份与租户【完全由码决定】，成为机构老师或学员。
    ★ 红线：body 里的 tenant_id / role 一律忽略并回显，绝不影响账号归属。
    """
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    display_name = str(body.get("display_name", "")).strip()
    code = str(body.get("invite_code", "")).strip().upper()
    ignored = {k: body.get(k) for k in ("tenant_id", "role") if k in body}

    if not USERNAME_RE.match(username):
        raise HttpError(400, "BAD_REQUEST", "账号需 3–24 位，以字母开头，仅含字母/数字/下划线/连字符")
    if len(password) < 8 or not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        raise HttpError(400, "BAD_REQUEST", "口令至少 8 位，且同时包含字母与数字")
    if not display_name or len(display_name) > 20:
        raise HttpError(400, "BAD_REQUEST", "昵称需 1–20 个字符")

    with DB_LOCK:
        # 登录按 username 单列查询，故必须【全局唯一】，不能只判同租户
        if CONN.execute("SELECT 1 FROM app_user WHERE username=?", (username,)).fetchone():
            raise HttpError(409, "CONFLICT", "该账号已被占用，请换一个")

        if code:
            inv = CONN.execute("SELECT * FROM trial_invite WHERE code=?", (code,)).fetchone()
            if not inv or inv["status"] != "active":
                raise HttpError(400, "BAD_REQUEST", "发放码无效，请向机构管理员索取")
            if inv["used"] >= inv["quota"]:
                raise HttpError(409, "CONFLICT", "该发放码名额已用完，请向机构索取新码")
            if inv["expire_at"] and inv["expire_at"] < _now():
                raise HttpError(409, "CONFLICT", "该发放码已过期，请向机构索取新码")
            tenant_id, role = inv["tenant_id"], inv["role"]
            org_exists = CONN.execute("SELECT 1 FROM org WHERE tenant_id=?",
                                      (tenant_id,)).fetchone()
            if role not in ("teacher", "student") or not org_exists:
                raise HttpError(400, "BAD_REQUEST", "发放码身份配置异常")
        else:
            role = "self"
            tenant_id = "t-personal-" + secrets.token_hex(5)

        uid = "u-" + secrets.token_hex(6)
        if role == "self":
            _provision_personal_tenant(tenant_id, display_name)
        CONN.execute("INSERT INTO app_user (id, tenant_id, username, password_hash,"
                     " display_name, role, phone_masked) VALUES (?,?,?,?,?,?,?)",
                     (uid, tenant_id, username, identity.hash_password(password),
                      display_name, role, identity.mask_phone(username) or None))
        identity.link_existing_user(CONN, uid, tenant_id, username, role, display_name,
                                    source="self_signup" if role == "self" else "invite_code")
        CONN.execute("INSERT INTO account_profile VALUES (?,?,?,?,?)",
                     (uid, tenant_id, "self_register" if role == "self" else "invite_code",
                      code or None, _now()))
        if role == "student":
            cl = CONN.execute("SELECT id FROM class WHERE tenant_id=? ORDER BY id LIMIT 1",
                              (tenant_id,)).fetchone()
            if cl:
                CONN.execute("INSERT OR IGNORE INTO enrollment VALUES (?,?,?,?,?)",
                             (tenant_id, cl["id"], uid, "active", _later(365)))
                CONN.execute("INSERT OR IGNORE INTO grant_license VALUES (?,?,?,?)",
                             (tenant_id, uid, "active", _later(365)))
        elif role == "teacher":
            cl = CONN.execute("SELECT id FROM class WHERE tenant_id=? ORDER BY id LIMIT 1",
                              (tenant_id,)).fetchone()
            if cl:
                CONN.execute("INSERT OR IGNORE INTO teacher_class VALUES (?,?,?,?,?)",
                             (tenant_id, cl["id"], uid, "note_publish", "active"))
        if code:
            CONN.execute("UPDATE trial_invite SET used=used+1 WHERE code=?", (code,))
        CONN.commit()
        u = CONN.execute("SELECT * FROM app_user WHERE id=?", (uid,)).fetchone()
    _log("register_ok", {"tenant_id": tenant_id, "user_id": uid, "username": username},
         "role=%s source=%s" % (role, "invite" if code else "self"))
    out = _login_payload(u)
    out["ignored_body_fields"] = ignored   # 回显伪造字段，证明其不生效
    out["registered"] = True
    return 200, out


def api_org_invites(ctx: dict, body: dict, method: str) -> tuple[int, dict]:
    """机构试用账号：查看 / 新建老师与学员发放码（登录身份不同的核心差异之一）。"""
    t = ctx["tenant_id"]
    with DB_LOCK:
        if method == "POST":
            role = str(body.get("role", "")).strip()
            try:
                quota = int(body.get("quota", 1))
            except (TypeError, ValueError):
                quota = 1
            if role not in ("teacher", "student"):
                raise HttpError(400, "BAD_REQUEST", "只能发放 teacher / student 身份")
            if quota < 1 or quota > 500:
                raise HttpError(400, "BAD_REQUEST", "名额需在 1–500 之间")
            code = "%s-%s-%s" % (t.replace("t-", "").upper(), role.upper(),
                                 secrets.token_hex(3).upper())
            CONN.execute("INSERT INTO trial_invite VALUES (?,?,?,?,?,?,?,?,?)",
                         (code, t, role, quota, 0, "active", ctx["user_id"],
                          _now(), _later(INVITE_TTL_DAYS)))
            CONN.commit()
            return 200, {"ok": True, "code": code, "role": role, "quota": quota,
                         "expire_at": _later(INVITE_TTL_DAYS),
                         "hint": "把此码发给对应老师/学员，对方在注册页凭码注册"}
        rows = CONN.execute(
            "SELECT code,role,quota,used,status,created_at,expire_at FROM trial_invite "
            "WHERE tenant_id=? ORDER BY created_at DESC,code", (t,)).fetchall()
    return 200, {"ok": True, "tenant_id": t,
                 "invites": [dict(r) for r in rows],
                 "hint": "发放码决定新账号的机构与身份；注册者无法自选 tenant_id / role"}


def _role_gate(ctx: dict, path: str) -> None:
    """接口级身份闸门：前端隐藏入口只是体验，真正的授权在这里。"""
    for prefix, allowed in ROLE_GATES.items():
        if path.startswith(prefix) and ctx["role"] not in allowed:
            m = ROLE_MATRIX.get(ctx["role"], {})
            raise HttpError(403, "FORBIDDEN", "当前身份无权访问该链路", constraints=[{
                "key": "role.capability", "effective": ctx["role"],
                "required": sorted(allowed), "constrained_by": "platform",
                "reason": "「%s」身份的功能链路不含此接口；服务端按角色闸门拦截，前端隐藏入口不改变授权。"
                          % m.get("label", ctx["role"]),
                "action_hint": "请切换到对应身份的账号，或回到自己的工作台。",
            }], extra={"required_roles": sorted(allowed),
                       "your_role": ctx["role"], "your_features": m.get("features", [])})


def _resolve_tenant_code(code: str) -> str:
    """机构短码 → tenant_id：支持 tenant_id 本身或机构显示名精确匹配。

    机构码只用来「缩小登录查找范围」，不构成授权——真正的授权仍由口令校验 + token 决定。
    """
    with DB_LOCK:
        r = CONN.execute("SELECT tenant_id FROM org WHERE tenant_id=?", (code,)).fetchone()
        if not r:
            r = CONN.execute("SELECT tenant_id FROM org WHERE name=?", (code,)).fetchone()
    if not r:
        raise HttpError(400, "BAD_REQUEST", "机构码不存在，请向管理员确认")
    return r["tenant_id"]


def api_login(body: dict, handler) -> tuple[int, dict]:
    """登录：机构码（可选）→ 定位候选账号 → 逐条校验口令 → 命中后按需升级哈希。

    修复点（P0）：原实现用 ``WHERE username=? AND password_hash=?`` 单条比对，
    多机构存在同名登录名时会串到别的机构；且口令哈希直接拼进 SQL 有侧信道。
    现在改为「先按 tenant 收敛候选 → 本地常数时间校验」。
    """
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    tenant_code = str(body.get("tenant_code") or body.get("tenant") or "").strip()
    if not username or not password:
        raise HttpError(400, "BAD_REQUEST", "账号与口令均为必填")
    u = None
    with DB_LOCK:
        if tenant_code:
            tid = _resolve_tenant_code(tenant_code)
            rows = CONN.execute("SELECT * FROM app_user WHERE tenant_id=? AND username=?",
                                (tid, username)).fetchall()
        else:
            rows = CONN.execute("SELECT * FROM app_user WHERE username=?",
                                (username,)).fetchall()
        matched = [r for r in rows if identity.verify_password(password, r["password_hash"])]
        if len(matched) > 1:
            raise HttpError(409, "TENANT_REQUIRED", "该登录名存在于多个机构，请指定机构码",
                            extra={"tenants": [
                                {"tenant_id": r["tenant_id"],
                                 "name": (CONN.execute("SELECT name FROM org WHERE tenant_id=?",
                                                       (r["tenant_id"],)).fetchone() or [""])[0]}
                                for r in matched]})
        if matched:
            u = matched[0]
            if identity.needs_upgrade(u["password_hash"]):
                # 旧格式（无盐 sha256）登录成功即静默升级，用户无感
                CONN.execute("UPDATE app_user SET password_hash=? WHERE id=?",
                             (identity.hash_password(password), u["id"]))
                CONN.commit()
    if not u:
        _log("login_failed", extra=f"username={username}")
        raise HttpError(401, "UNAUTHORIZED", "账号或口令错误（演示统一口令 trial2026）")
    # 无状态自签名 token：发布沙箱多副本 / 冷启动下，鉴权不依赖进程内的 auth_session 表
    ctx = {"tenant_id": u["tenant_id"], "username": u["username"], "user_id": u["id"]}
    _log("login_ok", ctx, f"role={u['role']}")
    return 200, _login_payload(u)


def api_bootstrap(ctx: dict, query: dict) -> tuple[int, dict]:
    t = ctx["tenant_id"]
    with DB_LOCK:
        teachers = CONN.execute(
            "SELECT id,display_name,role FROM app_user WHERE tenant_id=? AND role='teacher' ORDER BY id",
            (t,)).fetchall()
        kps = CONN.execute(
            "SELECT id,name FROM knowledge_point WHERE tenant_id=? ORDER BY id", (t,)).fetchall()
        questions = CONN.execute(
            "SELECT id,kp_id,stem,difficulty FROM question WHERE tenant_id=? ORDER BY id",
            (t,)).fetchall()
        classes = CONN.execute(
            "SELECT id,name,term FROM class WHERE tenant_id=? ORDER BY id", (t,)).fetchall()
        plan = CONN.execute(
            "SELECT * FROM plan_item WHERE tenant_id=? AND user_id=? ORDER BY adopted_at,id",
            (t, ctx["user_id"])).fetchall() if ctx["role"] == "student" else []
        reminders = CONN.execute(
            "SELECT * FROM notification WHERE tenant_id=? AND user_id=? ORDER BY created_at,id",
            (t, ctx["user_id"])).fetchall() if ctx["role"] == "student" else []
    return 200, {
        "ok": True,
        "tenant": _org_of(t),
        "tenant_source": "token(auth_session)",
        "ignored_query_tenant_id": query.get("tenant_id"),  # 回显伪造值，证明被忽略
        "user": {"id": ctx["user_id"], "username": ctx["username"],
                 "display_name": ctx["display_name"], "role": ctx["role"]},
        "capabilities": _capabilities(ctx["role"]),
        "source_chips": SRC_CHIPS, "main_accent": MAIN_ACCENT,
        "courses": _tree(t),
        "materials": _materials(t),
        "knowledge_points": [{"id": r["id"], "name": r["name"]} for r in kps],
        "questions": [{"id": r["id"], "kp_id": r["kp_id"], "stem": r["stem"],
                       "difficulty": r["difficulty"]} for r in questions],
        "classes": [{"id": r["id"], "name": r["name"], "term": r["term"]} for r in classes],
        "teachers": [{"id": r["id"], "display_name": _mask(r["display_name"]),
                      "role": r["role"]} for r in teachers],
        "plan": [{"id": r["id"], "title": r["title"], "kp_id": r["kp_id"],
                  "due_at": r["due_at"], "minutes": r["minutes"],
                  "source": r["source"], "source_chip": SRC_CHIPS.get(r["source"], {}).get("label"),
                  "status": r["status"], "review_at": r["review_at"]} for r in plan],
        "reminders": [{"id": r["id"], "type": r["type"], "title": r["title"],
                       "channel": r["channel"], "ref_id": r["ref_id"]} for r in reminders],
    }


def api_materials(ctx: dict, query: dict) -> tuple[int, dict]:
    t = ctx["tenant_id"]
    mats = _materials(t, ctx["user_id"])
    return 200, {
        "ok": True, "tenant_id": t, "tenant_source": "token(auth_session)",
        "ignored_query_tenant_id": query.get("tenant_id"),
        "count": len(mats), "materials": mats,
    }


def api_material_detail(ctx: dict, material_id: str) -> tuple[int, dict]:
    t = ctx["tenant_id"]
    with DB_LOCK:
        r = CONN.execute("SELECT * FROM material WHERE id=?", (material_id,)).fetchone()
    if not r:
        raise HttpError(404, "NOT_FOUND", f"资料 {material_id} 不存在")
    if r["tenant_id"] != t:
        raise HttpError(403, "FORBIDDEN", "跨机构访问资料被拦截", constraints=[{
            "key": "tenant.isolation", "requested": r["tenant_id"], "effective": t,
            "constrained_by": "platform",
            "reason": f"平台底线 G1：资料 {material_id} 属于租户 {r['tenant_id']}，"
                      f"当前会话租户为 {t}；tenant_id 全表隔离 + RLS，跨机构访问一律 403。",
            "action_hint": "请切换为本机构账号登录后访问；请求体/查询串里伪造的 tenant_id 一律忽略。",
        }], extra={"enforced_tenant_id": t, "resource_tenant_id": r["tenant_id"]})
    if (r["visibility"] or "org") != "org" and r["owner_user_id"] != ctx["user_id"]:
        raise HttpError(403, "FORBIDDEN", "该资料为私有资料，仅上传者可见", constraints=[{
            "key": "material.visibility", "visibility": r["visibility"],
            "reason": "私有资料仅上传者本人可读，同机构其他成员亦不可见。",
            "action_hint": "如需共享，请让上传者把可见性改为「全机构可见」。",
        }])
    return 200, {"ok": True, "material": {
        "id": r["id"], "tenant_id": r["tenant_id"], "title": r["title"], "type": r["type"],
        "kp_id": r["kp_id"], "course_id": r["course_id"], "chapter_id": r["chapter_id"],
        "source_type": r["source_type"], "source_chip": "org", "body": r["body"],
        "visibility": r["visibility"] or "org"}}


def api_create_material(ctx: dict, body: dict) -> tuple[int, dict]:
    """上传资料：org_trial / teacher / self 可用，机构学员 403。

    隔离要点：
    - tenant_id 只取 token 上下文；请求体里伪造的 tenant_id 一律忽略
    - 关联的课程/知识点必须属于本租户，否则 400（防止把资料挂到别家课程上）
    - 写入即 published，仅本租户可见；跨机构详情访问由 api_material_detail 403 拦截
    - 个人自学（self）写入 source_type=mine，归属其 t-personal 租户（1 租户 = 1 自然人）
    """
    role = ctx.get("role")
    if role not in ("org_trial", "teacher", "self"):
        raise HttpError(403, "FORBIDDEN", "当前角色无权上传资料（机构学员不可上传）")
    t = ctx["tenant_id"]
    title = str(body.get("title") or "").strip()
    content = str(body.get("body") or "").strip()
    if not title:
        raise HttpError(400, "INVALID_ARGUMENT", "title 不能为空")
    if not content:
        raise HttpError(400, "INVALID_ARGUMENT", "body 不能为空")
    if len(title) > 120:
        raise HttpError(400, "INVALID_ARGUMENT", "title 过长（上限 120 字）")
    if len(content) > 200000:
        raise HttpError(400, "INVALID_ARGUMENT", "正文过长（上限 20 万字）")
    mtype = (str(body.get("type") or "").strip() or "讲义")[:20]

    def _opt(name):
        v = body.get(name)
        v = str(v).strip() if v is not None else ""
        return v or None

    course_id, chapter_id, kp_id = _opt("course_id"), _opt("chapter_id"), _opt("kp_id")
    src = "mine" if role == "self" else "org"
    # 可见性：org=全机构可见（默认）；private=仅上传者本人可见（老师私密资料）
    vis = (str(body.get("visibility") or "org").strip().lower() or "org")
    if vis not in ("org", "private"):
        raise HttpError(400, "INVALID_ARGUMENT", "visibility 只能是 org 或 private")
    import uuid as _uuid   # 模块内其他函数用的是局部导入，此处同样局部引入
    with DB_LOCK:
        if course_id and not CONN.execute(
                "SELECT 1 FROM course WHERE tenant_id=? AND id=?", (t, course_id)).fetchone():
            raise HttpError(400, "INVALID_ARGUMENT", "课程不属于本机构")
        if kp_id and not CONN.execute(
                "SELECT 1 FROM knowledge_point WHERE tenant_id=? AND id=?", (t, kp_id)).fetchone():
            raise HttpError(400, "INVALID_ARGUMENT", "知识点不属于本机构")
        mid = "m-" + _uuid.uuid4().hex[:12]
        CONN.execute(
            "INSERT INTO material (id,tenant_id,course_id,chapter_id,kp_id,title,type,body,"
            "source_type,status,visibility,owner_user_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, t, course_id, chapter_id, kp_id, title, mtype, content, src, "published",
             vis, ctx["user_id"]))
        CONN.commit()
    return 201, {"ok": True, "material": {
        "id": mid, "tenant_id": t, "title": title, "type": mtype,
        "course_id": course_id, "chapter_id": chapter_id, "kp_id": kp_id,
        "source_type": src, "visibility": vis, "status": "published",
        "body_len": len(content)}}


# ---- 文件上传转资料（方案 B：只留解析后的正文，不落盘、不保存原件）----
MAX_UPLOAD_BYTES = 6 * 1024 * 1024      # 单文件 6MB（base64 后约 8MB）
MAX_MATERIAL_CHARS = 200_000            # 入库正文上限，防止超大 PDF 撑爆库
UPLOAD_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv"}
UPLOAD_ALLOWED_EXTS = UPLOAD_TEXT_EXTS | {".pdf", ".docx"}


def _extract_doc_text(data: bytes, ext: str) -> tuple[str, str]:
    """从文件字节抽取正文，返回 (text, error)。优先零依赖实现，PDF 走可选 pypdf。"""
    import io
    import zipfile
    from xml.etree import ElementTree as _ET

    if ext in UPLOAD_TEXT_EXTS:
        for enc in ("utf-8", "utf-8-sig", "gbk"):
            try:
                return data.decode(enc), ""
            except UnicodeDecodeError:
                continue
        return "", "文本编码无法识别，请另存为 UTF-8"
    if ext == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                xml = z.read("word/document.xml")
            root = _ET.fromstring(xml)
            parts = []
            for el in root.iter():
                if el.tag.endswith("}p"):
                    parts.append("\n")
                elif el.tag.endswith("}t") and el.text:
                    parts.append(el.text)
            return "".join(parts).strip(), ""
        except Exception:
            return "", "DOCX 解析失败（文件可能损坏或加密）"
    if ext == ".pdf":
        try:
            import pypdf
        except ImportError:
            return "", "服务端缺少 PDF 解析组件（pypdf），请改用 TXT/DOCX 上传"
        try:
            reader = pypdf.PdfReader(io.BytesIO(data))
            if getattr(reader, "is_encrypted", False):
                return "", "PDF 已加密，无法解析正文"
            return ("\n".join((p.extract_text() or "") for p in reader.pages)).strip(), ""
        except Exception:
            return "", "PDF 解析失败（若为扫描件，无文字层可直接提取）"
    return "", "不支持的文件类型"


def api_upload_material(ctx: dict, body: dict) -> tuple:
    """POST /api/materials/upload：上传 PDF/Word/TXT/Markdown，解析正文后建成资料。

    方案 B：只把解析出的正文写入 material.body，不落盘、不留原件，因此没有
    文件服务暴露面，AI 检索可直接命中。权限 / 可见性 / 租户校验全部复用
    api_create_material，避免两套逻辑产生分歧。
    """
    if ctx.get("role") not in ("org_trial", "teacher", "self"):
        raise HttpError(403, "FORBIDDEN", "当前角色无权上传资料（机构学员不可上传）")
    filename = str(body.get("filename") or "").strip()
    b64 = body.get("content_b64") or ""
    if not filename or not isinstance(b64, str) or not b64.strip():
        raise HttpError(400, "INVALID_ARGUMENT", "需要 filename 与 content_b64",
                        constraints=[{"key": "upload.fields",
                                      "required": ["filename", "content_b64"]}])
    ext = os.path.splitext(filename)[1].lower()
    if ext not in UPLOAD_ALLOWED_EXTS:
        raise HttpError(400, "INVALID_ARGUMENT",
                        "仅支持 PDF / Word(.docx) / TXT / Markdown / CSV",
                        constraints=[{"key": "upload.ext",
                                      "allowed": sorted(UPLOAD_ALLOWED_EXTS)}])
    if len(b64) > MAX_UPLOAD_BYTES * 2:
        raise HttpError(413, "FILE_TOO_LARGE", "文件超过 6MB 上限")
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception:
        raise HttpError(400, "INVALID_ARGUMENT", "content_b64 不是合法 base64")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HttpError(413, "FILE_TOO_LARGE", "文件超过 6MB 上限")
    text, err = _extract_doc_text(raw, ext)
    if err:
        raise HttpError(400, "PARSE_FAILED", err,
                        constraints=[{"key": "upload.parse", "ext": ext}])
    text = (text or "").strip()
    if len(text) < 20:
        raise HttpError(400, "PARSE_FAILED", "未能从文件中提取到有效正文（至少 20 字）")
    truncated = len(text) > MAX_MATERIAL_CHARS
    text = text[:MAX_MATERIAL_CHARS]
    title = str(body.get("title") or os.path.splitext(filename)[0]).strip()[:120] or "未命名资料"
    status, obj = api_create_material(ctx, {
        "title": title, "body": text,
        "type": str(body.get("type") or "文档"),
        "visibility": body.get("visibility"),
        "course_id": body.get("course_id"), "kp_id": body.get("kp_id"),
    })
    obj["source_file"] = {"filename": filename, "ext": ext, "bytes": len(raw),
                          "chars": len(text), "truncated": truncated}
    return status, obj


def api_teacher_instructions(ctx: dict, body: dict) -> tuple[int, dict]:
    """★ 老师发重点：按班级扇出 + 生成 delivery 与 plan 建议（不写 plan_item）。"""
    if ctx["role"] != "teacher":
        raise HttpError(403, "FORBIDDEN", "仅机构老师可发布重点")
    t = ctx["tenant_id"]
    class_id = str(body.get("class_id", "")).strip()
    inst_type = str(body.get("type", "error_prone")).strip()
    scope_type = str(body.get("scope_type", "kp")).strip()
    scope_ref_id = str(body.get("scope_ref_id", "")).strip() or None
    priority = str(body.get("priority", "P1")).strip()
    content = str(body.get("content", "")).strip()
    valid_types = {"must_read", "error_prone", "forbidden", "plan_adjust"}
    if inst_type not in valid_types:
        raise HttpError(400, "BAD_REQUEST", f"type 需为 {sorted(valid_types)} 之一")
    if not content:
        raise HttpError(400, "BAD_REQUEST", "重点内容 content 不能为空")

    with DB_LOCK:
        tc = CONN.execute(
            "SELECT * FROM teacher_class WHERE tenant_id=? AND class_id=? AND teacher_id=? AND status='active'",
            (t, class_id, ctx["user_id"])).fetchone()
        cls = CONN.execute("SELECT * FROM class WHERE id=?", (class_id,)).fetchone()
        if cls and cls["tenant_id"] != t:
            raise HttpError(403, "FORBIDDEN", "跨机构班级访问被拦截", constraints=[{
                "key": "tenant.isolation", "requested": cls["tenant_id"], "effective": t,
                "constrained_by": "platform",
                "reason": "平台底线 G1：该班级属于其他机构，tenant_id 隔离不允许跨机构任教。",
                "action_hint": "请切换到本机构老师账号，或联系机构管理员申请任教授权。",
            }])
        if not tc or tc["scope"] not in ("note_publish", "full"):
            raise HttpError(403, "FORBIDDEN", "该班级未授予你发布重点的权限（teacher_class.scope）")
        students = CONN.execute(
            "SELECT user_id FROM enrollment WHERE tenant_id=? AND class_id=? AND status='active'",
            (t, class_id)).fetchall()
        if not students:
            raise HttpError(400, "BAD_REQUEST", "该班级暂无在班学生，无法扇出")
        # 默认知识点：本租户第一个；校验 scope_ref_id 属于本租户
        if scope_ref_id:
            kp = CONN.execute(
                "SELECT id FROM knowledge_point WHERE tenant_id=? AND id=?",
                (t, scope_ref_id)).fetchone()
            if not kp:
                raise HttpError(403, "FORBIDDEN", "知识点不在本机构知识范围内")
        else:
            first = CONN.execute(
                "SELECT id FROM knowledge_point WHERE tenant_id=? ORDER BY id LIMIT 1", (t,)).fetchone()
            scope_ref_id = first["id"] if first else None
        first_mat = CONN.execute(
            "SELECT id FROM material WHERE tenant_id=? ORDER BY id LIMIT 1", (t,)).fetchone()

    source_ref = {"course_id": None, "chapter_id": None, "timestamp_ms": 755000,
                  "material_id": first_mat["id"] if first_mat else None}
    inst_id, note_id = _uid("inst"), _uid("note")
    deliveries, suggestions = [], []
    kp_name = _kp_name(t, scope_ref_id)

    with DB_LOCK:
        with CONN:
            # 老师笔记（演示简化：手写纯文字重点免人审直发，见架构文档 D9 / Q3）
            CONN.execute(
                "INSERT INTO teacher_note VALUES (?,?,?,?,?,?,?,?,?)",
                (note_id, t, ctx["user_id"], class_id, f"张老师重点·{kp_name}",
                 content, "published", 1, _now()))
            CONN.execute(
                "INSERT INTO teacher_instruction VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (inst_id, t, ctx["user_id"], class_id, note_id, inst_type, scope_type,
                 scope_ref_id, priority, content, _json_dumps(source_ref), "teacher",
                 _later(7), "published", _now()))
            for s in students:
                uid = s["user_id"]
                # ① 按人扇出 delivery（幂等键，一人一行）
                CONN.execute(
                    "INSERT INTO instruction_delivery VALUES (?,?,?,?,?,?,?,?,?)",
                    (_uid("idel"), t, inst_id, uid, class_id,
                     _idem(t, inst_id, uid), "sent", None, _now()))
                CONN.execute(
                    "INSERT INTO teacher_note_delivery VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_uid("ndel"), t, note_id, 1, uid, class_id,
                     _idem(t, note_id, 1, uid), "sent", 1, None, None, _now()))
                # ② 三层裁决 → 建议池（status=draft，不写 plan_item）
                adj = _adjudicate(t, uid, {"type": inst_type, "scope_ref_id": scope_ref_id,
                                           "priority": priority, "content": content})
                sid = _uid("sug")
                channels = ["inbox"]
                if priority in ("P0", "P1") and adj["effective"]["allow_push"]:
                    channels.append("push")
                CONN.execute(
                    "INSERT INTO plan_suggestion VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, t, uid, inst_id, adj["config_version"],
                     _json_dumps(adj["layers"]), _json_dumps(adj["constraints"]),
                     _json_dumps(adj["diff"]), "draft", None, None, _later(7),
                     _idem(t, inst_id, uid, "sug"), _now()))
                for ch in channels:
                    CONN.execute(
                        "INSERT INTO notification VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (_uid("ntf"), t, uid, "teacher_instruction", inst_id,
                         f"张老师发布了重点：{content[:24]}…",
                         f"类型={inst_type} 范围={kp_name} 优先级={priority}",
                         ch, "sent", _now()))
                # 每日摘要合并（当天一人一条，防打扰）
                CONN.execute(
                    "INSERT OR IGNORE INTO daily_digest VALUES (?,?,?,?,?)",
                    (t, uid, date.today().isoformat(), _json_dumps([inst_id]), "pending"))
                deliveries.append({"student_user_id": uid, "idempotent_key": _idem(t, inst_id, uid),
                                   "channels": channels})
                suggestions.append({
                    "suggestion_id": sid, "student_user_id": uid,
                    "config_version": adj["config_version"],
                    "constraints": adj["constraints"], "diff": adj["diff"],
                    "status": "draft"})
            _audit(t, ctx, "teacher_instruction_published", inst_id,
                   {"class_id": class_id, "type": inst_type, "fanout": len(students)})
    _log("teacher_instruction_published", ctx,
         f"class={class_id} type={inst_type} fanout={len(students)}")
    return 200, {
        "ok": True, "instruction_id": inst_id, "note_id": note_id,
        "class_id": class_id, "type": inst_type, "scope_ref_id": scope_ref_id,
        "scope_name": kp_name, "priority": priority, "source_chip": "teacher",
        "fanout_count": len(students), "deliveries": deliveries,
        "suggestions": suggestions,
        "adjudication": {
            "formula": "用户偏好 ∩ 机构策略 ∩ 平台底线",
            "apply_mode": "suggest_only",
            "note": "重点只进建议池（draft），未写任何 plan_item；学生需逐条采纳。",
            "constraints": suggestions[0]["constraints"] if suggestions else [],
        },
        "digest_merged": True,
        "push_suppressed_by_policy": not any("push" in d["channels"] for d in deliveries),
    }


def api_student_inbox(ctx: dict) -> tuple[int, dict]:
    if ctx["role"] != "student":
        raise HttpError(403, "FORBIDDEN", "仅学生可查看收件箱")
    t, u = ctx["tenant_id"], ctx["user_id"]
    with DB_LOCK:
        ntfs = CONN.execute(
            "SELECT * FROM notification WHERE tenant_id=? AND user_id=? ORDER BY created_at,id",
            (t, u)).fetchall()
        sugs = CONN.execute(
            "SELECT * FROM plan_suggestion WHERE tenant_id=? AND user_id=? AND status IN ('draft','snoozed') "
            "ORDER BY created_at,id", (t, u)).fetchall()
        insts = {r["id"]: dict(r) for r in CONN.execute(
            "SELECT * FROM teacher_instruction WHERE tenant_id=?", (t,)).fetchall()}
    items = []
    for s in sugs:
        inst = insts.get(s["instruction_id"], {})
        items.append({
            "suggestion_id": s["id"], "instruction_id": s["instruction_id"],
            "type": inst.get("type"), "priority": inst.get("priority"),
            "scope_name": _kp_name(t, inst.get("scope_ref_id")),
            "content": inst.get("content", ""), "source_chip": "teacher",
            "status": s["status"], "config_version": s["config_version"],
            "constraints": json.loads(s["constraints_json"]),
            "diff": json.loads(s["diff_json"]), "expires_at": s["expires_at"],
        })
    return 200, {
        "ok": True, "tenant_id": t, "user_id": u,
        "reminders": [{"id": r["id"], "type": r["type"], "title": r["title"],
                       "channel": r["channel"], "digest": r["digest"], "ref_id": r["ref_id"]}
                      for r in ntfs],
        "suggestions": items,
        "inbox_count": len(ntfs) + len(items),
        "hint": "待采纳建议均为 draft，点『纳入计划』后才写 plan_item(source=teacher)",
    }


def api_adopt(ctx: dict, suggestion_id: str) -> tuple[int, dict]:
    """★ 纳入计划：幂等。重复采纳返回同一组 plan_item_id，不重复写入。"""
    if ctx["role"] != "student":
        raise HttpError(403, "FORBIDDEN", "仅学生可采纳建议")
    t, u = ctx["tenant_id"], ctx["user_id"]
    with DB_LOCK:
        s = CONN.execute("SELECT * FROM plan_suggestion WHERE id=?", (suggestion_id,)).fetchone()
        if not s:
            raise HttpError(404, "NOT_FOUND", f"建议 {suggestion_id} 不存在")
        if s["tenant_id"] != t or s["user_id"] != u:
            raise HttpError(403, "FORBIDDEN", "跨账号/跨机构采纳被拦截", constraints=[{
                "key": "owner.isolation", "requested": s["tenant_id"], "effective": t,
                "constrained_by": "platform",
                "reason": "个人私有数据额外 user_id 硬过滤（§13.13.2），该建议不属于当前会话用户。",
                "action_hint": "请切换为接收该重点的学生账号后再采纳。",
            }])
        # 幂等：已有 plan_item 直接返回
        existing = CONN.execute(
            "SELECT id,title FROM plan_item WHERE tenant_id=? AND suggestion_id=? ORDER BY diff_index",
            (t, suggestion_id)).fetchall()
        if existing:
            return 200, {"ok": True, "already": True, "source": "teacher",
                         "plan_item_ids": [r["id"] for r in existing],
                         "count": len(existing),
                         "hint": "幂等命中：重复采纳未产生任何新 plan_item"}
        diff = json.loads(s["diff_json"])
        if s["status"] not in ("draft", "snoozed"):
            raise HttpError(409, "CONFLICT", f"建议当前状态 {s['status']} 不可采纳")
        ids = []
        with CONN:
            for i, d in enumerate(diff):
                pid = _uid("pi")
                CONN.execute(
                    "INSERT INTO plan_item VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, t, u, d["title"], d["kp_id"], d["task_type"], _due(2 + i),
                     d["minutes"], "teacher", _json_dumps({"op": d["op"], "reason": d["reason"]}),
                     s["instruction_id"], suggestion_id, i, "pending",
                     _due(2 + i), _now()))
                ids.append(pid)
            CONN.execute(
                "UPDATE plan_suggestion SET status='adopted', decision_at=?, plan_item_ids_json=? WHERE id=?",
                (_now(), _json_dumps(ids), suggestion_id))
            CONN.execute(
                "UPDATE instruction_delivery SET status='acked', ack_at=? "
                "WHERE tenant_id=? AND instruction_id=? AND student_user_id=?",
                (_now(), t, s["instruction_id"], u))
            CONN.execute(
                "INSERT INTO plan_change_log VALUES (?,?,?,?,?,?,?)",
                (_uid("pcl"), t, f"plan:{u}", _json_dumps(diff), "student",
                 "adopt teacher_instruction (source=teacher)", _now()))
            _audit(t, ctx, "plan_suggestion_adopted", suggestion_id,
                   {"plan_item_ids": ids, "source": "teacher"})
    _log("plan_suggestion_adopted", ctx, f"suggestion={suggestion_id} items={len(ids)}")
    return 200, {"ok": True, "already": False, "source": "teacher",
                 "plan_item_ids": ids, "count": len(ids),
                 "plan_diff_applied": diff,
                 "hint": "已采纳：plan_item 留痕 source=teacher，复习调度按 1/2/4/7/15 天联动"}


def api_student_plan(ctx: dict) -> tuple[int, dict]:
    if ctx["role"] != "student":
        raise HttpError(403, "FORBIDDEN", "仅学生可查看自己的计划")
    t, u = ctx["tenant_id"], ctx["user_id"]
    with DB_LOCK:
        rows = CONN.execute(
            "SELECT * FROM plan_item WHERE tenant_id=? AND user_id=? ORDER BY adopted_at,diff_index",
            (t, u)).fetchall()
    items = [{"id": r["id"], "title": r["title"], "kp_id": r["kp_id"],
              "due_at": r["due_at"], "minutes": r["minutes"], "source": r["source"],
              "source_chip": SRC_CHIPS.get(r["source"], {}).get("label"),
              "source_color": SRC_CHIPS.get(r["source"], {}).get("color"),
              "instruction_id": r["instruction_id"], "suggestion_id": r["suggestion_id"],
              "status": r["status"], "review_at": r["review_at"]} for r in rows]
    return 200, {"ok": True, "tenant_id": t, "user_id": u,
                 "count": len(items), "plan_items": items,
                 "source_chips": SRC_CHIPS,
                 "teacher_items": sum(1 for i in items if i["source"] == "teacher")}


def api_teacher_dashboard(ctx: dict, query: dict) -> tuple[int, dict]:
    """班级聚合学情：不返回私人笔记原文；跨机构班级 403。"""
    if ctx["role"] != "teacher":
        raise HttpError(403, "FORBIDDEN", "仅机构老师可查看学情看板")
    t = ctx["tenant_id"]
    with DB_LOCK:
        owned = CONN.execute(
            "SELECT class_id FROM teacher_class WHERE tenant_id=? AND teacher_id=? AND status='active'",
            (t, ctx["user_id"])).fetchall()
        owned_ids = [r["class_id"] for r in owned]
        class_id = str(query.get("class_id", [""])[0]).strip() or (owned_ids[0] if owned_ids else "")
        cls = CONN.execute("SELECT * FROM class WHERE id=?", (class_id,)).fetchone()
        if cls and cls["tenant_id"] != t:
            raise HttpError(403, "FORBIDDEN", "跨机构班级访问被拦截")
        if class_id not in owned_ids:
            raise HttpError(403, "FORBIDDEN", "该班级不在你的任教授权范围内", constraints=[{
                "key": "teacher_class.scope", "requested": class_id, "effective": owned_ids,
                "constrained_by": "org",
                "reason": "§3.5 权限模型：机构老师只能看本人负责班级的聚合学情。",
                "action_hint": "请从『我的班级』下拉选择，或联系机构管理员授予任教授权。",
            }])
        students = CONN.execute(
            "SELECT user_id FROM enrollment WHERE tenant_id=? AND class_id=? AND status='active'",
            (t, class_id)).fetchall()
        uids = [r["user_id"] for r in students]
        metrics = CONN.execute(
            "SELECT * FROM learning_metric_daily WHERE tenant_id=? AND class_id=?",
            (t, class_id)).fetchall()
        # 实时：提醒响应率
        deliv = CONN.execute(
            "SELECT status FROM instruction_delivery WHERE tenant_id=? AND class_id=?",
            (t, class_id)).fetchall()
        responded = sum(1 for d in deliv if d["status"] in ("sent", "read", "acked"))
        reminder_rate = round(responded / len(deliv), 3) if deliv else 0.0
        # 实时：重点采纳率
        sugs = CONN.execute(
            "SELECT status FROM plan_suggestion WHERE tenant_id=?", (t,)).fetchall()
        adopted = sum(1 for s in sugs if s["status"] == "adopted")
        adopt_rate = round(adopted / len(sugs), 3) if sugs else 0.0
        # 学生名脱敏（不查 private_note 表）
        names = CONN.execute(
            "SELECT id,display_name FROM app_user WHERE tenant_id=? AND role='student'",
            (t,)).fetchall()
    mastery_avg = round(sum(m["mastery_avg"] for m in metrics) / len(metrics), 3) if metrics else 0.0
    done_rate = round(sum(m["task_done_rate"] for m in metrics) / len(metrics), 3) if metrics else 0.0
    active_avg = round(sum(m["active_minutes"] for m in metrics) / len(metrics), 1) if metrics else 0.0
    weak = []
    for m in metrics:
        for k in json.loads(m["weak_kp_json"] or "[]"):
            if k not in weak:
                weak.append(k)
    return 200, {
        "ok": True, "tenant_id": t, "class_id": class_id,
        "class_name": cls["name"] if cls else "", "term": cls["term"] if cls else "",
        "aggregation_level": "class", "metric_version": "mv1",
        "student_count": len(uids),
        "students_masked": [_mask(n["display_name"]) for n in names],
        "mastery_avg": mastery_avg, "task_done_rate": done_rate,
        "weak_kp_topn": weak[:3], "active_minutes_avg": active_avg,
        "reminder_response_rate": reminder_rate,
        "instruction_adopt_rate": adopt_rate,
        "data_latency": "掌握度/完成率/薄弱点/活跃度为 T+1 预计算（数据截至 "
                        + date.today().isoformat() + "）；提醒响应率与重点采纳率为实时",
        "privacy": {
            "private_notes_included": False,
            "excluded_fields": ["private_note.content", "plan_item.title", "answer_record.*",
                                "note.content", "学生实名", "手机号"],
            "reason": "§13.13.1：机构老师默认不可见学生私人笔记原文；仅学生显式分享的单条可见。",
        },
        "hint": "老师只见聚合采纳率，看不到哪位学生采纳了哪条或计划条目内容",
    }


def api_try_cross_tenant(ctx: dict, body: dict) -> tuple[int, dict]:
    """★ 演示越权被拦：伪造的 tenant_id 被忽略，用 token 解析的 tenant 做 RLS 等价查询。"""
    t = ctx["tenant_id"]
    forged = body.get("tenant_id")  # 攻击者试图伪造 —— 完全忽略
    target = str(body.get("target_tenant_id", "")).strip()
    if not target:
        with DB_LOCK:
            other = CONN.execute(
                "SELECT tenant_id FROM org WHERE tenant_id<>? ORDER BY tenant_id LIMIT 1", (t,)
            ).fetchone()
        target = other["tenant_id"] if other else t
    material_id = str(body.get("material_id", "")).strip()
    if not material_id:
        with DB_LOCK:
            m = CONN.execute(
                "SELECT id FROM material WHERE tenant_id=? ORDER BY id LIMIT 1", (target,)
            ).fetchone()
        material_id = m["id"] if m else ""
    # 用【token 解析的 tenant_id】做 RLS 等价查询；目标资料属于别的租户 → 查不到 → 403
    with DB_LOCK:
        hit = CONN.execute(
            "SELECT id,tenant_id FROM material WHERE id=? AND tenant_id=?",
            (material_id, t)).fetchone()
        real = CONN.execute("SELECT tenant_id FROM material WHERE id=?", (material_id,)).fetchone()
    if target != t or hit is None:
        raise HttpError(403, "FORBIDDEN", "跨机构越权访问被拦截（演示）", constraints=[{
            "key": "tenant.isolation", "requested": target, "effective": t,
            "constrained_by": "platform",
            "reason": "平台底线 G1：tenant_id 全表隔离 + RLS，且 tenant_id 只从 token 解析；"
                      "请求体里伪造的 tenant_id 一律忽略，跨机构访问返回 403。",
            "action_hint": "请切换为目标机构的账号登录；或改用 GET /api/materials 查看本机构资料。",
        }], extra={
            "enforced_tenant_id": t,
            "ignored_body_tenant_id": forged,
            "attempted_target_tenant_id": target,
            "attempted_material_id": material_id,
            "resource_real_tenant_id": real["tenant_id"] if real else None,
            "rls_equivalent": "SELECT ... WHERE id=? AND tenant_id=<token.tenant_id> → 0 行",
        })
    return 200, {"ok": True, "note": "同一租户，不构成越权；请用本机构接口访问"}


# ---------------------------------------------------------------------------
# v4.28 LLM 接入与积分订阅；v4.29 全能力接入
#   ★ 唯一计费【执行链】是 _ai_run：预检 → 调模型 → 按真实 usage 结算；
#     失败/超时全额回补；幂等键由服务端派生，绝不信任前端传来的 tenant_id。
#     /api/ai/chat（通用问答）与 /api/ai/invoke（按能力）都委托它，
#     绝不允许出现第二份 precheck / settle / compensate 调用序列。
# ---------------------------------------------------------------------------

def _billing_channel(role: str) -> str:
    """C 端 self → personal；机构试用/老师/学员 → grant（记机构池，不碰个人桶）。"""
    return "personal" if role == "self" else "grant"


def _billing_ready(ctx: dict) -> None:
    """惰性建计费账户（幂等）。只在计费 / AI 路由调用，避免所有请求都写库。"""
    with DB_LOCK:
        billing.init_for_user(CONN, ctx["user_id"], ctx["tenant_id"],
                              _billing_channel(ctx["role"]))


# v4.35 · 修复「幂等重放响应缺 text、前端不渲染」的预存缺陷：
# billing_idempotency 是 SQLite 持久化的，同一输入（caKey 稳定幂等键）在重开抽屉 /
# 刷新页面 / 服务重启后再调用都会命中重放，而旧重放响应只有 billing 没有 text，
# 导致前端拿不到生成文本、静默不渲染。修复：首次结算时把生成文本作为不透明附加
# 字段 _ai_text 随结算结果持久化（billing 层只透传不解释），重放时回填 text 并
# 从结算字段重建 usage / model_used / mock——防重复扣费语义完全不变。


def api_ai_health() -> tuple[int, dict]:
    """网关状态：只回脱敏字段，绝不回显密钥、完整 base_url 或 prompt。"""
    return 200, {"ok": True, "gateway": llm_gateway.health(),
                 "note": "key_fp 仅为指纹；密钥不入库、不进日志"}


def _ai_run(ctx: dict, messages: list[dict], *, crid: str, est: int = 0,
            capability: str = "chat", reject_mock: bool = False,
            max_tokens: int | None = None) -> dict:
    """★ 唯一计费执行链（v4.29 契约 §3.4）。返回响应 payload（不含 HTTP 状态码）。

    /api/ai/chat 与 /api/ai/invoke 共用此函数：预扣 → 调模型 → 按真实 usage
    结算 → 失败全额回补 → 幂等重放不重复扣。绝不在这里之外再写一份计费序列。
    reject_mock=True（精读等必须真实模型的调用方）：网关 auto 降级返回 mock 时，
    在结算前全额回补并抛 503，客户没拿到内容也不被扣费。
    """
    # v4.74（GPT 阶段1·C1）：幂等键绑定能力、输入与 reject_mock。
    # 同一 client_request_id 复用不同正文/能力不再取回旧结果；同一请求重试仍稳定命中。
    request_binding = {"capability": capability, "reject_mock": bool(reject_mock),
                       "messages": messages}
    binding_hash = hashlib.sha256(
        _canonical_json(request_binding).encode("utf-8")).hexdigest()[:16]
    idem = "%s:%s:%s:%s" % (ctx["tenant_id"], ctx["user_id"], crid, binding_hash)
    # 跨版本保护：旧版幂等键没有正文摘要。若旧键已存在，不能证明新旧请求同文，
    # 直接冲突而不是按新键再次扣费；用户重新发起即可，历史账目与回补痕迹保留。
    legacy_idem = "%s:%s:%s" % (ctx["tenant_id"], ctx["user_id"], crid)
    if idem != legacy_idem:
        with DB_LOCK:
            old_idem = billing.find_idem(CONN, ctx, legacy_idem)
        if old_idem is not None:
            raise HttpError(409, "AI_REQUEST_VERSION_CONFLICT",
                            "同一请求已处理，请重新发起")
    # v4.75（GPT 阶段1·C1）：请求号与首次输入原子绑定。换正文/换能力直接 409，
    # 不会走到 precheck，因此不会新建 hold、不会调用模型、不会产生第二条扣费。
    # 同文重试仍走原来的幂等键，命中回放或补偿放行。
    with DB_LOCK:
        bound = billing.bind_request(CONN, ctx, crid=crid, capability=capability,
                                     input_hash=binding_hash, idem_key=idem)
    if not bound.get("ok"):
        if bound.get("reason") == "REQUEST_BINDING_STORE_FAILED":
            raise HttpError(503, "SERVICE_UNAVAILABLE",
                            "暂时无法处理请求，请稍后重试")
        raise HttpError(409, "AI_REQUEST_VERSION_CONFLICT",
                        "同一请求已处理，请重新发起")
    if est <= 0:
        est = max(32, sum(len(str(m.get("content", ""))) for m in messages
                          if isinstance(m, dict)))
    _billing_ready(ctx)
    with DB_LOCK:
        pre = billing.precheck(CONN, ctx, est_tokens=est, idempotency_key=idem)
    if str(pre.get("reason") or "").startswith(("IDEMPOTENCY_", "HOLD_")):
        raise HttpError(409, "AI_REQUEST_CONFLICT",
                        "请求与当前记录不一致，请重新发起")
    if not pre.get("allowed"):
        # 付费触点：402 不只给文案，直接带上「当前额度 + 可买的商品 + 下单接口」，
        # 前端无需再猜去哪个页面、买什么，点一下即可拉起收银台，减少转化流失。
        with DB_LOCK:
            _qv = billing.quota_view(CONN, ctx)
        raise HttpError(402, "PAYMENT_REQUIRED",
                        "免费额度与积分均已用尽，请订阅或充值后继续使用",
                        constraints=[{
                            "key": "billing.quota_exhausted",
                            "reason": "本账号可用额度不足，未发起任何模型调用，因此不产生扣费",
                            "action_hint": "调用 upgrade.checkout 下单，付款成功后额度自动到账",
                        }],
                        extra={"upgrade": {
                            "quota": _qv,
                            "plans": billing.plans(),
                            "products": [p for p in payment.CATALOG.values()
                                         if p.get("enabled")],
                            "checkout": {
                                "method": "POST",
                                "path": "/api/pay/orders",
                                "required": ["sku"],
                                "optional": ["quantity"],
                                "note": "任选一个 sku 下单，返回支付宝收银台链接，前端跳转即可",
                            },
                        }})
    if pre.get("replay"):
        if pre.get("status") != "committed" or not pre.get("result"):
            raise HttpError(409, "AI_REQUEST_IN_PROGRESS",
                            "同一请求正在处理中，请稍后查看结果")
        with DB_LOCK:
            view = billing.quota_view(CONN, ctx)
        res = dict(pre.get("result") or {})
        out = {"ok": True, "replay": True, "billing": res,
               "quota": view, "client_request_id": crid,
               "hint": "同一 client_request_id 命中幂等，未重复扣费"}
        text = res.pop("_ai_text", None)
        if text:
            out["text"] = text
            out["usage"] = {"prompt_tokens": int(res.get("prompt_tokens") or 0),
                            "completion_tokens": int(res.get("completion_tokens") or 0),
                            "total_tokens": int(res.get("total_tokens") or 0)}
            out["model_used"] = res.get("model") or billing.DEFAULT_MODEL
            out["mock"] = bool(res.get("is_mock"))
        return out
    try:
        # chat 保持 v4.28 行为（网关默认 max_tokens），按能力调用则用注册表上限；
        # 精读/生成类调用方通过 max_tokens 显式放宽输出上限（受网关硬上限约束）。
        if max_tokens is not None:
            r = llm_gateway.chat(messages, max_tokens=max_tokens)
        elif capability == "chat":
            r = llm_gateway.chat(messages)
        else:
            r = llm_gateway.chat(
                messages, max_tokens=ai_capabilities.max_tokens_of(capability))
    except llm_gateway.LLMError as exc:
        with DB_LOCK:
            billing.compensate(CONN, ctx, hold_id=pre["hold_id"],
                               reason="LLM_" + str(exc.kind).upper())
        raise HttpError(503, "LLM_UNAVAILABLE",
                        "模型服务暂不可用，本次预扣已全额回补：" + str(exc.message))
    # P1-2（审查修复）：reject_mock 开关——调用方拒绝 mock 产出（如精读必须真实模型）
    # 时，在结算【之前】检查：网关 auto 模式降级返回 mock 会让 _ai_run 按成功结算，
    # 而调用方随后 503 拒收，积分已被白扣。此处全额回补 hold 后抛 503，幂等键不变
    # （billing_idempotency 记 compensated，同键重试被 precheck 放行，见 billing.py:618）。
    if reject_mock and r.get("mock"):
        with DB_LOCK:
            billing.compensate(CONN, ctx, hold_id=pre["hold_id"],
                               reason="LLM_MOCK_REJECTED")
        raise HttpError(503, "MODEL_UNAVAILABLE",
                        "模型降级为本地模拟，本次预扣已全额回补；请稍后重试或检查模型配置。")
    ctx2 = dict(ctx)
    ctx2["mock"] = bool(r.get("mock"))
    # 护栏 #2（架构 27）：结算模型回落。供应商回显 / mock 的 model_used 若未登记价目，
    # 回落到已登记的配置模型（启动断言已保证其价目存在），避免 usage_log 记了未登记
    # 模型名却按默认价错价。响应仍回显真实 model_used 供前端展示透明度。
    billed_model = r["model_used"]
    if not billing.is_model_priced(billed_model):
        billed_model = billing.DEFAULT_MODEL
    with DB_LOCK:
        settled = billing.settle(CONN, ctx2, hold_id=pre["hold_id"],
                                 usage=r["usage"], model=billed_model,
                                 idempotency_key=idem, success=True,
                                 extra_fields={"_ai_text": r["text"]})
        view = billing.quota_view(CONN, ctx)
    if not settled.get("ok"):
        raise HttpError(409, "AI_SETTLEMENT_CONFLICT",
                        "请求状态已变化，请重新发起")
    settled.pop("_ai_text", None)   # 生成文本已单独回传 text，billing 不重复携带
    _log("ai_" + capability, ctx, "model=%s tokens=%s points=%s mock=%s" % (
        billed_model, r["usage"].get("total_tokens"), settled.get("points"),
        r.get("mock")))
    return {"ok": True, "text": r["text"], "usage": r["usage"],
            "model_used": billed_model, "mock": r["mock"],
            "billing": settled, "quota": view, "client_request_id": crid}


_RETRIEVAL_HEAD = "【用户资料检索结果】"
_WEB_HEAD = "【联网检索结果】"
_RETRIEVAL_TAIL = "请基于以上资料作答，引用处标注 [SOURCE]"


def _retrieval_query(value, messages: list) -> str:
    """取检索 query：显式字段优先，否则用最后一条 user 消息；不覆盖用户原问题。"""
    q = str(value or "").strip()
    if q:
        return q
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            return str(m.get("content") or "").strip()
    return ""


def _inject_retrieval(ctx: dict, messages: list, query: str, include_web: bool):
    """★ 修复：把本地资料片段 + 联网 title/content 真正拼进 prompt。

    旧实现先 _ai_run 生成文本、再 enrich_chat 追加 sources——检索内容从未进入
    prompt，回答与「联网回显」无异。这里改为在 _ai_run【之前】注入检索上下文，
    以独立 user 消息追加，绝不覆盖/改写用户原问题；响应 sources/web/
    external_query_sent 仍由 enrich_chat 生成，字段与向后兼容性保持不变。
    """
    with DB_LOCK:
        local_sources, _actions = assistant.search_local(
            CONN, ctx["tenant_id"], query, ctx["user_id"])
    web = assistant.search_web(query, bool(include_web))
    local_lines = ["- [%s] %s" % (s.get("source") or "本地资料", s.get("content") or "")
                   for s in local_sources[:5]]
    web_lines = ["- [%s] %s" % (s.get("source") or "网页", s.get("content") or "")
                 for s in web["sources"][:5]]
    injection = "\n".join([
        _RETRIEVAL_HEAD,
        "\n".join(local_lines) if local_lines else "（无本地命中）",
        _WEB_HEAD,
        "\n".join(web_lines) if web_lines else "（无联网结果）",
        _RETRIEVAL_TAIL,
    ])
    injected = [dict(m) for m in messages]
    injected.append({"role": "user", "content": injection})
    return injected, local_sources, web


def api_ai_chat(ctx: dict, body: dict) -> tuple[int, dict]:
    """通用问答（v4.28 响应结构逐字保持），内部委托 _ai_run。

    v4.74 修复：检索资料在调用模型【之前】注入 prompt，不再只挂在响应 sources。
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        prompt = str(body.get("prompt", "")).strip()
        if not prompt:
            raise HttpError(400, "BAD_REQUEST", "messages 或 prompt 不能为空")
        messages = [{"role": "user", "content": prompt}]
    query = _retrieval_query(body.get("question") or body.get("query"), messages)
    include_web = body.get("include_web") is True
    if query:
        messages, _local, _web = _inject_retrieval(ctx, messages, query, include_web)
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    try:
        est = int(body.get("est_tokens") or 0)
    except (TypeError, ValueError):
        est = 0
    out = _ai_run(ctx, messages, crid=crid, est=est, capability="chat")
    if query:
        # 仅追加 sources / actions / web / external_query_sent 字段，text / billing /
        # quota 保持原样；幂等重放时同样恢复这些声明字段。
        with DB_LOCK:
            assistant.enrich_chat(
                CONN, ctx, {"question": query, "include_web": include_web}, out)
    return 200, out


def api_ai_invoke(ctx: dict, body: dict) -> tuple[int, dict]:
    """v4.29 · 按能力调用：服务端注册表构造 messages，前端只传 capability + payload。"""
    cap = str(body.get("capability") or "").strip()
    if cap not in ai_capabilities.CAPABILITIES:
        raise HttpError(400, "BAD_REQUEST", "未知 AI 能力：%s" % (cap or "(空)"),
                        extra={"available": ai_capabilities.capability_ids()})
    try:
        messages = ai_capabilities.build_messages(cap, body.get("payload"))
    except ValueError as exc:
        raise HttpError(400, "BAD_REQUEST", str(exc))
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    query = _retrieval_query(payload.get("question") or payload.get("query"), messages)
    include_web = payload.get("include_web") is True
    if query:
        messages, _local, _web = _inject_retrieval(ctx, messages, query, include_web)
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    try:
        est = int(body.get("est_tokens") or 0)
    except (TypeError, ValueError):
        est = 0
    out = _ai_run(ctx, messages, crid=crid, est=est, capability=cap)
    out["capability"] = cap
    if query:
        # 关键接线：assistant.py 早已实现，但此前从未在【调用前】参与 prompt 构造，
        # 导致回答与联网回显一样、前端「确认跳转 / 网页来源 / 联网状态」拿不到数据。
        # enrich 只追加字段，不改 text / billing / quota，计费链路零影响。
        with DB_LOCK:
            assistant.enrich_chat(CONN, ctx, payload, out)
    return 200, out


# ---------------------------------------------------------------------------
# T10–T13 · Gemini 补齐链路的挂载层（主理人汇编）
# 设计：业务模块（study_methods / reading_vision / video_gateway）只做消息构造与
# 文本解析，纯函数可单测；本层负责把 asker 接到唯一计费链 _ai_run、把 persist
# 接到资料入库，并保证 tenant 只来自 ctx、mock 一律 fail-closed。
# ---------------------------------------------------------------------------

def _ensure_gemini_price() -> None:
    """Gemini 作为一等网关模型：按当前 LLM_MODEL 幂等登记价目。

    只在 provider=gemini 时登记，绝不改 deepseek 默认价目；解决「项目支持 Gemini
    原生网关但价目表未登记、Gemini 配置触发启动 fail-fast / 结算回落错价」的缺口。
    价目为演示值，与 deepseek 默认同量级，商务定价确定后可在此单点调整。
    """
    cfg = llm_gateway.load_config()
    if cfg.get("LLM_PROVIDER", "").strip().lower() not in ("gemini", "google", "google-gemini"):
        return
    model = cfg["LLM_MODEL"]
    if not billing.is_model_priced(model):
        billing.register_model_price(model, p_in=8, p_out=24)
    # 同步计费默认模型：__main__ 启动守卫要求二者一致，否则配置 Gemini 无法启动。
    billing.DEFAULT_MODEL = model


def _gemini_asker(ctx: dict, crid: str, capability: str):
    """返回 asker(messages, max_tokens) -> _ai_run 结果 dict（reject_mock 由 _ai_run 保证）。

    每个业务请求用独立 client_request_id，计费幂等键仍由 _ai_run 统一生成，绝不
    在模块里另写一份预扣/结算序列。max_tokens 由调用方给，受网关硬上限约束。
    """
    def asker(messages: list[dict], max_tokens: int = 800) -> dict:
        return _ai_run(ctx, messages, crid=crid, est=0,
                       capability=capability, reject_mock=True)
    return asker


def _transcript_persist(ctx: dict, title: str, text: str, meta: dict) -> str:
    """T11：把 Gemini 转写的讲稿文本入库为可检索资料，tenant 只取 ctx。"""
    role = ctx.get("role")
    if role not in ("org_trial", "teacher", "self"):
        raise HttpError(403, "FORBIDDEN", "当前角色无权把讲稿存入资料库")
    t = ctx["tenant_id"]
    mid = "m-" + secrets.token_hex(6)
    body = str(text or "").strip()[:MAX_MATERIAL_CHARS]
    if not body:
        raise HttpError(502, "EMPTY_TRANSCRIBE", "讲稿转写结果为空，未入库")
    src = "mine" if role == "self" else "org"
    with DB_LOCK:
        CONN.execute(
            "INSERT INTO material (id,tenant_id,course_id,chapter_id,kp_id,title,type,body,"
            "source_type,status,visibility,owner_user_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, t, None, None, None, title[:120], "讲稿", body, src, "published",
             "org", ctx["user_id"]))
        CONN.commit()
    return mid


def api_methods_rules(ctx: dict, query: dict) -> tuple[int, dict]:
    """T12：GET /api/methods/rules —— 解析方法规则库清单（纯本地，不计费、不调模型）。"""
    return 200, {"ok": True, "rules": study_methods.list_rules(),
                 "count": len(study_methods.RULES)}


def api_methods_apply(ctx: dict, body: dict) -> tuple[int, dict]:
    """T12：POST /api/methods/apply —— 按选定方法解析资料并输出依据角度 + 要点汇记。"""
    material = str(body.get("material") or "").strip()
    if not material:
        raise HttpError(400, "BAD_REQUEST", "material 不能为空")
    method_id = str(body.get("method_id") or "").strip() or None
    focus = str(body.get("focus") or "").strip()
    messages = study_methods.build_method_messages(material, method_id, focus=focus)
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    out = _ai_run(ctx, messages, crid=crid, est=0,
                  capability="material_summary", reject_mock=True)
    parsed = study_methods.parse_method_output(out.get("text") or "")
    grounding = study_methods.check_output_grounding(out.get("text") or "", material)
    return 200, {
        "ok": True,
        "structured": parsed,
        "grounding": grounding,
        "text": out.get("text") or "",
        "method_id": method_id or study_methods.DEFAULT_METHOD_ID,
        "rules": {"applied": ["T12:解析方法规则库", "每条要点标注依据角度", "末尾要点汇记"]},
        "billing": out.get("billing"), "quota": out.get("quota"),
        "client_request_id": crid, "mock": False,
    }


def api_video_ask(ctx: dict, body: dict) -> tuple[int, dict]:
    """T10：POST /api/video/ask —— 视频定位问答（讲稿为依据）+ 可选全网补充。"""
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    payload = {
        "question": str(body.get("question") or "").strip(),
        "sec": body.get("sec", 0),
        "kps": body.get("kps") if isinstance(body.get("kps"), list) else [],
        "include_web": body.get("include_web") is True,
    }
    if not payload["question"]:
        raise HttpError(400, "BAD_REQUEST", "question 不能为空")
    # kps 缺省时以服务端 /api/video/insight 讲稿解析为准（唯一事实源），不信任前端构造。
    if not payload["kps"]:
        with DB_LOCK:
            row = CONN.execute(
                "SELECT value_json FROM user_preference "
                "WHERE tenant_id=? AND user_id=? AND key=?",
                (ctx["tenant_id"], ctx["user_id"],
                 "video_insight:" + str(body.get("video") or "马原 · 第3讲 实践与认识"))
            ).fetchone()
        if row:
            try:
                payload["kps"] = json.loads(row["value_json"]).get("kps", [])
            except (ValueError, AttributeError):
                payload["kps"] = []
    asker = _gemini_asker(ctx, crid, "chat")
    try:
        out = video_gateway.video_ask(ctx, CONN, payload, asker=asker)
    except video_gateway.VideoGatewayUnavailable as exc:
        raise HttpError(400, "BAD_VIDEO_ASK", str(exc))
    # 只增字段：在既有三段答案之外叠加可追溯依据判定，不改前端已约定字段。
    out["grounding"] = study_methods.check_output_grounding(
        out.get("answer", {}).get("raw", ""), payload["question"])
    return 200, out


def api_video_transcribe(ctx: dict, body: dict) -> tuple[int, dict]:
    """T11：POST /api/video/transcribe —— 讲稿转对应文本入库，供检索。"""
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    payload = {
        "video": str(body.get("video") or "网课"),
        "transcript": body.get("transcript") if isinstance(body.get("transcript"), list) else [],
        "idea": str(body.get("idea") or "").strip(),
    }
    asker = _gemini_asker(ctx, crid, "chat")
    try:
        return 200, video_gateway.transcribe(
            ctx, CONN, payload, asker=asker, persist=_transcript_persist)
    except video_gateway.VideoGatewayUnavailable as exc:
        raise HttpError(400, "BAD_TRANSCRIBE", str(exc))


def api_image_process(ctx: dict, body: dict) -> tuple[int, dict]:
    """T13：POST /api/image/process —— Gemini 视觉处理图片（OCR/解题/批注）。"""
    image = str(body.get("image") or "").strip()
    if not image.startswith("data:image/"):
        raise HttpError(400, "BAD_REQUEST", "image 需为 data:image/...;base64 格式")
    mode = str(body.get("mode") or "ocr").strip()
    question = str(body.get("question") or "").strip()
    try:
        messages = reading_vision.build_vision_messages(image, mode, question=question)
    except ValueError as exc:
        raise HttpError(400, "BAD_REQUEST", str(exc))
    crid = str(body.get("client_request_id") or "").strip() or secrets.token_hex(8)
    out = _ai_run(ctx, messages, crid=crid, est=0,
                  capability="chat", reject_mock=True)
    parsed = reading_vision.parse_vision_output(out.get("text") or "")
    # ARCHIVE_AUTO=1 时图片处理成功后自动归档（默认关闭）；指定 id 则归档该条，
    # 否则归档该用户最近一条精读材料，保持与 /api/study/analyze 同口径。
    _auto_archive(ctx, str(body.get("material_id") or body.get("id") or "").strip() or None)
    return 200, {
        "ok": True,
        "result": parsed,
        "text": out.get("text") or "",
        "mode": mode,
        "rules": {"applied": ["T13:Gemini 视觉处理", "输出识别原文/要点/依据", "不虚构图中不存在内容"]},
        "billing": out.get("billing"), "quota": out.get("quota"),
        "client_request_id": crid, "mock": False,
    }


def api_ai_capabilities(ctx: dict) -> tuple[int, dict]:
    """能力清单：只回 id / name / fields / max_tokens，绝不回提示词原文或密钥。"""
    caps = ai_capabilities.list_capabilities()
    return 200, {"ok": True, "capabilities": caps, "count": len(caps),
                 "billable_count": sum(1 for c in caps if c["billable"]),
                 "note": "提示词与模型由服务端注册表统一管理；纯规则/统计型能力不在此表、不计费"}


def api_billing_quota(ctx: dict) -> tuple[int, dict]:
    _billing_ready(ctx)
    with DB_LOCK:
        return 200, {"ok": True, "quota": billing.quota_view(CONN, ctx),
                     "plans": billing.plans(),
                     "price": billing.price_of("deepseek-chat"),
                     "note": "1 积分 = ¥0.01；价格与额度为建议值，待商务拍板"}


def api_billing_usage(ctx: dict, query: dict) -> tuple[int, dict]:
    _billing_ready(ctx)
    raw = (query.get("limit") or ["50"])[0]
    try:
        lim = max(1, min(200, int(raw)))
    except (TypeError, ValueError):
        lim = 50
    with DB_LOCK:
        rows = [dict(x) for x in billing.usage_list(CONN, ctx, lim)]
    return 200, {"ok": True, "items": rows, "count": len(rows)}


def api_billing_subscribe(ctx: dict, body: dict) -> tuple[int, dict]:
    """一期模拟开通：显式 mock:true 留痕，绝不产生真实支付语义。"""
    _billing_ready(ctx)
    code = str(body.get("plan_code", "")).strip()
    with DB_LOCK:
        res = billing.subscribe(CONN, ctx, code, mock=True)
        view = billing.quota_view(CONN, ctx)
    if not res.get("ok"):
        raise HttpError(400, "BAD_REQUEST", "订阅未生效：" + str(res.get("reason")))
    return 200, {"ok": True, "subscription": res, "quota": view,
                 "hint": "一期为模拟开通，未发生任何真实支付"}


# ---------------------------------------------------------------------------
# v4.40 · 知识卡个人版（D6）服务端写入
# 正文唯一真值源 = personal_card 表；前端只消费接口返回，不再硬编码三份模板文本。
# tenant_id / user_id 只来自 _auth 注入的 ctx，body / query 里传值一律忽略。
# ---------------------------------------------------------------------------
CARD_TOPIC_DEFAULT = "实践与认识"
CARD_BASE = "实践是认识的基础（个人补充：结合真题 2023 单选记忆）。"
CARD_MASTER = "实践是认识的来源、动力、标准、目的。"
CARD_MINE = "补充真题记忆锚点（结合真题 2023 单选记忆）。"
CARD_MINE_LABEL = "补充真题记忆锚点"


def _card_topic_of(v) -> str:
    raw = v.get("topic") if isinstance(v, dict) else None
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    t = str(raw or "").strip()
    if len(t) > 60:
        raise HttpError(400, "BAD_REQUEST", "知识点名超过 60 字符")
    return t or CARD_TOPIC_DEFAULT


def _card_row(ctx: dict, topic: str):
    return CONN.execute(
        "SELECT content,source,version,updated_at FROM personal_card "
        "WHERE tenant_id=? AND user_id=? AND topic=?",
        (ctx["tenant_id"], ctx["user_id"], topic)).fetchone()


def _card_payload(ctx: dict, topic: str, idempotent: bool = False) -> dict:
    r = _card_row(ctx, topic)
    hist = CONN.execute(
        "SELECT version,action,content,at FROM personal_card_history "
        "WHERE tenant_id=? AND user_id=? AND topic=? ORDER BY rowid DESC LIMIT 8",
        (ctx["tenant_id"], ctx["user_id"], topic)).fetchall()
    return {
        "ok": True,
        "card": {"topic": topic,
                 "content": r["content"] if r else CARD_BASE,
                 "source": r["source"] if r else "original",
                 "version": r["version"] if r else 0,
                 "updated_at": r["updated_at"] if r else None,
                 "merged": bool(r and r["source"] == "merge")},
        "defaults": {"base": CARD_BASE, "master": CARD_MASTER,
                     "mine": CARD_MINE, "mine_label": CARD_MINE_LABEL},
        "history": [{"version": h["version"], "action": h["action"],
                     "at": h["at"], "content": h["content"]} for h in hist],
        "idempotent": idempotent,
    }


def _card_write(ctx: dict, topic: str, content: str, source: str,
                action: str, before: str, before_source: str, request_id: str) -> int:
    row = _card_row(ctx, topic)
    ver = (row["version"] if row else 0) + 1
    at = _now()
    CONN.execute(
        "INSERT INTO personal_card (tenant_id,user_id,topic,content,source,version,updated_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(tenant_id,user_id,topic) DO UPDATE SET "
        "content=excluded.content, source=excluded.source, version=excluded.version, "
        "updated_at=excluded.updated_at",
        (ctx["tenant_id"], ctx["user_id"], topic, content, source, ver, at))
    CONN.execute(
        "INSERT INTO personal_card_history "
        "(id,tenant_id,user_id,topic,version,content,action,before_content,"
        "before_source,request_id,at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (secrets.token_hex(12), ctx["tenant_id"], ctx["user_id"], topic,
         ver, content, action, before, before_source, request_id, at))
    CONN.commit()
    _log("card_write", ctx, f"action={action}&topic={topic}&v={ver}")
    return ver


def _card_replay(ctx: dict, request_id: str, topic: str):
    """同一 client_request_id 重放直接回当前卡片，不重复写入（幂等）。"""
    if not request_id:
        return None
    r = CONN.execute(
        "SELECT 1 FROM personal_card_history "
        "WHERE tenant_id=? AND user_id=? AND request_id=?",
        (ctx["tenant_id"], ctx["user_id"], request_id)).fetchone()
    return _card_payload(ctx, topic, idempotent=True) if r else None


def _card_rid(body: dict) -> str:
    v = str(body.get("client_request_id") or "").strip()
    return v[:80] if v else "auto-" + secrets.token_hex(10)


def api_kp_personal(ctx: dict, query: dict) -> tuple[int, dict]:
    with DB_LOCK:
        return 200, _card_payload(ctx, _card_topic_of(query))


def api_kp_personal_merge(ctx: dict, body: dict) -> tuple[int, dict]:
    topic = _card_topic_of(body)
    keep_master, keep_mine = bool(body.get("keep_master")), bool(body.get("keep_mine"))
    if not keep_master and not keep_mine:
        raise HttpError(400, "BAD_REQUEST", "请至少勾选一项要保留的内容")
    parts = []
    if keep_master:
        parts.append(CARD_MASTER)
    if keep_mine:
        parts.append(CARD_MINE)
    content = " ".join(parts)
    rid = _card_rid(body)
    with DB_LOCK:
        replay = _card_replay(ctx, rid, topic)
        if replay is not None:
            return 200, replay
        row = _card_row(ctx, topic)
        before = row["content"] if row else CARD_BASE
        before_source = row["source"] if row else "original"
        _card_write(ctx, topic, content, "merge", "merge", before, before_source, rid)
        return 200, _card_payload(ctx, topic)


def api_kp_personal_save(ctx: dict, body: dict) -> tuple[int, dict]:
    """学生自己写知识卡正文：真正的「写入」，不受合并模板限制。"""
    topic = _card_topic_of(body)
    content = str(body.get("content") or "").strip()
    if not content:
        raise HttpError(400, "BAD_REQUEST", "知识卡内容不能为空")
    if len(content) > 2000:
        raise HttpError(400, "BAD_REQUEST", "知识卡内容超过 2000 字上限")
    rid = _card_rid(body)
    with DB_LOCK:
        replay = _card_replay(ctx, rid, topic)
        if replay is not None:
            return 200, replay
        row = _card_row(ctx, topic)
        before = row["content"] if row else CARD_BASE
        before_source = row["source"] if row else "original"
        # 写回母版初始正文视为恢复原状，来源标签也回到 original（撤销语义才准确）
        source = "original" if content == CARD_BASE else "edit"
        _card_write(ctx, topic, content, source, "save", before, before_source, rid)
        return 200, _card_payload(ctx, topic)


def api_kp_personal_undo(ctx: dict, body: dict) -> tuple[int, dict]:
    topic = _card_topic_of(body)
    rid = _card_rid(body)
    with DB_LOCK:
        replay = _card_replay(ctx, rid, topic)
        if replay is not None:
            return 200, replay
        last = CONN.execute(
            "SELECT action,before_content,before_source FROM personal_card_history "
            "WHERE tenant_id=? AND user_id=? AND topic=? ORDER BY rowid DESC LIMIT 1",
            (ctx["tenant_id"], ctx["user_id"], topic)).fetchone()
        if not last or last["action"] == "undo":
            return 200, _card_payload(ctx, topic, idempotent=True)  # 重复撤销无害
        content = last["before_content"] or CARD_BASE
        restored = last["before_source"] or ("original" if content == CARD_BASE else "edit")
        row = _card_row(ctx, topic)
        before = row["content"] if row else CARD_BASE
        _card_write(ctx, topic, content, restored, "undo", before,
                    row["source"] if row else "original", rid)
        return 200, _card_payload(ctx, topic)


# ---------------------------------------------------------------------------
# 新增能力：归档 / 背诵库 / 试卷库 / 段落技能 / 检索注入 prompt
# 设计约束：tenant / owner 只取验签 ctx；POST 处理函数一律 (ctx, body)，
# 请求体已由 _dispatch 读过一次，任何 handler 都不得二次读 self.rfile。
# AI 端点统一走 _ai_run（预扣 → usage 结算 → 失败全额回补 → 幂等重放）。
# ---------------------------------------------------------------------------

FEATURE_DDL = """
CREATE TABLE IF NOT EXISTS feature_idempotency (
    idem_key TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
    endpoint TEXT NOT NULL, result_json TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recite_item (
    id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'manual', source_id TEXT,
    proficiency INTEGER NOT NULL DEFAULT 1, next_review TEXT, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_recite_owner ON recite_item(tenant, owner, created);
CREATE TABLE IF NOT EXISTS paper_item (
    id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
    title TEXT NOT NULL, subject TEXT NOT NULL,
    stems TEXT NOT NULL, summary TEXT, created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_paper_owner ON paper_item(tenant, owner, created);
"""


def _ensure_feature_tables() -> None:
    """新旧库幂等建表 + material 老库补列；已有数据一行不动。"""
    with DB_LOCK:
        CONN.executescript(FEATURE_DDL)
        cols = {r[1] for r in CONN.execute("PRAGMA table_info(material)")}
        if cols:
            if "archived" not in cols:
                CONN.execute("ALTER TABLE material ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "created" not in cols:
                CONN.execute("ALTER TABLE material ADD COLUMN created TEXT")
        CONN.commit()


def _crid_of(body: dict) -> str:
    return str(body.get("client_request_id") or "").strip()


def _feature_idem(ctx: dict, crid: str, endpoint: str, producer) -> dict:
    """非 AI 写端点的 client_request_id 幂等；AI 端点复用 _ai_run 的 billing 幂等。

    命中时返回首次写入的同一结果（如同一 id），不重复写库、不重复扣费。
    """
    key = "%s:%s:%s:%s" % (ctx["tenant_id"], ctx["user_id"], endpoint, crid) if crid else ""
    if key:
        with DB_LOCK:
            row = CONN.execute(
                "SELECT result_json FROM feature_idempotency WHERE idem_key=?", (key,)
            ).fetchone()
        if row:
            try:
                cached = json.loads(row[0])
                if isinstance(cached, dict):
                    return cached
            except (ValueError, TypeError):
                pass
    out = producer()
    if key:
        with DB_LOCK:
            CONN.execute(
                "INSERT OR IGNORE INTO feature_idempotency"
                "(idem_key,tenant,owner,endpoint,result_json,created) VALUES(?,?,?,?,?,?)",
                (key, ctx["tenant_id"], ctx["user_id"], endpoint, _json_dumps(out), _now()))
            CONN.commit()
    return out


def _archive_auto() -> bool:
    """ARCHIVE_AUTO=1 才开启自动归档；默认关闭，保留既有手动归档行为。"""
    return os.environ.get("ARCHIVE_AUTO", "").strip() == "1"


def _auto_archive(ctx: dict, ident: str | None = None) -> None:
    """分析/处理成功后自动归档；ident 为空时归档该用户最近一条精读材料。"""
    if not _archive_auto():
        return
    t, u = ctx["tenant_id"], ctx["user_id"]
    with DB_LOCK:
        if ident:
            CONN.execute(
                "UPDATE study_material SET archived=1 WHERE tenant=? AND owner=? AND id=?",
                (t, u, str(ident)))
        else:
            row = CONN.execute(
                "SELECT id FROM study_material WHERE tenant=? AND owner=? "
                "ORDER BY created DESC LIMIT 1", (t, u)).fetchone()
            if row:
                CONN.execute(
                    "UPDATE study_material SET archived=1 WHERE tenant=? AND owner=? AND id=?",
                    (t, u, row[0]))
        CONN.commit()


def api_archive_list(ctx: dict, query: dict) -> tuple[int, dict]:
    """GET /api/archive/list?kind=study|material —— 归档清单（含当前自动归档开关）。"""
    kind = str((query.get("kind") or ["study"])[0] if isinstance(query.get("kind"), list)
               else query.get("kind") or "study").strip().lower()
    if kind not in ("study", "material"):
        raise HttpError(400, "BAD_REQUEST", "kind 需为 study 或 material")
    t, u = ctx["tenant_id"], ctx["user_id"]
    with DB_LOCK:
        if kind == "study":
            rows = CONN.execute(
                "SELECT id,created,archived,result FROM study_material "
                "WHERE tenant=? AND owner=? ORDER BY created DESC", (t, u)).fetchall()
        else:
            cols = {r[1] for r in CONN.execute("PRAGMA table_info(material)")}
            visible = (" AND (visibility='org' OR owner_user_id=?)"
                       if {"visibility", "owner_user_id"} <= cols else "")
            args = (t, u) if visible else (t,)
            rows = CONN.execute(
                "SELECT id,created,archived,title,source_type FROM material "
                "WHERE tenant_id=?" + visible + " ORDER BY created DESC, id DESC", args).fetchall()
    items = []
    for r in rows:
        if kind == "study":
            try:
                parsed = json.loads(r["result"]) or {}
            except (ValueError, TypeError):
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            items.append({
                "id": r["id"],
                "title": str(parsed.get("title") or "学习材料")[:180],
                "created": r["created"],
                "archived": bool(r["archived"]),
                "source": str(parsed.get("source") or parsed.get("mime") or "study"),
            })
        else:
            items.append({
                "id": r["id"], "title": r["title"], "created": r["created"] or "",
                "archived": bool(r["archived"]), "source": r["source_type"] or "org",
            })
    return 200, {"ok": True, "items": items, "archive_auto": _archive_auto()}


def api_archive_set(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/archive/set {id, archived} —— 手动归档/取消归档（两种库都支持）。"""
    ident = str(body.get("id") or "").strip()
    if not ident:
        raise HttpError(400, "BAD_REQUEST", "id 不能为空")
    archived = 1 if body.get("archived") is True else 0

    def produce():
        t, u = ctx["tenant_id"], ctx["user_id"]
        with DB_LOCK:
            cur = CONN.execute(
                "UPDATE study_material SET archived=? WHERE tenant=? AND owner=? AND id=?",
                (archived, t, u, ident))
            if cur.rowcount == 0:
                cols = {r[1] for r in CONN.execute("PRAGMA table_info(material)")}
                visible = (" AND (visibility='org' OR owner_user_id=?)"
                           if {"visibility", "owner_user_id"} <= cols else "")
                args = (archived, t, ident, u) if visible else (archived, t, ident)
                cur = CONN.execute(
                    "UPDATE material SET archived=? WHERE tenant_id=? AND id=?" + visible, args)
            CONN.commit()
        if cur.rowcount == 0:
            raise HttpError(404, "NOT_FOUND", "没有找到这份材料")
        return {"ok": True}

    return 200, _feature_idem(ctx, _crid_of(body), "archive.set", produce)


def _recite_get(ctx: dict, ident: str) -> dict:
    if not ident:
        raise HttpError(400, "BAD_REQUEST", "id 不能为空")
    with DB_LOCK:
        row = CONN.execute(
            "SELECT * FROM recite_item WHERE id=? AND tenant=? AND owner=?",
            (ident, ctx["tenant_id"], ctx["user_id"])).fetchone()
    if not row:
        raise HttpError(404, "NOT_FOUND", "背诵条目不存在")
    return dict(row)


def _recite_ai(ctx: dict, body: dict, mode: str):
    """背诵 AI 四能力共用：延迟 import → 构造 messages → _ai_run → 解析。"""
    row = _recite_get(ctx, str(body.get("id") or "").strip())
    try:
        import recite_methods
    except ImportError:
        raise HttpError(503, "CAPABILITY_UNAVAILABLE", "背诵能力模块尚未就绪")
    builders = {
        "keywords": recite_methods.build_keywords_messages,
        "logic": recite_methods.build_logic_messages,
        "cloze": recite_methods.build_cloze_messages,
    }
    if mode == "check":
        answer = str(body.get("answer") or "").strip()
        if not answer:
            raise HttpError(400, "BAD_REQUEST", "answer 不能为空")
        messages = recite_methods.build_check_messages(row["content"], answer)
    else:
        messages = builders[mode](row["content"])
    crid = _crid_of(body) or secrets.token_hex(8)
    out = _ai_run(ctx, messages, crid=crid, est=0, capability="chat", reject_mock=True)
    parsed = recite_methods.parse_recite_result(out.get("text") or "", mode)
    return row, crid, out, parsed


def _recite_normalize(parsed, defaults: list[str]):
    """兼容 {keywords:...} / {data:{...},rules} / {result:{...},rules} 三种返回。"""
    inner = parsed if isinstance(parsed, dict) else {}
    data = None
    for key in ("result", "data"):
        if isinstance(inner.get(key), dict):
            data = inner[key]
            break
    if data is None:
        data = inner
    rules = inner.get("rules")
    if not isinstance(rules, dict):
        rules = {}
    rules = dict(rules)
    if not isinstance(rules.get("applied"), list):
        rules["applied"] = list(defaults)
    return data, rules


def _recite_response(out: dict, crid: str, **fields) -> dict:
    res = {"ok": True}
    res.update(fields)
    res.update({"billing": out.get("billing"), "quota": out.get("quota"),
                "client_request_id": crid, "mock": False})
    return res


def api_recite_list(ctx: dict) -> tuple[int, dict]:
    """GET /api/recite/list —— 背诵条目（tenant + owner 隔离）。"""
    with DB_LOCK:
        rows = CONN.execute(
            "SELECT id,tenant,owner,title,content,source_type,source_id,"
            "proficiency,next_review,created FROM recite_item "
            "WHERE tenant=? AND owner=? ORDER BY created DESC",
            (ctx["tenant_id"], ctx["user_id"])).fetchall()
    return 200, {"ok": True, "items": [dict(r) for r in rows]}


def api_recite_add(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/add —— 新增背诵条目。"""
    title = str(body.get("title") or "").strip()[:180]
    content = str(body.get("content") or "").strip()
    if not title or not content:
        raise HttpError(400, "BAD_REQUEST", "title 与 content 不能为空")
    if len(content) > 20000:
        raise HttpError(400, "BAD_REQUEST", "content 超过 20000 字符上限")
    source_type = str(body.get("source_type") or "manual").strip()[:40]
    source_id = str(body.get("source_id") or "").strip()[:120]

    def produce():
        rid = "r-" + secrets.token_hex(8)
        with DB_LOCK, CONN:
            CONN.execute(
                "INSERT INTO recite_item(id,tenant,owner,title,content,source_type,"
                "source_id,proficiency,next_review,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rid, ctx["tenant_id"], ctx["user_id"], title, content,
                 source_type, source_id or None, 1, None, _now()))
        return {"ok": True, "id": rid}

    return 200, _feature_idem(ctx, _crid_of(body), "recite.add", produce)


def api_recite_keywords(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/keywords —— 背诵关键词提取（AI，走 _ai_run）。"""
    _, crid, out, parsed = _recite_ai(ctx, body, "keywords")
    data, rules = _recite_normalize(parsed, ["T:背诵关键词提取"])
    keywords = data.get("keywords")
    if not isinstance(keywords, list):
        keywords = []
    return 200, _recite_response(
        out, crid, keywords=keywords, hint=str(data.get("hint") or ""), rules=rules)


def api_recite_logic(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/logic —— 背诵逻辑链（AI，走 _ai_run）。"""
    _, crid, out, parsed = _recite_ai(ctx, body, "logic")
    data, rules = _recite_normalize(parsed, ["T:背诵逻辑链"])
    chain = data.get("chain", data.get("logic", data.get("steps", [])))
    keys = data.get("keys")
    if not isinstance(keys, list):
        keys = []
    return 200, _recite_response(out, crid, chain=chain, keys=keys, rules=rules)


def api_recite_check(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/check —— 复述评分（AI，走 _ai_run）。"""
    _, crid, out, parsed = _recite_ai(ctx, body, "check")
    data, rules = _recite_normalize(parsed, ["T:复述评分"])
    score = data.get("score", 0)
    try:
        score = int(score)
    except (TypeError, ValueError):
        score = 0
    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = []
    feedback = str(data.get("feedback") or data.get("advice") or "")
    if not feedback and issues:
        feedback = "；".join(str(x) for x in issues)
    return 200, _recite_response(
        out, crid, score=max(0, min(100, score)), feedback=feedback,
        issues=issues, rules=rules)


def api_recite_cloze(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/cloze —— 挖空练习（AI，走 _ai_run）。"""
    _, crid, out, parsed = _recite_ai(ctx, body, "cloze")
    data, rules = _recite_normalize(parsed, ["T:挖空练习"])
    blanks = data.get("blanks", data.get("answers"))
    if not isinstance(blanks, list):
        blanks = []
    return 200, _recite_response(
        out, crid, cloze=str(data.get("cloze") or data.get("text") or ""),
        blanks=blanks, rules=rules)


def api_recite_proficiency(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/recite/proficiency —— 五档掌握度 1~5 → 1/2/3/5/7 天后复习。

    前端渲染 1~5 五颗星，2/4 星也必须可提交；不再只接受 1/3/5。
    """
    ident = str(body.get("id") or "").strip()
    try:
        level = int(body.get("level"))
    except (TypeError, ValueError):
        raise HttpError(400, "BAD_REQUEST", "level 需为 1~5")
    if level not in (1, 2, 3, 4, 5):
        raise HttpError(400, "BAD_REQUEST", "level 需为 1~5")
    days = {1: 1, 2: 2, 3: 3, 4: 5, 5: 7}[level]
    next_review = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()

    def produce():
        with DB_LOCK:
            cur = CONN.execute(
                "UPDATE recite_item SET proficiency=?, next_review=? "
                "WHERE id=? AND tenant=? AND owner=?",
                (level, next_review, ident, ctx["tenant_id"], ctx["user_id"]))
            CONN.commit()
        if cur.rowcount == 0:
            raise HttpError(404, "NOT_FOUND", "背诵条目不存在")
        return {"ok": True, "next_review": next_review}

    return 200, _feature_idem(ctx, _crid_of(body), "recite.proficiency", produce)


def api_recite_reminders(ctx: dict) -> tuple[int, dict]:
    """GET /api/recite/reminders —— 到期/逾期复习提醒。"""
    now = datetime.now(timezone.utc).isoformat()
    with DB_LOCK:
        rows = CONN.execute(
            "SELECT id,title,next_review FROM recite_item "
            "WHERE tenant=? AND owner=? AND next_review IS NOT NULL "
            "ORDER BY next_review LIMIT 200",
            (ctx["tenant_id"], ctx["user_id"])).fetchall()
    items = [{"id": r["id"], "title": r["title"], "due": r["next_review"],
              "overdue": bool(r["next_review"] and r["next_review"] <= now)} for r in rows]
    return 200, {"ok": True, "items": items}


def _paper_pub(row) -> dict:
    try:
        stems = json.loads(row["stems"])
    except (ValueError, TypeError):
        stems = []
    if not isinstance(stems, list):
        stems = []
    return {"id": row["id"], "title": row["title"], "subject": row["subject"],
            "created": row["created"], "summary": row["summary"] or "",
            "stem_count": len(stems)}


def api_paper_library(ctx: dict) -> tuple[int, dict]:
    """GET /api/paper/library —— 试卷归纳库清单（与 wrong_log 完全分离）。"""
    with DB_LOCK:
        rows = CONN.execute(
            "SELECT id,title,subject,stems,summary,created FROM paper_item "
            "WHERE tenant=? AND owner=? ORDER BY created DESC",
            (ctx["tenant_id"], ctx["user_id"])).fetchall()
    return 200, {"ok": True, "items": [_paper_pub(r) for r in rows]}


def api_paper_detail(ctx: dict, query: dict) -> tuple[int, dict]:
    """GET /api/paper/detail?id=xxx —— 试卷详情（含 stems 数组）。"""
    ident = _qval(query, "id")
    if not ident:
        raise HttpError(400, "BAD_REQUEST", "id 不能为空")
    with DB_LOCK:
        row = CONN.execute(
            "SELECT * FROM paper_item WHERE id=? AND tenant=? AND owner=?",
            (ident, ctx["tenant_id"], ctx["user_id"])).fetchone()
    if not row:
        raise HttpError(404, "NOT_FOUND", "试卷不存在")
    paper = dict(row)
    try:
        paper["stems"] = json.loads(row["stems"])
    except (ValueError, TypeError):
        paper["stems"] = []
    return 200, {"ok": True, "paper": paper}


def api_paper_save(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/paper/save —— 试卷入库。"""
    title = str(body.get("title") or "").strip()[:180]
    subject = str(body.get("subject") or "").strip()[:80]
    stems = body.get("stems")
    if not title or not subject:
        raise HttpError(400, "BAD_REQUEST", "title 与 subject 不能为空")
    if not isinstance(stems, list):
        raise HttpError(400, "BAD_REQUEST", "stems 需为数组")
    stems = stems[:200]
    summary = str(body.get("summary") or "").strip()[:4000]

    def produce():
        pid = "p-" + secrets.token_hex(8)
        with DB_LOCK, CONN:
            CONN.execute(
                "INSERT INTO paper_item(id,tenant,owner,title,subject,stems,summary,created) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (pid, ctx["tenant_id"], ctx["user_id"], title, subject,
                 _json_dumps(stems), summary or None, _now()))
        return {"ok": True, "id": pid}

    return 200, _feature_idem(ctx, _crid_of(body), "paper.save", produce)


def api_paper_summarize(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/paper/summarize —— 试卷归纳（AI，走 _ai_run，rules.applied 必返）。"""
    paper = body.get("paper")
    if not isinstance(paper, dict):
        raise HttpError(400, "BAD_REQUEST", "paper 需为对象")
    stems = paper.get("stems") if isinstance(paper.get("stems"), list) else []
    material = json.dumps({
        "title": str(paper.get("title") or "")[:180],
        "subject": str(paper.get("subject") or "")[:80],
        "stems": stems[:60],
    }, ensure_ascii=False)[:12000]
    messages = [
        {"role": "system", "content":
         "你是试卷归纳助手。只依据给定题干归纳考点、题型与易错点，不虚构题干中不存在的"
         "知识点；输出简短有条理的中文摘要，末尾给出【要点汇记】。"},
        {"role": "user", "content": "【试卷】\n" + material + "\n【/试卷】\n请归纳这份试卷。"},
    ]
    crid = _crid_of(body) or secrets.token_hex(8)
    out = _ai_run(ctx, messages, crid=crid, est=0,
                  capability="material_summary", reject_mock=True)
    summary = out.get("text") or ""
    # P1-1a：前端传 paper.id 时把归纳结果回写，刷新后仍在试卷库；
    # 无 id 时仅返回摘要（未入库试卷不凭空写库）。tenant/owner 只取 ctx。
    pid = str(paper.get("id") or "").strip()
    if pid:
        with DB_LOCK:
            CONN.execute(
                "UPDATE paper_item SET summary=? WHERE id=? AND tenant=? AND owner=?",
                (summary[:4000], pid, ctx["tenant_id"], ctx["user_id"]))
            CONN.commit()
    return 200, {
        "ok": True, "summary": summary,
        "rules": {"applied": ["T:试卷归纳", "仅依据题干", "末尾要点汇记"]},
        "billing": out.get("billing"), "quota": out.get("quota"),
        "client_request_id": crid, "mock": False,
    }


def api_paragraph_skill(ctx: dict, body: dict) -> tuple[int, dict]:
    """POST /api/paragraph/skill —— 划词段落技能（AI，走 _ai_run）。"""
    text = str(body.get("text") or "").strip()
    if not text:
        raise HttpError(400, "BAD_REQUEST", "text 不能为空")
    skill = str(body.get("skill") or "plain").strip()
    question = str(body.get("question") or "").strip()
    try:
        import paragraph_skills
    except ImportError:
        raise HttpError(503, "CAPABILITY_UNAVAILABLE", "段落技能模块尚未就绪")
    if skill not in paragraph_skills.SKILLS:
        skill = paragraph_skills.DEFAULT_SKILL_ID
    messages = paragraph_skills.build_skill_messages(text, skill, question=question)
    crid = _crid_of(body) or secrets.token_hex(8)
    out = _ai_run(ctx, messages, crid=crid, est=0, capability="chat", reject_mock=True)
    parsed = paragraph_skills.parse_skill_result(out.get("text") or "")
    result = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
    # 脱稿输出不直接拒绝，只打标 + 写进 rules.applied，由前端提示用户。
    grounded = bool(paragraph_skills.check_paragraph_grounded(text, result))
    parsed_rules = parsed.get("rules") if isinstance(parsed.get("rules"), dict) else {}
    applied = parsed_rules.get("applied")
    applied = list(applied) if isinstance(applied, list) else []
    applied.append("grounded" if grounded else "grounded:false")
    return 200, {
        "ok": bool(parsed.get("ok")),
        "result": result,
        "grounded": grounded,
        "rules": applied,
        "billing": out.get("billing"), "quota": out.get("quota"),
        "client_request_id": crid, "mock": False,
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

def route(method: str, path: str, query: dict, body: dict, handler) -> tuple[int, dict]:
    if method == "GET" and path == "/api/health":
        return 200, {"ok": True, "service": "demo-backend", "time": _now(),
                     "db": os.path.basename(DB_PATH), "build": "v8-all-capabilities",
                     "single_process_mode": _instance_lock_fd is not None,
                     "auth_channels": list(TOKEN_HEADERS) + ["Authorization", SESSION_COOKIE, *TOKEN_QUERY_KEYS],
                     "secret_fp": hashlib.sha256(SESSION_SECRET.encode("utf-8")).hexdigest()[:12],
                     "secret_source": SESSION_SECRET_SOURCE,
                     "demo_auth": SESSION_SECRET_SOURCE == "demo-public-constant",
                     "llm": llm_gateway.health()}
    if method == "GET" and path == "/api/ai/health":
        return api_ai_health()   # 无需登录即可诊断，但只回脱敏指纹
    if method == "POST" and path == "/api/login":
        return api_login(body, handler)
    if method == "GET" and path == "/api/roles":
        return 200, {"ok": True, "roles": {k: _capabilities(k) for k in ROLE_MATRIX},
                     "note": "机构账号由平台/机构发放，自助注册仅产生个人自学身份"}
    if method == "POST" and path == "/api/register":
        return api_register(body, handler)

    ctx = _auth(handler, query, body)
    _role_gate(ctx, path)
    if path.startswith("/api/study/"):
        # 精读题目接入题库（只读）：租户与权限全部来自验签后的 ctx；可见性口径与
        # api_bootstrap 的 question 查询一致（同租户即登录可见），后续如增加
        # 「教师未发布 / 考试未交卷」等状态字段，只需改这两个谓词，study_reader 不重查会话。
        def _question_visible(row: dict, _ctx: dict = ctx) -> bool:
            return row.get("tenant_id") == _ctx["tenant_id"]

        # P1-1（审查修复）：题库答案门控。demo 现行口径里 question.answer/analysis
        # 从不随 bootstrap 下发（api_bootstrap 只回 id/kp_id/stem/difficulty，判分在
        # 前端本地），唯一服务端判分口径 = submit_record 是否已有该用户对该题的
        # 提交记录（交卷后可看解析）。学生：已提交过原题 → 揭晓答案与解析；
        # 未提交 → 只给题面（answer=None, answer_revealed=False）。教师角色
        # 出题组卷需要核对答案，视为始终可揭晓。谓词显式传参，不在 study_reader 内重查。
        def _answer_revealed(row: dict, _ctx: dict = ctx) -> bool:
            if _ctx.get("role") in ("teacher", "org_trial"):
                return True
            with DB_LOCK:
                submitted = CONN.execute(
                    "SELECT 1 FROM submit_record WHERE tenant_id=? AND user_id=? "
                    "AND qid=? LIMIT 1",
                    (_ctx["tenant_id"], _ctx["user_id"], row.get("id"))).fetchone()
            return submitted is not None

        try:
            result = study_reader.dispatch(
                CONN, DB_LOCK, _ai_run, ctx, method,
                path.removeprefix("/api/study/"), query, body,
                question_visibility=_question_visible,
                question_reveal_answer=_answer_revealed)
            # ARCHIVE_AUTO=1：精读成功后自动归档（默认关闭，保留原手动归档行为）。
            if method == "POST" and path.endswith("/analyze") and isinstance(result, dict):
                _auto_archive(ctx, result.get("id"))
            return 200, result
        except study_reader.StudyError as exc:
            raise HttpError(exc.status, exc.code, str(exc)) from None

    # v4.66（GPT 阶段1 A2/A3）：练习提交幂等落库 + QA 只读账本（登录即可，隔离靠 ctx）
    if method == "POST" and path == "/api/practice/submit":
        return api_practice_submit(ctx, body, handler)
    if method == "GET" and path == "/api/practice/ledger":
        return api_practice_ledger(ctx, query)

    # v4.40 知识卡个人版：正文真实落库。GET 读唯一真值源；三个 POST 全部真实写 SQLite。
    # 不设角色闸（任何登录身份都只读写自己的卡），隔离靠 ctx 的 tenant_id + user_id。
    if path == "/api/kp/personal":
        if method == "GET":
            return api_kp_personal(ctx, query)
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET")
    if path.startswith("/api/kp/personal/"):
        if method != "POST":
            raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 POST")
        action = path[len("/api/kp/personal/"):].strip("/")
        if action == "merge":
            return api_kp_personal_merge(ctx, body)
        if action == "save":
            return api_kp_personal_save(ctx, body)
        if action == "undo":
            return api_kp_personal_undo(ctx, body)
        raise HttpError(404, "NOT_FOUND", f"未定义的接口 {method} {path}")

    # v4.36 视频观看进度（「继续听课」退出前定位）：存 user_preference(key=video_progress)。
    # 登录即可读写（不设角色闸），progress 只含演示字段，绝不接受 body 里的 tenant_id。
    if path == "/api/video/progress":
        if method == "GET":
            with DB_LOCK:
                row = CONN.execute(
                    "SELECT value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key='video_progress'",
                    (ctx["tenant_id"], ctx["user_id"])).fetchone()
            return 200, {"ok": True,
                         "progress": json.loads(row["value_json"]) if row else None}
        if method == "POST":
            v = body.get("progress") if isinstance(body, dict) else None
            if not isinstance(v, dict) or not isinstance(v.get("sec"), (int, float)) \
                    or v["sec"] < 0:
                raise HttpError(400, "BAD_REQUEST", "progress 需含非负数值 sec")
            v = {"video": str(v.get("video") or "马原 · 第3讲 实践与认识"),
                 "sec": round(float(v["sec"]), 1),
                 "dur": round(float(v.get("dur") or 2880), 1),
                 "updated_at": _now()}
            with DB_LOCK:
                CONN.execute(
                    "INSERT INTO user_preference (tenant_id,user_id,key,value_json) "
                    "VALUES (?,?,?,?) ON CONFLICT(tenant_id,user_id,key) "
                    "DO UPDATE SET value_json=excluded.value_json",
                    (ctx["tenant_id"], ctx["user_id"], "video_progress",
                     _json_dumps(v)))
            return 200, {"ok": True, "progress": v}
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET / POST")

    # v4.37 电子书阅读器写画标注持久化：按资料名存 user_preference(key=reader_marks:<doc>)。
    # strokes 为分页笔迹数组（演示口径：坐标为当次会话画布像素，窗口尺寸变化可能偏移）。
    if path == "/api/reader/marks":
        if method == "GET":
            with DB_LOCK:
                rows = CONN.execute(
                    "SELECT key,value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key LIKE 'reader_marks:%'",
                    (ctx["tenant_id"], ctx["user_id"])).fetchall()
            out = {}
            for r in rows:
                try:
                    out[r["key"][len("reader_marks:"):]] = json.loads(r["value_json"])
                except ValueError:
                    continue
            return 200, {"ok": True, "marks": out}
        if method == "POST":
            doc = str(body.get("doc") or "").strip()
            if not doc or len(doc) > 120:
                raise HttpError(400, "BAD_REQUEST", "doc 需为 1~120 字符的资料名")
            data = body.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("strokes"), dict):
                raise HttpError(400, "BAD_REQUEST", "data 需含 strokes 对象")
            payload = _json_dumps(data)
            if len(payload) > 512 * 1024:
                raise HttpError(400, "BAD_REQUEST", "标注数据超过 512KB 上限")
            with DB_LOCK:
                CONN.execute(
                    "INSERT INTO user_preference (tenant_id,user_id,key,value_json) "
                    "VALUES (?,?,?,?) ON CONFLICT(tenant_id,user_id,key) "
                    "DO UPDATE SET value_json=excluded.value_json",
                    (ctx["tenant_id"], ctx["user_id"], "reader_marks:" + doc, payload))
            return 200, {"ok": True, "doc": doc, "saved": True}
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET / POST")

    # v4.39 错题日志：按 用户+机构（token 解析）隔离，存 user_preference(key=wrong_log)。
    # 仅在判分为错时由前端写入；错题本 / 薄弱考点 / 逐题错因诊断的唯一数据源。
    if path == "/api/wrong/log":
        if method == "GET":
            with DB_LOCK:
                row = CONN.execute(
                    "SELECT value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key='wrong_log'",
                    (ctx["tenant_id"], ctx["user_id"])).fetchone()
            return 200, {"ok": True,
                         "log": json.loads(row["value_json"]) if row else {}}
        if method == "POST":
            log = body.get("log")
            if not isinstance(log, dict):
                raise HttpError(400, "BAD_REQUEST", "log 需为对象")
            payload = _json_dumps(log)
            if len(payload) > 512 * 1024:
                raise HttpError(400, "BAD_REQUEST", "错题日志超过 512KB 上限")
            with DB_LOCK:
                CONN.execute(
                    "INSERT INTO user_preference (tenant_id,user_id,key,value_json) "
                    "VALUES (?,?,?,?) ON CONFLICT(tenant_id,user_id,key) "
                    "DO UPDATE SET value_json=excluded.value_json",
                    (ctx["tenant_id"], ctx["user_id"], "wrong_log", payload))
            return 200, {"ok": True, "count": len(log)}
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET / POST")

    # v4.41 视频考点解析：老师讲稿 → 标记词规则解析 → 多知识点结构化清单。
    # 处理规则框架（规范化）：
    #   ① 输入 = 内置讲稿片段 seed（演示口径：视频不转码不转写，讲稿为内置事实源）；
    #   ② 规则解析器逐条识别标记词（这是考点 / 这是重点 / 这个易错 / 易错点 / 重点），
    #      归入对应知识点，保留老师原话与时间戳，绝不虚构讲稿之外的知识点；
    #   ③ 结果按 用户+视频 缓存于 user_preference(key=video_insight:<video>)，
    #      首次解析后幂等读回；同时返回 via 字段标明解析来源，便于端到端核验。
    if path == "/api/video/insight":
        if method == "GET":
            video = (query.get("video") or [""])[0] or "马原 · 第3讲 实践与认识"
            key = "video_insight:" + video
            with DB_LOCK:
                row = CONN.execute(
                    "SELECT value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key=?",
                    (ctx["tenant_id"], ctx["user_id"], key)).fetchone()
            if row:
                return 200, {"ok": True, "video": video, "via": "cache",
                             "insight": json.loads(row["value_json"])}
            # 内置讲稿片段（老师原话，含标记词与时间戳）——唯一事实源
            transcript = [
                {"ts": "03:12", "text": "这里大家注意，实践是认识的来源、动力、目的和检验标准——这是考点，每年必考。"},
                {"ts": "08:12", "text": "意识的本质是主观映象，这一点是重点，很多同学在这里丢分。"},
                {"ts": "12:35", "text": "实践是检验真理的唯一标准——这是考点，也是重点，两个标记同时命中。"},
                {"ts": "18:40", "text": "这个易错：千万不能说「认识先于实践」，关系不能颠倒。"},
                {"ts": "25:05", "text": "矛盾的同一性与斗争性推动事物发展——这是下一讲的引子，先记个钩子。"},
            ]
            MARKS = (("这是考点", "考点"), ("这是重点", "重点"),
                     ("这个易错", "易错"), ("易错", "易错"), ("重点", "重点"))
            kps, order = {}, []
            for seg in transcript:
                hits = [lab for kw, lab in MARKS if kw in seg["text"]]
                if not hits:
                    continue
                # 归类规则：具体主题词优先于泛词（「检验真理」→ 真理考点，而非泛实践）
                kp = ("真理与检验标准" if "真理" in seg["text"]
                      else "唯物辩证法" if ("矛盾" in seg["text"] or "辩证" in seg["text"])
                      else "物质与意识" if "意识" in seg["text"]
                      else "实践与认识")
                e = kps.setdefault(kp, {"kp": kp, "tags": [], "evidence": [], "ts": []})
                if kp not in order:
                    order.append(kp)
                for lab in hits:
                    if lab not in e["tags"]:
                        e["tags"].append(lab)
                e["evidence"].append(seg["text"])
                e["ts"].append(seg["ts"])
            insight = {"kps": [kps[k] for k in order],
                       "transcript": transcript,
                       "parsed_at": _now()}
            with DB_LOCK:
                CONN.execute(
                    "INSERT INTO user_preference (tenant_id,user_id,key,value_json) "
                    "VALUES (?,?,?,?) ON CONFLICT(tenant_id,user_id,key) "
                    "DO UPDATE SET value_json=excluded.value_json",
                    (ctx["tenant_id"], ctx["user_id"], key, _json_dumps(insight)))
            return 200, {"ok": True, "video": video, "via": "rule-parser",
                         "insight": insight}
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET")

    # v4.41 用户视频批注：时间戳 + 文本，按 用户+机构 存 user_preference(key=video_notes)。
    if path == "/api/video/notes":
        if method == "GET":
            with DB_LOCK:
                row = CONN.execute(
                    "SELECT value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key='video_notes'",
                    (ctx["tenant_id"], ctx["user_id"])).fetchone()
            return 200, {"ok": True,
                         "notes": json.loads(row["value_json"]) if row else []}
        if method == "POST":
            v = body.get("note") if isinstance(body, dict) else None
            if not isinstance(v, dict) or not str(v.get("text") or "").strip():
                raise HttpError(400, "BAD_REQUEST", "note 需含非空 text")
            sec = v.get("sec")
            if not isinstance(sec, (int, float)) or sec < 0:
                raise HttpError(400, "BAD_REQUEST", "note.sec 需为非负数值")
            note = {"id": "vn" + secrets.token_hex(5),
                    "video": str(v.get("video") or "马原 · 第3讲 实践与认识")[:120],
                    "sec": round(float(sec), 1),
                    "text": str(v["text"]).strip()[:500],
                    "at": _now()}
            with DB_LOCK:
                row = CONN.execute(
                    "SELECT value_json FROM user_preference "
                    "WHERE tenant_id=? AND user_id=? AND key='video_notes'",
                    (ctx["tenant_id"], ctx["user_id"])).fetchone()
            notes = json.loads(row["value_json"]) if row else []
            notes.insert(0, note)
            payload = _json_dumps(notes)
            if len(payload) > 512 * 1024:
                raise HttpError(400, "BAD_REQUEST", "批注总数超过 512KB 上限")
            with DB_LOCK:
                CONN.execute(
                    "INSERT INTO user_preference (tenant_id,user_id,key,value_json) "
                    "VALUES (?,?,?,?) ON CONFLICT(tenant_id,user_id,key) "
                    "DO UPDATE SET value_json=excluded.value_json",
                    (ctx["tenant_id"], ctx["user_id"], "video_notes", payload))
            return 200, {"ok": True, "note": note, "count": len(notes)}
        raise HttpError(405, "METHOD_NOT_ALLOWED", "仅 GET / POST")

    # v4.31 C 端多格式导入（architecture/23 §3）：tenant_id 只来自 ctx，
    # body/query/header 传值一律忽略；chunk 与 file 由 _dispatch 特判处理（二进制）。
    if path.startswith("/api/import/"):
        if method == "POST" and path == "/api/import/init":
            return importer.api_init(ctx, body)
        if method == "POST" and path == "/api/import/complete":
            return importer.api_complete(ctx, body)
        if method == "POST" and path == "/api/import/parse":
            return importer.api_parse(ctx, body)
        if method == "POST" and path.startswith("/api/import/assets/") and path.endswith("/delete"):
            aid = path[len("/api/import/assets/"):-len("/delete")].strip("/")
            return importer.api_delete(ctx, aid)
        if method == "GET" and path == "/api/import/assets":
            return importer.api_assets(ctx, query)
        if method == "GET" and path.startswith("/api/import/jobs/"):
            return importer.api_job(ctx, path[len("/api/import/jobs/"):].strip("/"))
        if method == "GET" and path == "/api/import/courses":
            return importer.api_courses(ctx)
        if method == "GET" and path.startswith("/api/import/courses/"):
            return importer.api_course_detail(ctx, path[len("/api/import/courses/"):].strip("/"))
        if method == "GET" and path.startswith("/api/import/assets/"):
            return importer.api_asset_detail(ctx, path[len("/api/import/assets/"):].strip("/"))
        raise HttpError(404, "NOT_FOUND", f"未定义的接口 {method} {path}")

    # ---------------------------------------------------------------------------
    # 跨软件接入层（architecture/26）：身份联邦 + Connector 适配器。
    # tenant_id 只来自 _auth 注入的 ctx；凭据加密落库；跨境 connector 一期 fail-closed。
    # ---------------------------------------------------------------------------
    if path.startswith("/api/integration/"):
        if method == "GET" and path == "/api/integration/connectors":
            return 200, {"ok": True, "connectors": integration.list_connectors()}
        # ---- 合规：PIPL 告知-同意（26 §11），第三方数据授权 gate ----
        if method == "GET" and path == "/api/integration/consent/terms":
            ct = _qval(query, "connector_type") or "canvas"
            return 200, {"ok": True, "terms": integration.consent_terms(ct)}
        if method == "POST" and path == "/api/integration/consent/grant":
            return _integration_consent_grant(ctx, body)
        if method == "POST" and path == "/api/integration/consent/revoke":
            return _integration_consent_revoke(ctx, body)
        if method == "GET" and path == "/api/integration/consent/list":
            iid = _qval(query, "integration_id")
            return 200, {"ok": True,
                         "consents": integration.list_consents(ctx, iid or None)}
        if method == "POST" and path == "/api/integration/register":
            return _integration_register(ctx, body)
        if method == "GET" and path == "/api/integration/list":
            rows = [_pub_integration(r) for r in integration.list_integrations(ctx)]
            return 200, {"ok": True, "integrations": rows}
        if method == "POST" and path.startswith("/api/integration/update/"):
            iid = path[len("/api/integration/update/"):].strip("/")
            return _integration_update(ctx, iid, body)
        if method == "GET" and path.startswith("/api/integration/identities"):
            prov = _qval(query, "provider")
            return 200, {"ok": True,
                         "identities": integration.list_external_identities(ctx, prov or None)}
        if method == "GET" and path.startswith("/api/integration/jwks/"):
            iid = path[len("/api/integration/jwks/"):].strip("/")
            row = integration.get_integration(iid)
            if not row or row["tenant_id"] != ctx["tenant_id"]:
                raise HttpError(404, "NOT_FOUND", "集成不存在")
            return 200, integration.CanvasConnector.jwks(row)
        if method == "POST" and path == "/api/integration/oidc/login":
            return _integration_oidc_login(ctx, body)
        if method == "POST" and path == "/api/integration/oidc/callback":
            return _integration_oidc_callback(ctx, body)
        if method == "POST" and path == "/api/integration/sctc_edu/sync":
            return api_sctc_edu_sync(ctx, body)
        if method == "POST" and path.startswith("/api/integration/sync/"):
            iid = path[len("/api/integration/sync/"):].strip("/")
            return _integration_sync(ctx, iid, body)
        if method == "GET" and (path == "/api/integration/jobs"
                                 or path.startswith("/api/integration/jobs/")):
            jid = path[len("/api/integration/jobs/"):].strip("/") if path != "/api/integration/jobs" else ""
            if jid:
                job = integration.get_sync_job(jid)
                if not job or job["tenant_id"] != ctx["tenant_id"]:
                    raise HttpError(404, "NOT_FOUND", "任务不存在")
                return 200, {"ok": True, "job": dict(job)}
            iid = _qval(query, "integration_id")
            return 200, {"ok": True,
                         "jobs": integration.list_sync_jobs(ctx, iid or None)}
        raise HttpError(404, "NOT_FOUND", f"未定义的接口 {method} {path}")

    # v4.30：本地可插拔支付层路由分发（mock + v4.73 alipay）。tenant_id 只来自 _auth 注入的
    # ctx，绝不读 body/query/header 的 tenant_id；/api/pay/notify/mock、
    # /api/pay/notify/alipay、/api/pay/return 由 _dispatch 单独处理
    # （契约要求回调原样返回纯文本 success/fail，不走统一 JSON 序列化）。
    if path.startswith("/api/pay/") and path not in (
            "/api/pay/notify/mock", "/api/pay/notify/alipay", "/api/pay/return"):
        api = payment.PaymentAPI(CONN, ctx, path, query)
        if method == "GET":
            if path == "/api/pay/catalog":
                return api.catalog()
            if path == "/api/pay/ledger":
                return api.ledger()
            if path.startswith("/api/pay/orders/"):
                return api.order_detail()
        if method == "POST":
            if path == "/api/pay/orders":
                return api.create_order(body)
            if path == "/api/pay/refunds":
                return api.refund(body)
            if path.startswith("/api/pay/orders/") and path.endswith("/confirm"):
                return api.confirm(body)
        raise HttpError(404, "NOT_FOUND", f"未定义的接口 {method} {path}")

    if method == "GET":
        if path == "/api/me":
            return 200, {"ok": True, "user": {
                "id": ctx["user_id"], "username": ctx["username"],
                "display_name": ctx["display_name"], "role": ctx["role"]},
                "tenant_id": ctx["tenant_id"], "capabilities": _capabilities(ctx["role"])}
        if path == "/api/billing/quota":
            return api_billing_quota(ctx)
        if path == "/api/billing/usage":
            return api_billing_usage(ctx, query)
        if path == "/api/billing/plans":
            return 200, {"ok": True, "plans": billing.plans(),
                         "note": "一期不接真实支付，价格为建议值，待商务拍板"}
        if path == "/api/billing/prices":
            return 200, {"ok": True, "model": "deepseek-chat",
                         "price": billing.price_of("deepseek-chat"),
                         "formula": "points = min(max((in*p_in + out*p_out + 999)//1000, min_charge), max_charge)",
                         "note": "1 积分 = ¥0.01"}
        if path == "/api/ai/capabilities":
            return api_ai_capabilities(ctx)
        if path == "/api/methods/rules":          # T12：解析方法规则库清单
            return api_methods_rules(ctx, query)
        # 新增只读端点：归档清单 / 背诵库 / 试卷库（tenant+owner 全由 ctx 提供）
        if path == "/api/archive/list":
            return api_archive_list(ctx, query)
        if path == "/api/recite/list":
            return api_recite_list(ctx)
        if path == "/api/recite/reminders":
            return api_recite_reminders(ctx)
        if path == "/api/paper/library":
            return api_paper_library(ctx)
        if path == "/api/paper/detail":
            return api_paper_detail(ctx, query)
        if path == "/api/org/invites":
            return api_org_invites(ctx, body, "GET")
        if path == "/api/bootstrap":
            return api_bootstrap(ctx, query)
        if path == "/api/materials":
            return api_materials(ctx, query)
        if path.startswith("/api/materials/"):
            return api_material_detail(ctx, path[len("/api/materials/"):].strip("/"))
        if path == "/api/student/inbox":
            return api_student_inbox(ctx)
        if path == "/api/student/plan":
            return api_student_plan(ctx)
        if path == "/api/teacher/dashboard":
            return api_teacher_dashboard(ctx, query)
    if method == "POST":
        if path == "/api/ai/chat":
            return api_ai_chat(ctx, body)
        if path == "/api/ai/invoke":
            return api_ai_invoke(ctx, body)
        # 新增写端点：归档 / 背诵库 / 试卷库 / 段落技能（POST 一律 (ctx, body)）
        if path == "/api/archive/set":
            return api_archive_set(ctx, body)
        if path == "/api/recite/add":
            return api_recite_add(ctx, body)
        if path == "/api/recite/keywords":
            return api_recite_keywords(ctx, body)
        if path == "/api/recite/logic":
            return api_recite_logic(ctx, body)
        if path == "/api/recite/check":
            return api_recite_check(ctx, body)
        if path == "/api/recite/cloze":
            return api_recite_cloze(ctx, body)
        if path == "/api/recite/proficiency":
            return api_recite_proficiency(ctx, body)
        if path == "/api/paper/save":
            return api_paper_save(ctx, body)
        if path == "/api/paper/summarize":
            return api_paper_summarize(ctx, body)
        if path == "/api/paragraph/skill":
            return api_paragraph_skill(ctx, body)
        # T10–T13：Gemini 补齐链路（均需登录态 ctx，tenant 只来自 ctx）
        if path == "/api/video/ask":
            return api_video_ask(ctx, body)
        if path == "/api/video/transcribe":
            return api_video_transcribe(ctx, body)
        if path == "/api/methods/apply":
            return api_methods_apply(ctx, body)
        if path == "/api/image/process":
            return api_image_process(ctx, body)
        if path == "/api/billing/subscribe":
            return api_billing_subscribe(ctx, body)
        if path == "/api/org/invites":
            return api_org_invites(ctx, body, "POST")
        if path == "/api/materials":
            return api_create_material(ctx, body)
        if path == "/api/materials/upload":
            return api_upload_material(ctx, body)
        if path == "/api/teacher/instructions":
            return api_teacher_instructions(ctx, body)
        parts = path.strip("/").split("/")
        # /api/student/inbox/<sid>/adopt
        if len(parts) == 5 and parts[:3] == ["api", "student", "inbox"] and parts[4] == "adopt":
            return api_adopt(ctx, parts[3])
        if path == "/api/admin/try-cross-tenant":
            return api_try_cross_tenant(ctx, body)
    raise HttpError(404, "NOT_FOUND", f"未定义的接口 {method} {path}")


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "DemoBackend/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 屏蔽默认访问日志，只用 _log 脱敏日志
        pass

    def _read_body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        if self.path.split('?', 1)[0].startswith('/api/study/') and n > 7_050_000:
            # 不解析/不缓存请求体，但要分块排空 socket 中已发来的字节；
            # 否则 Windows 上带未读入站数据直接关连接会发 RST，客户端拿不到 413 JSON。
            left = n
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
            raise HttpError(413, 'SIZE', '精读上传请求过大。')
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _dispatch(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if method == "OPTIONS":
            self.send_response(204)
            _cors(self)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "GET" and path == "/demo.html":
            _send_html(self, "demo.html")
            return
        if method == "GET" and path in ("/", "/prototype", "/index.html"):
            # 试用款：根路径就是主原型 + 首屏登录/注册门（配置由本函数注入，源文件不变）
            _send_prototype(self)
            return
        if method == "GET" and path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # v4.73：支付宝同步回跳落地页（匿名 GET，参数不可信，实际到账以异步通知为准）
        if method == "GET" and path == "/api/pay/return":
            raw = payment.return_page_html(query).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            _cors(self)
            self.end_headers()
            self.wfile.write(raw)
            return
        # v4.31 · GET /api/import/file/<id>：二进制回传 + Range 206，不能用 _send（JSON）。
        if method == "GET" and path.startswith("/api/import/file/"):
            try:
                ctx = _auth(self, query)
                importer.send_file(self, ctx, path[len("/api/import/file/"):].strip("/"))
            except HttpError as e:
                _send(self, e.status, e.payload)
            except Exception:
                _log("error", extra="type=import_file")
                _send(self, 500, {"ok": False, "error": "INTERNAL_ERROR",
                                  "message": "导入文件回传失败"})
            return
        # v4.33 · GET /web-src/<path>：静态资源（VibePay ES Module 等），详见 _send_static。
        #   仅 GET、无鉴权（公开 JS）；路径穿越在 _send_static 内拒绝；不进入 route()。
        if method == "GET" and path.startswith("/web-src/"):
            _send_static(self, path[len("/web-src/"):].strip("/"))
            return
        # v4.31 · POST /api/import/chunk：必须在 _read_body() 之前按 path 特判，
        # 按 Content-Length 用 64KB 循环流式写 .part，绝不复用 _read_body()；
        # 处理函数 api_chunk(ctx, body) 绝不二次读 self.rfile（keep-alive 会卡死）。
        if method == "POST" and path == "/api/import/chunk":
            try:
                ctx = _auth(self, query)                    # 分片仍过 _auth（token 走 query/header/cookie）
                body = importer.stream_chunk(self, query)   # 唯一一次读 rfile
                status, obj = importer.api_chunk(ctx, body)
            except HttpError as e:
                status, obj = e.status, e.payload
            except Exception:
                _log("error", extra="type=import_chunk")
                status, obj = 500, {"ok": False, "error": "INTERNAL_ERROR",
                                    "message": "导入分片处理失败"}
            _send(self, status, obj)
            return
        # v4.73：支付宝异步通知——匿名 POST、application/x-www-form-urlencoded。
        # 本分支在 _read_body() 之前特判并自行读取请求体（表单而非 JSON）；
        # 租户由 payment 层在 RSA2 验签后用 out_trade_no 反查订单确定；
        # 按契约原样返回纯文本 success/fail，不走统一 JSON 序列化。
        if method == "POST" and path == "/api/pay/notify/alipay":
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except (TypeError, ValueError):
                n = 0
            raw_in = self.rfile.read(n) if 0 < n <= 1024 * 1024 else b""
            params = {k: v[0] for k, v in urllib.parse.parse_qs(
                raw_in.decode("utf-8", "replace"), keep_blank_values=True).items()}
            try:
                text = payment.alipay_notify_anonymous(CONN, params)
            except Exception:  # 不泄露堆栈到回调方
                _log("error", extra="type=pay_notify_alipay")
                text = "fail"
            raw = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            _cors(self)
            self.end_headers()
            self.wfile.write(raw)
            return
        if method == "POST":
            try:
                body = self._read_body()
            except HttpError as e:
                # 超限请求体尚未读取；先按统一 JSON 契约回错误，再关闭连接，
                # 避免 keep-alive 下残留字节污染下一条请求或客户端收到空响应。
                self.close_connection = True
                _send(self, e.status, e.payload)
                return
        else:
            body = {}
        # v4.30：支付模拟回调按契约（22 §5 / 21 §5-7）原样返回【纯文本】success/fail，
        # 不走统一 JSON 序列化。仍沿用 _auth 鉴权，tenant_id 只来自验签 token。
        # body 已由上面读取一次；payment 层 POST 方法签名 (self, body)，绝不二次读取请求体
        # （HTTP/1.1 keep-alive 下重复 read 会阻塞卡死）。
        if method == "POST" and path == "/api/pay/notify/mock":
            try:
                ctx = _auth(self, query, body)
                text = payment.PaymentAPI(CONN, ctx, path, query).notify(body)
            except HttpError as e:
                _send(self, e.status, e.payload)
                return
            except Exception:  # 不泄露堆栈到回调方
                _log("error", extra="type=pay_notify")
                text = "fail"
            raw = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            _cors(self)
            self.end_headers()
            self.wfile.write(raw)
            return
        try:
            status, obj = route(method, path, query, body, self)
        except HttpError as e:
            status, obj = e.status, e.payload
            _log("blocked", extra=f"status={status} code={obj.get('error')}")
        except Exception as exc:  # 不泄露堆栈到客户端（§15 第 1 条）
            _log("error", extra=f"type={type(exc).__name__}")
            status, obj = 500, {"ok": False, "error": "INTERNAL_ERROR",
                               "message": "演示服务内部错误，请查看服务端日志"}
        _send(self, status, obj)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------------------
# 跨软件接入层 · HTTP 辅助处理器（凭据加密落库 / 身份联邦 / 同步任务）
# ---------------------------------------------------------------------------
def _qval(query, key: str):
    """parse_qs 把每个参数值包成 list，取首个；无则空串。"""
    v = query.get(key) if query else None
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def _pub_integration(row) -> dict:
    """对外集成视图：绝不回传 encrypted_secret / encrypted_private_key 明文或密文。"""
    d = dict(row)  # sqlite3.Row → dict（Row 无 .get）
    d["has_secret"] = bool(d.get("encrypted_secret"))
    d["has_private_key"] = bool(d.get("encrypted_private_key"))
    d.pop("encrypted_secret", None)
    d.pop("encrypted_private_key", None)
    return d


def _integration_register(ctx: dict, body: dict) -> tuple:
    connector_type = str(body.get("connector_type") or "").strip()
    mode = str(body.get("mode") or "").strip()
    row = integration.register_integration(
        ctx, connector_type=connector_type, mode=mode,
        display_name=body.get("display_name"), base_url=body.get("base_url"),
        client_id=body.get("client_id"), secret=body.get("secret"),
        scopes=body.get("scopes"), config=body.get("config"))
    # 标杆 connector 且要求 LTI 工具签名：自动生成 RSA 密钥对（私钥加密落库）
    if connector_type == "canvas" and body.get("lti_signing"):
        integration.CanvasConnector.generate_lti_keypair(row["integration_id"])
        row = integration.get_integration(row["integration_id"])
    _audit(ctx["tenant_id"], ctx, "integration.register",
           row["integration_id"], {"connector_type": connector_type, "mode": mode})
    return 200, {"ok": True, "integration": _pub_integration(row)}


def _integration_update(ctx: dict, integration_id: str, body: dict) -> tuple:
    row = integration.update_integration(
        ctx, integration_id, display_name=body.get("display_name"),
        base_url=body.get("base_url"), client_id=body.get("client_id"),
        secret=body.get("secret"), scopes=body.get("scopes"),
        status=body.get("status"), config=body.get("config"))
    if body.get("lti_signing") and not row["public_jwk"]:
        integration.CanvasConnector.generate_lti_keypair(row["integration_id"])
        row = integration.get_integration(row["integration_id"])
    return 200, {"ok": True, "integration": _pub_integration(row)}


def _integration_oidc_login(ctx: dict, body: dict) -> tuple:
    """LTI 1.3 登录握手第一步：拼出 LMS 授权 URL + 生成 state/nonce。"""
    iid = str(body.get("integration_id") or "").strip()
    row = integration.get_integration(iid)
    if not row or row["tenant_id"] != ctx["tenant_id"]:
        raise HttpError(404, "NOT_FOUND", "集成不存在")
    if not integration.is_connector_implemented(row["connector_type"]):
        raise HttpError(501, "NOT_IMPLEMENTED",
                        "connector %s 一期仅登记，未实现 OIDC 适配器" % row["connector_type"])
    import secrets as _secrets
    state = _secrets.token_urlsafe(16)
    nonce = _secrets.token_urlsafe(24)
    url = integration.CanvasConnector.build_oidc_login_url(
        row, login_hint=body.get("login_hint", ctx["user_id"]),
        target_link_uri=body.get("target_link_uri", ""),
        state=state, nonce=nonce, lti_message_hint=body.get("lti_message_hint"))
    return 200, {"ok": True, "authorization_url": url, "state": state, "nonce": nonce}


def _integration_oidc_callback(ctx: dict, body: dict) -> tuple:
    """LTI 1.3 登录握手第二步：验签 id_token，落外部身份（按账号定位学员/老师）。"""
    iid = str(body.get("integration_id") or "").strip()
    row = integration.get_integration(iid)
    if not row or row["tenant_id"] != ctx["tenant_id"]:
        raise HttpError(404, "NOT_FOUND", "集成不存在")
    if not integration.is_connector_implemented(row["connector_type"]):
        raise HttpError(501, "NOT_IMPLEMENTED",
                        "connector %s 一期仅登记，未实现 OIDC 适配器" % row["connector_type"])
    id_token = str(body.get("id_token") or "").strip()
    trusted = body.get("trusted_jwk") or body.get("trusted_jwks")
    if not trusted:
        raise HttpError(400, "BAD_REQUEST", "缺少 LMS 平台公钥（trusted_jwk/jwks）")
    try:
        identity = integration.CanvasConnector.validate_id_token(
            id_token, trusted, client_id=row["client_id"] or "",
            issuer=body.get("issuer", ""), expected_nonce=body.get("nonce"))
    except ValueError as e:
        raise HttpError(400, "LTI_TOKEN_INVALID", "id_token 校验失败：%s" % e)
    link = integration.upsert_external_identity(
        ctx, provider=row["connector_type"],
        external_user_id=identity["external_user_id"],
        external_email=identity.get("external_email"),
        external_name=identity.get("external_name"),
        external_login_id=identity.get("external_login_id"),
        role=identity.get("role"), raw=identity.get("raw"))
    _audit(ctx["tenant_id"], ctx, "integration.oidc_link", link["link_id"],
           {"provider": row["connector_type"], "ext": identity["external_user_id"]})
    return 200, {"ok": True, "identity": dict(link)}


def _require_consent(ctx: dict, integration_id: str, scope: str) -> None:
    """同步合规闸门：缺失 active 授权即 403（PIPL §13/§14，26 §11）。"""
    if not integration.has_active_consent(ctx, integration_id, scope):
        raise HttpError(403, "CONSENT_REQUIRED",
                        "缺少第三方数据授权（scope=%s）；请先在前端同意页授权" % scope)


def _integration_consent_grant(ctx: dict, body: dict) -> tuple:
    """授予第三方数据授权；校验集成归属本租户，scope 合法（roster/course_materials）。"""
    iid = str(body.get("integration_id") or "").strip()
    scope = str(body.get("scope") or "").strip()
    if scope not in ("roster", "course_materials"):
        raise HttpError(400, "BAD_REQUEST", "scope 必须为 roster 或 course_materials")
    row = integration.get_integration(iid)
    if not row or row["tenant_id"] != ctx["tenant_id"]:
        raise HttpError(404, "NOT_FOUND", "集成不存在")
    consent = integration.grant_consent(
        ctx, iid, scope, connector_type=row["connector_type"],
        external_org=row["display_name"] or row["base_url"])
    _audit(ctx["tenant_id"], ctx, "integration.consent_grant", iid,
           {"scope": scope, "status": "active"})
    return 200, {"ok": True, "consent": dict(consent)}


def _integration_consent_revoke(ctx: dict, body: dict) -> tuple:
    iid = str(body.get("integration_id") or "").strip()
    scope = str(body.get("scope") or "").strip()
    if scope not in ("roster", "course_materials"):
        raise HttpError(400, "BAD_REQUEST", "scope 必须为 roster 或 course_materials")
    row = integration.get_integration(iid)
    if not row or row["tenant_id"] != ctx["tenant_id"]:
        raise HttpError(404, "NOT_FOUND", "集成不存在")
    consent = integration.revoke_consent(ctx, iid, scope)
    if not consent:
        raise HttpError(404, "NOT_FOUND", "该授权记录不存在")
    _audit(ctx["tenant_id"], ctx, "integration.consent_revoke", iid, {"scope": scope})
    return 200, {"ok": True, "consent": dict(consent)}


def _integration_sync(ctx: dict, integration_id: str, body: dict) -> tuple:
    """触发同步：roster（花名册归一化入库）/ materials（资料归一化落库）。

    演示不隐式联网：调用方传入已拉取的 NRPS / Files JSON（与 26 §4 一致，网络由
    部署侧注入）。materials 的二进制正文通过 contents={title: base64} 携带。
    """
    row = integration.get_integration(integration_id)
    if not row or row["tenant_id"] != ctx["tenant_id"]:
        raise HttpError(404, "NOT_FOUND", "集成不存在")
    # 未实现专属适配器的 connector（如 moodle/超星/雨课堂/钉钉/企微）一期返回 501。
    if not integration.is_connector_implemented(row["connector_type"]):
        raise HttpError(501, "NOT_IMPLEMENTED",
                        "connector %s 一期仅登记，未实现同步适配器" % row["connector_type"])
    kind = str(body.get("kind") or "").strip()
    # 同步合规闸门：roster→roster 授权、materials→course_materials 授权，
    # 缺失即 403 CONSENT_REQUIRED（PIPL §13/§14 最小必要，26 §11）。
    if kind == "roster":
        _require_consent(ctx, integration_id, "roster")
    elif kind == "materials":
        _require_consent(ctx, integration_id, "course_materials")
    if kind == "roster":
        members = integration.CanvasConnector.norm_roster(body.get("nrps") or {})
        job = integration.create_sync_job(ctx, integration_id, "roster")
        for m in members:
            integration.upsert_external_identity(
                ctx, provider=row["connector_type"],
                external_user_id=m["external_user_id"],
                external_email=m.get("external_email"),
                external_name=m.get("external_name"),
                external_login_id=m.get("external_login_id"),
                role=m.get("role"), raw=m.get("raw"))
        integration.update_sync_job(job["job_id"], status="success",
                                    total=len(members), imported=len(members))
        _audit(ctx["tenant_id"], ctx, "integration.sync_roster", integration_id,
               {"imported": len(members)})
        return 200, {"ok": True, "job": dict(job), "imported": len(members)}
    if kind == "materials":
        files = integration.CanvasConnector.norm_materials(
            body.get("files") or {}, row["base_url"] or "")
        contents = body.get("contents") or {}

        def _content_for(m):
            b = contents.get(m["title"])
            if not b:
                return None
            import base64 as _b64
            try:
                return _b64.b64decode(b)
            except Exception:
                return None

        job = integration.create_sync_job(ctx, integration_id, "materials")
        summary = integration.CanvasConnector.import_materials(
            ctx, row, files, content_for=_content_for)
        integration.update_sync_job(
            job["job_id"],
            status="success" if summary["failed"] == 0 else "partial",
            total=len(files), imported=summary["imported"],
            skipped=summary["skipped"], failed=summary["failed"],
            errors=summary["errors"] if summary["errors"] else None)
        _audit(ctx["tenant_id"], ctx, "integration.sync_materials", integration_id,
               {"summary": {k: summary[k] for k in ("imported", "skipped", "failed")}})
        return 200, {"ok": True, "job": dict(job), "summary": summary}
    raise HttpError(400, "BAD_REQUEST", "未知同步类型：%s（应为 roster / materials）" % (kind or "(空)"))


def main() -> None:
    global _startup_external

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="AI 学习平台 · 师生关联与教学闭环演示后端")
    ap.add_argument("--port", type=int,
                    default=int(_startup_port_env) if _startup_port_env.isdigit() else 8899,
                    help="监听端口，默认 8899（或环境变量 PORT）")
    ap.add_argument("--host", default=_default_bind_host,
                    help="监听地址，默认 127.0.0.1；发布环境自动 0.0.0.0")
    args = ap.parse_args()

# localhost 显式绑定回环地址，使实际 bind 不依赖名称解析配置。
    host = "127.0.0.1" if args.host.lower() == "localhost" else args.host
    # CLI 可以触发保数，但不能撤销导入期已确定的保数要求。
    _startup_external = _startup_external or _effective_external(host, _startup_port_env)
    if _startup_external and SESSION_SECRET_SOURCE != "env":
        raise SystemExit(_secret_required)

    srv = Server((host, args.port), DemoHandler)
    try:
        _acquire_instance_lock(DB_PATH)
        init_db()
        try:
            _llm_cfg = llm_gateway.load_config()
            billing.assert_models_priced([_llm_cfg["LLM_MODEL"]])
            if billing.DEFAULT_MODEL != _llm_cfg["LLM_MODEL"]:
                raise RuntimeError("billing.DEFAULT_MODEL 与 llm_gateway.LLM_MODEL 不一致")
            print(f"[demo] 服务已启动: http://{host}:{args.port}/", flush=True)
            try:
                srv.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                pass
        finally:
            # 先关闭服务，再关闭请求处理所用的数据库连接。
            pass
    finally:
        try:
            srv.server_close()
        finally:
            if _instance_lock_fd is not None and globals().get("CONN") is not None:
                with DB_LOCK:
                    CONN.close()


if __name__ == "__main__":
    main()
