# -*- coding: utf-8 -*-
"""T10 视频定位问答 + T11 网课讲稿转文本入库：零第三方依赖、可注入的独立后端模块。

设计铁律：
- 不持有 server 的 CONN / DB_LOCK / _ai_run 全局状态；模型调用（asker）与入库（persist）
  全部由调用方注入，便于独立单测与路由集成。
- 模型返回 mock=True / 空文本 / 结构异常一律 fail-closed（抛 VideoGatewayUnavailable），
  绝不把本地模拟当成真实回答。
- 所有进入 prompt 的字段走白名单 + 长度截断，避免超长讲稿把上下文撑爆。
"""
from __future__ import annotations

try:  # 兼容 unittest discover -s backend/demo 与 -m backend.demo 两种运行方式
    import assistant
except ImportError:  # pragma: no cover - 取决于启动方式，两种分支都会被执行到
    from backend.demo import assistant


class VideoGatewayUnavailable(Exception):
    """素材不足或模型不可用/降级为 mock 时抛出；禁止把模拟输出当成真实回答。"""


# ---- 白名单截断上限（唯一事实源，测试据此断言） ----
QUESTION_LIMIT = 600
EVIDENCE_LIMIT = 400
WEB_LIMIT = 300
KPS_LIMIT = 5
WEB_SOURCES_LIMIT = 3
SEGMENTS_LIMIT = 40
SEGMENT_TEXT_LIMIT = 300
TITLE_LIMIT = 200
IDEA_LIMIT = 300
TS_LIMIT = 24
TAG_LIMIT = 24
MAX_TAGS = 8
MAX_EVIDENCE = 3

ASK_MAX_TOKENS = 800
TRANSCRIBE_MAX_TOKENS = 2000

_SECTION_MARKERS = (
    ("【先拆解】", "breakdown"),
    ("【有依据】", "evidence"),
    ("【举个例子】", "example"),
)
_RULES_VIDEO_ASK = ["T10:视频定位", "依据仅取讲稿", "全网补充标注"]
_RULES_TRANSCRIBE = ["T11:讲稿转文本", "文本与讲稿一一对应", "入库可检索"]

_ASK_SYSTEM = (
    "你是网课视频定位问答助手，只能依据给定的讲稿考点与全网补充素材回答，禁止虚构。\n"
    "硬性约束：\n"
    "1. 先按当前播放时间点定位本节讲稿考点；时间戳最接近当前时间的考点优先。\n"
    "2. 回答严格分三段，且只输出这三段，段名逐字使用：【先拆解】【有依据】【举个例子】。\n"
    "3. 【有依据】只能引用给定 kps 的 evidence（老师原话），逐条标注对应时间戳；"
    "禁止把全网来源写进【有依据】。\n"
    "4. 全网来源必须在【举个例子】内以「全网补充（外部来源，仅供参考）」单独标注，"
    "并明确指出其说法可能与课本不同，不能替代老师原话。\n"
    "5. 只依据给定素材，不虚构、不自行联网、不引入素材外的知识；简体中文作答。\n"
    "6. 素材不足以回答时，明确说明素材不足，不要编造。"
)

_TRANSCRIBE_SYSTEM = (
    "你是网课讲稿转写整理器，负责把讲稿片段转成供数据库检索的文本。\n"
    "硬性约束：\n"
    "1. 逐片段输出，严格一行一段，格式：[MM:SS] 老师原话 → 标记/考点；"
    "时间戳与老师原话必须与输入一一对应，不得合并、省略或改写原话。\n"
    "2. 「标记/考点」只取原话中真实出现的标记词"
    "（这是考点/这是重点/这个易错/易错/重点）或据原话直接归纳的考点名；"
    "原话没有标记就写「无标记」，禁止编造。\n"
    "3. 最后另起一段输出「本节考点汇总」，逐条列出考点名与对应时间戳。\n"
    "4. 只依据给定讲稿，不虚构、不补充外部知识；简体中文。"
)


# ---------------------------------------------------------------- 内部工具
def _clip(value, limit: int) -> str:
    """白名单截断：任何字段统一 str 化后限长，None/空值归一为 ''。"""
    return "" if value is None else str(value)[:limit]


def _as_list(value) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        return [value]
    return []


