#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.31 · C 端多格式导入后端（architecture/23 是唯一契约）。

纯 Python 标准库 + sqlite3，零第三方依赖、零外网请求。个人文件绝不进 material 表。

与 server.py 的耦合只有一处：server.py 顶层调用 ``bind_server(globals())``，
本模块保存的是【模块命名空间 dict 的引用】，运行时按需取 CONN / DB_LOCK /
HttpError / _ai_run / _uid / _now / _log / _audit / _cors 等既有资产 —— 这样
无论以 ``python server.py``(__main__) / ``import server`` / ``runpy.run_path``
哪种方式启动都能拿到同一份全局，且不产生循环 import。

红线（23 §2.6 / §3）：tenant_id 与 user_id 只从 _auth() 注入的 ctx 取，
所有 SQL 同时带 tenant_id=? AND user_id=?；跨租户/跨用户一律 404。
init/chunk/complete/解包/列举/详情/预览/删除/课程目录一律 0 额度；
只有 POST /api/import/parse 复用既有 _ai_run() 计费链。
"""
from __future__ import annotations

import codecs
import hashlib
import json
import math
import os
import posixpath
import re
import secrets
import shutil
import stat
import struct
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import ai_capabilities  # 同目录、无循环依赖（只用到注册表/模板）

# ---------------------------------------------------------------------------
# 运行时绑定：server.py 顶层 bind_server(globals())
# ---------------------------------------------------------------------------
SERVER: dict | None = None


def bind_server(module_globals: dict) -> None:
    global SERVER
    SERVER = module_globals


def _conn():
    return SERVER["CONN"]


def _lock():
    return SERVER["DB_LOCK"]


def _err(status: int, code: str, message: str, extra=None, constraints=None):
    """构造既有 HttpError（raise _err(...) 使用）。"""
    return SERVER["HttpError"](status, code, message,
                               constraints=constraints, extra=extra)


def _uid(prefix: str) -> str:
    return SERVER["_uid"](prefix)


def _now() -> str:
    return SERVER["_now"]()


def _log(action: str, ctx=None, extra: str = "") -> None:
    try:
        SERVER["_log"](action, ctx, extra)
    except Exception:
        pass


def _audit(tenant: str, ctx, action: str, target: str, detail: dict) -> None:
    # audit_log 属于主 DDL；临时库单测可能没有该表，安全降级不影响主流程
    try:
        SERVER["_audit"](tenant, ctx, action, target, detail)
    except Exception:
        pass


def _cors(handler) -> None:
    try:
        SERVER["_cors"](handler)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 常量（23 §2.1 / §2.3）—— 模块级变量，单测可覆盖以构造超限场景
# ---------------------------------------------------------------------------
STORE_DIR = os.path.join(BASE_DIR, "_store")
CHUNKS_DIR = os.path.join(BASE_DIR, "_chunks")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


MAX_FILE_MB = _env_int("IMPORT_MAX_FILE_MB", 200)
MAX_SPACE_MB = _env_int("IMPORT_MAX_SPACE_MB", 1024)   # 1 GB
CHUNK_SIZE = 1024 * 1024                                # 1 MB
MAX_CHUNKS = 512
CHUNK_TTL_HOURS = 24
ZIP_MAX_ENTRIES = 300
ZIP_MAX_TOTAL_MB = 400
ZIP_MAX_SINGLE_MB = 200
ZIP_MAX_RATIO = 100


def _max_file_bytes() -> int:
    return MAX_FILE_MB * 1024 * 1024


def _max_space_bytes() -> int:
    return MAX_SPACE_MB * 1024 * 1024


def _zip_max_total() -> int:
    return ZIP_MAX_TOTAL_MB * 1024 * 1024


def _zip_max_single() -> int:
    return ZIP_MAX_SINGLE_MB * 1024 * 1024


EXT_KIND = {
    ".txt": "doc", ".md": "doc", ".csv": "doc", ".json": "doc",
    ".docx": "doc", ".pdf": "doc", ".srt": "doc", ".vtt": "doc",
    ".mp4": "video", ".webm": "video", ".mov": "video", ".m4v": "video",
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio",
    ".png": "image", ".jpg": "image", ".jpeg": "image",
    ".webp": "image", ".gif": "image",
    ".zip": "archive",
}
MIME = {
    ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
    ".srt": "application/x-subrip", ".vtt": "text/vtt",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
    ".zip": "application/zip",
}
_KIND_VALUES = frozenset({"doc", "video", "audio", "image", "archive"})
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fa5 ]")
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")

# ---------------------------------------------------------------------------
# 数据表（23 §5）：全部 CREATE TABLE IF NOT EXISTS + tenant_id
# ---------------------------------------------------------------------------
DDL = """
CREATE TABLE IF NOT EXISTS import_job (
  upload_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  filename TEXT, size INTEGER, sha1 TEXT, chunk_size INTEGER, total_chunks INTEGER,
  received_json TEXT, status TEXT, course_id TEXT, created_at TEXT, expires_at TEXT
);
CREATE TABLE IF NOT EXISTS user_asset (
  asset_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  sha1 TEXT, filename TEXT, ext TEXT, mime TEXT, size INTEGER, kind TEXT,
  storage_path TEXT, status TEXT, text_preview TEXT, transcript_status TEXT,
  parent_asset_id TEXT, course_id TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS user_course (
  course_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  title TEXT, subject TEXT, manifest_sha1 TEXT, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS user_course_item (
  item_id TEXT PRIMARY KEY, course_id TEXT, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  chapter_index INTEGER, chapter_title TEXT, item_index INTEGER, title TEXT,
  kind TEXT, asset_id TEXT, missing INTEGER, created_at TEXT
);
"""


def ensure_tables(conn) -> None:
    """幂等建表（仿 payment.ensure_tables）：init_db 旧库 / 新库两条路径都会调用。"""
    conn.executescript(DDL)
    conn.commit()
    try:
        cleanup_expired()   # 23 §2.3：启动时清理 24h 孤儿 _chunks/
    except Exception:
        pass


# ---------------------------------------------------------------------------
# DB 小工具：DB_LOCK + with CONN: 事务（复用既有并发语义）
# ---------------------------------------------------------------------------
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


def _limits() -> dict:
    return {"max_file_mb": MAX_FILE_MB, "chunk_size": CHUNK_SIZE,
            "max_chunks": MAX_CHUNKS, "max_space_mb": MAX_SPACE_MB,
            "zip_max_entries": ZIP_MAX_ENTRIES, "zip_max_total_mb": ZIP_MAX_TOTAL_MB,
            "zip_max_single_mb": ZIP_MAX_SINGLE_MB, "zip_max_ratio": ZIP_MAX_RATIO,
            "chunk_ttl_hours": CHUNK_TTL_HOURS}


def _qval(query, key: str) -> str:
    v = query.get(key) if query else None
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def _received(job) -> list:
    try:
        return sorted({int(i) for i in json.loads(job["received_json"] or "[]")})
    except Exception:
        return []


def _used_space(tenant: str, user: str) -> int:
    r = _q1("SELECT COALESCE(SUM(size),0) AS s FROM user_asset "
            "WHERE tenant_id=? AND user_id=? AND status!='DELETED'",
            (tenant, user))
    return int(r["s"]) if r else 0


def _asset_public(row) -> dict:
    """对外资产视图：绝不回传 storage_path（防路径泄露）。"""
    return {
        "asset_id": row["asset_id"], "sha1": row["sha1"],
        "filename": row["filename"], "ext": row["ext"], "mime": row["mime"],
        "size": row["size"], "kind": row["kind"], "status": row["status"],
        "text_preview": row["text_preview"],
        "transcript_status": row["transcript_status"],
        "parent_asset_id": row["parent_asset_id"], "course_id": row["course_id"],
        "created_at": row["created_at"],
    }


def _get_asset(ctx, asset_id):
    return _q1("SELECT * FROM user_asset WHERE asset_id=? AND tenant_id=? "
               "AND user_id=? AND status!='DELETED'",
               (asset_id, ctx["tenant_id"], ctx["user_id"]))


def _course_exists(ctx, course_id: str) -> bool:
    return _q1("SELECT course_id FROM user_course WHERE course_id=? AND tenant_id=? "
               "AND user_id=? AND status!='DELETED'",
               (course_id, ctx["tenant_id"], ctx["user_id"])) is not None


# ---------------------------------------------------------------------------
# 文件名 / 扩展名 / 魔数（23 §2.1 / §2.2）
# ---------------------------------------------------------------------------
def sanitize_filename(name) -> str:
    """只保留 [A-Za-z0-9._\\-\\u4e00-\\u9fa5 ]，其余替换 _，截断 120。"""
    name = str(name or "").strip().replace("\\", "_")
    return _SAFE_NAME_RE.sub("_", name)[:120]


def ext_of(filename: str) -> str:
    # 只取最后一段：a.pdf.exe / evil.png.exe 的 .exe 不在白名单 → 拒绝
    return os.path.splitext(filename)[1].lower()


def sniff(head: bytes, ext: str) -> bool:
    """扩展名说了不算：按 23 §2.2 校验完整文件头部魔数。"""
    if ext == ".png":
        return head[:4] == b"\x89PNG"
    if ext in (".jpg", ".jpeg"):
        return head[:3] == b"\xff\xd8\xff"
    if ext == ".gif":
        return head[:4] == b"GIF8"
    if ext == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == ".pdf":
        return head[:5] == b"%PDF-"
    if ext in (".docx", ".zip"):
        return head[:4] in (b"PK\x03\x04", b"PK\x05\x06")
    if ext in (".mp4", ".mov", ".m4v"):
        return head[4:8] == b"ftyp"
    if ext == ".webm":
        return head[:4] == b"\x1a\x45\xdf\xa3"
    if ext == ".mp3":
        return head[:3] == b"ID3" or head[:2] == b"\xff\xfb"
    if ext == ".wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext in (".txt", ".md", ".csv", ".json", ".srt", ".vtt"):
        b = head[:8192]
        if b"\x00" in b:
            return False
        try:
            # v4.31 修复：head[:8192] 是任意字节切片，末尾可能正好切断一个多字节汉字
            # （验收实测：92B/条的中文文本，8192%92=4 → 误判 MAGIC_MISMATCH，complete 400）。
            # 增量解码器 final=False 把不完整尾序列缓存而不报错；再校验缓存确实只是
            # 「某个合法 UTF-8 字符的前缀」，避免把真正的非法字节（如 0xFF）当尾巴放过。
            dec = codecs.getincrementaldecoder("utf-8")()
            dec.decode(b, final=False)
            tail = getattr(dec, "buffer", b"") or b""
            if tail:
                lead = tail[0]
                need = (2 if 0xC2 <= lead <= 0xDF else
                        3 if 0xE0 <= lead <= 0xEF else
                        4 if 0xF0 <= lead <= 0xF4 else 0)
                if not need or len(tail) >= need or any(
                        not (0x80 <= x <= 0xBF) for x in tail[1:]):
                    return False
            return True
        except UnicodeDecodeError:
            return False
    return False


# ---------------------------------------------------------------------------
# 文本抽取 / 视频时长（纯 stdlib；PDF 只登记不解析正文）
# ---------------------------------------------------------------------------
def extract_text(path: str, ext: str):
    """返回 (text_preview|None, note)。txt/md/csv/json 直读；docx 读 document.xml。"""
    if ext == ".docx":
        try:
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml")
            root = ET.fromstring(xml)
            parts = []
            for el in root.iter():
                if el.tag.endswith("}p"):
                    parts.append("\n")
                elif el.tag.endswith("}t") and el.text:
                    parts.append(el.text)
            text = "".join(parts).strip()
            return (text[:2000] or None), None
        except Exception:
            return None, "DOCX 正文抽取失败"
    if ext in (".txt", ".md", ".csv", ".json", ".srt", ".vtt"):
        try:
            with open(path, "rb") as f:
                text = f.read().decode("utf-8")
            return (text[:2000] or None), None
        except (UnicodeDecodeError, OSError):
            return None, "文本正文抽取失败"
    if ext == ".pdf":
        return None, "PDF 暂不解析正文（仅登记 + 浏览器预览/下载）"
    return None, None


def mp4_duration(path: str):
    """可选：解析 mp4 moov/mvhd 的 timescale/duration（秒），失败留空 None。
    绝不做转码/抽帧/ASR。"""
    try:
        with open(path, "rb") as f:
            data = f.read(16 * 1024 * 1024)
        i = data.find(b"mvhd")
        if i < 0 or i + 4 + 24 > len(data):
            return None
        p = i + 4
        ver = data[p]
        p += 4                       # version + flags
        if ver == 1:
            p += 16                  # creation + modification (64-bit)
            timescale = struct.unpack(">I", data[p:p + 4])[0]
            p += 4
            duration = struct.unpack(">Q", data[p:p + 8])[0]
        else:
            p += 8                   # creation + modification (32-bit)
            timescale = struct.unpack(">I", data[p:p + 4])[0]
            p += 4
            duration = struct.unpack(">I", data[p:p + 4])[0]
        if timescale > 0:
            return int(duration // timescale)
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 字幕 / 转写稿解析（视频重点笔记 · v4.34）：SRT / VTT 时间轴 → [{start,end,text}]
# 纯 stdlib；不做 ASR（语音转写由部署侧注入，见 26 §12.1 ③）。
# ---------------------------------------------------------------------------
_CUE_RE_HMS = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})")
_CUE_RE_MS = re.compile(
    r"(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _cue_to_sec(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def _fmt_ts(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%02d:%02d" % (m, s)


def parse_cue_text(text: str):
    """解析 SRT/VTT 字幕 → [{start, end, text}]（start/end 为秒，float）。
    无时间轴（纯文字稿）返回 []。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    cues, cur = [], None
    for ln in text.split("\n"):
        ln = ln.strip()
        m = _CUE_RE_HMS.search(ln)
        if m:
            g = m.groups()
            start = _cue_to_sec(g[0], g[1], g[2], g[3])
            end = _cue_to_sec(g[4], g[5], g[6], g[7])
        else:
            m = _CUE_RE_MS.search(ln)
            if m:
                g = m.groups()
                start = _cue_to_sec("0", g[0], g[1], g[2])
                end = _cue_to_sec("0", g[3], g[4], g[5])
        if m:
            cur = {"start": start, "end": end, "text": ""}
            cues.append(cur)
        elif cur is not None and ln:
            if ln.isdigit():
                continue                    # SRT 序号行，非字幕文本
            cur["text"] = (cur["text"] + " " + ln).strip()
    return [c for c in cues if c["text"]]


def _video_transcript(ctx: dict, asset):
    """视频配套文字稿：同 user 下、文件名主干相同的 .srt/.vtt/.txt/.md 资产。"""
    stem = os.path.splitext(asset["filename"])[0].lower()
    for ext in (".srt", ".vtt", ".txt", ".md"):
        row = _q1("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? "
                  "AND status='READY' AND kind='doc' AND lower(filename)=? "
                  "ORDER BY rowid DESC LIMIT 1",
                  (ctx["tenant_id"], ctx["user_id"], stem + ext))
        if row:
            return row
    return None


def _read_asset_text(row) -> str:
    """读 doc 类资产完整正文（读 storage 而非 2000 字节预览，字幕需要更长）。"""
    if row["kind"] != "doc" or row["ext"] == ".pdf":
        return ""
    try:
        with open(row["storage_path"], "r", encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


# ---------------------------------------------------------------------------
# 内容寻址落盘（23 §2.5）：临时文件 + os.replace 原子写；失败按「同 sha1 复用」
# ---------------------------------------------------------------------------
def _tenant_hash2(tenant: str) -> str:
    return hashlib.sha1(str(tenant).encode("utf-8")).hexdigest()[:2]


def _store_path(tenant: str, sha1: str) -> str:
    # 用户文件名绝不拼进落盘路径
    return os.path.join(STORE_DIR, _tenant_hash2(tenant), sha1[:2], sha1)


def store_blob(src: str, tenant: str, sha1: str) -> str:
    final = _store_path(tenant, sha1)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    if os.path.isfile(final):
        return final                       # 同 sha1 已存在即复用，不覆盖
    tmp = final + ".tmp-" + secrets.token_hex(6)
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 65536)
    except OSError:
        return final if os.path.isfile(final) else tmp
    try:
        os.replace(tmp, final)
    except OSError:
        # 本机已存在文件覆盖写可能被拒（历史铁律）：绝不抛错掀翻主流程
        if os.path.isfile(final):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return final
        return tmp                         # 兜底：临时文件仍可读
    return final


def _cleanup_chunks(upload_id: str) -> None:
    try:
        shutil.rmtree(os.path.join(CHUNKS_DIR, upload_id))
    except OSError:
        pass


def cleanup_expired() -> None:
    """启动清理：删掉 mtime 超过 24h 的孤儿 _chunks/<upload_id>/。"""
    if not os.path.isdir(CHUNKS_DIR):
        return
    cutoff = time.time() - CHUNK_TTL_HOURS * 3600
    for name in os.listdir(CHUNKS_DIR):
        p = os.path.join(CHUNKS_DIR, name)
        if not os.path.isdir(p):
            continue
        try:
            if os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# §3-1 POST /api/import/init
# ---------------------------------------------------------------------------
def api_init(ctx: dict, body: dict) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    filename = sanitize_filename(body.get("filename"))
    ext = ext_of(filename)
    if not ext or ext not in EXT_KIND:
        raise _err(400, "BAD_EXTENSION", "扩展名不在白名单或缺失：%s" % (ext or "无"))
    kind = EXT_KIND[ext]
    body_kind = str(body.get("kind") or "").strip()
    if body_kind and body_kind != kind:
        raise _err(400, "BAD_KIND", "kind 与扩展名推断不一致")
    try:
        size = int(body.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0 or size > _max_file_bytes():
        raise _err(400, "FILE_TOO_LARGE", "单文件超过 %d MB 上限" % MAX_FILE_MB)
    total_chunks = int(math.ceil(size / CHUNK_SIZE))
    if total_chunks > MAX_CHUNKS:
        raise _err(400, "TOO_MANY_CHUNKS", "分片数超过 %d" % MAX_CHUNKS)
    if _used_space(tenant, user) + size > _max_space_bytes():
        raise _err(400, "SPACE_QUOTA_EXCEEDED", "单用户空间超过 %d MB 上限" % MAX_SPACE_MB)

    sha1 = str(body.get("sha1") or "").strip().lower()
    course_id = str(body.get("course_id") or "").strip() or None
    if course_id and not _course_exists(ctx, course_id):
        raise _err(404, "NOT_FOUND", "课程包不存在")

    # init 阶段去重：同 tenant+user+sha1 直接复用，不重复落盘/建行
    if re.fullmatch(r"[0-9a-f]{40}", sha1 or ""):
        hit = _q1("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? "
                  "AND sha1=? AND status='READY'", (tenant, user, sha1))
        if hit:
            return 200, {"ok": True, "deduplicated": True, "asset": _asset_public(hit),
                         "upload_id": _uid("up"), "chunk_size": CHUNK_SIZE,
                         "total_chunks": total_chunks, "received": [], "resumed": False,
                         "limits": _limits(), "course_id": course_id}

    # 断点续传：同参数（文件名/大小/sha1）未完成的 job 复用其 upload_id + 已收分片
    now = _now()
    expires = (datetime.now(timezone.utc) + timedelta(hours=CHUNK_TTL_HOURS)) \
        .replace(microsecond=0).isoformat()
    existing = _q1(
        "SELECT * FROM import_job WHERE tenant_id=? AND user_id=? AND filename=? "
        "AND size=? AND sha1 IS ? AND status='UPLOADING' AND expires_at>?",
        (tenant, user, filename, size, sha1 or None, now))
    if existing:
        return 200, {"ok": True, "upload_id": existing["upload_id"],
                     "chunk_size": CHUNK_SIZE, "total_chunks": existing["total_chunks"],
                     "received": _received(existing), "resumed": True, "limits": _limits(),
                     "course_id": existing["course_id"]}

    upload_id = _uid("up")
    _x("INSERT INTO import_job VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (upload_id, tenant, user, filename, size, sha1 or None, CHUNK_SIZE,
        total_chunks, "[]", "UPLOADING", course_id, now, expires))
    _audit(tenant, ctx, "import.init", upload_id, {"filename": filename, "size": size})
    return 200, {"ok": True, "upload_id": upload_id, "chunk_size": CHUNK_SIZE,
                 "total_chunks": total_chunks, "received": [], "resumed": False,
                 "limits": _limits(), "course_id": course_id}


# ---------------------------------------------------------------------------
# §3-2 POST /api/import/chunk —— 二进制流式（唯一读 rfile 的地方）
#   server._dispatch 按 path 特判后调用本函数；api_chunk 处理函数签名 (ctx, body)，
#   绝不二次读 self.rfile（HTTP/1.1 keep-alive 会卡死）。
# ---------------------------------------------------------------------------
def stream_chunk(handler, query: dict) -> dict:
    upload_id = _qval(query, "upload_id")
    idx_raw = _qval(query, "index")
    if not _UPLOAD_ID_RE.fullmatch(upload_id):
        raise _err(400, "BAD_UPLOAD_ID", "upload_id 非法")
    try:
        index = int(idx_raw)
    except ValueError:
        raise _err(400, "BAD_INDEX", "index 非法")
    if index < 0 or index >= MAX_CHUNKS:
        raise _err(400, "BAD_INDEX", "index 越界")
    try:
        content_length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError):
        content_length = 0
    # 分片阶段只做长度与序号校验（魔数在 complete 对完整文件做一次）
    if content_length <= 0 or content_length > CHUNK_SIZE:
        raise _err(400, "BAD_CHUNK_LENGTH", "分片长度须在 1..%d 字节" % CHUNK_SIZE)

    d = os.path.join(CHUNKS_DIR, upload_id)
    os.makedirs(d, exist_ok=True)
    part = os.path.join(d, "%d.part" % index)
    tmp = part + ".tmp-" + secrets.token_hex(4)
    written = 0
    with open(tmp, "wb") as fo:
        remaining = content_length
        while remaining > 0:
            buf = handler.rfile.read(min(65536, remaining))   # 64KB 循环流式
            if not buf:
                break
            fo.write(buf)
            written += len(buf)
            remaining -= len(buf)
    if written != content_length:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise _err(400, "INCOMPLETE_CHUNK", "分片读取不完整")
    os.replace(tmp, part)     # 重复分片覆盖，天然幂等
    return {"upload_id": upload_id, "index": index, "written": written,
            "content_length": content_length, "part_path": part}


def api_chunk(ctx: dict, body: dict) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    upload_id, index = body.get("upload_id"), body.get("index")
    job = _q1("SELECT * FROM import_job WHERE upload_id=? AND tenant_id=? AND user_id=?",
              (upload_id, tenant, user))
    if not job:
        raise _err(404, "NOT_FOUND", "上传任务不存在")
    if job["status"] != "UPLOADING":
        raise _err(400, "JOB_CLOSED", "上传任务已完成或关闭")
    if job["expires_at"] and job["expires_at"] < _now():
        raise _err(400, "JOB_EXPIRED", "上传任务已过期")
    if index is None or index < 0 or index >= job["total_chunks"]:
        raise _err(400, "BAD_INDEX", "index 超出 total_chunks")
    part = body.get("part_path")
    if not part or not os.path.isfile(part):
        raise _err(400, "CHUNK_MISSING", "分片文件缺失")
    rec = set(_received(job))
    rec.add(index)
    _x("UPDATE import_job SET received_json=? WHERE upload_id=? AND tenant_id=? AND user_id=?",
       (json.dumps(sorted(rec)), upload_id, tenant, user))
    received = sorted(rec)
    nxt = next((i for i in range(job["total_chunks"]) if i not in rec), None)
    return 200, {"ok": True, "upload_id": upload_id, "received": received,
                 "next_index": nxt}


# ---------------------------------------------------------------------------
# §3-4 GET /api/import/jobs/<upload_id>
# ---------------------------------------------------------------------------
def api_job(ctx: dict, upload_id: str) -> tuple:
    job = _q1("SELECT * FROM import_job WHERE upload_id=? AND tenant_id=? AND user_id=?",
              (upload_id, ctx["tenant_id"], ctx["user_id"]))
    if not job:
        raise _err(404, "NOT_FOUND", "上传任务不存在")
    return 200, {"ok": True, "upload_id": upload_id, "status": job["status"],
                 "received": _received(job), "total_chunks": job["total_chunks"],
                 "expires_at": job["expires_at"], "size": job["size"],
                 "filename": job["filename"]}


# ---------------------------------------------------------------------------
# §3-3 POST /api/import/complete
# ---------------------------------------------------------------------------
def _merge_chunks(upload_id: str, total_chunks: int):
    d = os.path.join(CHUNKS_DIR, upload_id)
    merged = os.path.join(d, "_merged.tmp")
    h = hashlib.sha1()
    total = 0
    with open(merged, "wb") as out:
        for i in range(total_chunks):
            p = os.path.join(d, "%d.part" % i)
            with open(p, "rb") as f:
                while True:
                    b = f.read(65536)
                    if not b:
                        break
                    out.write(b)
                    h.update(b)
                    total += len(b)
    return merged, h.hexdigest(), total


def api_complete(ctx: dict, body: dict) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    upload_id = str(body.get("upload_id") or "").strip()
    job = _q1("SELECT * FROM import_job WHERE upload_id=? AND tenant_id=? AND user_id=?",
              (upload_id, tenant, user))
    if not job:
        raise _err(404, "NOT_FOUND", "上传任务不存在")
    if job["status"] == "DEDUP":
        hit = _q1("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? AND sha1=? "
                  "AND status='READY'", (tenant, user, job["sha1"]))
        return 200, {"ok": True, "deduplicated": True,
                     "asset": _asset_public(hit) if hit else None,
                     "job": {"upload_id": upload_id, "status": "DEDUP"}}
    if job["status"] != "UPLOADING":
        raise _err(400, "JOB_CLOSED", "上传任务已完成")
    rec = set(_received(job))
    need = set(range(job["total_chunks"]))
    if rec != need:
        raise _err(400, "CHUNKS_INCOMPLETE",
                   "分片未全部到达，缺 %d 片" % len(need - rec))
    try:
        merged, sha1, total = _merge_chunks(upload_id, job["total_chunks"])
    except OSError:
        raise _err(400, "CHUNKS_INCOMPLETE", "分片文件缺失")
    try:
        if total != job["size"]:
            raise _err(400, "SIZE_MISMATCH", "合并后大小与 init 不一致")
        declared = (job["sha1"] or "").strip().lower()
        if declared and declared != sha1:
            raise _err(400, "SHA1_MISMATCH", "sha1 不一致，拒绝入库")
        filename = job["filename"]
        ext = ext_of(filename)
        if ext not in EXT_KIND:
            raise _err(400, "BAD_EXTENSION", "扩展名非法")
        kind = EXT_KIND[ext]
        with open(merged, "rb") as f:
            head = f.read(8192)
        if not sniff(head, ext):
            raise _err(400, "MAGIC_MISMATCH", "文件内容与扩展名魔数不符，拒绝入库")

        # complete 阶段再次去重（真实 sha1，覆盖 init 未传/传错的情况）
        dup = _q1("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? AND sha1=? "
                  "AND status='READY'", (tenant, user, sha1))
        if dup:
            _x("UPDATE import_job SET status='DEDUP', sha1=? WHERE upload_id=?",
               (sha1, upload_id))
            _cleanup_chunks(upload_id)
            return 200, {"ok": True, "deduplicated": True, "asset": _asset_public(dup),
                         "job": {"upload_id": upload_id, "status": "DEDUP"}}
        if _used_space(tenant, user) + total > _max_space_bytes():
            raise _err(400, "SPACE_QUOTA_EXCEEDED", "单用户空间超限")

        storage = store_blob(merged, tenant, sha1)
        preview, note = extract_text(storage, ext)
        transcript = "not_available" if kind in ("video", "audio") else None
        duration = mp4_duration(storage) if (kind == "video" and ext in (".mp4", ".mov", ".m4v")) else None
        asset_id = _uid("as")
        _x("INSERT INTO user_asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (asset_id, tenant, user, sha1, filename, ext,
            MIME.get(ext, "application/octet-stream"), total, kind, storage,
            "READY", preview, transcript, None, job["course_id"], _now()))

        children, course, rejected = [], None, []
        if kind == "archive":
            children, course, rejected = _unpack_archive(
                ctx, asset_id, storage, job["course_id"])
        _x("UPDATE import_job SET status='DONE', sha1=? WHERE upload_id=?",
           (sha1, upload_id))
        _cleanup_chunks(upload_id)
        _audit(tenant, ctx, "import.complete", asset_id,
               {"sha1": sha1, "kind": kind, "children": len(children),
                "rejected": len(rejected)})
        out = {"ok": True,
               "asset": _asset_public(_q1("SELECT * FROM user_asset WHERE asset_id=?",
                                          (asset_id,))),
               "job": {"upload_id": upload_id, "status": "DONE", "sha1": sha1,
                       "size": total}}
        if children:
            out["children"] = children
        if course:
            out["course"] = course
        if rejected:
            out["rejected"] = rejected
        if note:
            out["note"] = note
        if duration is not None:
            out["duration_seconds"] = duration
        return 200, out
    finally:
        try:
            if os.path.isfile(merged):
                os.remove(merged)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# ZIP 安全解包（23 §2.4 七条逐条实现）
