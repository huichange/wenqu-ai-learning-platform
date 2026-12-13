#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新增端点单测：归档 / 背诵库 / 试卷库 / 段落技能 / 检索注入 prompt。

只依赖标准库 unittest；用临时 SQLite 库 + 进程内模型 stub，不连外网、不用真实密钥。
运行：python backend/demo/test_new_features.py -v
"""
import contextlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import server

CTX = {"tenant_id": "t-feature", "user_id": "u-feature", "role": "self",
       "username": "feature", "display_name": "功能测试"}
ANCHOR = "检索注入唯一锚点XYZ"
WEB_TITLE = "联网标题锚点WEB"
WEB_BODY = "联网正文锚点WEBCONTENT"

KEYWORDS_TEXT = """【关键词】
实践
认识
【记忆提示】
结合真题记忆
【要点汇记】
实践是认识的来源。"""

CHECK_TEXT = """【评分】
85 分
【错漏定位】
漏了动力
【改进建议】
补充例子
【要点汇记】
实践是认识的目的。"""

CLOZE_TEXT = """【挖空文本】
实践是认识的[来源]。
【空位答案】
来源
【要点汇记】
实践出真知。"""

LOGIC_TEXT = """【逻辑链】
实践 → 认识 → 再实践
【关键点】
循环上升
【要点汇记】
认识在实践中深化。"""

PARAGRAPH_TEXT = """【通俗解释】
实践就是去做。
【术语翻译】
认识 = 想法
【一句话结论】
先做再懂。
【要点汇记】
实践出真知。"""


class NewFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_db = os.environ.get("DEMO_DB")
        cls._old_auto = os.environ.get("ARCHIVE_AUTO")
        cls._old_llm = {k: os.environ.get(k) for k in
                        ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODE", "LLM_MODEL")}
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ.update({
            "DEMO_DB": os.path.join(cls._tmp.name, "new-features.db"),
            "DEMO_SEED": "0", "ARCHIVE_AUTO": "0", "LLM_PROVIDER": "fixture",
            "LLM_API_KEY": "fixture-only-local", "LLM_MODE": "live",
            "LLM_MODEL": "deepseek-chat",
        })
        server.DB_PATH = os.environ["DEMO_DB"]
        server.init_db()

    @classmethod
    def tearDownClass(cls):
        with contextlib.suppress(Exception):
            server.CONN.close()
        server.CONN = None
        cls._tmp.cleanup()
        for k, v in cls._old_llm.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in (("DEMO_DB", cls._old_db), ("ARCHIVE_AUTO", cls._old_auto)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        server.DB_PATH = cls._old_db or os.path.join(
            os.path.dirname(os.path.abspath(server.__file__)), "demo.db")

    def setUp(self):
        with server.DB_LOCK, server.CONN:
            for table in ("study_material", "material", "knowledge_point",
                          "recite_item", "paper_item", "feature_idempotency"):
                server.CONN.execute("DELETE FROM " + table)

    def _insert_study(self, ident="s-1", title="测试材料", archived=0):
        result = {"id": ident, "title": title, "text": "正文", "summary": "摘要",
                  "mime": "text/plain", "mode": "reading", "created_at": _now_iso()}
        with server.DB_LOCK, server.CONN:
            server.CONN.execute(
                "INSERT INTO study_material(id,tenant,owner,created,archived,result,original) "
                "VALUES(?,?,?,?,?,?,?)",
                (ident, CTX["tenant_id"], CTX["user_id"], result["created_at"],
                 archived, json.dumps(result, ensure_ascii=False), "{}"))
        return ident

    def _insert_material(self, ident="m-1", title="机构资料"):
        with server.DB_LOCK, server.CONN:
            server.CONN.execute(
                "INSERT INTO material(id,tenant_id,course_id,chapter_id,kp_id,title,type,"
                "body,source_type,status,visibility,owner_user_id,archived,created) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ident, CTX["tenant_id"], None, None, None, title, "pdf", "正文",
                 "org", "published", "org", None, 0, _now_iso()))

    @contextlib.contextmanager
    def fake_llm(self, texts):
        """录制发给模型的 messages，并按序返回固定文本（不联网、不扣真实费用）。"""
        calls = []
        seq = list(texts)

        def chat(messages, **kwargs):
            calls.append([dict(m) for m in messages])
            text = seq.pop(0) if seq else "【要点汇记】\n测试完成"
            return {
                "text": text,
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                "model_used": "deepseek-chat", "mock": False,
            }

        with mock.patch.object(server.llm_gateway, "chat", side_effect=chat):
            yield calls

    @contextlib.contextmanager
    def fake_web(self, sources=None):
        payload = {"status": "ok", "sources": sources if sources is not None else [
            {"kind": "web", "source": WEB_TITLE, "content": WEB_BODY,
             "url": "https://example.com"}]}
        with mock.patch.object(server.assistant, "search_web", return_value=payload) as call:
            yield call

    # ---------------- 归档 ----------------
    def test_archive_study_crud(self):
        status, out = server.api_archive_list(CTX, {"kind": ["study"]})
        self.assertEqual((status, out["items"], out["archive_auto"]), (200, [], False))

        mid = self._insert_study(title="我的精读")
        _, out = server.api_archive_list(CTX, {"kind": ["study"]})
        self.assertEqual(out["items"][0]["title"], "我的精读")
        self.assertFalse(out["items"][0]["archived"])

        _, out = server.api_archive_set(
            CTX, {"id": mid, "archived": True, "client_request_id": "arc-1"})
        self.assertTrue(out["ok"])
        _, out = server.api_archive_list(CTX, {"kind": ["study"]})
        self.assertTrue(out["items"][0]["archived"])

        # 同 client_request_id 重放不重复写；另一 crid 可取消归档
        server.api_archive_set(CTX, {"id": mid, "archived": True,
                                     "client_request_id": "arc-1"})
        with server.DB_LOCK:
            n = server.CONN.execute(
                "SELECT COUNT(*) FROM feature_idempotency WHERE endpoint='archive.set'"
            ).fetchone()[0]
        self.assertEqual(n, 1)
        server.api_archive_set(CTX, {"id": mid, "archived": False,
                                     "client_request_id": "arc-2"})
        _, out = server.api_archive_list(CTX, {"kind": ["study"]})
        self.assertFalse(out["items"][0]["archived"])

    def test_archive_material_compat_and_auto_switch(self):
        self._insert_material()
        # 老库兼容：archived / created 列应已由 _ensure_feature_tables 补齐
        with server.DB_LOCK:
            cols = {r[1] for r in server.CONN.execute("PRAGMA table_info(material)")}
        self.assertIn("archived", cols)
        self.assertIn("created", cols)
        _, out = server.api_archive_list(CTX, {"kind": ["material"]})
        self.assertEqual(out["items"][0]["source"], "org")
        self.assertFalse(out["items"][0]["archived"])
        server.api_archive_set(CTX, {"id": "m-1", "archived": True,
                                     "client_request_id": "arc-mat"})
        _, out = server.api_archive_list(CTX, {"kind": ["material"]})
        self.assertTrue(out["items"][0]["archived"])

        with mock.patch.dict(os.environ, {"ARCHIVE_AUTO": "1"}):
            _, out = server.api_archive_list(CTX, {"kind": ["study"]})
            self.assertTrue(out["archive_auto"])
            mid = self._insert_study("s-auto", "自动归档")
            server._auto_archive(CTX, mid)
        with server.DB_LOCK:
            row = server.CONN.execute(
                "SELECT archived FROM study_material WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row[0], 1)

    # ---------------- 背诵库 ----------------
    def test_recite_crud_and_idempotency(self):
        body = {"title": "实践与认识", "content": "实践是认识的来源。",
                "source_type": "study", "source_id": "s-1",
                "client_request_id": "recite-add-1"}
        _, first = server.api_recite_add(CTX, body)
        _, again = server.api_recite_add(CTX, body)
        self.assertEqual(first["id"], again["id"])
        _, out = server.api_recite_list(CTX)
        self.assertEqual(len(out["items"]), 1)
        self.assertEqual(out["items"][0]["title"], "实践与认识")
        self.assertEqual(out["items"][0]["proficiency"], 1)

        # P0-2：前端 1~5 五颗星，2/4 星也必须可提交，不再只接受 1/3/5
        for level, days in ((1, 1), (2, 2), (3, 3), (4, 5), (5, 7)):
            _, out = server.api_recite_proficiency(
                CTX, {"id": first["id"], "level": level,
                      "client_request_id": "prof-%d" % level})
            nxt = datetime.fromisoformat(out["next_review"])
            self.assertGreaterEqual(
                nxt, datetime.now(timezone.utc) + timedelta(days=days - 1))
        with self.assertRaises(server.HttpError) as bad:
            server.api_recite_proficiency(CTX, {"id": first["id"], "level": 6})
        self.assertEqual(bad.exception.status, 400)
        _, out = server.api_recite_reminders(CTX)
        self.assertEqual(out["items"][0]["id"], first["id"])
        self.assertIn("due", out["items"][0])
        self.assertIn("overdue", out["items"][0])

    def test_recite_ai_endpoints_use_ai_run(self):
        _, added = server.api_recite_add(CTX, {"title": "考点", "content": "实践是认识的来源。",
                                               "source_type": "manual", "source_id": ""})
        rid = added["id"]
        with self.fake_llm([KEYWORDS_TEXT]) as calls:
            _, out = server.api_recite_keywords(
                CTX, {"id": rid, "client_request_id": "ai-kw"})
        self.assertIn("实践", out["keywords"])
        self.assertIn("真题", out["hint"])
        self.assertIn("要点汇记", out["rules"]["applied"])
        self.assertTrue(out.get("billing"))
        self.assertTrue(calls)  # 确实调用了模型

        with self.fake_llm([LOGIC_TEXT]):
            _, out = server.api_recite_logic(CTX, {"id": rid, "client_request_id": "ai-lg"})
        self.assertTrue(any("实践" in str(x) for x in out["chain"]))
        self.assertTrue(any("循环" in str(x) for x in out["keys"]))
        self.assertIn("applied", out["rules"])

        with self.fake_llm([CHECK_TEXT]):
            _, out = server.api_recite_check(
                CTX, {"id": rid, "answer": "实践是来源", "client_request_id": "ai-ck"})
        self.assertEqual(out["score"], 85)
        self.assertIn("补充例子", out["feedback"])
        self.assertTrue(any("漏了动力" in str(x) for x in out["issues"]))

        with self.fake_llm([CLOZE_TEXT]):
            _, out = server.api_recite_cloze(CTX, {"id": rid, "client_request_id": "ai-cl"})
        self.assertIn("来源", out["cloze"])
        self.assertIn("来源", out["blanks"])

    # ---------------- 试卷库 ----------------
    def test_paper_crud_and_separate_from_wrong_log(self):
        with server.DB_LOCK:
            before = server.CONN.execute(
                "SELECT COUNT(*) FROM user_preference WHERE tenant_id=? AND user_id=? "
                "AND key='wrong_log'", (CTX["tenant_id"], CTX["user_id"])).fetchone()[0]
        body = {"title": "马原模拟卷", "subject": "考研政治",
                "stems": [{"q": "实践是认识的？"}, "单选第二题"],
                "summary": "重点：实践", "client_request_id": "paper-save-1"}
        _, first = server.api_paper_save(CTX, body)
        _, again = server.api_paper_save(CTX, body)
        self.assertEqual(first["id"], again["id"])

        _, out = server.api_paper_library(CTX)
        self.assertEqual(out["items"][0]["stem_count"], 2)
        self.assertEqual(out["items"][0]["title"], "马原模拟卷")
        status, out = server.api_paper_detail(CTX, {"id": [first["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(len(out["paper"]["stems"]), 2)

        with server.DB_LOCK:
            after = server.CONN.execute(
                "SELECT COUNT(*) FROM user_preference WHERE tenant_id=? AND user_id=? "
                "AND key='wrong_log'", (CTX["tenant_id"], CTX["user_id"])).fetchone()[0]
        self.assertEqual(before, after)

    def test_paper_summarize_ai_and_persist(self):
        _, saved = server.api_paper_save(CTX, {
            "title": "模拟卷", "subject": "政治", "stems": ["题干一"],
            "client_request_id": "paper-save-sum"})
        with self.fake_llm(["【要点汇记】\n本卷考查实践与认识。"]) as calls:
            _, out = server.api_paper_summarize(CTX, {
                "paper": {"id": saved["id"], "title": "模拟卷", "subject": "政治",
                          "stems": ["题干一"]},
                "client_request_id": "paper-sum-1"})
        self.assertTrue(out["ok"])
        self.assertIn("实践与认识", out["summary"])
        self.assertIn("T:试卷归纳", out["rules"]["applied"])
        self.assertTrue(calls)
        # P1-1a：归纳结果回写试卷库，刷新后仍在
        with server.DB_LOCK:
            row = server.CONN.execute(
                "SELECT summary FROM paper_item WHERE id=? AND tenant=? AND owner=?",
                (saved["id"], CTX["tenant_id"], CTX["user_id"])).fetchone()
        self.assertIn("实践与认识", row["summary"])

    # ---------------- 段落技能 ----------------
    def test_paragraph_skill_route(self):
        with self.fake_llm([PARAGRAPH_TEXT]) as calls:
            status, out = server.api_paragraph_skill(CTX, {
                "text": "实践是认识的来源。", "skill": "plain", "question": "",
                "client_request_id": "para-1"})
        self.assertEqual(status, 200)
        self.assertTrue(out["ok"])
        self.assertTrue(out["result"]["sections"])
        self.assertIsInstance(out["rules"], list)
        self.assertIn("通俗解释", out["rules"])
        self.assertIn("要点汇记", out["rules"])
        self.assertIn("grounded", out["rules"])
        self.assertTrue(out["grounded"])
        self.assertTrue(calls)

        # 脱稿输出不拒绝，只打 grounded:false 标记，交前端提示
        off_text = """【通俗解释】
