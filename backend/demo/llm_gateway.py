# -*- coding: utf-8 -*-
"""backend/demo/llm_gateway.py —— 零第三方依赖的 LLM 网关。

唯一实施依据：architecture/17-裁决与统一接口契约.md §3.1（公开符号逐字对齐）。
设计细节参考：architecture/13-LLM网关与密钥安全方案.md
（三态断路器 / token 估算 / 脱敏 / 指数退避 / 降级判据）。
注：13 号方案裁决「demo 不直连 LLM」，与契约 17 的 D1「demo 内置标准库网关直连为主」
冲突时，按契约 17 抬头「冲突以本文为准」以 17 为准。

硬约束：
- 纯 Python 3 标准库，绝不 import openai / requests / python-dotenv 等第三方包。
- 配置：进程环境变量 > backend/demo/.env.local > 默认值；只用契约 §2 的 LLM_* 键名，
  不另起别名；api_key 只在内存。
- 真实调用：POST {LLM_BASE_URL}/chat/completions（base_url 已含 /v1，不重复拼 /v1），
  OpenAI 兼容 body，Authorization: Bearer，显式 ProxyHandler({}) 不走系统代理。
- 绝不把 API key / prompt 原文写进日志、异常消息、health 响应；
  health 只回脱敏字段（key_fp / base_url_host 等）。
- 三态断路器 closed/open/half_open，多条解除条件，禁止「一次失败永久 503」。
- LLM_MODE=auto：有 key 走 live，失败按 kind 降级 MOCK（标 mock:true 且可自愈）；
  live 缺 key fail-fast；mock 强制本地模拟、不联网。
- MOCK 返回确定性文本 + 按字符估算 usage，零密钥可跑。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# 配置：单一真值源（architecture/17 §2）。只用这些 LLM_* 键名，绝不另起别名。
# ---------------------------------------------------------------------------
_CONFIG_KEYS = (
    "LLM_PROVIDER",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_TIMEOUT_S",
    "LLM_MAX_TOKENS",
    "LLM_MODE",
)

_DEFAULT_BASE_URL = "https://api.deepseek.com/v1"

_DEFAULTS = {
    "LLM_PROVIDER": "deepseek",
    "LLM_BASE_URL": _DEFAULT_BASE_URL,
    "LLM_MODEL": "deepseek-chat",
    "LLM_API_KEY": "",                  # 敏感项：永不给非空默认值
    "LLM_TIMEOUT_S": "25",
    "LLM_MAX_TOKENS": "800",
    "LLM_MODE": "auto",
}

_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.local")

# 占位 / 空值一律视为「无可用密钥」，避免 health 指纹与 live fail-fast 误判。
_KEY_PLACEHOLDERS = {
    "", "none", "null", "empty", "changeme", "change-me",
    "sk-xxx", "sk-placeholder", "your-api-key", "xxx", "todo",
}

# ---------------------------------------------------------------------------
# 治理常量：代码内常量，不新增 LLM_* 配置键，遵守单一真值源。
# ---------------------------------------------------------------------------
_MAX_RETRIES = 2                  # 不含首次，最多 3 次尝试（用户硬约束：最多 2 次重试）
_BACKOFF_BASE_S = 0.5
_BACKOFF_CAP_S = 4.0
_HARD_MAX_TOKENS = 4096          # 单次 completion 绝对硬上限
_TIMEOUT_FLOOR_S = 1.0
_TIMEOUT_CAP_S = 60.0
_CB_FAILURE_THRESHOLD = 3        # 连续暂时性失败 → 熔断
_CB_COOLDOWN_S = 30.0            # 冷却窗口：到期必然放行半开探测（禁止永久 503）
_CB_HALF_OPEN_PROBES = 1

# auto 模式允许降级 MOCK 的失败类型（对齐 13 号 §4.5 判据矩阵）。
# auth / bad_response 禁止降级：静默降级会掩盖密钥事故与参数错误。
_FALLBACK_KINDS = frozenset({"timeout", "network", "quota", "disabled"})


# ---------------------------------------------------------------------------
# 公开异常（契约 §3.1）
# ---------------------------------------------------------------------------
class LLMError(Exception):
    """网关错误。

    .kind ∈ {"auth", "quota", "timeout", "network", "bad_response", "disabled"}
    .retryable: bool
    .message: str（已脱敏，绝不含 key / prompt 原文 / 完整 url / 底层异常文本）
    """

    __slots__ = ("kind", "retryable", "message")

    def __init__(self, kind: str, retryable: bool, message: str):
        super().__init__(message)
        self.kind = kind
        self.retryable = bool(retryable)
        self.message = message

    def __str__(self) -> str:
        # 只回脱敏文案，绝不携带任何请求上下文。
        return f"[{self.kind}] {self.message}"


# ---------------------------------------------------------------------------
# 脱敏日志：只接受白名单枚举值，绝不接收/打印任意原文字符串。
# ---------------------------------------------------------------------------
def _log(action: str, kind: str = "", attempt: int = -1) -> None:
    print(f"[llm_gateway] action={action} kind={kind} attempt={attempt}", flush=True)


# ---------------------------------------------------------------------------
# 标准库 .env.local 解析：# 注释 / KEY=VALUE / 引号剥离 / export 前缀。
# 只把键值放在内存字典里，不打印、不落盘任何值。
# ---------------------------------------------------------------------------
def _parse_dotenv(path: str) -> dict:
    out = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return out
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if val and val[0] in ("'", '"'):
            quote = val[0]
            end = val.find(quote, 1)
            val = val[1:end] if end != -1 else val[1:]
        else:
            idx = val.find(" #")           # 去行内注释（不误伤值内的 #）
            if idx != -1:
                val = val[:idx].rstrip()
        if key:
            out[key] = val
    return out


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def load_config() -> dict:
    """读取并返回契约 §2 的 LLM_* 配置（api_key 只在内存，绝不落盘/日志）。

    优先级：进程环境变量 > backend/demo/.env.local > 默认值。
    每次调用都重新读取，保证环境变量轮换与 MOCK 自愈即时生效。
    """
    file_vals = _parse_dotenv(_ENV_PATH)
    resolved = {}
    for key in _CONFIG_KEYS:
        if key in os.environ:                  # 存在即优先（含显式置空），绝不覆盖
            resolved[key] = os.environ[key]
        elif key in file_vals:
            resolved[key] = file_vals[key]
        else:
            resolved[key] = _DEFAULTS[key]

    mode = str(resolved["LLM_MODE"]).strip().lower()
    if mode not in ("auto", "live", "mock"):
        mode = "auto"

    base = str(resolved["LLM_BASE_URL"]).strip().rstrip("/") or _DEFAULT_BASE_URL
    timeout = max(_TIMEOUT_FLOOR_S, min(
        _TIMEOUT_CAP_S, _as_float(resolved["LLM_TIMEOUT_S"], 25.0)))
    max_tokens = max(1, min(
        _HARD_MAX_TOKENS, _as_int(resolved["LLM_MAX_TOKENS"], 800)))

    return {
        "LLM_PROVIDER": str(resolved["LLM_PROVIDER"]).strip() or "deepseek",
        "LLM_BASE_URL": base,
        "LLM_MODEL": str(resolved["LLM_MODEL"]).strip() or "deepseek-chat",
        "LLM_API_KEY": str(resolved["LLM_API_KEY"]).strip(),
        "LLM_TIMEOUT_S": timeout,
        "LLM_MAX_TOKENS": max_tokens,
        "LLM_MODE": mode,
    }


def _effective_key(cfg: dict) -> str:
    """返回可用密钥；空 / 占位值返回 ''。绝不打印。"""
    key = cfg.get("LLM_API_KEY", "") or ""
    if key.lower() in _KEY_PLACEHOLDERS or len(key) < 8:
        return ""
    return key


def fingerprint() -> str:
    """sha256(key)[:8]；无可用密钥返回 "none"。绝不回显明文。"""
    key = _effective_key(load_config())
    if not key:
        return "none"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------------------
# 三态断路器（threading.Lock 保护）
# 解除条件：① 成功调用 ② 半开探测成功 ③ 冷却窗口过期自动半开
#           ④ 被动健康探测（health() 推进 TTL） ⑤ 显式 reset_circuit()
# 禁止任何「一次失败 → 永久 503」的无时间戳锁死布尔量。
# ---------------------------------------------------------------------------
class _CircuitBreaker:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(self):
        self._lock = threading.Lock()
        self._state = self.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probes = 0

    def _advance(self) -> None:
        """已持锁：OPEN 且冷却窗口到期 → 自动转 HALF_OPEN（解除条件 ③/④）。"""
        if self._state == self.OPEN and \
                (time.monotonic() - self._opened_at) >= _CB_COOLDOWN_S:
            self._state = self.HALF_OPEN
            self._probes = 0

    def allow(self) -> bool:
        with self._lock:
            self._advance()
            if self._state == self.CLOSED:
                return True
            if self._state == self.HALF_OPEN:
                if self._probes < _CB_HALF_OPEN_PROBES:
                    self._probes += 1
                    return True
                return False
            return False                       # OPEN 且冷却未到

    def on_success(self) -> None:
        with self._lock:
            # 解除条件 ①②：任意一次真实成功（含半开探测）立即闭合、清零。
            self._state = self.CLOSED
            self._failures = 0
            self._opened_at = 0.0
            self._probes = 0

    def on_failure(self) -> None:
        """仅由可重试的暂时性失败调用；auth / bad_response 不计入熔断。"""
        with self._lock:
            if self._state == self.HALF_OPEN:
                # 探测失败：重新打开并重新计时，绝不留永久锁。
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                self._probes = 0
                return
            self._failures += 1
            if self._failures >= _CB_FAILURE_THRESHOLD:
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                self._probes = 0

    def reset(self) -> None:
        with self._lock:
            self._state = self.CLOSED
            self._failures = 0
            self._opened_at = 0.0
            self._probes = 0

    def state(self) -> str:
        """只读快照；顺带推进 TTL（被动健康探测，解除条件 ④）。"""
        with self._lock:
            self._advance()
            return self._state


_BREAKER = _CircuitBreaker()


def reset_circuit() -> None:
    """显式解除熔断（解除条件 ⑤），线程安全。"""
    _BREAKER.reset()


def health() -> dict:
    """只回脱敏字段（契约 §3.1 注释）：
    mode / provider / model / base_url_host / key_fp / circuit。

    其中敏感维度仅 key_fp（sha256 前 8 位）与 base_url_host（只回 host）。
    绝不含 key 明文、完整 base_url、prompt 原文或任何请求上下文。
    """
    cfg = load_config()
    try:
        host = urllib.parse.urlsplit(cfg["LLM_BASE_URL"]).hostname or ""
    except ValueError:
        host = ""
    return {
        "mode": cfg["LLM_MODE"],
        "provider": cfg["LLM_PROVIDER"],
        "model": cfg["LLM_MODEL"],
        "base_url_host": host,
        "key_fp": fingerprint(),
        "circuit": _BREAKER.state(),
    }


# ---------------------------------------------------------------------------
# 内部工具：护栏 / token 估算 / usage 兜底
# ---------------------------------------------------------------------------
def _estimate_tokens(text: str) -> int:
    """按字符保守估算（13 号 §5.2）：CJK 1 字 ≈ 1 token，其余 4 字符 ≈ 1 token。零依赖。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _prompt_text(messages: list) -> str:
    """仅在内存拼接用于 token 估算；绝不写进日志 / 异常 / health。"""
    parts = []
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif part.get("type") == "image_url":
                    # No provider usage: estimate text only, never tokenize encoded file bytes.
                    parts.append("[image]")
    return "\n".join(parts)


