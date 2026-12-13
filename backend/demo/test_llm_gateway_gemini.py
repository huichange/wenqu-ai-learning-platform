# -*- coding: utf-8 -*-
"""llm_gateway Gemini 原生协议单测：不发真实网络请求。"""
import json
import unittest
from unittest.mock import patch

import llm_gateway as lg


class _FakeResponse:
    status = 200

    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _FakeOpener:
    def __init__(self, payload: dict):
        self.response = _FakeResponse(payload)
        self.request = None
        self.timeout = None

    def open(self, req, timeout=None):
        self.request = req
        self.timeout = timeout
        return self.response


def _cfg(provider="gemini", model="gemini-4-hydrogen"):
    return {
        "LLM_PROVIDER": provider,
        "LLM_BASE_URL": "https://www.blackaicoding.com/v1beta" if provider == "gemini"
                        else "https://api.deepseek.com/v1",
        "LLM_MODEL": model,
        "LLM_API_KEY": "sk-unit-test-only",
        "LLM_TIMEOUT_S": 25.0,
        "LLM_MAX_TOKENS": 800,
        "LLM_MODE": "live",
    }


def _gemini_payload(text="OK"):
    return {
        "candidates": [{
            "content": {"parts": [{"text": text}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 7,
            "candidatesTokenCount": 2,
            "totalTokenCount": 9,
        },
        "modelVersion": "gemini-4-hydrogen",
    }


class GeminiGatewayTests(unittest.TestCase):
    def setUp(self):
        lg.reset_circuit()

    def test_gemini_native_endpoint_header_body_and_response(self):
        cfg = _cfg()
        fake = _FakeOpener(_gemini_payload())
        messages = [
            {"role": "system", "content": "简短回答"},
            {"role": "user", "content": [
                {"type": "text", "text": "看图回答"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64,AAAA",
                }},
            ]},
        ]
        with patch.object(lg, "load_config", return_value=cfg), \
             patch.object(lg.urllib.request, "build_opener", return_value=fake):
            result = lg.chat(messages, max_tokens=64)

        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "OK")
        self.assertFalse(result["mock"])
        self.assertEqual(result["usage"]["prompt_tokens"], 7)
        self.assertTrue(fake.request.full_url.endswith(
            "/v1beta/models/gemini-4-hydrogen:generateContent"))
        self.assertEqual(fake.request.get_header("X-goog-api-key"),
                         cfg["LLM_API_KEY"])
        self.assertIsNone(fake.request.get_header("Authorization"))

        body = json.loads(fake.request.data.decode("utf-8"))
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], "简短回答")
        parts = body["contents"][0]["parts"]
        self.assertEqual(parts[0]["text"], "看图回答")
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")
        self.assertEqual(parts[1]["inline_data"]["data"], "AAAA")
        self.assertEqual(body["generationConfig"]["thinkingConfig"]["thinkingBudget"], 8192)
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 9216)

    def test_gemini_pdf_inline_data(self):
        cfg = _cfg(model="gemini-2.5-pro")
        fake = _FakeOpener(_gemini_payload("PDF OK"))
        messages = [{"role": "user", "content": [{
            "type": "input_file",
            "input_file": {
                "mime_type": "application/pdf",
                "file_data": "data:application/pdf;base64,JVBERg==",
            },
        }]}]
        with patch.object(lg, "load_config", return_value=cfg), \
             patch.object(lg.urllib.request, "build_opener", return_value=fake):
            result = lg.chat(messages)

        self.assertEqual(result["text"], "PDF OK")
        body = json.loads(fake.request.data.decode("utf-8"))
        inline = body["contents"][0]["parts"][0]["inline_data"]
        self.assertEqual(inline["mime_type"], "application/pdf")
        self.assertEqual(inline["data"], "JVBERg==")
        self.assertEqual(body["generationConfig"]["thinkingConfig"]["thinkingBudget"], 24576)

    def test_openai_compatible_branch_is_unchanged(self):
        cfg = _cfg(provider="deepseek", model="deepseek-chat")
        fake = _FakeOpener({
            "choices": [{"message": {"content": "OPENAI OK"}}],
            "model": "deepseek-chat",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
        with patch.object(lg, "load_config", return_value=cfg), \
             patch.object(lg.urllib.request, "build_opener", return_value=fake):
            result = lg.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(result["text"], "OPENAI OK")
        self.assertTrue(fake.request.full_url.endswith("/v1/chat/completions"))
        self.assertEqual(fake.request.get_header("Authorization"),
                         "Bearer " + cfg["LLM_API_KEY"])
        self.assertIsNone(fake.request.get_header("X-goog-api-key"))
        body = json.loads(fake.request.data.decode("utf-8"))
        self.assertEqual(body["messages"][0]["content"], "hi")


if __name__ == "__main__":
    unittest.main()