# ---------------------------------------------------------------------------
def _zip_item_problem(info, name: str, tmpdir: str):
    """返回拒绝原因；'DIR' 表示目录条目（跳过）；None 表示通过。"""
    if not name:
        return "空条目名"
    if name.endswith("/"):
        return "DIR"
    # zipfile 会把 \ 规范化成 / 存进 filename，但保留 orig_filename；
    # 用 orig_filename 精确实现「拒绝反斜杠穿越」（23 §2.4.1）。
    orig = getattr(info, "orig_filename", None) or name
    if "\\" in orig or "\\" in name:
        return "反斜杠穿越"
    if name.startswith("/") or posixpath.isabs(name):
        return "绝对路径"
    if re.match(r"^[A-Za-z]:", name) or (":" in name.split("/")[0]):
        return "盘符/绝对路径"
    if ".." in name.split("/"):
        return "../ 路径穿越"
    mode = (info.external_attr >> 16) & 0xFFFF
    if mode:
        ft = stat.S_IFMT(mode)
        if ft not in (0, stat.S_IFREG, stat.S_IFDIR):
            return "符号链接/设备文件"
    if info.flag_bits & 0x1:
        return "加密条目"
    # 归一化后必须仍位于独立临时解包目录内
    dest = os.path.abspath(os.path.normpath(os.path.join(tmpdir, name)))
    root = os.path.abspath(tmpdir)
    try:
        if os.path.commonpath([dest, root]) != root:
            return "归一化后路径越界"
    except ValueError:
        return "归一化后路径越界"
    return None


