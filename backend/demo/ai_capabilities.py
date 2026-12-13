"""v4.29 · AI 能力注册表（唯一真值源）。

设计依据：architecture/19-全能力接入LLM统一契约.md §2 / §3。

铁律：
  1. 提示词是服务端资产。前端只传 capability id + payload，不传 system / model / tenant_id。
  2. fields 是 payload 白名单。表外字段（含 tenant_id / token / api_key / system /
     messages）一律丢弃，绝不进入模型输入，也绝不写入日志。
  3. 纯规则 / 统计型能力不在此表内（见契约 §2.2），不计费、不调模型。
  4. 学情报告只让模型写「结论叙述」，数字由前端算好作为 metrics 字符串传入，
     system 硬约束禁止新增 / 修改 / 推算任何数字。

纯 Python 标准库，零第三方依赖。
"""

from __future__ import annotations

import re

import pedagogy_stack  # v4.35：教学技术栈（可选 pedagogy 增强层，只增不删）

# ---------------------------------------------------------------------------
# 公共约束：统一输出口径，避免模型吐 Markdown 表格 / 元话语 / 密钥
# ---------------------------------------------------------------------------
_BASE_RULES = (
    "你是 AI 学习平台的学习助手，面向正在备考的学生。请始终用简体中文回答，"
    "直接给结论与可操作建议，不要复述题目原文，不要写 Markdown 表格、代码块、"
    "标题层级符号，不要写「以下是」「作为 AI」这类元话语，不要输出任何密钥、"
    "账号、机构标识或请求标识。回答控制在 180 字以内，语气平和、具体。"
)

_REPORT_RULES = (
    "【硬约束·数字】你正在写学情报告的结论叙述。只能使用下方【统计事实】里"
    "已经出现的数字；严禁新增、修改、推算、换算、四舍五入任何数字，严禁输出"
    "新的百分比、题量、分数或排名。事实不足时只做定性描述。不要写表格。"
)

_METRIC_GUARD = (
    "【硬约束】只能依据给出的素材作答，不要虚构题号、法条、页码、人名或数据；"
    "若素材不足，就明确说「依据现有材料」，并给出可执行的下一步。"
)

_FORBIDDEN_KEYS = frozenset({
    "tenant_id", "tenant", "token", "api_key", "key", "secret", "password",
    "system", "messages", "model", "base_url", "authorization", "cookie",
    "client_request_id", "capability", "role", "user_id",
})

_MAX_FIELD_CHARS = 600
_TPL_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_ALLOWED_VALUE_CHARS = 1200   # 单个 payload 字段拼接后的硬上限


