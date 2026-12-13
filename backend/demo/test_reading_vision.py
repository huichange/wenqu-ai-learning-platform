# -*- coding: utf-8 -*-
"""T13 单测：图片处理提示词库模式覆盖、消息构造与输出解析。不依赖真实密钥。"""
import unittest

try:                                    # 兼容 discover -s backend/demo 与 -m backend.demo
    import reading_vision as rv
except ImportError:
    from backend.demo import reading_vision as rv


_PNG = "data:image/png;base64," + "A" * 64
_JPEG = "data:image/jpeg;base64," + "B" * 64


class VisionModeTests(unittest.TestCase):
    def test_three_modes_complete(self):
        self.assertTrue({"ocr", "solve", "annotate"}.issubset(set(rv.VISION_MODES)))
        for key, conf in rv.VISION_MODES.items():
            for field in ("name", "prompt", "expected_fields"):
                self.assertIn(field, conf)
            self.assertTrue(conf["name"] and conf["prompt"])
            self.assertTrue(isinstance(conf["expected_fields"], list) and conf["expected_fields"])

    def test_every_prompt_has_required_markers(self):
        for conf in rv.VISION_MODES.values():
            for token in ("识别原文", "【要点】", "【依据】", "简体中文", "不虚构"):
                self.assertIn(token, conf["prompt"])

    def test_build_messages_uses_mode_prompt(self):
        for mode in ("ocr", "solve", "annotate"):
            messages = rv.build_vision_messages(_PNG, mode)
            self.assertEqual(messages[0]["content"], rv.VISION_MODES[mode]["prompt"])

    def test_jpeg_data_url_accepted(self):
        messages = rv.build_vision_messages(_JPEG, "annotate")
        self.assertEqual(messages[1]["content"][1]["image_url"]["url"], _JPEG)

    def test_question_truncated_and_control_chars_removed(self):
        messages = rv.build_vision_messages(_PNG, "solve", question="这题" * 500 + "\x00")
        text = messages[1]["content"][0]["text"]
        self.assertIn("…", text)
        self.assertNotIn("\x00", text)
        self.assertLessEqual(len(text), rv._MAX_QUESTION_CHARS + 80)

    def test_invalid_mode_raises_value_error(self):
        with self.assertRaises(ValueError):
            rv.build_vision_messages(_PNG, "unknown_mode")

    def test_empty_question_has_no_extra_block(self):
        messages = rv.build_vision_messages(_PNG, "ocr")
        self.assertNotIn("【本次关注】", messages[1]["content"][0]["text"])


class VisionParseTests(unittest.TestCase):
    def test_multiline_sections_parsed(self):
        text = (
            "【识别原文】第一行文字\n第二行文字\n"
            "【要点】要点甲\n要点乙\n要点丙\n"
            "【依据】甲见第一行；乙见第二行；丙为综合判断。"
        )
        parsed = rv.parse_vision_output(text)
        self.assertEqual(parsed["recognized"], "第一行文字\n第二行文字")
        self.assertEqual(parsed["points"], ["要点甲", "要点乙", "要点丙"])
        self.assertIn("综合判断", parsed["evidence"])
        self.assertEqual(parsed["raw"], text)

    def test_bullet_prefix_stripped(self):
        text = "【要点】- 第一点\n② 第二点\n3. 第三点"
        parsed = rv.parse_vision_output(text)
        self.assertEqual(parsed["points"], ["第一点", "第二点", "第三点"])

    def test_non_string_input_degrades(self):
        parsed = rv.parse_vision_output(None)
        self.assertEqual(parsed, {"recognized": "", "points": [], "evidence": "", "raw": ""})

    def test_unknown_sections_are_ignored(self):
        text = "【其他】随便写\n【要点】只有一个要点\n【依据】对应图中标题。"
        parsed = rv.parse_vision_output(text)
        self.assertEqual(parsed["points"], ["只有一个要点"])
        self.assertEqual(parsed["recognized"], "")


if __name__ == "__main__":
    unittest.main()