def _normalized_rel(name: str) -> str:
    return posixpath.normpath(name.replace("\\", "/")).lstrip("/")


def _safe_manifest_file(f: str) -> bool:
    if not f or "\\" in f:
        return False
    if f.startswith("/") or posixpath.isabs(f) or re.match(r"^[A-Za-z]:", f):
        return False
    if ".." in f.split("/"):
        return False
    return True


def _insert_rejected(ctx, parent_asset_id, name, reason, course_id):
    """任一子项失败只标该子项 REJECTED 并写明原因（23 §2.4.7）。"""
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    base = sanitize_filename(os.path.basename(name))
    sub_ext = ext_of(base)
    _x("INSERT INTO user_asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
       (_uid("as"), tenant, user, None, base, sub_ext,
        "application/octet-stream", 0, EXT_KIND.get(sub_ext, "doc"), None,
        "REJECTED", reason, None, parent_asset_id, course_id, _now()))


def _unpack_archive(ctx, parent_asset_id, zip_path, course_id):
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    children, rejected, rel_map = [], [], {}
    manifest_obj, manifest_sha1 = None, None
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        return [], None, [{"name": os.path.basename(zip_path), "reason": "非法 zip 文件"}]

    with zf:
        infos = zf.infolist()
        # 整体级解压炸弹（§2.3 / §8）：条目数 / 解压总量 / 剩余空间 / 压缩比
        if len(infos) > ZIP_MAX_ENTRIES:
            raise _err(400, "ZIP_BOMB", "ZIP 条目数超过 %d" % ZIP_MAX_ENTRIES)
        total_unc = sum(int(i.file_size) for i in infos)
        zip_size = max(1, os.path.getsize(zip_path))
        if total_unc > _zip_max_total():
            raise _err(400, "ZIP_BOMB", "解压总量超过 %d MB" % ZIP_MAX_TOTAL_MB)
        if total_unc > max(0, _max_space_bytes() - _used_space(tenant, user)):
            raise _err(400, "ZIP_BOMB", "解压总量超过单用户剩余空间")
        if total_unc / zip_size > ZIP_MAX_RATIO:
            raise _err(400, "ZIP_BOMB", "压缩比超过 %d:1" % ZIP_MAX_RATIO)

        # 绝不 extractall() 到用户路径：先解到独立临时目录，逐项校验通过才入库
        tmpdir = tempfile.mkdtemp(prefix="imp_zip_")
        try:
            for info in infos:
                name = info.filename
                problem = _zip_item_problem(info, name, tmpdir)
                if problem == "DIR":
                    continue
                if problem:
                    rejected.append({"name": name, "reason": problem})
                    _insert_rejected(ctx, parent_asset_id, name, problem, course_id)
                    continue

                safe_rel = _normalized_rel(name)
                dest = os.path.abspath(os.path.normpath(os.path.join(tmpdir, name)))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                h = hashlib.sha1()
                size = 0
                with zf.open(info) as src, open(dest, "wb") as fo:
                    while True:
                        b = src.read(65536)
                        if not b:
                            break
                        fo.write(b)
                        h.update(b)
                        size += len(b)
                        if size > int(info.file_size) + 1:
                            break
                if size > _zip_max_single():
                    r = "单条目超过 %d MB" % ZIP_MAX_SINGLE_MB
                    rejected.append({"name": name, "reason": r})
                    _insert_rejected(ctx, parent_asset_id, name, r, course_id)
                    continue

                base = sanitize_filename(os.path.basename(name))
                sub_ext = ext_of(base)
                if sub_ext not in EXT_KIND:              # 子项过 §2.1 白名单
                    r = "子项扩展名不在白名单"
                    rejected.append({"name": name, "reason": r})
                    _insert_rejected(ctx, parent_asset_id, name, r, course_id)
                    continue
                with open(dest, "rb") as f:
                    sub_head = f.read(8192)
                if not sniff(sub_head, sub_ext):        # 子项过 §2.2 魔数
                    r = "子项内容魔数与扩展名不符"
                    rejected.append({"name": name, "reason": r})
                    _insert_rejected(ctx, parent_asset_id, name, r, course_id)
                    continue

                # manifest.json 本身不入库（§4）
                if base.lower() == "manifest.json":
                    try:
                        with open(dest, "rb") as f:
                            manifest_obj = json.loads(f.read().decode("utf-8"))
                        manifest_sha1 = h.hexdigest()
                    except Exception:
                        rejected.append({"name": name, "reason": "manifest.json 非法"})
                    continue

                sub_sha1 = h.hexdigest()
                dup = _q1("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? "
                          "AND sha1=? AND status='READY'", (tenant, user, sub_sha1))
                if dup:
                    aid = dup["asset_id"]
                else:
                    storage = store_blob(dest, tenant, sub_sha1)
                    preview, _ = extract_text(storage, sub_ext)
                    sub_kind = EXT_KIND[sub_ext]
                    transcript = "not_available" if sub_kind in ("video", "audio") else None
                    aid = _uid("as")
                    # 嵌套 zip 不递归（§2.4.7）：内层 .zip 仅作为独立资产登记
                    _x("INSERT INTO user_asset VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (aid, tenant, user, sub_sha1, base, sub_ext,
                        MIME.get(sub_ext, "application/octet-stream"), size, sub_kind,
                        storage, "READY", preview, transcript, parent_asset_id,
                        course_id, _now()))
                rel_map[safe_rel] = aid
                rel_map[name] = aid
                children.append(_asset_public(
                    _q1("SELECT * FROM user_asset WHERE asset_id=?", (aid,))))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    course = None
    if manifest_obj is not None:
        course = _build_course(ctx, manifest_obj, manifest_sha1, rel_map, parent_asset_id)
    return children, course, rejected