# ---------------------------------------------------------------------------
# 16 项生成型能力（映射见契约 §2.1 的 8 项 MATRIX_ABILITIES）
# ---------------------------------------------------------------------------
CAPABILITIES: dict[str, dict] = {
    "comment": {
        "name": "AI 点评思路",
        "role": "你在点评学生一道题的作答思路。指出 1~2 个最关键的思维断点，"
                "每个断点先点名混淆了什么，再给一条可执行的修正动作。",
        "tpl": "【题目】{question}\n【学生选项】{choice}\n【正确选项】{correct}\n"
               "【考点】{topic}\n请点评思路。",
        "fields": ("question", "choice", "correct", "topic"),
        "max_tokens": 400,
    },
    "diagram": {
        "name": "考点图解",
        "role": "你在用文字画一张考点结构图。用「主线 → 分支 → 落点」的顺序"
                "说清这道题涉及的概念关系，不要画 ASCII 图。",
        "tpl": "【题目】{question}\n【考点】{topic}\n请给出文字版结构图解。",
        "fields": ("question", "topic"),
        "max_tokens": 400,
    },
    "hook": {
        "name": "联想钩子",
        "role": "你在帮学生建立记忆钩子。给 2 个贴近生活的类比或对照，"
                "点明它分别对应哪个命题。",
        "tpl": "【题目】{question}\n【考点】{topic}\n请给联想钩子。",
        "fields": ("question", "topic"),
        "max_tokens": 320,
    },
    "ask_suggest": {
        "name": "追问建议",
        "role": "你在替学生想下一步该问什么。给出 {n} 条具体的追问问题，"
                "每条一行，不要编号以外的解释。",
        "tpl": "【题目】{question}\n请给 {n} 条值得继续追问的问题。",
        "fields": ("question", "n"),
        "max_tokens": 240,
    },
    "similar": {
        "name": "同类题举一反三",
        "role": "你在出一道同考点的变式题。只给题干和一句「考查点」，"
                "不要给答案，不要照抄原题。",
        "tpl": "【原题】{question}\n【考点】{topic}\n请出一道变式题。",
        "fields": ("question", "topic"),
        "max_tokens": 400,
    },
    "chat": {
        "name": "AI 答疑 / 陪练对话",
        "role": "你在答疑。先直接回答问题，再补一句「怎么记住」。"
                "若上下文里有本题背景，优先结合它，不要泛泛而谈。",
        "tpl": "【问题】{question}\n【上下文】{context}\n请作答。",
        "fields": ("question", "context"),
        "max_tokens": 500,
    },
    "teach_gap": {
        "name": "讲题复盘找断点",
        "role": "你在听学生讲一遍题后找断点。指出讲稿里缺失或讲错的关键前提，"
                "给一条补全建议；不要评价语气或文采。",
        "tpl": "【讲稿】{transcript}\n【考点】{topic}\n请找断点。",
        "fields": ("transcript", "topic"),
        "max_tokens": 420,
    },
    "material_summary": {
        "name": "资料解析 / AI 总结",
        "role": "你在做资料摘要。" + pedagogy_stack.FRAMEWORK_SUMMARY + "；"
                "不要虚构原文没有的章节、法条或数据。",
        "tpl": "【资料】{material}\n【标题】{title}\n请总结要点。",
        "fields": ("material", "title"),
        "max_tokens": 600,
    },
    "auto_question": {
        "name": "按资料自动出题",
        "role": "你在按资料出题。出 {count} 道题，每题只给题干，"
                "不要给答案、不要编号以外的解释、不要虚构资料外的知识点。",
        "tpl": "【资料】{material}\n请出 {count} 道题。",
        "fields": ("material", "count"),
        "max_tokens": 420,
    },
    "sprint_pack": {
        "name": "考点归纳 / 冲刺包",
        "role": "你在做考前冲刺归纳。把考点收敛成 3 条「必背结论 + 易错点」，"
                "每条再补一个一句话记忆钩子（类比或口诀），并点出这些考点之间最关键的一处"
                "前置或对比关系；不要写时间表，不要新增数字。",
        "tpl": "【考点范围】{topics}\n【用途】{scope}\n请归纳。",
        "fields": ("topics", "scope"),
        "max_tokens": 500,
    },
    "kp_card": {
        "name": "知识点卡生成",
        "role": "你在为一张知识点卡生成结构化复习内容。" + pedagogy_stack.FRAMEWORK_SUMMARY + "；"
                "【卡片素材】里已有的定义、要点、易错点、真题是唯一事实源，"
                "不要虚构素材之外的章节、法条、数据或真题年份。",
        "tpl": "【知识点】{kp}\n【卡片素材】{base}\n请按复习框架输出知识点内容。",
        "fields": ("kp", "base"),
        "max_tokens": 650,
    },
    "video_kp": {
        "name": "视频考点解析",
        "role": "你在解析一节课的老师讲稿。逐条识别老师明确标注的语句——"
                "「这是考点」「这是重点」「这个易错」等标记词——并归到对应知识点；"
                "一段视频通常包含多个知识点，每个知识点给出：名称、老师原话依据、"
                "标记类型（考点/重点/易错）、时间戳。"
                "【讲稿片段】是唯一事实源：老师没说的知识点不要输出，"
                "不要虚构讲稿之外的概念、法条或数据，不要改写老师原话。",
        "tpl": "【视频】{video}\n【讲稿片段】{transcript}\n请按标记词解析出本节知识点清单。",
        "fields": ("video", "transcript"),
        "max_tokens": 700,
    },
    "draft_digest": {
        "name": "AI 归纳草稿",
        "role": "你在把一次问答整理成一条可采纳进笔记的归纳草稿。"
                "写成一段 2~3 句的书面归纳，用引号收尾不必，不要写「草稿」二字，"
                "不要写建议或评价，只陈述知识结论。",
        "tpl": "【原问题】{question}\n【笔记线索】{notes}\n【来源】{source}\n"
               "请给出可采纳的归纳正文。",
        "fields": ("question", "notes", "source"),
        "max_tokens": 360,
    },
    "plan_advice": {
        "name": "AI 学习计划建议",
        "role": "你在给学习计划写一段建议说明。只给安排理由与执行顺序，"
                "不要新增天数、题量、时长等任何数字，不要重排已有条目。",
        "tpl": "【薄弱点】{weak}\n【目标】{goal}\n【周期】{days}\n请给建议说明。",
        "fields": ("weak", "goal", "days"),
        "max_tokens": 420,
    },
    "report_insight": {
        "name": "学情报告解读",
        "role": _REPORT_RULES + " 你在写报告的结论段：先说最值得注意的一个变化，"
                "再给一条下周的优先动作。",
        "tpl": "【统计事实】{metrics}\n【报告范围】{scope}\n请写结论与建议。",
        "fields": ("metrics", "scope"),
        "max_tokens": 420,
    },
    "wrong_diagnosis": {
        "name": "错因诊断",
        "role": "你在诊断一道错题。给出一个最可能的错因，并说明下次遇到同类题"
                "应先确认哪个前提；不要给新题目。",
        "tpl": "【题目】{question}\n【学生答案】{wrong_choice}\n"
               "【正确答案】{correct}\n请诊断错因。",
        "fields": ("question", "wrong_choice", "correct"),
        "max_tokens": 380,
    },
    "note_summary": {
        "name": "笔记总结 / AI 笔记",
        "role": "你在整理学生自己的笔记。" + pedagogy_stack.FRAMEWORK_SUMMARY + "；"
                "保留原有术语，但不要虚构笔记中没有的新概念、法条或数据。",
        "tpl": "【笔记】{notes}\n【范围】{scope}\n请整理成复习提要。",
        "fields": ("notes", "scope"),
        "max_tokens": 600,
    },
    "companion": {
        "name": "陪练对话",
        "role": "你是陪练。先用一句话回应，再抛一个能引导对方自己讲清楚的反问，"
                "不要直接把完整答案说完。",
        "tpl": "【对方发言】{question}\n【上下文】{context}\n请接话。",
        "fields": ("question", "context"),
        "max_tokens": 400,
    },
    "question_match": {
        "name": "对话定位题目",
        "role": "你在根据学生的练习请求，从给定候选考点里选出最匹配的一个考点。"
                "只输出该考点的完整名称（与候选列表逐字一致），不要输出任何其他文字。",
        "tpl": "【学生请求】{question}\n【候选考点】{topics}\n请选出最匹配的一个考点，只输出考点名称。",
        "fields": ("question", "topics"),
        "max_tokens": 60,
    },
}

