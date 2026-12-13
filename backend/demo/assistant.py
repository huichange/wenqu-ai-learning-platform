"""演示 BFF 的 AI 助手检索/导航/可选联网补充。

只增强既有 /api/ai/invoke 响应；模型调用、额度、审计和幂等仍由 server._ai_run 负责。
本模块不接收 tenant_id 参数值以外的任何客户端租户声明，调用方必须传 token 上下文真值。
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

TRANSCRIPT = [
    ("03:12", "这里大家注意，实践是认识的来源、动力、目的和检验标准——这是考点，每年必考。"),
    ("08:12", "意识的本质是主观映象，这一点是重点，很多同学在这里丢分。"),
    ("12:35", "实践是检验真理的唯一标准——这是考点，也是重点，两个标记同时命中。"),
    ("18:40", "这个易错：千万不能说「认识先于实践」，关系不能颠倒。"),
    ("25:05", "矛盾的同一性与斗争性推动事物发展——这是下一讲的引子，先记个钩子。"),
]
ROUTES = {"D1", "D2", "D9", "D10", "K3", "K4", "K5", "L2", "L3", "L4"}


def _seconds(ts: str) -> int:
    minute, second = ts.split(":", 1)
    return int(minute) * 60 + int(second)


def _score(query: str, *values: str) -> int:
    q = query.strip().lower()
    score = 0
    for value in values:
        text = str(value or "").strip().lower()
        if not text:
            continue
        plain = re.sub(r"\.[a-z0-9]+$", "", text)
        for key in {text, plain}:
            if len(key) >= 2 and key in q:
                score += min(20, len(key) * 2)
        # 知识点/讲稿中的关键短语被用户直接引用时也计分。
        # 窗口需覆盖常见考点全名（如「唯物辩证法三大规律」9 字）；8 字窗口会被
        # 贪婪切分截断成「唯物辩证法三大规」，导致用户按完整词提问反而召回不到。
        for word in re.findall(r"[\u4e00-\u9fff]{2,16}|\d{1,2}:\d{2}", text):
            if len(word) >= 2 and word in q:
                score += 2
        for topic in ("实践", "认识", "真理", "意识", "矛盾", "检验标准", "来源", "动力", "易错"):
            if topic in q and topic in text:
                score += 4
    return score


def search_local(conn, tenant_id: str, query: str,
                 user_id: str | None = None) -> tuple[list[dict], list[dict]]:
    """仅检索 token 对应租户的已发布资料与知识点；无租户时零结果。

    私有资料（visibility='private'）只对上传者本人可见，避免 AI 引用后泄露给同机构他人。
    """
    if not tenant_id:
        return [], []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(material)")}
    if "visibility" in cols:
        sql = ("SELECT id,title,type,kp_id FROM material WHERE tenant_id=? "
               "AND status='published' AND (visibility='org' OR owner_user_id=?) "
               "ORDER BY id LIMIT 100")
        args = (tenant_id, user_id)
    else:  # 兼容尚未迁移可见性列的旧库
        sql = ("SELECT id,title,type,kp_id FROM material WHERE tenant_id=? "
               "AND status='published' ORDER BY id LIMIT 100")
        args = (tenant_id,)
    materials = conn.execute(sql, args).fetchall()
    kps = conn.execute(
        "SELECT id,name FROM knowledge_point WHERE tenant_id=? ORDER BY id LIMIT 100",
        (tenant_id,),
    ).fetchall()
    candidates = []
    for row in materials:
        item = {
            "id": f"material-{row['id']}", "kind": "material",
            "source": row["title"], "content": f"已发布资料 · {row['type']}",
        }
        action = {
            "id": f"open-material-{row['id']}", "type": "open_resource", "route": "D10",
            "material_id": row["id"], "title": row["title"], "requires_confirmation": True,
        }
        candidates.append((_score(query, row["title"], "资料" if "资料" in query else ""), item, action))
    for row in kps:
        item = {
            "id": f"kp-{row['id']}", "kind": "knowledge_point",
            "source": f"考点 · {row['name']}", "content": row["name"],
        }
        action = {
            "id": f"open-kp-{row['id']}", "type": "open_resource", "route": "K4",
            "kp_id": row["id"], "title": row["name"], "requires_confirmation": True,
        }
        candidates.append((_score(query, row["name"]), item, action))
    for ts, text in TRANSCRIPT:
        item = {
            "id": f"video-{ts.replace(':', '-')}", "kind": "video_segment",
            "source": f"马原·第3讲 · {ts}", "content": text,
        }
        action = {
            "id": f"open-video-{ts.replace(':', '-')}", "type": "video_seek", "route": "K3",
            "seconds": _seconds(ts), "title": f"马原·第3讲 · {ts}", "requires_confirmation": True,
        }
        candidates.append((_score(query, text, ts, "网课 课程"), item, action))
    hits = sorted((x for x in candidates if x[0] >= 4), key=lambda x: x[0], reverse=True)[:5]
    return [x[1] for x in hits], [x[2] for x in hits]


def search_web(query: str, enabled: bool) -> dict:
    if not enabled:
        return {"status": "disabled", "sources": []}
    key = os.getenv("WEB_SEARCH_API_KEY", "").strip()
    if not key:
        return {"status": "not_configured", "sources": []}
    body = json.dumps({
        "api_key": key, "query": query, "search_depth": "basic", "include_answer": False,
        "include_raw_content": False, "max_results": 3,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        sources = []
        for index, item in enumerate(data.get("results", [])[:3]):
            url = str(item.get("url") or "")
            if not url.startswith(("https://", "http://")):
                continue
            sources.append({
                "id": f"web-{index + 1}", "kind": "web",
                "source": str(item.get("title") or "网页结果")[:200],
                "content": str(item.get("content") or "")[:1200], "url": url,
            })
        return {"status": "ok", "sources": sources}
    except Exception:
        # 演示服务不向前端回传供应商响应、密钥或堆栈。
        return {"status": "unavailable", "sources": []}


def enrich_chat(conn, ctx: dict, payload: dict, out: dict) -> dict:
    """在既有 AI 响应上追加声明式检索结果，不改变原响应字段。"""
    data = payload if isinstance(payload, dict) else {}
    query = str(data.get("question") or data.get("query") or "").strip()
    if not query:
        return out
    local_sources, actions = search_local(conn, ctx.get("tenant_id"), query,
                                          ctx.get("user_id"))
    include_web = data.get("include_web") is True
    web = search_web(query, include_web)
    out["sources"] = local_sources + web["sources"]
    out["actions"] = [a for a in actions if a.get("route") in ROUTES]
    out["follow_up_questions"] = (
        ["需要我打开对应资料或课程时间点吗？", "要不要先把这部分整理成考点笔记？"]
        if actions else ["你更希望我按概念、例题，还是易错点继续讲？"]
    )
    out["web"] = {"status": web["status"], "result_count": len(web["sources"])}
    out["external_query_sent"] = include_web and web["status"] in {"ok", "unavailable"}
    # 元数据随响应一起进幂等快照：重放不能只恢复 text 而丢失确认跳转和网页来源。
    billing_result = out.get("billing")
    if isinstance(billing_result, dict):
        billing_result["_ai_assistant"] = {
            "sources": out["sources"], "actions": out["actions"],
            "follow_up_questions": out["follow_up_questions"], "web": out["web"],
            "external_query_sent": out["external_query_sent"],
        }
    return out