def _build_course(ctx, manifest, manifest_sha1, rel_map, parent_asset_id):
    """§4 manifest.json → user_course + user_course_item（缺引用标 missing，不伪造资产）。"""
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    if not isinstance(manifest, dict) or manifest.get("schema") != "prepdojo.course/1":
        return None
    title = str(manifest.get("title") or "").strip()[:200]
    subject = str(manifest.get("subject") or "").strip()[:200]
    chapters = manifest.get("chapters")
    if not isinstance(chapters, list) or len(chapters) > 100:
        return None
    total_items = sum(len(c.get("items") or []) if isinstance(c, dict) else 0
                      for c in chapters)
    if total_items > 500:
        return None
    course_id = _uid("uc")
    _x("INSERT INTO user_course VALUES (?,?,?,?,?,?,?,?)",
       (course_id, tenant, user, title, subject, manifest_sha1, "READY", _now()))
    # 把该 zip 已成功解包的子资产挂到课程包
    _x("UPDATE user_asset SET course_id=? WHERE parent_asset_id=? AND tenant_id=? "
       "AND user_id=? AND status='READY'", (course_id, parent_asset_id, tenant, user))
    tree = []
    for ci, ch in enumerate(chapters):
        if not isinstance(ch, dict):
            continue
        ch_title = str(ch.get("title") or "").strip()[:200]
        items = ch.get("items") if isinstance(ch.get("items"), list) else []
        it_views = []
        for ii, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            f = str(it.get("file") or "").strip()
            kind = str(it.get("kind") or "").strip()
            it_title = str(it.get("title") or "").strip()[:200]
            missing, asset_id = 1, None
            if _safe_manifest_file(f) and kind in _KIND_VALUES:
                key = posixpath.normpath(f.replace("\\", "/"))
                asset_id = rel_map.get(key) or rel_map.get(f)
                if asset_id:
                    missing = 0
            iid = _uid("ui")
            _x("INSERT INTO user_course_item VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (iid, course_id, tenant, user, ci, ch_title, ii, it_title,
                kind if kind in _KIND_VALUES else None, asset_id, missing, _now()))
            it_views.append({"item_id": iid, "title": it_title, "kind": kind,
                             "asset_id": asset_id, "missing": bool(missing), "file": f})
        tree.append({"chapter_index": ci, "title": ch_title, "items": it_views})
    _audit(tenant, ctx, "import.course", course_id,
           {"title": title, "chapters": len(tree)})
    return {"course_id": course_id, "title": title, "subject": subject,
            "manifest_sha1": manifest_sha1, "chapters": tree}


