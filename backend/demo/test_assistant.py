#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sqlite3
import unittest
from unittest import mock

import assistant


class AssistantSearchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE material (id TEXT, tenant_id TEXT, title TEXT, type TEXT, kp_id TEXT, status TEXT);
            CREATE TABLE knowledge_point (id TEXT, tenant_id TEXT, name TEXT);
            """
        )
        self.conn.executemany(
            "INSERT INTO material VALUES (?,?,?,?,?,'published')",
            [
                ("a-1", "tenant-a", "马原背诵手册.pdf", "pdf", "kp-a"),
                ("b-1", "tenant-b", "其他机构绝密资料.pdf", "pdf", "kp-b"),
            ],
        )
        self.conn.executemany(
            "INSERT INTO knowledge_point VALUES (?,?,?)",
            [("kp-a", "tenant-a", "实践与认识"), ("kp-b", "tenant-b", "其他机构私有考点")],
        )

    def tearDown(self):
        self.conn.close()

    def test_tenant_scoped_material_and_knowledge_search(self):
        sources, actions = assistant.search_local(self.conn, "tenant-a", "马原背诵手册 实践")
        self.assertTrue(any(x["source"] == "马原背诵手册.pdf" for x in sources))
        self.assertFalse(any("其他机构" in x["source"] + x["content"] for x in sources))
        self.assertTrue(all(x["requires_confirmation"] for x in actions))

    def test_missing_tenant_returns_zero(self):
        self.assertEqual(assistant.search_local(self.conn, None, "马原"), ([], []))

    def test_video_action_is_declarative_and_requires_confirmation(self):
        sources, actions = assistant.search_local(self.conn, "tenant-a", "实践 12:35")
        video = next(a for a in actions if a["type"] == "video_seek")
        self.assertEqual(video["route"], "K3")
        self.assertEqual(video["seconds"], 755)
        self.assertTrue(video["requires_confirmation"])

    def test_enrich_preserves_billing_response_and_defaults_web_off(self):
        out = {"ok": True, "text": "答案", "billing": {"points": 2}}
        result = assistant.enrich_chat(
            self.conn, {"tenant_id": "tenant-a"},
            {"question": "马原背诵手册", "include_web": False}, out,
        )
        self.assertIs(result, out)
        # billing 积分不变；enrich_chat 有意追加 _ai_assistant 元数据进幂等快照
        # （重放时需恢复确认跳转与网页来源，见 assistant.enrich_chat 注释）。
        self.assertEqual(result["billing"]["points"], 2)
        self.assertIn("_ai_assistant", result["billing"])
        self.assertEqual(result["web"]["status"], "disabled")
        self.assertFalse(result["external_query_sent"])

    def test_web_not_configured_is_explicit(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            result = assistant.search_web("实践", True)
        self.assertEqual(result, {"status": "not_configured", "sources": []})

    def test_web_sources_only_after_explicit_opt_in(self):
        fake = {"status": "ok", "sources": [{"kind": "web", "url": "https://example.com", "source": "例"}]}
        with mock.patch.object(assistant, "search_web", return_value=fake) as search:
            result = assistant.enrich_chat(
                self.conn, {"tenant_id": "tenant-a"},
                {"question": "实践", "include_web": True}, {"ok": True, "text": "答案"},
            )
        search.assert_called_once_with("实践", True)
        self.assertTrue(result["external_query_sent"])
        self.assertEqual(result["web"]["result_count"], 1)


if __name__ == "__main__":
    unittest.main()