今天天气不错。
【要点汇记】
明天会下雨。"""
        with self.fake_llm([off_text]):
            _, out = server.api_paragraph_skill(CTX, {
                "text": "实践是认识的来源。", "skill": "plain",
                "client_request_id": "para-off"})
        self.assertFalse(out["grounded"])
        self.assertIn("grounded:false", out["rules"])
        self.assertTrue(out["ok"])  # 不直接拒绝

    def test_reading_rules_seed_covers_four_tags_idempotently(self):
        with server.DB_LOCK:
            rows = server.CONN.execute(
                "SELECT keyword,tag FROM reading_rules WHERE enabled=1").fetchall()
            before = len(rows)
        tags = {r["tag"] for r in rows}
        self.assertTrue({"运用场景", "对象", "规则", "易错"} <= tags)
        self.assertTrue(any(r["keyword"] == "应用于" for r in rows))
        server._seed_reading_rules()  # 重跑不产生重复
        with server.DB_LOCK:
            after = server.CONN.execute(
                "SELECT COUNT(*) FROM reading_rules WHERE enabled=1").fetchone()[0]
        self.assertEqual(after, before)

    # ---------------- ★ 检索注入 prompt（关键修复证据） ----------------
    def test_retrieval_injected_into_chat_prompt(self):
        with server.DB_LOCK, server.CONN:
            server.CONN.execute(
                "INSERT INTO material(id,tenant_id,course_id,chapter_id,kp_id,title,type,"
                "body,source_type,status,visibility,owner_user_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("m-anchor", CTX["tenant_id"], None, None, None, ANCHOR, "pdf",
                 "资料正文", "org", "published", "org", None))
            server.CONN.execute(
                "INSERT INTO knowledge_point(id,tenant_id,course_id,name) VALUES(?,?,?,?)",
                ("kp-anchor", CTX["tenant_id"], "c-anchor", ANCHOR))
        question = "请解释 " + ANCHOR + " 的含义"
        with self.fake_web() as web_call, self.fake_llm(["基于资料作答。"]) as calls:
            status, out = server.api_ai_chat(CTX, {
                "prompt": question, "include_web": True,
                "client_request_id": "inject-chat-1"})
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        prompt = "\n".join(str(m.get("content", "")) for m in calls[0])
        # 关键断言：检索内容在【调用模型之前】真的进了 prompt
        self.assertIn("【用户资料检索结果】", prompt)
        self.assertIn(ANCHOR, prompt)
        self.assertIn("【联网检索结果】", prompt)
        self.assertIn(WEB_TITLE, prompt)
        self.assertIn(WEB_BODY, prompt)
        self.assertIn("请基于以上资料作答，引用处标注 [SOURCE]", prompt)
        # 原问题没有被覆盖
        self.assertEqual(calls[0][0]["content"], question)
        # P1 风险评估：连续两条 user 消息仍通过网关自身校验（Gemini 适配器会合并同角色）
        server.llm_gateway._validate_messages(calls[0])
        # 响应字段向后兼容
        self.assertTrue(any(s["source"] == ANCHOR for s in out["sources"]))
        self.assertEqual(out["web"]["status"], "ok")
        self.assertTrue(out["external_query_sent"])

    def test_retrieval_injected_into_invoke_prompt(self):
        with server.DB_LOCK, server.CONN:
            server.CONN.execute(
                "INSERT INTO material(id,tenant_id,course_id,chapter_id,kp_id,title,type,"
                "body,source_type,status,visibility,owner_user_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("m-invoke", CTX["tenant_id"], None, None, None, ANCHOR, "pdf",
                 "资料正文", "org", "published", "org", None))
        with self.fake_web(), self.fake_llm(["基于资料作答。"]) as calls:
            status, out = server.api_ai_invoke(CTX, {
                "capability": "chat",
                "payload": {"question": ANCHOR, "include_web": True},
                "client_request_id": "inject-invoke-1"})
        self.assertEqual(status, 200)
        self.assertEqual(out["capability"], "chat")
        prompt = "\n".join(str(m.get("content", "")) for m in calls[0])
        self.assertIn(ANCHOR, prompt)
        self.assertIn(WEB_TITLE, prompt)
        self.assertIn("请基于以上资料作答，引用处标注 [SOURCE]", prompt)
        self.assertEqual(out["web"]["status"], "ok")

    def test_chat_idempotent_replay_does_not_call_model_twice(self):
        with self.fake_llm(["只生成一次"]) as calls:
            _, first = server.api_ai_chat(CTX, {
                "prompt": "幂等问题", "client_request_id": "replay-chat-1"})
            _, second = server.api_ai_chat(CTX, {
                "prompt": "幂等问题", "client_request_id": "replay-chat-1"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["text"], second["text"])
        self.assertEqual(first["billing"]["points"], second["billing"]["points"])

    def test_binding_store_failure_returns_503_without_model_hold_or_charge(self):
        def ledger_counts():
            holds = server.CONN.execute(
                "SELECT COUNT(*) FROM billing_hold WHERE tenant_id=? AND user_id=?",
                (CTX["tenant_id"], CTX["user_id"])).fetchone()[0]
            charges = sum(row["event_type"] == "charge"
                          for row in server.billing.usage_list(server.CONN, CTX))
            return holds, charges

        before = ledger_counts()
        with self.fake_llm(["不应被调用"]) as calls:
            with mock.patch.object(server.billing, "bind_request", return_value={
                    "ok": False, "reason": "REQUEST_BINDING_STORE_FAILED"}) as bind:
                with self.assertRaises(server.HttpError) as caught:
                    server.api_ai_chat(CTX, {"prompt": "存储失败请求",
                                             "client_request_id": "bind-store-503"})
            bind.assert_called_once()
            self.assertEqual(caught.exception.status, 503)
            self.assertEqual(caught.exception.payload["error"], "SERVICE_UNAVAILABLE")
            self.assertEqual(len(calls), 0)
        self.assertEqual(ledger_counts(), before)

    def test_chat_same_request_id_with_different_prompt_is_not_replayed(self):
        """GPT 复核 C1：同一请求号必须绑定首次正文；换正文直接 409，不二次调用模型/扣费。"""
        with self.fake_llm(["第一版答案"]) as calls:
            _, first = server.api_ai_chat(CTX, {
                "prompt": "同一请求号·问题甲", "client_request_id": "replay-binding-1"})
            before_quota = server.billing.quota_view(server.CONN, CTX)
            before_charges = len([x for x in server.billing.usage_list(server.CONN, CTX)
                                  if x["event_type"] == "charge"])
            with self.assertRaises(server.HttpError) as caught:
                server.api_ai_chat(CTX, {
                    "prompt": "同一请求号·问题乙", "client_request_id": "replay-binding-1"})
        # v4.77（GPT 复核 C1）：返回后先证明写事务已结束，再做其他查询。
        self.assertFalse(server.CONN.in_transaction)
        other = sqlite3.connect(server.DB_PATH, timeout=2)
        try:
            other.execute("UPDATE app_user SET display_name=display_name WHERE id=?",
                          (CTX["user_id"],))
            other.commit()
        finally:
            other.close()
        self.assertEqual(len(calls), 1)      # 第二版正文没有进入模型
        self.assertEqual(first["text"], "第一版答案")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.payload["error"], "AI_REQUEST_VERSION_CONFLICT")
        # v4.76（GPT 复核 B2）：用户看到的是中文业务文案，不含机器码。
        shown = caught.exception.payload["message"]
        self.assertIn("请求", shown)
        self.assertNotIn("AI_REQUEST_VERSION_CONFLICT", shown)
        self.assertNotIn("/api/", shown)
        after_quota = server.billing.quota_view(server.CONN, CTX)
        self.assertEqual(after_quota["free_left"], before_quota["free_left"])
        self.assertEqual(after_quota["points_balance"], before_quota["points_balance"])
        self.assertEqual(len([x for x in server.billing.usage_list(server.CONN, CTX)
                              if x["event_type"] == "charge"]), before_charges)
    def test_concurrent_same_request_id_only_one_model_call_and_charge(self):
        """GPT 复核 C1：并发同号请求只算一次模型调用、一次结算。"""
        crid = "replay-concurrent-1"
        prompt = "并发同号唯一正文"
        results = []
        errors = []
        before_charges = len([x for x in server.billing.usage_list(server.CONN, CTX)
                              if x["event_type"] == "charge"])

        def run():
            try:
                _, out = server.api_ai_chat(CTX, {"prompt": prompt,
                                                  "client_request_id": crid})
                results.append(out)
            except server.HttpError as exc:
                errors.append(exc)

        with self.fake_llm(["并发唯一答案"]) as calls:
            threads = [threading.Thread(target=run) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results) + len(errors), 4)
        # 在途请求可以返回 409 让调用方稍后查看，但绝不能拿到另一份正文。
        for exc in errors:
            self.assertEqual(exc.status, 409)
        texts = {r.get("text") for r in results}
        self.assertEqual(texts, {"并发唯一答案"})
        charges = [x for x in server.billing.usage_list(server.CONN, CTX)
                   if x["event_type"] == "charge"]
        self.assertEqual(len(charges) - before_charges, 1)

    def test_legacy_idempotency_key_blocks_new_binding_retry(self):
        """GPT 复核 C1：升级前旧键已存在时，新键不得再次调用模型并扣费。"""
        crid = "legacy-replay-1"
        legacy_key = "%s:%s:%s" % (CTX["tenant_id"], CTX["user_id"], crid)
        pre = server.billing.precheck(server.CONN, CTX, est_tokens=100,
                                      idempotency_key=legacy_key)
        server.billing.settle(server.CONN, CTX, hold_id=pre["hold_id"],
                              usage={"prompt_tokens": 9, "completion_tokens": 21},
                              model="deepseek-chat", idempotency_key=legacy_key, success=True)
        with self.fake_llm(["不应再次调用模型"]) as calls:
            with self.assertRaises(server.HttpError) as caught:
                server.api_ai_chat(CTX, {"prompt": "同一请求", "client_request_id": crid})
        self.assertEqual(len(calls), 0)
        self.assertEqual(caught.exception.status, 409)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    unittest.main(verbosity=2)