# ---------------------------------------------------------------------------
# §3-5/6 GET /api/import/assets、assets/<id>、delete
# ---------------------------------------------------------------------------
def api_assets(ctx: dict, query: dict) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    sql = ("SELECT * FROM user_asset WHERE tenant_id=? AND user_id=? "
           "AND status='READY'")
    args = [tenant, user]
    kind = _qval(query, "kind")
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    course_id = _qval(query, "course_id")
    if course_id:
        sql += " AND course_id=?"
        args.append(course_id)
    sql += " ORDER BY created_at DESC, rowid DESC"
    rows = _q(sql, tuple(args))
    return 200, {"ok": True, "assets": [_asset_public(r) for r in rows],
                 "count": len(rows)}


def api_asset_detail(ctx: dict, asset_id: str) -> tuple:
    r = _get_asset(ctx, asset_id)
    if not r:
        raise _err(404, "NOT_FOUND", "资产不存在")
    return 200, {"ok": True, "asset": _asset_public(r)}


def api_delete(ctx: dict, asset_id: str) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    cur = _x("UPDATE user_asset SET status='DELETED' WHERE asset_id=? "
             "AND tenant_id=? AND user_id=? AND status!='DELETED'",
             (asset_id, tenant, user))
    if cur.rowcount == 0:
        raise _err(404, "NOT_FOUND", "资产不存在")
    _audit(tenant, ctx, "import.delete", asset_id, {"soft_delete": True})
    return 200, {"ok": True, "asset_id": asset_id, "status": "DELETED",
                 "soft_delete": True}


