# -*- coding: utf-8 -*-
"""video_gateway 独立单测：假 asker / 假 persist / patch 检索，不依赖真实密钥与真实 DB。

运行：python -m unittest backend.demo.test_video_gateway -v
"""
import unittest
from unittest.mock import patch

try:  # 兼容 discover -s backend/demo 与 -m backend.demo 两种运行方式
    import video_gateway as vg
except ImportError:  # pragma: no cover
    from backend.demo import video_gateway as vg

try:
    import assistant
except ImportError:  # pragma: no cover
    from backend.demo import assistant


_ANSWER = (
    "【先拆解】问题问的是实践与认识的关系。\n"
    "【有依据】[03:12] 实践是认识的来源、动力、目的和检验标准。\n"
    "【举个例子】刷题后自我检验。全网补充（外部来源，仅供参考）：某网页说法可能与课本不同。"
)


def _fake_asker(text=None, mock=False):
    def ask(messages, max_tokens=800):
        return {"ok": True, "text": _ANSWER if text is None else text,
                "mock": mock, "model_used": "fake", "usage": {}}
    return ask


def _recording_asker(text=None, mock=False):
    calls = []

    def ask(messages, max_tokens=800):
        calls.append((messages, max_tokens))
        return {"ok": True, "text": _ANSWER if text is None else text,
                "mock": mock, "model_used": "fake", "usage": {}}
    return ask, calls


class BuildVideoAskMessagesTests(unittest.TestCase):
    def setUp(self):
        self.kps = [{
            "kp": "实践与认识", "tags": ["考点", "重点"],
            "evidence": ["这里大家注意，实践是认识的来源——这是考点。"],
            "ts": ["03:12"],
        }]
        self.web = [{"id": "web-1", "kind": "web", "source": "网页A",
                     "content": "外部说法", "url": "https://a.example"}]

    def test_system_has_three_sections_and_web_marking(self):
        messages = vg.build_video_ask_messages("问题", 192, self.kps, self.web)
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        system = messages[0]["content"]
        for token in ("【先拆解】", "【有依据】", "【举个例子】",
                      "全网补充（外部来源，仅供参考）", "可能与课本不同",
                      "简体中文", "禁止虚构"):
            self.assertIn(token, system)

    def test_user_has_question_timestamp_kps_and_web(self):
        user = vg.build_video_ask_messages(
            "实践是认识的来源吗？", 192, self.kps, self.web)[1]["content"]
        self.assertIn("实践是认识的来源吗？", user)
        self.assertIn("当前时间：03:12", user)
        self.assertIn("03:12", user)
        self.assertIn("实践与认识", user)
        self.assertIn("考点 / 重点", user)
        self.assertIn("这里大家注意，实践是认识的来源——这是考点。", user)
        self.assertIn("网页A", user)
        self.assertIn("https://a.example", user)

    def test_question_evidence_and_kps_are_clipped(self):
        long_q = "问" * 900
        long_evidence = "证" * 900
        kps = [{"kp": "考点%d" % i, "tags": [], "evidence": [long_evidence],
                "ts": ["01:0%d" % i]} for i in range(9)]
        user = vg.build_video_ask_messages(long_q, 0, kps, [])[1]["content"]
        self.assertIn("问" * 600, user)
        self.assertNotIn("问" * 601, user)
        self.assertIn("证" * 400, user)
        self.assertNotIn("证" * 401, user)
        for i in range(vg.KPS_LIMIT):
            self.assertIn("考点%d" % i, user)
        for i in range(vg.KPS_LIMIT, 9):
            self.assertNotIn("考点%d" % i, user)

    def test_web_sources_limited_and_clipped(self):
        web = [{"source": "页%d" % i, "content": "外" * 400,
                "url": "https://x.example"} for i in range(6)]
        user = vg.build_video_ask_messages("问题", 0, [], web)[1]["content"]
        for i in range(vg.WEB_SOURCES_LIMIT):
            self.assertIn("页%d" % i, user)
        for i in range(vg.WEB_SOURCES_LIMIT, 6):
            self.assertNotIn("页%d" % i, user)
        self.assertIn("外" * vg.WEB_LIMIT, user)
        self.assertNotIn("外" * (vg.WEB_LIMIT + 1), user)

    def test_sec_normalizes_seconds_and_existing_timestamp(self):
        user1 = vg.build_video_ask_messages("q", 61.9, [], [])[1]["content"]
        self.assertIn("当前时间：01:01", user1)
        user2 = vg.build_video_ask_messages("q", "12:35", [], [])[1]["content"]
        self.assertIn("当前时间：12:35", user2)

    def test_empty_material_says_no_fabrication(self):
        user = vg.build_video_ask_messages("q", 0, [], [])[1]["content"]
        self.assertIn("禁止编造依据", user)
        self.assertIn("不得自行联网或虚构", user)


