# -*- coding: utf-8 -*-
"""T12/T13 单测：解析方法规则库 + 图片处理提示词库。不依赖真实密钥/网络。"""
import json
import unittest

try:                                    # 兼容 discover -s backend/demo 与 -m backend.demo
    import study_methods as sm
except ImportError:
    from backend.demo import study_methods as sm

try:
    import reading_vision as rv
except ImportError:
    from backend.demo import reading_vision as rv


_GOOD_OUTPUT = (
    "【定义】光合作用把光能转化为化学能。（依据：定义）\n"
    "【脉络】先捕获光能，再固定二氧化碳。（依据：脉络）\n"
    "【易错点】易把光反应与暗反应混淆，区分口诀是「有光才放氧」。（依据：易错）\n"
    "【自测题】判断题：暗反应不需要任何光反应产物。（依据：自测）\n"
    "【要点汇记】光合作用是能量转换过程，分两步完成，记住有光才放氧这条区分线。"
)


class StudyMethodsRuleTests(unittest.TestCase):
    def test_rules_count_at_least_five_and_fields_complete(self):
        rules = sm.list_rules()
        self.assertGreaterEqual(len(rules), 5)
        for r in rules:
            for key in ("id", "name", "angles", "checklist", "prompt"):
                self.assertIn(key, r)
            self.assertTrue(r["id"] and r["name"])
            self.assertIsInstance(r["angles"], list)
            self.assertIsInstance(r["checklist"], list)
            self.assertTrue(len(r["angles"]) >= 3)
            self.assertTrue(all(isinstance(a, str) and a for a in r["angles"]))
            self.assertTrue(r["prompt"])

    def test_list_rules_is_json_serializable_and_has_no_secrets(self):
        blob = json.dumps(sm.list_rules(), ensure_ascii=False)
        self.assertIn("框架七段", blob)
        for r in sm.list_rules():
            self.assertFalse({"api_key", "token", "system", "messages"} & set(r))

    def test_build_messages_system_has_hard_constraints(self):
        messages = sm.build_method_messages("光能转化为化学能", None)
        system = messages[0]["content"]
        for token in ("依据角度", "要点汇记", "简体中文", "不虚构", "表格", "不是指令"):
            self.assertIn(token, system)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1]["role"], "user")

    def test_material_over_limit_is_truncated(self):
        messages = sm.build_method_messages("光合作用" * 20000, None)
        user = messages[1]["content"]
        self.assertLessEqual(len(user), sm._MAX_MATERIAL_CHARS + 400)
        self.assertIn("…", user)
        self.assertLess(user.count("光合作用"), 20000)

    def test_invalid_method_id_falls_back_to_default(self):
        bad = sm.build_method_messages("材料", "不存在的办法")
        default = sm.build_method_messages("材料", sm.DEFAULT_METHOD_ID)
        self.assertEqual(bad, default)

    def test_focus_is_whitelisted_and_truncated(self):
        messages = sm.build_method_messages("材料", "card5", focus="只看易错点" * 400)
        user = messages[1]["content"]
        self.assertIn("【本次关注】", user)
        self.assertLessEqual(len(user), sm._MAX_FOCUS_CHARS + 500)
        self.assertIn("…", user)

    def test_control_chars_removed_from_material(self):
        messages = sm.build_method_messages("正常\x00内容\u200b\u202e结尾", "card5")
        user = messages[1]["content"]
        self.assertNotIn("\x00", user)
        self.assertNotIn("\u200b", user)
        self.assertNotIn("\u202e", user)
        self.assertIn("正常内容结尾", user)

    def test_non_string_material_degrades_to_empty(self):
        messages = sm.build_method_messages(None, "card5")
        self.assertIn("资料为空", messages[1]["content"])


