# -*- coding: utf-8 -*-
"""T13 · Gemini 图片处理提示词库（纯标准库，零第三方依赖）。

用户诉求原文：
  「AI 对图片处理，这部分模型处理也不多（把我之前提的词〔提示词〕给你，可以试一下）。」

本模块把图片处理做成三种可复用模式（OCR / 解题 / 批注）的服务端提示词资产，
并只负责：校验 data_url → 构造 system + user(文本 + 图片 part) messages → 解析输出。
真正调用模型由调用方把 messages 交给 llm_gateway.chat（Gemini 原生 generateContent
会把 image_url part 转成 inline_data）。本模块不读密钥、不新增任何 LLM_* 配置键。
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# 输入校验 / 清洗
# ---------------------------------------------------------------------------
_DATA_URL_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|gif|webp|bmp);base64,[A-Za-z0-9+/=]+$",
    re.IGNORECASE,
)
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f"
    r"\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_BULLET_RE = re.compile(r"^\s*(?:[-•*·]|\d+[.、)]|[①②③④⑤⑥⑦⑧⑨⑩])\s*")
_SECTION_RE = re.compile(r"^\s*【([^】]{1,32})】\s*(.*)$")

_MAX_QUESTION_CHARS = 600


def _clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if not isinstance(value, str):
        value = str(value)
    return _CONTROL_RE.sub("", value).strip()


def _strip_bullet(line: str) -> str:
    return _BULLET_RE.sub("", line).strip()


# ---------------------------------------------------------------------------
# 图片处理提示词库（system 指令是服务端资产）
# ---------------------------------------------------------------------------
_BASE_VISION_RULES = (
    "你是 AI 学习平台的图片理解助手。请始终用简体中文回答。"
    "只依据图片里实际可见的内容作答，看不清或不存在的就写「图片中未能辨认」，"
    "不虚构任何文字、数字、公式或结论。"
    "不要写 Markdown 表格、代码块、标题层级符号或「以下是」这类元话语。"
    "严格按下面三段输出，每段以段首标记开头、不得省略："
    "【识别原文】忠实转录图片中与任务相关的文字，保持原有顺序；"
    "【要点】逐条列出关键信息，每条独占一行；"
    "【依据】针对上面每个要点，写明它对应图片中的哪一处文字或区域，作为判断依据。"
)

VISION_MODES: dict[str, dict] = {
    "ocr": {
        "name": "图片文字识别",
        "prompt": (
            _BASE_VISION_RULES + " "
            "本次任务：逐字识别图片中的文字。按从左到右、从上到下的顺序转录；"
            "字迹模糊处用「？」标注而不是猜测；【要点】给出这段文字的结构化提炼。"
        ),
        "expected_fields": ["recognized", "points", "evidence"],
    },
    "solve": {
        "name": "图片题目解答",
        "prompt": (
            _BASE_VISION_RULES + " "
            "本次任务：解决图片里的题目。【识别原文】完整抄录题干与选项/条件；"
            "【要点】给出分步解题推理（每步一行，只依据图中条件与通用学科规则）；"
            "【依据】写明每一步用到的图中条件。条件不足时明确说无法唯一求解，不编答案。"
        ),
        "expected_fields": ["recognized", "points", "evidence"],
    },
    "annotate": {
        "name": "图片要点批注",
        "prompt": (
            _BASE_VISION_RULES + " "
            "本次任务：给图片做学习批注。【识别原文】抄录被批注的文字；"
            "【要点】逐条指出重点、易错点与可深挖处；"
            "【依据】写明每条批注对应图片中的哪一行或哪个区域。"
        ),
        "expected_fields": ["recognized", "points", "evidence"],
    },
}


def build_vision_messages(data_url: str, mode: str, *, question: str = "") -> list[dict]:
    """构造 Gemini 可用 messages；data_url 非法或 mode 未知抛 ValueError。"""
    conf = VISION_MODES.get(mode) if isinstance(mode, str) else None
    if not conf:
        raise ValueError("未知图片模式 %r；可用：%s" % (mode, ", ".join(VISION_MODES)))
    if not isinstance(data_url, str) or not _DATA_URL_RE.match(data_url.strip()):
        raise ValueError("data_url 必须是 data:image/<类型>;base64,<内容> 格式")

    # question 白名单：去控制字符、方括号降级（防伪造段首标记）、截断 600 字。
    safe_question = _clean(question).replace("【", "[").replace("】", "]")
    if len(safe_question) > _MAX_QUESTION_CHARS:
        safe_question = safe_question[:_MAX_QUESTION_CHARS] + "…"

    text = "请严格按 system 指令处理这张图片。"
    if safe_question:
        text += "\n【本次关注】" + safe_question + "【/本次关注】"
    user_content = [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": data_url.strip()}},
    ]
    return [
        {"role": "system", "content": conf["prompt"]},
        {"role": "user", "content": user_content},
    ]


# ---------------------------------------------------------------------------
# 输出解析（fail-closed，永不抛异常）
# ---------------------------------------------------------------------------
def parse_vision_output(text: str) -> dict:
    """解析为 {recognized, points, evidence, raw}；解析不出给空字段降级结构。"""
    result: dict = {"recognized": "", "points": [], "evidence": "", "raw": text if isinstance(text, str) else ""}
    if not isinstance(text, str) or not text.strip():
        return result

    recognized_lines: list[str] = []
    evidence_lines: list[str] = []
    section: str | None = None

    for line in text.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            name = m.group(1).strip()
            rest = m.group(2).strip()
            if "识别原文" in name or name == "原文":
                section = "recognized"
                if rest:
                    recognized_lines.append(rest)
            elif "要点" in name:
                section = "points"
                if rest:
                    result["points"].append(_strip_bullet(rest))
            elif "依据" in name or "证据" in name:
                section = "evidence"
                if rest:
                    evidence_lines.append(rest)
            else:
                section = None
            continue

        stripped = line.strip()
        if not stripped:
            continue
        if section == "recognized":
            recognized_lines.append(stripped)
        elif section == "points":
            result["points"].append(_strip_bullet(stripped))
        elif section == "evidence":
            evidence_lines.append(stripped)

    result["recognized"] = "\n".join(recognized_lines).strip()
    result["evidence"] = "\n".join(evidence_lines).strip()
    return result