class ParseVideoAnswerTests(unittest.TestCase):
    def test_standard_three_sections(self):
        got = vg.parse_video_answer(_ANSWER)
        self.assertEqual(got["breakdown"], "问题问的是实践与认识的关系。")
        self.assertIn("实践是认识的来源", got["evidence"])
        self.assertIn("全网补充（外部来源，仅供参考）", got["example"])
        self.assertEqual(got["raw"], _ANSWER)

    def test_empty_text_degrades_without_raising(self):
        self.assertEqual(vg.parse_video_answer(""),
                         {"breakdown": "", "evidence": "", "example": "", "raw": ""})
        self.assertEqual(vg.parse_video_answer(None)["raw"], "")

    def test_unmarked_and_partial_text_degrade(self):
        partial = vg.parse_video_answer("【先拆解】只有第一段")
        self.assertEqual(partial["breakdown"], "只有第一段")
        self.assertEqual(partial["evidence"], "")
        self.assertEqual(partial["example"], "")
        plain = vg.parse_video_answer("普通回答，没有段标记")
        self.assertEqual(plain["breakdown"], "普通回答，没有段标记")
        self.assertEqual(plain["evidence"], "")


class VideoAskTests(unittest.TestCase):
    def setUp(self):
        self.ctx = {"tenant_id": "org", "user_id": "u1"}
        self.local = [{"id": "material-1", "kind": "material",
                       "source": "本地资料", "content": "已发布资料"}]
        self.web_ok = {"status": "ok", "sources": [
            {"id": "web-1", "kind": "web", "source": "网页A", "content": "补充",
             "url": "https://a.example"}]}
        self.kps = [{"kp": "实践与认识", "tags": ["考点"],
                     "evidence": ["实践是认识的来源"], "ts": ["03:12"]}]

    def test_answer_sources_web_status_and_asker_contract(self):
        asker, calls = _recording_asker()
        conn = object()
        with patch.object(assistant, "search_local", return_value=(self.local, [])) as sl, \
             patch.object(assistant, "search_web", return_value=self.web_ok):
            result = vg.video_ask(self.ctx, conn, {
                "question": "实践是来源吗？", "sec": 192,
                "kps": self.kps, "include_web": True}, asker=asker)
        self.assertTrue(result["ok"])
        self.assertEqual(result["answer"]["breakdown"], "问题问的是实践与认识的关系。")
        self.assertEqual(result["answer"]["evidence"],
                         "[03:12] 实践是认识的来源、动力、目的和检验标准。")
        self.assertEqual(result["sources"], self.local + self.web_ok["sources"])
        self.assertEqual(result["web"], "ok")
        self.assertTrue(result["external_query_sent"])
        self.assertFalse(result["mock"])
        self.assertEqual(result["rules"]["applied"],
                         ["T10:视频定位", "依据仅取讲稿", "全网补充标注"])
        sl.assert_called_once_with(conn, "org", "实践是来源吗？", "u1")
        self.assertEqual(calls[0][1], vg.ASK_MAX_TOKENS)
        self.assertEqual(calls[0][0][0]["role"], "system")
        self.assertIn("实践与认识", calls[0][0][1]["content"])

    def test_web_disabled_does_not_mark_external_query(self):
        with patch.object(assistant, "search_local", return_value=([], [])), \
             patch.object(assistant, "search_web",
                          return_value={"status": "disabled", "sources": []}):
            result = vg.video_ask(self.ctx, None,
                                  {"question": "q", "include_web": False},
                                  asker=_fake_asker())
        self.assertEqual(result["web"], "disabled")
        self.assertFalse(result["external_query_sent"])
        self.assertEqual(result["sources"], [])

    def test_web_not_configured_does_not_mark_external_query(self):
        with patch.object(assistant, "search_local", return_value=([], [])), \
             patch.object(assistant, "search_web",
                          return_value={"status": "not_configured", "sources": []}):
            result = vg.video_ask(self.ctx, None,
                                  {"question": "q", "include_web": True},
                                  asker=_fake_asker())
        self.assertEqual(result["web"], "not_configured")
        self.assertFalse(result["external_query_sent"])

    def test_web_unavailable_still_marks_external_query_sent(self):
        with patch.object(assistant, "search_local", return_value=([], [])), \
             patch.object(assistant, "search_web",
                          return_value={"status": "unavailable", "sources": []}):
            result = vg.video_ask(self.ctx, None,
                                  {"question": "q", "include_web": True},
                                  asker=_fake_asker())
        self.assertEqual(result["web"], "unavailable")
        self.assertTrue(result["external_query_sent"])

    def test_mock_asker_fails_closed(self):
        with patch.object(assistant, "search_local", return_value=([], [])), \
             patch.object(assistant, "search_web",
                          return_value={"status": "disabled", "sources": []}):
            with self.assertRaises(vg.VideoGatewayUnavailable):
                vg.video_ask(self.ctx, None, {"question": "q"},
                             asker=_fake_asker(mock=True))

    def test_empty_question_fails_closed(self):
        with self.assertRaises(vg.VideoGatewayUnavailable):
            vg.video_ask(self.ctx, None, {"question": "   "}, asker=_fake_asker())