# ---------------------------------------------------------------------------
# §3-10/11 GET /api/import/courses、courses/<id>
# ---------------------------------------------------------------------------
def api_courses(ctx: dict) -> tuple:
    rows = _q("SELECT * FROM user_course WHERE tenant_id=? AND user_id=? "
              "AND status!='DELETED' ORDER BY created_at DESC",
              (ctx["tenant_id"], ctx["user_id"]))
    return 200, {"ok": True,
                 "courses": [{"course_id": r["course_id"], "title": r["title"],
                              "subject": r["subject"],
                              "manifest_sha1": r["manifest_sha1"],
                              "status": r["status"], "created_at": r["created_at"]}
                             for r in rows],
                 "count": len(rows)}


def api_course_detail(ctx: dict, course_id: str) -> tuple:
    tenant, user = ctx["tenant_id"], ctx["user_id"]
    c = _q1("SELECT * FROM user_course WHERE course_id=? AND tenant_id=? "
            "AND user_id=? AND status!='DELETED'", (course_id, tenant, user))
    if not c:
        raise _err(404, "NOT_FOUND", "课程包不存在")
    items = _q("SELECT * FROM user_course_item WHERE course_id=? AND tenant_id=? "
               "AND user_id=? ORDER BY chapter_index, item_index, rowid",
               (course_id, tenant, user))
    chapters = []
    for it in items:
        ci = int(it["chapter_index"])
        while len(chapters) <= ci:
            chapters.append({"chapter_index": len(chapters), "title": "", "items": []})
        chapters[ci]["title"] = it["chapter_title"]
        chapters[ci]["items"].append({
            "item_id": it["item_id"], "title": it["title"], "kind": it["kind"],
            "asset_id": it["asset_id"], "missing": bool(it["missing"])})
    return 200, {"ok": True, "course_id": course_id, "title": c["title"],
                 "subject": c["subject"], "manifest_sha1": c["manifest_sha1"],
                 "chapters": chapters}


