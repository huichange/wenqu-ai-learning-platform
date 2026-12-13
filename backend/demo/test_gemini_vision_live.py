# -*- coding: utf-8 -*-
"""真实 Gemini 视觉模型验证（gpt.ge 中转 / OpenAI 兼容端点）。

目的：受控接口测试只证明交互链路正确，不证明真实视觉模型能 OCR / 解题。
本文件在配置真实密钥后，用一张【已知文字内容】的自动生成书页图走真实网关，
断言：(1) 非 mock 真实返回；(2) 能识别出图中植入的关键字。无密钥自动 skip，
绝不伪造通过、绝不把 mock 结果当成视觉验证通过。

启用方式（三选一）：
  1) backend/demo/.env.local 填 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL（见 .env.example）
  2) 进程环境变量 LLM_API_KEY=... LLM_BASE_URL=https://api.gpt.ge/v1 LLM_MODEL=gemini-3.8-flash
  3) 只想临时单测：设置环境变量 GEMINI_VISION_LIVE=1 并给出上述 key

运行：python -m unittest backend.demo.test_gemini_vision_live -v
"""

from __future__ import annotations

import base64
import io
import os
import unittest

try:                                    # 兼容 discover -s backend/demo 与 -m backend.demo 两种运行方式
    import llm_gateway
except ImportError:
    from backend.demo import llm_gateway

_MARKER = 'PHOTOSYNTHESIS'   # 植入图中的已知英文词，OCR 应当能识别
_PROMPT = '这张图里写了一个英文单词。请只回答：这个单词是什么？不要解释。'


def _make_page_png() -> bytes:
    """用 PIL 生成一张含已知文字的书页图（黑字白底，模拟扫描书页）。"""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new('RGB', (900, 320), 'white')
    draw = ImageDraw.Draw(img)
    font_path = None
    for p in ('C:/Windows/Fonts/arial.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'):
        if os.path.exists(p):
            font_path = p
            break
    font = ImageFont.truetype(font_path, 96) if font_path else ImageFont.load_default()
    draw.text((40, 40), _MARKER, fill='black', font=font)
    draw.text((40, 170), 'Chapter 1 / Biology', fill='#333333', font=ImageFont.load_default())
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


class GeminiVisionLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = llm_gateway.load_config()
        cls.cfg = cfg
        cls.key_ok = bool(llm_gateway._effective_key(cfg))
        cls.enabled = os.environ.get('GEMINI_VISION_LIVE') == '1'

    def test_real_vision_ocr(self):
        """真实视觉模型必须非 mock 返回，且能识别图中已知单词。"""
        if not (self.key_ok and self.enabled):
            self.skipTest(
                '未启用真实视觉测试：需配置 LLM_API_KEY 并设 GEMINI_VISION_LIVE=1。'
                '这是刻意设计——没有真实密钥时不伪造视觉验证通过。')
        png = _make_page_png()
        data_url = 'data:image/png;base64,' + base64.b64encode(png).decode()
        messages = [
            {'role': 'user', 'content': [
                {'type': 'text', 'text': _PROMPT},
                {'type': 'image_url', 'image_url': {'url': data_url}},
            ]},
        ]
        # live 模式：失败直接抛 LLMError，绝不降级 mock。
        result = llm_gateway.chat(messages, timeout_s=45)
        self.assertFalse(result.get('mock'), '真实视觉测试收到了 mock 返回，配置有误')
        text = (result.get('text') or '').strip()
        self.assertTrue(text, '真实模型返回空文本')
        self.assertIn(_MARKER.lower(), text.lower(),
                      '真实视觉模型未能识别图中已知单词：%r' % text[:200])
        self.assertTrue(result.get('usage', {}).get('total_tokens', 0) > 0,
                        '真实调用未上报 usage')


if __name__ == '__main__':
    unittest.main()