class BuildTranscribeMessagesTests(unittest.TestCase):
    def test_system_constraints_and_user_line_format(self):
        messages = vg.build_transcribe_messages(
            "马原第3讲", [{"ts": "03:12", "text": "实践是认识的来源——这是考点。"}])
        system, user = messages[0]["content"], messages[1]["content"]
        self.assertIn("[MM:SS] 老师原话 → 标记/考点", system)
        self.assertIn("本节考点汇总", system)
        self.assertIn("无标记", system)
        self.assertIn("不虚构", system)
        self.assertIn("禁止编造", system)
        self.assertIn("简体中文", system)
        self.assertIn("马原第3讲", user)
        self.assertIn("[03:12] 实践是认识的来源——这是考点。", user)

    def test_transcript_segment_limit_and_text_clip(self):
        transcript = [{"ts": "01:00", "text": "原" * 400} for _ in range(50)]
        user = vg.build_transcribe_messages("课", transcript)[1]["content"]
        self.assertEqual(user.count("[01:00]"), vg.SEGMENTS_LIMIT)
        self.assertIn("原" * vg.SEGMENT_TEXT_LIMIT, user)
        self.assertNotIn("原" * (vg.SEGMENT_TEXT_LIMIT + 1), user)


class TranscribeTests(unittest.TestCase):
    def setUp(self):
        self.ctx = {"tenant_id": "org", "user_id": "u1"}
        self.text = "[03:12] 实践是认识的来源 → 考点\n本节考点汇总：实践与认识 03:12"

    def test_persist_called_and_return_structure(self):
        asker, calls = _recording_asker(self.text)
        persist_calls = []

        def fake_persist(ctx, title, body, meta):
            persist_calls.append((ctx, title, body, meta))
            return "mat-1"

        result = vg.transcribe(self.ctx, object(), {
            "video": "马原第3讲", "transcript": [{"ts": "03:12", "text": "实践是认识的来源"}],
            "idea": "按考点整理"}, asker=asker, persist=fake_persist)
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], self.text)
        self.assertEqual(result["material_id"], "mat-1")
        self.assertFalse(result["mock"])
        self.assertEqual(result["rules"]["applied"],
                         ["T11:讲稿转文本", "文本与讲稿一一对应", "入库可检索"])
        self.assertEqual(calls[0][1], vg.TRANSCRIBE_MAX_TOKENS)
        self.assertIn("学生整理偏好", calls[0][0][1]["content"])
        self.assertEqual(persist_calls[0][0], self.ctx)
        self.assertEqual(persist_calls[0][2], self.text)
        self.assertEqual(persist_calls[0][3]["segments"], 1)
        self.assertEqual(persist_calls[0][3]["video"], "马原第3讲")
        self.assertEqual(persist_calls[0][3]["idea"], "按考点整理")

    def test_mock_asker_fails_closed_and_skips_persist(self):
        persist_calls = []

        def fake_persist(*args, **kwargs):
            persist_calls.append(1)
            return "mat-x"

        with self.assertRaises(vg.VideoGatewayUnavailable):
            vg.transcribe(self.ctx, None, {
                "video": "课", "transcript": [{"ts": "00:01", "text": "话"}]},
                asker=_fake_asker(mock=True), persist=fake_persist)
        self.assertFalse(persist_calls)

    def test_missing_transcript_falls_back_to_builtin(self):
        asker, calls = _recording_asker(self.text)
        persist_calls = []

        def fake_persist(ctx, title, body, meta):
            persist_calls.append(meta)
            return "mat-2"

        result = vg.transcribe(self.ctx, None, {"video": "课"},
                               asker=asker, persist=fake_persist)
        self.assertTrue(result["ok"])
        self.assertEqual(persist_calls[0]["segments"], len(assistant.TRANSCRIPT))
        self.assertIn("[03:12]", calls[0][0][1]["content"])


if __name__ == "__main__":
    unittest.main()