def _resolve_usage(usage_obj, prompt_text: str, completion_text: str) -> dict:
    """供应商 usage 缺失 / 非法时按文本长度估算兜底（用户硬约束 9）。"""
    u = usage_obj if isinstance(usage_obj, dict) else {}

    def _pick(name, fallback):
        try:
            n = int(u[name])
            return n if n >= 0 else fallback
        except (KeyError, TypeError, ValueError):
            return fallback

    pt = _pick("prompt_tokens", _estimate_tokens(prompt_text))
    ct = _pick("completion_tokens", _estimate_tokens(completion_text))
    tt = _pick("total_tokens", pt + ct)
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


def _clamp_max_tokens(max_tokens, cfg: dict) -> int:
    default = cfg["LLM_MAX_TOKENS"]          # 默认上限；load_config 已夹到 _HARD_MAX_TOKENS
    value = default if max_tokens is None else _as_int(max_tokens, default)
    return max(1, min(value, _HARD_MAX_TOKENS))


def _clamp_timeout(timeout_s, cfg: dict) -> float:
    value = cfg["LLM_TIMEOUT_S"] if timeout_s is None \
        else _as_float(timeout_s, cfg["LLM_TIMEOUT_S"])
    return max(_TIMEOUT_FLOOR_S, min(_TIMEOUT_CAP_S, value))