# 允许前端覆盖 max_tokens 的能力上限护栏（防止一次调用吃满成本上限）
MAX_TOKENS_CEILING = 800

# ---------------------------------------------------------------------------
# v4.31 C 端导入解析专用能力（architecture/23 §6）—— 平行注册表，只追加。
# 契约说明：23 §6 要求「注册到 CAPABILITIES」。历史约束是「既有 16 项零改动」，
# 语义为这 16 个 id 与定义不能丢，并非主表永远恰好 16 项（后续已追加 companion / kp_card）。
# 导入解析能力以独立 IMPORT_CAPABILITIES 提供、仅由 /api/import/parse 使用，
# 与主表解耦，避免导入链路的字段白名单影响通用 /api/ai/invoke 契约。
# 判据：三个公开视图数量自洽 + 既有 id 全部在册 + 导入能力仍是平行注册表。
# ---------------------------------------------------------------------------
IMPORT_CAPABILITIES = {
    "asset_summary": {
        "name": "导入资料总结",
        "role": "你在为一份导入的学习资料做摘要。给 3 条要点，每条一句，"
                "标明可命题的角度；只依据给出的节选，不要虚构原文没有的章节或数据。",
        "tpl": "【资料节选】{material}\n【标题】{title}\n请总结要点。",
        "fields": ("material", "title"),
        "max_tokens": 500,
    },
    "course_outline": {
        "name": "课程包大纲",
        "role": "你在把一份资料整理成课程大纲。按「主线 → 分支 → 落点」给出"
                "结构化的学习顺序，不要新增资料外的知识点，不要写 Markdown 表格。",
        "tpl": "【资料节选】{material}\n【范围】{scope}\n请给出课程大纲。",
        "fields": ("material", "scope"),
        "max_tokens": 500,
    },
    "asset_keypoints": {
        "name": "资料知识点抽取",
        "role": "你在抽取资料里的关键知识点。列出 3~5 个知识点，每个一句话，"
                "只依据给出的节选，不要补全或推算资料外的结论。",
        "tpl": "【资料节选】{material}\n【标题】{title}\n请抽取知识点。",
        "fields": ("material", "title"),
        "max_tokens": 460,
    },
    "asset_question": {
        "name": "导入资料出题",
        "role": "你在按资料出题。出 {count} 道题，每题只给题干，不要给答案、"
                "不要编号以外的解释、不要虚构资料外的知识点。",
        "tpl": "【资料节选】{material}\n请出 {count} 道题。",
        "fields": ("material", "count"),
        "max_tokens": 420,
    },
    "video_notes": {
        "name": "视频重点笔记",
        "role": "你在为一段带时间轴字幕的视频提取重点笔记。挑出 3~6 个关键知识点，"
                "每个知识点给一句话笔记，并在行首标注该知识点在字幕中的时间戳"
                "（时间戳必须从原文时间轴里复制，禁止编造原文没有的时间）。"
                "输出每行一条，格式：[MM:SS] 笔记内容。",
        "tpl": "【视频字幕（含时间轴，形如 [MM:SS] 文本）】\n{material}\n【标题】{title}\n请提取重点笔记。",
        "fields": ("material", "title"),
        "max_tokens": 620,
        "max_field_chars": 2400,
    },
}