# ---------------------------------------------------------------------------
# §3-7 GET /api/import/file/<id> 二进制回传 + Range 206（视频预览）
#   由 server._dispatch 特判直接调用（不能用 _send，那是 JSON）。
# ---------------------------------------------------------------------------
def send_file(handler, ctx: dict, asset_id: str) -> None:
    a = _get_asset(ctx, asset_id)
    if not a:
        raise _err(404, "NOT_FOUND", "资产不存在")
    path = a["storage_path"]
    if not path or not os.path.isfile(path):
        raise _err(404, "NOT_FOUND", "文件不存在")
    total = os.path.getsize(path)
    mime = a["mime"] or "application/octet-stream"
    rng = str(handler.headers.get("Range", "") or "").strip()
    start, end, status = 0, total - 1, 200
    if rng.startswith("bytes="):
        spec = rng[6:].split(",", 1)[0].strip()
        m = re.fullmatch(r"(\d*)-(\d*)", spec)
        if m:
            s, e = m.group(1), m.group(2)
            if s == "" and e != "":
                suffix = int(e)
                start = max(0, total - suffix)
                end = total - 1
            else:
                start = int(s) if s else 0
                end = min(int(e), total - 1) if e else total - 1
            if start > end or start >= total:
                handler.send_response(416)
                handler.send_header("Content-Range", "bytes */%d" % total)
                handler.send_header("Content-Length", "0")
                _cors(handler)
                handler.end_headers()
                return
            status = 206
    length = (end - start + 1) if total > 0 else 0
    handler.send_response(status)
    handler.send_header("Content-Type", mime)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
    _cors(handler)
    handler.end_headers()
    with open(path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            buf = f.read(min(65536, remaining))
            if not buf:
                break
            handler.wfile.write(buf)
            remaining -= len(buf)


# ---------------------------------------------------------------------------
# §3-12 POST /api/import/parse —— 唯一计费入口（复用既有 _ai_run）
# ---------------------------------------------------------------------------
def _parse_video(ctx: dict, asset, cap: str, caps, body: dict) -> tuple:
    """视频重点笔记：配套文字稿（同名 .srt/.vtt/.txt）→ 时间轴字幕 → 复用 _ai_run 计费链。
    找不到配套文字稿 / 文字稿为空时不调模型、不计费，明确提示。"""
    sub = _video_transcript(ctx, asset)
    if not sub:
        return 200, {"ok": True, "supported": False, "billed": False,
                     "capability": cap, "text": "视频暂无可解析内容",
                     "note": "未找到配套转写稿：请导入与视频同名的 .srt/.vtt/.txt 文字稿后重试"}
    raw = _read_asset_text(sub).strip()
    if not raw:
        return 200, {"ok": True, "supported": False, "billed": False,
                     "capability": cap, "text": "配套文字稿为空",
                     "note": "文字稿内容为空，无法提取重点笔记"}
    cues = parse_cue_text(raw)
    if cues:
        material = "\n".join("[%s] %s" % (_fmt_ts(c["start"]), c["text"]) for c in cues)
        timed = True
    else:
        material = raw
        timed = False
    payload = {"material": material, "title": asset["filename"]}
    messages = caps.build_import_messages(cap, payload)
    crid = (str(body.get("idempotency_key") or "").strip()
            or str(body.get("client_request_id") or "").strip()
            or secrets.token_hex(8))
    out = SERVER["_ai_run"](ctx, messages, crid=crid, est=0, capability=cap)
    out["capability"] = cap
    out["billed"] = not bool(out.get("replay"))   # 幂等重放不重复扣费
    out["timed"] = timed
    out["cues"] = [{"start": c["start"], "end": c["end"], "text": c["text"]}
                   for c in cues]
    out["transcript"] = sub["filename"]
    return 200, out


def api_parse(ctx: dict, body: dict) -> tuple:
    caps = SERVER.get("ai_capabilities") or ai_capabilities
    import_caps = getattr(caps, "IMPORT_CAPABILITIES", {})
    cap = str(body.get("capability") or "").strip()
    if cap not in import_caps:
        raise _err(400, "BAD_REQUEST", "未知导入解析能力：%s" % (cap or "(空)"),
                   extra={"available": list(import_caps.keys())})
    asset_id = str(body.get("asset_id") or "").strip()
    asset = _get_asset(ctx, asset_id)
    if not asset:
        raise _err(404, "NOT_FOUND", "资产不存在")

    # 视频：优先找配套文字稿（同名 .srt/.vtt/.txt）走重点笔记
    if asset["kind"] == "video":
        return _parse_video(ctx, asset, cap, caps, body)

    # 音频/图片/压缩包/PDF 无可抽取正文：明确留白，不计费、不调 _ai_run
    if asset["kind"] in ("audio", "image", "archive") or \
            not (asset["text_preview"] or "").strip():
        return 200, {"ok": True, "supported": False, "billed": False,
                     "capability": cap, "text": "暂不支持内容解析",
                     "note": "该类型资产（音频/图片/压缩包/PDF）暂不做内容理解，"
                             "未发起模型调用、未扣费"}

    # 服务端读出资产正文（text_preview 本身即前 2000 字节节选），注明「以下为节选」，
    # 不谎称全文分析；ai_capabilities._MAX_FIELD_CHARS=600 还会再截断一次。
    excerpt = asset["text_preview"][:500]
    payload = {
        "material": "以下为资料正文节选（非全文）：\n" + excerpt,
        "title": asset["filename"],
        "count": 3,
        "scope": "导入资料",
        "topics": asset["filename"],
    }
    messages = caps.build_import_messages(cap, payload)
    crid = (str(body.get("idempotency_key") or "").strip()
            or str(body.get("client_request_id") or "").strip()
            or secrets.token_hex(8))
    out = SERVER["_ai_run"](ctx, messages, crid=crid, est=0, capability=cap)
    out["capability"] = cap
    out["billed"] = not bool(out.get("replay"))   # 幂等重放不重复扣费，不算本次计费
    out["excerpt_only"] = True
    return 200, out