def _validate_messages(messages) -> None:
    if not isinstance(messages, list) or not messages:
        raise LLMError("bad_response", False, "messages 必须是非空 list")
    for item in messages:
        if not isinstance(item, dict) or "role" not in item or "content" not in item:
            raise LLMError("bad_response", False,
                           "messages 元素必须是含 role/content 的 dict")


# ---------------------------------------------------------------------------
# MOCK：确定性文本 + 按字符估算 usage，零密钥 / 零联网可跑全链路。
# ---------------------------------------------------------------------------
def _mock_result(messages: list, start: float) -> dict:
    prompt_text = _prompt_text(messages)
    text = (
        "【MOCK·本地模拟】真实 LLM 未启用或暂不可用，本回答由本地确定性逻辑生成，"
        f"不联网；仍按模拟 token 计量并计入用量流水。已接收 {len(messages)} 条消息。"
    )
    return {
        "ok": True,
        "text": text,
        "model_used": "mock-local",
        "usage": _resolve_usage(None, prompt_text, text),
        "mock": True,
        "latency_ms": int((time.monotonic() - start) * 1000),
    }


# ---------------------------------------------------------------------------
# 真实调用：OpenAI 兼容 /chat/completions
# ---------------------------------------------------------------------------
def _classify_http_error(code: int) -> LLMError:
    """只按状态码分类，固定脱敏文案；绝不拼接响应体 / 头 / URL / 底层异常。"""
    if code in (401, 403):
        return LLMError("auth", False, "LLM 鉴权失败（401/403），请核对密钥配置")
    if code == 429:
        return LLMError("quota", True, "LLM 配额/限流（429）")
    if code == 402:
        # 上游余额不足：属可用额度问题而非请求非法——按 quota（可重试/可降级），
        # auto 模式降级 MOCK 标 mock:true；此前误入 400-499 的 bad_response 分支
        # （禁降级禁重试），一次欠费即整网关持续 503。
        return LLMError("quota", True, "LLM 上游余额不足（402）")
    if code in (408, 504):
        return LLMError("timeout", True, "LLM 上游超时")
    if 500 <= code <= 599:
        return LLMError("network", True, "LLM 服务端暂时不可用（5xx）")
    if 400 <= code <= 499:
        return LLMError("bad_response", False, "LLM 请求被拒绝（参数或模型非法）")
    return LLMError("bad_response", False, "LLM 返回异常状态码")