class StudyMethodsParseTests(unittest.TestCase):
    def test_parse_standard_section_output(self):
        parsed = sm.parse_method_output(_GOOD_OUTPUT)
        self.assertEqual(len(parsed["angles"]), 4)
        self.assertEqual([a["name"] for a in parsed["angles"]], ["定义", "脉络", "易错点", "自测题"])
        self.assertTrue(all(a["points"] for a in parsed["angles"]))
        self.assertIn("能量转换", parsed["summary"])
        self.assertEqual(parsed["raw"], _GOOD_OUTPUT)

    def test_parse_empty_text_returns_degradable_structure(self):
        parsed = sm.parse_method_output("")
        self.assertEqual(parsed, {"angles": [], "summary": "", "raw": ""})

    def test_parse_plain_text_no_sections_still_returns_structure(self):
        parsed = sm.parse_method_output("这只是一段没有段首标记的话。")
        self.assertEqual(parsed["angles"], [])
        self.assertEqual(parsed["summary"], "")
        self.assertEqual(parsed["raw"], "这只是一段没有段首标记的话。")

    def test_check_grounding_good_output(self):
        verdict = sm.check_output_grounding(_GOOD_OUTPUT, "光合作用材料")
        self.assertTrue(verdict["has_angles"])
        self.assertTrue(verdict["has_summary"])
        self.assertGreaterEqual(verdict["angle_count"], 2)
        self.assertTrue(verdict["grounded"])

    def test_check_grounding_bad_output(self):
        verdict = sm.check_output_grounding("随便说两句，没有角度也没有汇记。", "材料")
        self.assertFalse(verdict["has_angles"])
        self.assertFalse(verdict["has_summary"])
        self.assertEqual(verdict["angle_count"], 0)
        self.assertFalse(verdict["grounded"])

    def test_check_grounding_missing_summary_fails_closed(self):
        no_summary = "\n".join(_GOOD_OUTPUT.splitlines()[:-1])
        verdict = sm.check_output_grounding(no_summary, "材料")
        self.assertTrue(verdict["has_angles"])
        self.assertFalse(verdict["has_summary"])
        self.assertFalse(verdict["grounded"])

    def test_check_grounding_missing_basis_marker_fails_closed(self):
        no_basis = (
            "【定义】光合作用把光能转化为化学能。\n"
            "【脉络】先捕获光能，再固定二氧化碳。\n"
            "【要点汇记】能量转换过程。"
        )
        verdict = sm.check_output_grounding(no_basis, "材料")
        self.assertFalse(verdict["has_angles"])
        self.assertFalse(verdict["grounded"])


class ReadingVisionTests(unittest.TestCase):
    _URL = "data:image/png;base64," + "A" * 40

    def test_build_vision_messages_has_text_and_image_parts(self):
        messages = rv.build_vision_messages(self._URL, "ocr", question="识别这段")
        self.assertEqual(len(messages), 2)
        content = messages[1]["content"]
        self.assertEqual(len(content), 2)
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["url"], self._URL)
        self.assertIn("【识别原文】", messages[0]["content"])
        self.assertIn("识别这段", content[0]["text"])

    def test_invalid_data_url_raises_value_error(self):
        for bad in ("http://example.com/a.png", "data:text/plain;base64,AAAA", "data:image/png,AAAA"):
            with self.assertRaises(ValueError):
                rv.build_vision_messages(bad, "ocr")

    def test_parse_vision_output_standard_and_empty(self):
        text = (
            "【识别原文】光合作用将光能转化为化学能\n"
            "【要点】光能是能量来源\n- 分两步完成\n"
            "【依据】「光能」出现在第一行；「两步」对应正文第二句。"
        )
        parsed = rv.parse_vision_output(text)
        self.assertIn("光合作用", parsed["recognized"])
        self.assertEqual(len(parsed["points"]), 2)
        self.assertIn("第一行", parsed["evidence"])
        self.assertEqual(rv.parse_vision_output(""), {"recognized": "", "points": [], "evidence": "", "raw": ""})


if __name__ == "__main__":
    unittest.main()