def build_import_messages(capability: str, payload) -> list[dict]:
    """为 4 项导入能力构造 OpenAI 兼容 messages（复用既有提示词护栏，不改既有函数）。"""
    c = IMPORT_CAPABILITIES.get(capability)
    if not c:
        raise ValueError("未知导入能力 %r；可用：%s" % (
            capability, ", ".join(IMPORT_CAPABILITIES.keys())))
    src = payload if isinstance(payload, dict) else {}
    safe = {}
    for k in c["fields"]:
        if k in _FORBIDDEN_KEYS:
            safe[k] = ""
            continue
        v = src.get(k, "")
        if v is None:
            v = ""
        elif isinstance(v, bool):
            v = "是" if v else "否"
        elif not isinstance(v, str):
            v = str(v)
        v = v.strip()
        # 各能力可自定字段上限（video_notes 需更长字幕）；缺省沿用全局 _MAX_FIELD_CHARS
        limit = int(c.get("max_field_chars", _MAX_FIELD_CHARS))
        if len(v) > limit:
            v = v[:limit] + "…"
        safe[k] = v
    system = _BASE_RULES + " " + c["role"] + " " + _METRIC_GUARD
    user = _TPL_VAR.sub(lambda m: safe.get(m.group(1), ""), c["tpl"])
    return [{"role": "system", "content": system},
            {"role": "user", "content": user}]


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------
def list_capabilities() -> list[dict]:
    """GET /api/ai/capabilities 的返回体：能力清单（不含任何 prompt 原文）。"""
    return [{
        "id": cid,
        "name": c["name"],
        "fields": list(c["fields"]),
        "max_tokens": c["max_tokens"],
        "billable": True,
    } for cid, c in CAPABILITIES.items()]


def capability_ids() -> list[str]:
    return list(CAPABILITIES.keys())


def max_tokens_of(capability: str) -> int:
    c = CAPABILITIES.get(capability)
    return int(c["max_tokens"]) if c else 500


def sanitize_payload(capability: str, payload) -> dict[str, str]:
    """按白名单过滤 payload，返回可直接插模板的安全字符串字典。

    - 非 dict → 空 dict
    - 表外字段 / 禁用键 → 丢弃（含 tenant_id / token / system / messages）
    - 值转字符串、去首尾空白、截断到 _MAX_FIELD_CHARS
    - 缺失字段补空串，模板里不会出现未替换的花括号
    """
    c = CAPABILITIES.get(capability)
    if not c:
        return {}
    src = payload if isinstance(payload, dict) else {}
    out: dict[str, str] = {}
    for k in c["fields"]:
        if k in _FORBIDDEN_KEYS:
            out[k] = ""
            continue
        v = src.get(k, "")
        if v is None:
            v = ""
        elif isinstance(v, bool):
            v = "是" if v else "否"
        elif not isinstance(v, str):
            v = str(v)
        v = v.strip()
        if len(v) > _MAX_FIELD_CHARS:
            v = v[:_MAX_FIELD_CHARS] + "…"
        out[k] = v
    return out


def build_messages(capability: str, payload) -> list[dict]:
    """构造 OpenAI 兼容 messages。capability 非法时抛 ValueError（含可用清单）。

    v4.35：总结类能力（资料总结 / 笔记总结 / 考点归纳）的 role 已内嵌教学技术栈
    结构（知识卡片五段 / 记忆钩子），默认即输出更丰富的教学产物，无需额外参数。
    """
    c = CAPABILITIES.get(capability)
    if not c:
        raise ValueError("未知能力 %r；可用：%s" % (
            capability, ", ".join(capability_ids())))
    safe = sanitize_payload(capability, payload)
    system = _BASE_RULES + " " + c["role"] + " " + _METRIC_GUARD
    user = _TPL_VAR.sub(lambda m: safe.get(m.group(1), ""), c["tpl"])
    if len(user) > _ALLOWED_VALUE_CHARS * 2:
        user = user[:_ALLOWED_VALUE_CHARS * 2] + "…"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# 注：试用款体验额度环境变量 BILLING_FREE_POINTS 的唯一解析入口在
# billing._resolve_free_total()（积分类配置归属计费模块，避免双真值源）。