def _parse_response(raw: bytes, status: int, messages: list,
                    cfg: dict, start: float) -> dict:
    if not (200 <= status < 300):
        raise _classify_http_error(status)
    try:
        data = json.loads(raw.decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise ValueError("content not str")
        model_used = str(data.get("model") or cfg["LLM_MODEL"])
        usage_obj = data.get("usage")
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise LLMError("bad_response", False, "LLM 响应结构非法")
    return {
        "ok": True,
        "text": text,
        "model_used": model_used,
        "usage": _resolve_usage(usage_obj, _prompt_text(messages), text),
        "mock": False,
        "latency_ms": int((time.monotonic() - start) * 1000),
    }


# ---------------------------------------------------------------------------
# Gemini 原生 generateContent 适配（v1beta）
# 与 OpenAI 兼容分支并存；provider=gemini/google 时走本分支，绝不新增 LLM_* 键。
# ---------------------------------------------------------------------------
def _is_gemini(cfg: dict) -> bool:
    return str(cfg.get("LLM_PROVIDER", "")).strip().lower() in {
        "gemini", "google", "google-gemini",
    }


def _gemini_endpoint(cfg: dict) -> str:
    base = str(cfg["LLM_BASE_URL"]).rstrip("/")
    model = urllib.parse.quote(str(cfg["LLM_MODEL"]), safe="")
    if base.endswith(":generateContent") or "/models/" in base:
        return base
    if base.endswith("/v1beta"):
        root = base
    elif base.endswith("/v1"):
        root = base[:-3] + "/v1beta"
    else:
        root = base + "/v1beta"
    return root + "/models/" + model + ":generateContent"


def _split_data_url(value) -> tuple[str, str] | None:
    if not isinstance(value, str) or not value.startswith("data:"):
        return None
    head, sep, data = value.partition(",")
    if not sep:
        return None
    mime = head[5:].split(";", 1)[0] or "application/octet-stream"
    return mime, data


def _gemini_part(part) -> dict | None:
    if not isinstance(part, dict):
        return None
    kind = str(part.get("type") or "")
    if kind == "text":
        text = part.get("text")
        return {"text": str(text)} if isinstance(text, str) else None
    if kind == "image_url":
        ref = part.get("image_url")
        url = ref.get("url") if isinstance(ref, dict) else ref
        decoded = _split_data_url(url)
        if decoded:
            return {"inline_data": {
                "mime_type": decoded[0] or "image/jpeg",
                "data": decoded[1],
            }}
        if isinstance(url, str) and url:
            return {"file_data": {"file_uri": url}}
    if kind in ("input_file", "file"):
        ref = part.get("input_file") or part.get("file") or {}
        if isinstance(ref, dict):
            url = ref.get("file_data") or ref.get("data") or ref.get("url")
            mime = ref.get("mime_type") or ref.get("mimeType")
            decoded = _split_data_url(url)
            if decoded:
                return {"inline_data": {
                    "mime_type": mime or decoded[0],
                    "data": decoded[1],
                }}
            if isinstance(url, str) and url:
                return {"file_data": {"file_uri": url, "mime_type": mime} if mime
                        else {"file_uri": url}}
    return None


def _gemini_contents(messages: list) -> tuple[list[str], list[dict]]:
    instructions: list[str] = []
    contents: list[dict] = []
    for item in messages:
        role = str(item.get("role") or "user")
        content = item.get("content", "")
        parts: list[dict] = []
        if isinstance(content, str):
            if content:
                parts.append({"text": content})
        elif isinstance(content, list):
            for raw in content:
                part = _gemini_part(raw)
                if part:
                    parts.append(part)
        if role == "system":
            instructions.extend(
                p["text"] for p in parts if isinstance(p.get("text"), str)
            )
            continue
        if not parts:
            continue
        gem_role = "model" if role == "assistant" else "user"
        if contents and contents[-1]["role"] == gem_role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": gem_role, "parts": parts})
    if not contents:
        contents = [{"role": "user", "parts": [{"text": ""}]}]
    return instructions, contents


def _gemini_generation(cfg: dict, eff_max: int) -> dict:
    model = str(cfg["LLM_MODEL"]).lower()
    budget = 0
    if "pro" in model:
        budget = 24576
    elif "gemini-4" in model:
        budget = 8192
    output = max(eff_max + budget, budget + 1024) if budget else eff_max
    generation = {"maxOutputTokens": output}
    if budget:
        generation["thinkingConfig"] = {"thinkingBudget": budget}
    return generation


def _gemini_body(messages: list, cfg: dict, eff_max: int) -> dict:
    instructions, contents = _gemini_contents(messages)
    body = {
        "contents": contents,
        "generationConfig": _gemini_generation(cfg, eff_max),
    }
    if instructions:
        body["systemInstruction"] = {"parts": [{"text": "\n".join(instructions)}]}
    return body


def _parse_gemini_response(raw: bytes, status: int, messages: list,
                           cfg: dict, start: float) -> dict:
    if not (200 <= status < 300):
        raise _classify_http_error(status)
    try:
        data = json.loads(raw.decode("utf-8"))
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(
            p.get("text", "") for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
        if not text:
            raise ValueError("no visible text")
        model_used = str(data.get("modelVersion") or cfg["LLM_MODEL"])
        usage = data.get("usageMetadata") or {}
        usage_obj = {
            "prompt_tokens": usage.get("promptTokenCount"),
            "completion_tokens": usage.get("candidatesTokenCount"),
            "total_tokens": usage.get("totalTokenCount"),
        }
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise LLMError("bad_response", False, "LLM 响应结构非法")
    return {
        "ok": True,
        "text": text,
        "model_used": model_used,
        "usage": _resolve_usage(usage_obj, _prompt_text(messages), text),
        "mock": False,
        "latency_ms": int((time.monotonic() - start) * 1000),
    }


def _http_post(url: str, headers: dict, body_bytes: bytes,
               timeout_s: float) -> tuple[bytes, int]:
    """单次 HTTP POST；把底层异常统一转成脱敏 LLMError。"""
    try:
        req = urllib.request.Request(url, data=body_bytes, method="POST",
                                     headers=headers)
        # 显式空代理表：禁用系统 / 环境变量代理，本机系统代理会干扰直连。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read()
            status = getattr(resp, "status", None) or resp.getcode()
    except urllib.error.HTTPError as exc:
        # 只用状态码；绝不读取 exc 的 body / headers / url / reason 原文。
        raise _classify_http_error(exc.code)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise LLMError("timeout", True, "LLM 请求超时")
        raise LLMError("network", True, "LLM 网络连接失败")
    except (socket.timeout, TimeoutError):
        raise LLMError("timeout", True, "LLM 请求超时")
    except OSError:
        raise LLMError("network", True, "LLM 网络 I/O 失败")
    except Exception:
        raise LLMError("network", True, "LLM 请求异常终止")
    return raw, status


def _one_attempt(url: str, headers: dict, body_bytes: bytes,
                 timeout_s: float, messages: list, cfg: dict, start: float) -> dict:
    """OpenAI 兼容协议单次尝试。"""
    raw, status = _http_post(url, headers, body_bytes, timeout_s)
    return _parse_response(raw, status, messages, cfg, start)


def _backoff(attempt: int) -> float:
    """指数退避 + full jitter，上限 _BACKOFF_CAP_S。"""
    ceiling = min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * (2 ** attempt))
    return random.uniform(0.0, ceiling)


def _call_gemini_live(messages: list, cfg: dict, eff_max: int,
                      eff_timeout: float, start: float) -> dict:
    """Gemini 原生 generateContent 调用；重试/熔断语义与 OpenAI 分支一致。"""
    key = _effective_key(cfg)
    url = _gemini_endpoint(cfg)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": key,
    }
    try:
        body_bytes = json.dumps(_gemini_body(messages, cfg, eff_max),
                                ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raise LLMError("bad_response", False, "messages 无法序列化")

    last_error = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            raw, status = _http_post(url, headers, body_bytes, eff_timeout)
            result = _parse_gemini_response(raw, status, messages, cfg, start)
            _BREAKER.on_success()
            return result
        except LLMError as exc:
            if exc.retryable:
                _BREAKER.on_failure()
            last_error = exc
            if not exc.retryable or attempt == _MAX_RETRIES:
                raise
            _log("retry", exc.kind, attempt)
            time.sleep(_backoff(attempt))
    if last_error is not None:
        raise last_error
    raise LLMError("network", True, "LLM 调用失败")


def _call_live(messages: list, cfg: dict, eff_max: int,
               eff_timeout: float, start: float) -> dict:
    """真实调用 + 指数退避重试（最多 2 次）+ 断路器计数。失败抛脱敏 LLMError。"""
    if not _BREAKER.allow():
        # 冷却未到：不联网。retryable=True 表示「可自愈」，TTL 到期自动半开。
        raise LLMError("disabled", True, "LLM 网关暂时熔断，冷却后可自动恢复")

    if _is_gemini(cfg):
        return _call_gemini_live(messages, cfg, eff_max, eff_timeout, start)

    key = _effective_key(cfg)
    # base_url 已含 /v1，只拼 /chat/completions，绝不重复拼 /v1。
    url = cfg["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,        # 只在内存 header
    }
    try:
        body_bytes = json.dumps({
            "model": cfg["LLM_MODEL"],
            "messages": messages,
            "max_tokens": eff_max,
            "stream": False,
        }, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raise LLMError("bad_response", False, "messages 无法序列化")

    last_error = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            result = _one_attempt(url, headers, body_bytes, eff_timeout,
                                  messages, cfg, start)
            _BREAKER.on_success()
            return result
        except LLMError as exc:
            if exc.retryable:
                _BREAKER.on_failure()
            last_error = exc
            if not exc.retryable or attempt == _MAX_RETRIES:
                raise
            _log("retry", exc.kind, attempt)
            time.sleep(_backoff(attempt))
    if last_error is not None:
        raise last_error
    raise LLMError("network", True, "LLM 调用失败")


# ---------------------------------------------------------------------------
# 公开入口 chat()（契约 §3.1 精确 dict / 失败 raise LLMError）
# ---------------------------------------------------------------------------
def chat(messages: list[dict], *, max_tokens=None, timeout_s=None) -> dict:
    """成功 → {"ok":True,"text":...,"model_used":...,"usage":{...},
               "mock":bool,"latency_ms":int}；失败 → raise LLMError。

    - mock：强制本地模拟，不联网。
    - live：缺 key 直接 fail-fast；任何失败抛 LLMError，不静默降级。
    - auto：有 key 走 live，失败按 kind 判断降级 MOCK（标 mock:true、可自愈）；
            无 key 直接降级 MOCK。
    """
    start = time.monotonic()
    cfg = load_config()
    _validate_messages(messages)
    eff_max = _clamp_max_tokens(max_tokens, cfg)
    eff_timeout = _clamp_timeout(timeout_s, cfg)
    mode = cfg["LLM_MODE"]

    if mode == "mock":
        return _mock_result(messages, start)

    has_key = bool(_effective_key(cfg))

    if mode == "live":
        if not has_key:
            raise LLMError("auth", False, "live 模式缺少 LLM_API_KEY（fail-fast）")
        return _call_live(messages, cfg, eff_max, eff_timeout, start)

    # ---- auto ----
    if not has_key:
        return _mock_result(messages, start)      # 无密钥：非静默降级，标 mock:true
    try:
        return _call_live(messages, cfg, eff_max, eff_timeout, start)
    except LLMError as exc:
        if exc.kind in _FALLBACK_KINDS:
            _log("degrade", exc.kind)             # 脱敏日志：仅枚举值
            return _mock_result(messages, start)   # 可自愈：下次请求仍会探测 live
        raise                                     # auth / bad_response 禁止降级
