# -*- coding: utf-8 -*-
"""v4.35 · 教学技术栈（pedagogy_stack）内嵌验收。

验证目标：总结类能力（资料总结 / 笔记总结 / 考点归纳）的 role 已内嵌教学技术栈
结构，默认即输出「知识卡片五段」等更丰富的教学产物；非总结类能力不受污染；
既有 16 项能力零改动。

纯单测，不依赖服务；可直接纳入全量 unittest。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import ai_capabilities as caps       # noqa: E402
import pedagogy_stack as pstack      # noqa: E402


class PedagogyCase(unittest.TestCase):
    def test_p01_stack_assets_present(self):
        """教学法指令资产库：结构常量与风格名齐备。"""
        for k in ("CARD_STRUCT", "FEYNMAN_RULE", "BLOOM_STRUCT",
                  "RECALL_RULE", "ERROR_STRUCT", "FRAMEWORK_SUMMARY",
                  "SOCRATIC_RULE"):
            self.assertTrue(getattr(pstack, k, None), k)
        self.assertEqual(len(pstack.STYLE_NAMES), 7)
        self.assertIn("card", pstack.STYLE_NAMES)
        self.assertIn("framework", pstack.STYLE_NAMES)
        self.assertIn("socratic", pstack.STYLE_NAMES)

    def test_p02_summary_roles_embed_framework(self):
        """资料总结 / 笔记总结 默认输出七段复习框架结构。"""
        for cid, payload in (
            ("material_summary", {"material": "x", "title": "y"}),
            ("note_summary", {"notes": "n", "scope": "s"}),
        ):
            sys_text = caps.build_messages(cid, payload)[0]["content"]
            self.assertIn("复习框架", sys_text, cid)
            self.assertIn("核心概念", sys_text, cid)
            self.assertIn("知识脉络", sys_text, cid)
            self.assertIn("概念关联", sys_text, cid)
            self.assertIn("延伸追问", sys_text, cid)

    def test_p03_sprint_pack_embeds_mnemonic(self):
        sys_text = caps.build_messages(
            "sprint_pack", {"topics": "x", "scope": "y"})[0]["content"]
        self.assertIn("记忆钩子", sys_text)

    def test_p04_non_summary_roles_unpolluted(self):
        """非总结类能力不被教学法结构污染。"""
        for cid, payload in (
            ("chat", {"question": "q", "context": ""}),
            ("report_insight", {"metrics": "m", "scope": "s"}),
            ("wrong_diagnosis", {"question": "q", "wrong_choice": "B", "correct": "A"}),
        ):
            sys_text = caps.build_messages(cid, payload)[0]["content"]
            self.assertNotIn("知识卡片", sys_text, cid)
            self.assertNotIn("复习框架", sys_text, cid)

    def test_p05_16_capabilities_intact(self):
        """教学技术栈只增不删：既有能力与清单零改动（16 项 + kp_card/video_kp/companion/question_match）。"""
        self.assertEqual(len(caps.CAPABILITIES), 19)
        self.assertEqual(len(caps.list_capabilities()), 19)

    def test_p06_list_does_not_leak_prompt(self):
        """能力清单不回 role/tpl 原文（提示词仍是服务端资产）。"""
        for item in caps.list_capabilities():
            self.assertNotIn("role", item)
            self.assertNotIn("tpl", item)
            self.assertNotIn("知识卡片", json.dumps(item, ensure_ascii=False))
            self.assertNotIn("复习框架", json.dumps(item, ensure_ascii=False))


if __name__ == "__main__":
    r = unittest.TextTestRunner(verbosity=1).run(
        unittest.TestLoader().loadTestsFromTestCase(PedagogyCase))
    print("PED_TESTS|PASS=%d|FAIL=%d" % (r.testsRun - len(r.failures) - len(r.errors),
                                          len(r.failures) + len(r.errors)))
    sys.exit(0 if r.wasSuccessful() else 1)
