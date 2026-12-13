#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.31 · C 端多格式导入专项单测（architecture/23 §8）。

独立：每个用例 :memory: 临时库 + 临时目录（_store/_chunks），
绝不连接 / 污染真实 demo.db 与真实 _store/，不需要启动 8899。
判据一律「测行为不测实现」：真上传、真解包、真落盘、真扣费、真隔离。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import server            # 顶层会 importer.bind_server(globals())
import importer
import billing
import llm_gateway
import ai_capabilities


def ctx(uid="u1", tid="t1", role="self"):
    return {"user_id": uid, "tenant_id": tid, "username": uid,
            "display_name": uid, "role": role, "token_prefix": "x"}


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 32
TXT = "第一章 唯物论：实践是认识的来源与检验标准。".encode("utf-8")
DOCX_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    b'<w:body><w:p><w:r><w:t>\xe9\xa9\xac\xe5\x8e\x9f '
    b'\xe5\xae\x9e\xe8\xb7\xb5\xe4\xb8\x8e\xe8\xae\xa4\xe8\xaf\x86</w:t>'
    b'</w:r></w:p></w:body></w:document>')


def make_zip(entries):
    """entries: (name, data[, compress_type, external_attr, flag_bits])。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for e in entries:
            name, data = e[0], e[1]
            zi = zipfile.ZipInfo(name)
            zi.compress_type = (e[2] if len(e) > 2 and e[2] is not None
                                else zipfile.ZIP_DEFLATED)
            if len(e) > 3 and e[3] is not None:
                zi.external_attr = e[3]
            if len(e) > 4 and e[4] is not None:
                zi.flag_bits = e[4]
            z.writestr(zi, data)
    return buf.getvalue()


def mark_encrypted(zb):
    """在字节层面把【第一个】条目的 general purpose flag 第 0 位置 1（加密标志）。
    zipfile.writestr 会重置 zinfo.flag_bits，故手动置位构造真实加密条目。"""
    import struct
    b = bytearray(zb)
    struct.pack_into("<H", b, 6,
                     struct.unpack_from("<H", b, 6)[0] | 0x1)          # local header
    eocd = zb.rfind(b"PK\x05\x06")
    cd_off = struct.unpack_from("<I", zb, eocd + 16)[0]
    struct.pack_into("<H", b, cd_off + 8,
                     struct.unpack_from("<H", b, cd_off + 8)[0] | 0x1)  # central dir
    return bytes(b)


def fake_chat(messages, *, max_tokens=None, timeout_s=None):
    """本地模拟网关结果：不发外网、不读密钥，供 _ai_run 计费链结算。"""
    return {"ok": True, "text": "（mock）要点：实践与认识。",
            "model_used": "deepseek-chat",
            "usage": {"prompt_tokens": 120, "completion_tokens": 80,
                      "total_tokens": 200},
            "mock": True, "latency_ms": 1}


class ChunkHandler:
    """二进制分片用的最小 handler：只有 headers.get 与 rfile.read。"""
    def __init__(self, data):
        self.headers = {"Content-Length": str(len(data))}
        self.rfile = io.BytesIO(data)


class FileHandler:
    """二进制回传用的最小 handler。"""
    def __init__(self, rng=None):
        self.headers = {"Range": rng} if rng else {}
        self.status = None
        self.h = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.h[k] = v

    def end_headers(self):
        pass


TABLES = ("import_job", "user_asset", "user_course", "user_course_item")


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="imp_test_")
        self._orig = {k: getattr(importer, k) for k in
                      ("STORE_DIR", "CHUNKS_DIR", "MAX_FILE_MB", "MAX_SPACE_MB",
                       "ZIP_MAX_ENTRIES", "ZIP_MAX_TOTAL_MB",
                       "ZIP_MAX_SINGLE_MB", "ZIP_MAX_RATIO")}
        importer.STORE_DIR = os.path.join(self.tmp, "_store")
        importer.CHUNKS_DIR = os.path.join(self.tmp, "_chunks")
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        billing.ensure_tables(self.conn)
        importer.ensure_tables(self.conn)
        billing.init_for_user(self.conn, "u1", "t1", "personal")
        server.CONN = self.conn
        importer.bind_server(server.__dict__)
        self._patcher = mock.patch.object(llm_gateway, "chat", side_effect=fake_chat)
        self._chat = self._patcher.start()
        self.ctx = ctx()
        self.addCleanup(self._restore)

    def _restore(self):
        for k, v in self._orig.items():
            setattr(importer, k, v)
        try:
            self._patcher.stop()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        server.CONN = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def _http(self, status, fn, *a, **kw):
        with self.assertRaises(server.HttpError) as cm:
            fn(*a, **kw)
        self.assertEqual(cm.exception.status, status)
        return cm.exception

    def _usage(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM usage_log WHERE tenant_id=? AND user_id=?",
            ("t1", "u1")).fetchone()[0]

    def _balance(self):
        r = self.conn.execute(
            "SELECT free_left, points_balance FROM billing_account "
            "WHERE tenant_id=? AND user_id=?", ("t1", "u1")).fetchone()
        return (int(r[0]) + int(r[1])) if r else 0

    def _init(self, filename, data, sha1=None, c=None, **kw):
        c = c or self.ctx
        body = {"filename": filename, "size": len(data)}
        if sha1 == "auto":
            body["sha1"] = hashlib.sha1(data).hexdigest()
        elif sha1 is not None:
            body["sha1"] = sha1
        body.update(kw)
        st, o = importer.api_init(c, body)
        self.assertEqual(st, 200)
        return o

    def _chunk(self, upload_id, index, part, c=None):
        c = c or self.ctx
        h = ChunkHandler(part)
        meta = importer.stream_chunk(h, {"upload_id": upload_id,
                                         "index": str(index)})
        self.assertEqual(h.rfile.tell(), len(part))   # rfile 只读一次，不二次读
        st, r = importer.api_chunk(c, meta)           # (ctx, body) 不碰 rfile
        self.assertEqual(st, 200)
        return r

    def _upload(self, filename, data, sha1="auto", c=None, order=None, **kw):
        c = c or self.ctx
        o = self._init(filename, data, sha1=sha1, c=c, **kw)
        uid, total = o["upload_id"], o["total_chunks"]
        slices = [data[i * importer.CHUNK_SIZE:(i + 1) * importer.CHUNK_SIZE]
                  for i in range(total)]
        for i in (order if order is not None else list(range(total))):
            self._chunk(uid, i, slices[i], c)
        st, out = importer.api_complete(c, {"upload_id": uid})
        self.assertEqual(st, 200)
        return out

    def _zip_upload(self, entries, filename="pack.zip"):
        return self._upload(filename, make_zip(entries))

    def _rejected(self, bad_name, *extra):
        entries = [(bad_name, b"evil payload")]
        entries.extend(extra)
        out = self._zip_upload(entries)
        rej = {r["name"]: r["reason"] for r in out.get("rejected", [])}
        self.assertIn(bad_name, rej)
        return out, rej[bad_name]

    # ================================================================= 安全专项
    def test_sec_path_dotdot(self):
        out, reason = self._rejected("../evil.txt", ("ok.txt", b"good"))
        self.assertIn("穿越", reason)
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_path_absolute(self):
        out, reason = self._rejected("/etc/evil.txt", ("ok.txt", b"good"))
        self.assertIn("绝对路径", reason)
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_path_drive(self):
        out, reason = self._rejected("C:/evil.txt", ("ok.txt", b"good"))
        self.assertIn("盘符", reason)
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_path_backslash(self):
        out = self._zip_upload([("..\\evil.txt", b"evil"), ("ok.txt", b"good")])
        rej = out.get("rejected", [])
        self.assertGreaterEqual(len(rej), 1)
        self.assertTrue(any("反斜杠" in r["reason"] or "穿越" in r["reason"]
                            for r in rej))
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_symlink(self):
        attr = (stat.S_IFLNK | 0o777) << 16
        out = self._zip_upload([("link.txt", b"evil", None, attr),
                                ("ok.txt", b"good")])
        rej = {r["name"]: r["reason"] for r in out.get("rejected", [])}
        self.assertIn("link.txt", rej)
        self.assertIn("符号链接", rej["link.txt"])
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_encrypted(self):
        zb = make_zip([("enc.txt", b"evil"), ("ok.txt", b"good")])
        out = self._upload("pack.zip", mark_encrypted(zb))
        rej = {r["name"]: r["reason"] for r in out.get("rejected", [])}
        self.assertIn("enc.txt", rej)
        self.assertIn("加密", rej["enc.txt"])
        self.assertEqual(len(out.get("children", [])), 1)

    def test_sec_zip_bomb_ratio(self):
        big = b"A" * (2 * 1024 * 1024)      # 压缩比 >> 100:1
        zb = make_zip([("bomb.txt", big)])
        e = self._http(400, self._upload, "bomb.zip", zb)
        self.assertEqual(e.payload["error"], "ZIP_BOMB")

    def test_sec_disguised_extension_rejected(self):
        for name in ("a.pdf.exe", "evil.png.exe", "noext", "x.py", "x.html"):
            self._http(400, importer.api_init, self.ctx,
                       {"filename": name, "size": 100})

    def test_sec_magic_mismatch_rejected(self):
        e = self._http(400, self._upload, "x.png", b"plain text, not a png")
        self.assertEqual(e.payload["error"], "MAGIC_MISMATCH")

    def test_sec_over_file_limit(self):
        self._http(400, importer.api_init, self.ctx,
                   {"filename": "big.mp4",
                    "size": (importer.MAX_FILE_MB + 1) * 1024 * 1024})

    def test_sec_over_space_quota(self):
        importer.MAX_SPACE_MB = 0
        e = self._http(400, importer.api_init, self.ctx,
                       {"filename": "a.txt", "size": 10})
        self.assertEqual(e.payload["error"], "SPACE_QUOTA_EXCEEDED")

    def test_sec_nested_zip_no_recursion(self):
        inner = make_zip([("inside.txt", b"inner secret")])
        out = self._upload("outer.zip", make_zip([("inner.zip", inner)]))
        self.assertEqual(len(out.get("children", [])), 1)
        self.assertEqual(out["children"][0]["filename"], "inner.zip")
        st, o = importer.api_assets(self.ctx, {})
        self.assertNotIn("inside.txt", [a["filename"] for a in o["assets"]])

    # ================================================================= 功能专项
    def test_fun_chunk_out_of_order(self):
        data = b"ABCDEFGH" * 300000          # > 2MB → 3 片
        out = self._upload("big.txt", data, order=[2, 0, 1, 1])
        self.assertTrue(out["ok"])
        row = self.conn.execute("SELECT sha1 FROM user_asset WHERE kind='doc'").fetchone()
        self.assertEqual(row["sha1"], hashlib.sha1(data).hexdigest())

    def test_fun_chunk_duplicate_and_resume(self):
        data = TXT * 100000                  # 多片
        o = self._init("r.txt", data, sha1="auto")
        uid, total = o["upload_id"], o["total_chunks"]
        slices = [data[i * importer.CHUNK_SIZE:(i + 1) * importer.CHUNK_SIZE]
                  for i in range(total)]
        for i in (0, 0, 1):                  # 含重复分片
            self._chunk(uid, i, slices[i])
        o2 = self._init("r.txt", data, sha1="auto")   # 断点续传
        self.assertTrue(o2["resumed"])
        self.assertEqual(o2["upload_id"], uid)
        self.assertEqual(o2["received"], [0, 1])
        for i in range(2, total):
            self._chunk(uid, i, slices[i])
        st, out = importer.api_complete(self.ctx, {"upload_id": uid})
        self.assertTrue(out["ok"])
        self.assertEqual(out["job"]["sha1"], hashlib.sha1(data).hexdigest())

    def test_fun_sha1_mismatch(self):
        e = self._http(400, self._upload, "s.txt", TXT, sha1="0" * 40)
        self.assertEqual(e.payload["error"], "SHA1_MISMATCH")

    def test_fun_init_dedup(self):
        out1 = self._upload("a.txt", TXT)
        o2 = self._init("b.txt", TXT, sha1="auto")
        self.assertTrue(o2.get("deduplicated"))
        self.assertEqual(o2["asset"]["asset_id"], out1["asset"]["asset_id"])

    def test_fun_complete_dedup(self):
        out1 = self._upload("a.txt", TXT)
        o = self._init("c.txt", TXT, sha1=None)       # init 不传 sha1
        uid = o["upload_id"]
        for i in range(o["total_chunks"]):
            self._chunk(uid, i, TXT[i * importer.CHUNK_SIZE:
                                    (i + 1) * importer.CHUNK_SIZE])
        st, out2 = importer.api_complete(self.ctx, {"upload_id": uid})
        self.assertTrue(out2.get("deduplicated"))
        self.assertEqual(out2["asset"]["asset_id"], out1["asset"]["asset_id"])
        st, listed = importer.api_assets(self.ctx, {})
        self.assertEqual(listed["count"], 1)          # 不重复建资产行

    def test_fun_zip_partial_success(self):
        out = self._zip_upload([("good.txt", b"hello \xe6\xad\xa3\xe6\x96\x87"),
                                ("evil.exe", b"MZ fake exe")])
        self.assertEqual(len(out.get("children", [])), 1)
        self.assertEqual(len(out.get("rejected", [])), 1)
        st, o = importer.api_assets(self.ctx, {})
        self.assertEqual(o["count"], 2)               # 父 zip + 1 个成功子项（READY）

    def test_fun_manifest_missing_ref(self):
        manifest = {"schema": "prepdojo.course/1", "title": "考研政治·马原 精讲",
                    "subject": "考研政治",
                    "chapters": [{"title": "第一章 唯物论", "items": [
                        {"file": "ch1/01.txt", "kind": "doc", "title": "讲义"},
                        {"file": "missing.pdf", "kind": "doc", "title": "缺失"}]}]}
        out = self._zip_upload([
            ("ch1/01.txt", b"\xe8\xae\xb2\xe4\xb9\x89\xe6\xad\xa3\xe6\x96\x87"),
            ("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8")),
        ])
        self.assertIsNotNone(out.get("course"))
        items = out["course"]["chapters"][0]["items"]
        self.assertFalse(items[0]["missing"])
        self.assertIsNotNone(items[0]["asset_id"])
        self.assertTrue(items[1]["missing"])
        self.assertIsNone(items[1]["asset_id"])
        # manifest 本身不入库
        st, o = importer.api_assets(self.ctx, {})
        self.assertNotIn("manifest.json", [a["filename"] for a in o["assets"]])

    def test_fun_manifest_file_outside_rejected(self):
        manifest = {"schema": "prepdojo.course/1", "title": "越权引用",
                    "chapters": [{"title": "第一章", "items": [
                        {"file": "../secret.txt", "kind": "doc", "title": "越界"},
                        {"file": "/etc/passwd", "kind": "doc", "title": "绝对"}]}]}
        out = self._zip_upload([
            ("ok.txt", b"ok"),
            ("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8")),
        ])
        self.assertIsNotNone(out.get("course"))
        for it in out["course"]["chapters"][0]["items"]:
            self.assertTrue(it["missing"])
            self.assertIsNone(it["asset_id"])

    def test_fun_course_tree(self):
        manifest = {"schema": "prepdojo.course/1", "title": "马原精讲",
                    "subject": "考研政治",
                    "chapters": [{"title": "第一章 唯物论", "items": [
                        {"file": "ch1/01.txt", "kind": "doc", "title": "讲义"},
                        {"file": "ch1/01.mp4", "kind": "video", "title": "精讲视频"}]}]}
        out = self._zip_upload([
            ("ch1/01.txt", b"\xe8\xae\xb2\xe4\xb9\x89\xe6\xad\xa3\xe6\x96\x87"),
            ("ch1/01.mp4", MP4),
            ("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8")),
        ])
        course = out["course"]
        self.assertEqual(course["title"], "马原精讲")
        self.assertEqual(len(course["chapters"]), 1)
        for it in course["chapters"][0]["items"]:
            self.assertFalse(it["missing"])
            self.assertIsNotNone(it["asset_id"])
        cid = course["course_id"]
        st, listed = importer.api_courses(self.ctx)
        self.assertEqual(listed["count"], 1)
        st, detail = importer.api_course_detail(self.ctx, cid)
        self.assertEqual(detail["chapters"][0]["title"], "第一章 唯物论")
        self.assertEqual(len(detail["chapters"][0]["items"]), 2)
        # 跨租户取课程树 → 404
        self._http(404, importer.api_course_detail, ctx(tid="t2"), cid)

    def test_fun_range_206(self):
        data = b"0123456789ABCDEFGHIJ" * 10
        out = self._upload("v.mp4", MP4 + data)        # mp4 魔数在头部
        aid = out["asset"]["asset_id"]
        h = FileHandler("bytes=0-9")
        importer.send_file(h, self.ctx, aid)
        self.assertEqual(h.status, 206)
        self.assertIn("bytes 0-9/", h.h.get("Content-Range", ""))
        self.assertEqual(h.wfile.getvalue(), (MP4 + data)[:10])
        self.assertEqual(h.h.get("Content-Type"), "video/mp4")

    def test_fun_range_full_200(self):
        out = self._upload("v.mp4", MP4)
        aid = out["asset"]["asset_id"]
        h = FileHandler()
        importer.send_file(h, self.ctx, aid)
        self.assertEqual(h.status, 200)
        self.assertEqual(int(h.h["Content-Length"]), len(MP4))
        self.assertEqual(h.wfile.getvalue(), MP4)
        self.assertEqual(h.h.get("Accept-Ranges"), "bytes")

    def test_fun_docx_and_txt_text(self):
        o1 = self._upload("note.txt", TXT)
        self.assertIn("唯物论", o1["asset"]["text_preview"])
        docx = make_zip([("word/document.xml", DOCX_XML)])
        o2 = self._upload("d.docx", docx)
        self.assertIn("实践", o2["asset"]["text_preview"])

    def test_fun_pdf_not_parsed(self):
        out = self._upload("p.pdf", PDF)
        self.assertIsNone(out["asset"]["text_preview"])
        self.assertIn("暂不解析", out.get("note", ""))

    def test_fun_video_transcript_and_parse_free(self):
        out = self._upload("v.mp4", MP4)
        self.assertEqual(out["asset"]["kind"], "video")
        self.assertEqual(out["asset"]["transcript_status"], "not_available")
        # 无配套文字稿 → 不解析、不计费、明确提示
        st, r = importer.api_parse(self.ctx, {"asset_id": out["asset"]["asset_id"],
                                              "capability": "video_notes"})
        self.assertEqual(st, 200)
        self.assertFalse(r["supported"])
        self.assertFalse(r["billed"])
        self.assertIn("文字稿", r["note"])
        self.assertEqual(self._usage(), 0)

    def test_fun_video_with_srt_transcript_parses(self):
        # 先传视频，再传同名 .srt 转写稿 → 视频重点笔记走计费链
        v = self._upload("lecture.mp4", MP4)
        vid = v["asset"]["asset_id"]
        srt = ("1\n00:00:01,000 --> 00:00:04,000\n实践是认识的来源\n\n"
               "2\n00:00:05,000 --> 00:00:09,000\n真理具有绝对性\n").encode("utf-8")
        self._upload("lecture.srt", srt)
        st, r = importer.api_parse(self.ctx, {"asset_id": vid,
                                              "capability": "video_notes"})
        self.assertEqual(st, 200)
        self.assertTrue(r["billed"])
        self.assertTrue(r["timed"])
        self.assertEqual(len(r["cues"]), 2)
        self.assertEqual(r["transcript"], "lecture.srt")
        self.assertIn("实践与认识", r["text"])   # fake_chat mock 结果
        self.assertEqual(self._usage(), 1)       # 真实发起了一次模型调用

    def test_cue_parse_srt_vtt(self):
        srt = ("1\n00:00:01,500 --> 00:00:04,000\n第一句\n\n"
               "2\n00:00:04,200 --> 00:00:08,000\n第二句\n")
        cues = importer.parse_cue_text(srt)
        self.assertEqual(len(cues), 2)
        self.assertAlmostEqual(cues[0]["start"], 1.5)
        self.assertEqual(cues[0]["text"], "第一句")
        self.assertEqual(cues[1]["text"], "第二句")
        vtt = "WEBVTT\n\n00:05.000 --> 00:09.000\n第三句\n"
        self.assertEqual(importer.parse_cue_text(vtt)[0]["text"], "第三句")
        self.assertEqual(importer.parse_cue_text("无时间轴的纯文字稿"), [])

    def test_fun_soft_delete(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        row = self.conn.execute("SELECT storage_path FROM user_asset WHERE asset_id=?",
                                (aid,)).fetchone()
        storage = row["storage_path"]
        st, d = importer.api_delete(self.ctx, aid)
        self.assertTrue(d["soft_delete"])
        st, o = importer.api_assets(self.ctx, {})
        self.assertEqual(o["count"], 0)
        self.assertTrue(os.path.isfile(storage))      # 不物理删文件
        self.assertEqual(self.conn.execute(
            "SELECT status FROM user_asset WHERE asset_id=?", (aid,)).fetchone()[0],
            "DELETED")

    def test_fun_store_replace_failure_no_raise(self):
        src = os.path.join(self.tmp, "src.bin")
        with open(src, "wb") as f:
            f.write(b"abc")
        sha1 = hashlib.sha1(b"abc").hexdigest()
        with mock.patch.object(importer.os, "replace", side_effect=OSError("denied")):
            p = importer.store_blob(src, "t1", sha1)   # 绝不抛错掀翻主流程
        self.assertTrue(os.path.isfile(p))

    def test_fun_store_same_sha1_reuse(self):
        src = os.path.join(self.tmp, "src.bin")
        with open(src, "wb") as f:
            f.write(b"same content")
        sha1 = hashlib.sha1(b"same content").hexdigest()
        p1 = importer.store_blob(src, "t1", sha1)
        p2 = importer.store_blob(src, "t1", sha1)
        self.assertEqual(p1, p2)

    def test_fun_jobs_and_assets_list(self):
        data = TXT
        o = self._init("a.txt", data, sha1="auto")
        uid = o["upload_id"]
        st, j = importer.api_job(self.ctx, uid)
        self.assertEqual(j["status"], "UPLOADING")
        self.assertEqual(j["received"], [])
        for i in range(o["total_chunks"]):
            self._chunk(uid, i, data[i * importer.CHUNK_SIZE:
                                     (i + 1) * importer.CHUNK_SIZE])
        st, j = importer.api_job(self.ctx, uid)
        self.assertEqual(j["received"], list(range(o["total_chunks"])))
        st, out = importer.api_complete(self.ctx, {"upload_id": uid})
        self.assertTrue(out["ok"])
        st, j = importer.api_job(self.ctx, uid)
        self.assertEqual(j["status"], "DONE")
        st, o = importer.api_assets(self.ctx, {"kind": "doc"})
        self.assertEqual(o["count"], 1)

    # ============================================================= 隔离与计费
    def test_iso_cross_tenant_user_404(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        uid = out["job"]["upload_id"]
        self._http(404, importer.api_asset_detail, ctx(tid="t2"), aid)
        self._http(404, importer.api_asset_detail, ctx(uid="u2"), aid)
        self._http(404, importer.api_delete, ctx(tid="t2"), aid)
        self._http(404, importer.api_job, ctx(tid="t2"), uid)
        self._http(404, importer.api_job, ctx(uid="u2"), uid)

    def test_iso_body_tenant_ignored(self):
        st, o = importer.api_init(self.ctx, {
            "filename": "a.txt", "size": len(TXT),
            "sha1": hashlib.sha1(TXT).hexdigest(),
            "tenant_id": "t-evil", "user_id": "evil"})
        row = self.conn.execute(
            "SELECT tenant_id,user_id FROM import_job WHERE upload_id=?",
            (o["upload_id"],)).fetchone()
        self.assertEqual(row["tenant_id"], "t1")
        self.assertEqual(row["user_id"], "u1")
        # query 伪 tenant_id 同样被忽略
        self._upload("a.txt", TXT)
        st, r = importer.api_assets(self.ctx, {"tenant_id": "t2", "user_id": "u2"})
        self.assertEqual(r["count"], 1)

    def test_bill_import_zero_quota(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        importer.api_assets(self.ctx, {})
        importer.api_asset_detail(self.ctx, aid)
        importer.send_file(FileHandler(), self.ctx, aid)
        importer.api_delete(self.ctx, aid)
        self.assertEqual(self._usage(), 0)          # 导入全链 0 额度，无 usage_log 计费行

    def test_bill_parse_charges(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        before = self._usage()
        st, r = importer.api_parse(self.ctx, {"asset_id": aid,
                                              "capability": "asset_summary",
                                              "idempotency_key": "k1"})
        self.assertEqual(st, 200)
        self.assertTrue(r["ok"])
        self.assertTrue(r["billed"])
        self.assertEqual(self._usage(), before + 1)

    def test_bill_parse_compensate(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        before = self._balance()
        self._chat.side_effect = llm_gateway.LLMError("network", False, "boom")
        e = self._http(503, importer.api_parse, self.ctx,
                       {"asset_id": aid, "capability": "asset_summary",
                        "idempotency_key": "kfail"})
        self.assertEqual(e.payload["error"], "LLM_UNAVAILABLE")
        self.assertEqual(self._balance(), before)     # 全额回补，余额不减少

    def test_bill_parse_idempotency(self):
        out = self._upload("a.txt", TXT)
        aid = out["asset"]["asset_id"]
        body = {"asset_id": aid, "capability": "asset_keypoints",
                "idempotency_key": "kidem"}
        st, r1 = importer.api_parse(self.ctx, body)
        st, r2 = importer.api_parse(self.ctx, body)
        self.assertTrue(r2.get("replay"))
        self.assertFalse(r2.get("billed"))
        self.assertEqual(self._usage(), 1)            # 幂等重放不重复扣

    # ================================================================ 表 / 契约
    def test_tables_tenant_columns_and_idempotent(self):
        for t in TABLES:
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(%s)" % t)]
            self.assertIn("tenant_id", cols)
            self.assertIn("user_id", cols)
        importer.ensure_tables(self.conn)             # 二次幂等，不报错
        names = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in TABLES:
            self.assertIn(t, names)

    def test_tables_legacy_db_path(self):
        # 模拟「旧库已有 app_user 数据 → 只补表、不重建」的 init_db 旧库路径
        c2 = sqlite3.connect(":memory:")
        c2.execute("CREATE TABLE app_user (id TEXT PRIMARY KEY)")
        c2.execute("INSERT INTO app_user VALUES ('seed-user')")
        importer.ensure_tables(c2)
        for t in TABLES:
            self.assertIsNotNone(c2.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (t,)).fetchone())
        self.assertEqual(c2.execute("SELECT COUNT(*) FROM app_user").fetchone()[0], 1)
        c2.close()

    def test_existing_16_caps_unchanged_import_caps(self):
        # 「既有 16 项零改动」= 这 16 个 id 一个都不能丢，不是「能力表永远只有 16 项」。
        # 主注册表允许后续版本追加（v4.36 追加了 companion），三个公开视图必须自洽。
        existing = ("comment", "diagram", "hook", "ask_suggest", "similar", "chat",
                    "teach_gap", "material_summary", "auto_question", "sprint_pack",
                    "kp_card", "draft_digest", "plan_advice", "report_insight",
                    "wrong_diagnosis", "note_summary")
        ids = ai_capabilities.capability_ids()
        for cid in existing:
            self.assertIn(cid, ids)
        self.assertGreaterEqual(len(ai_capabilities.CAPABILITIES), 16)
        self.assertEqual(len(ai_capabilities.list_capabilities()),
                         len(ai_capabilities.CAPABILITIES))
        self.assertEqual(len(ids), len(ai_capabilities.CAPABILITIES))
        self.assertEqual(len(ai_capabilities.IMPORT_CAPABILITIES), 5)
        for c in ("asset_summary", "course_outline", "asset_keypoints",
                  "asset_question", "video_notes"):
            self.assertIn(c, ai_capabilities.IMPORT_CAPABILITIES)
            self.assertEqual(len(ai_capabilities.build_import_messages(
                c, {"material": "节选", "title": "t", "count": 3, "scope": "s"})), 2)

    def test_prompt_excerpt_and_600_truncation(self):
        msgs = ai_capabilities.build_import_messages(
            "asset_summary", {"material": "以下为资料正文节选（非全文）：\n" + "字" * 2000,
                              "title": "讲义"})
        user = msgs[1]["content"]
        self.assertIn("节选", user)
        self.assertIn("…", user)                       # 600 字截断留痕，不谎称全文
        self.assertIn("system", msgs[0]["role"])


class TestUtf8SniffBoundary(unittest.TestCase):
    """v4.31 修复回归：验收实测的真实中文样本在前 8KB 边界切断汉字时曾被误判拒收。"""

    def test_chinese_line_cut_at_8192_accepted(self):
        unit = ("中" * 30 + "a\n").encode("utf-8")   # 92 B/条，8192 % 92 == 4
        self.assertEqual(len(unit), 92)
        data = unit * 90
        head = data[:8192]
        self.assertTrue(0xC2 <= head[-1] <= 0xF4)     # 末字节确为被切断的汉字首字节
        self.assertTrue(importer.sniff(head, ".txt"))
        self.assertTrue(importer.sniff(data, ".txt"))
        self.assertTrue(importer.sniff(head, ".md"))

    def test_real_invalid_utf8_still_rejected(self):
        self.assertFalse(importer.sniff(b"abc\xff\xfe", ".txt"))       # 非法起始字节
        self.assertFalse(importer.sniff(b"abc\xe4\x28\xa1", ".txt"))   # 非法续字节
        self.assertFalse(importer.sniff(b"\x00abc", ".txt"))            # NUL


if __name__ == "__main__":
    unittest.main(verbosity=2)