def _format_mmss(sec) -> str:
    """把秒数（int/float/数字字符串）或已有 mm:ss 归一成 MM:SS。"""
    if isinstance(sec, str) and ":" in sec:
        head, _, tail = sec.strip().partition(":")
        try:
            minute, second = int(head), int(float(tail))
            return "%02d:%02d" % (max(0, minute), max(0, min(59, second)))
        except (TypeError, ValueError):
            return _clip(sec, TS_LIMIT)
    try:
        total = max(0, int(float(sec)))
    except (TypeError, ValueError):
        total = 0
    return "%02d:%02d" % (total // 60, total % 60)


def _clean_kp(raw) -> dict | None:
    """只保留 kp/tags/evidence/ts 四个白名单字段并逐字段截断。"""
    if not isinstance(raw, dict):
        return None
    name = _clip(raw.get("kp") or raw.get("name"), 120).strip()
    if not name:
        return None
    tags = [_clip(t, TAG_LIMIT) for t in _as_list(raw.get("tags"))[:MAX_TAGS]
            if str(t or "").strip()]
    evidence = [_clip(e, EVIDENCE_LIMIT) for e in _as_list(raw.get("evidence"))[:MAX_EVIDENCE]
                if str(e or "").strip()]
    ts = [_clip(t, TS_LIMIT) for t in _as_list(raw.get("ts"))[:MAX_EVIDENCE]
          if str(t or "").strip()]
    return {"kp": name, "tags": tags, "evidence": evidence, "ts": ts}


def _normalize_transcript(transcript) -> list[dict]:
    """讲稿片段白名单化：最多 40 段，每段文本 300 字，时间戳 24 字。"""
    out = []
    for item in _as_list(transcript)[:SEGMENTS_LIMIT]:
        if isinstance(item, dict):
            ts, text = item.get("ts") or item.get("time") or "", item.get("text") or ""
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            ts, text = item[0], item[1]
        else:
            continue
        out.append({"ts": _clip(ts, TS_LIMIT), "text": _clip(text, SEGMENT_TEXT_LIMIT)})
    return out


def _result_text(result) -> str:
    """模型结果闸门：mock / 失败 / 空文本一律 fail-closed。"""
    if not isinstance(result, dict):
        raise VideoGatewayUnavailable("模型返回结构不合法")
    if result.get("mock") is True:
        raise VideoGatewayUnavailable("模型降级为 mock，拒绝把模拟输出当作真实回答")
    if result.get("ok") is False:
        raise VideoGatewayUnavailable("模型返回失败状态")
    text = str(result.get("text") or "").strip()
    if not text:
        raise VideoGatewayUnavailable("模型返回空文本")
    return text


# ---------------------------------------------------------------- 公开 API
def build_video_ask_messages(question: str, sec: float, kps: list[dict],
                             web_sources: list[dict]) -> list[dict]:
    """构造视频定位问答的 system + user 消息；所有字段白名单截断。"""
    q = _clip(question, QUESTION_LIMIT).strip()
    lines = [
        "问题：" + q,
        "当前时间：" + _format_mmss(sec),
        "本节考点清单（依据的唯一来源，最多 %d 条；按时间戳定位）：" % KPS_LIMIT,
    ]
    clean_kps = [x for x in (_clean_kp(k) for k in _as_list(kps)[:KPS_LIMIT]) if x]
    if clean_kps:
        for kp in clean_kps:
            lines.append("- 考点：" + kp["kp"])
            lines.append("  时间戳：" + (", ".join(kp["ts"]) if kp["ts"] else "无"))
            lines.append("  标记：" + (" / ".join(kp["tags"]) if kp["tags"] else "无"))
            for evidence in kp["evidence"]:
                lines.append("  老师原话（唯一依据）：" + evidence)
    else:
        lines.append("（本节未提供可引用的考点，禁止编造依据。）")

    lines.append("全网来源摘要（外部，仅供参考，最多 %d 条）：" % WEB_SOURCES_LIMIT)
    used = 0
    for item in _as_list(web_sources):
        if used >= WEB_SOURCES_LIMIT:
            break
        if not isinstance(item, dict):
            continue
        source = _clip(item.get("source"), WEB_LIMIT)
        content = _clip(item.get("content"), WEB_LIMIT)
        url = _clip(item.get("url"), WEB_LIMIT)
        if not (source or content):
            continue
        used += 1
        lines.append("%d. %s%s：%s" % (
            used, source, ("（" + url + "）") if url else "", content))
    if not used:
        lines.append("（未提供全网来源；不得自行联网或虚构。）")

    return [
        {"role": "system", "content": _ASK_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def parse_video_answer(text: str) -> dict:
    """把三段标记解析成结构化答案；解析不出时降级为 breakdown=全文，永不抛异常。"""
    raw = str(text or "")
    result = {"breakdown": "", "evidence": "", "example": "", "raw": raw}
    found = []
    for marker, key in _SECTION_MARKERS:
        idx = raw.find(marker)
        if idx >= 0:
            found.append((idx, marker, key))
    if not found:
        result["breakdown"] = raw.strip()
        return result
    found.sort(key=lambda x: x[0])
    for i, (idx, marker, key) in enumerate(found):
        end = found[i + 1][0] if i + 1 < len(found) else len(raw)
        result[key] = raw[idx + len(marker):end].strip()
    return result


def video_ask(ctx: dict, conn, payload: dict, *, asker) -> dict:
    """T10：基于讲稿考点的视频定位问答 + 可选全网补充。

    asker 契约：asker(messages, max_tokens=800) -> llm_gateway 结果 dict。
    """
    context = ctx if isinstance(ctx, dict) else {}
    data = payload if isinstance(payload, dict) else {}
    question = _clip(data.get("question") or data.get("query"), QUESTION_LIMIT).strip()
    if not question:
        raise VideoGatewayUnavailable("问题为空，拒绝发起视频定位问答")

    local_sources, _actions = assistant.search_local(
        conn, context.get("tenant_id"), question, context.get("user_id"))
    include_web = data.get("include_web") is True
    web = assistant.search_web(question, include_web)
    web_sources = [s for s in _as_list(web.get("sources")) if isinstance(s, dict)]

    messages = build_video_ask_messages(
        question, data.get("sec", 0), _as_list(data.get("kps")), web_sources)
    text = _result_text(asker(messages, max_tokens=ASK_MAX_TOKENS))
    answer = parse_video_answer(text)

    status = str(web.get("status") or "unavailable")
    return {
        "ok": True,
        "answer": answer,
        "sources": list(local_sources) + web_sources,
        "web": status,
        # 只有真的发起过外部请求（成功或请求失败）才算 sent；disabled/未配置均不算。
        "external_query_sent": include_web and status in {"ok", "unavailable"},
        "mock": False,
        "rules": {"applied": list(_RULES_VIDEO_ASK)},
    }


def build_transcribe_messages(video: str, transcript: list[dict]) -> list[dict]:
    """构造讲稿转可检索文本的 system + user 消息；讲稿最多 40 段、每段 300 字。"""
    lines = [
        "课程：" + _clip(video, TITLE_LIMIT),
        "讲稿片段（最多 %d 段，按原顺序）：" % SEGMENTS_LIMIT,
    ]
    segments = _normalize_transcript(transcript)
    if segments:
        for seg in segments:
            lines.append("[%s] %s" % (_format_mmss(seg["ts"]), seg["text"]))
    else:
        lines.append("（未提供讲稿片段，禁止编造。）")
    return [
        {"role": "system", "content": _TRANSCRIBE_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def transcribe(ctx: dict, conn, payload: dict, *, asker, persist) -> dict:
    """T11：讲稿转文本 → 注入的 persist 入库为可检索资料。

    asker 契约：asker(messages, max_tokens=2000) -> llm_gateway 结果 dict。
    persist 契约：persist(ctx, title, text, meta) -> material_id。
    conn 仅为签名兼容保留；本模块不触碰全局连接，入库完全由 persist 完成。
    """
    context = ctx if isinstance(ctx, dict) else {}
    data = payload if isinstance(payload, dict) else {}
    video = _clip(data.get("video") or "网课", TITLE_LIMIT)
    raw_transcript = data.get("transcript")
    transcript = _normalize_transcript(raw_transcript)
    if not transcript:  # 演示后端内置讲稿兜底，避免空素材触发模型编造
        transcript = _normalize_transcript(
            [{"ts": ts, "text": text} for ts, text in assistant.TRANSCRIPT])

    messages = build_transcribe_messages(video, transcript)
    idea = _clip(data.get("idea"), IDEA_LIMIT).strip()
    if idea:
        messages[-1]["content"] += "\n学生整理偏好（仅作排版参考，不得写入老师原话）：" + idea

    text = _result_text(asker(messages, max_tokens=TRANSCRIBE_MAX_TOKENS))
    meta = {
        "video": video,
        "segments": len(transcript),
        "source": "video_transcribe",
        "idea": idea,
    }
    material_id = persist(context, (video + " · 讲稿转写")[:TITLE_LIMIT + 20], text, meta)
    return {
        "ok": True,
        "text": text,
        "material_id": material_id,
        "mock": False,
        "rules": {"applied": list(_RULES_TRANSCRIBE)},
    }
