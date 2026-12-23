"""标准 OpenAI 兼容 LLM 客户端与 JSON 提取。

配置优先级（高 → 低）：
1. Web 设置页本地覆盖：web/.model_cfg.json（已在 .gitignore）
2. 环境变量或项目根目录 .env 文件：
   - OPENAI_BASE_URL（兼容 AI_BASE_URL，默认 https://api.openai.com/v1）
   - OPENAI_MODEL（兼容 AI_MODEL，默认 gpt-4o-mini）
   - OPENAI_API_KEY（兼容 AI_API_KEY）
   - OPENAI_REASONING_EFFORT（可选：low / medium / high，留空则不发送该字段）

所有请求直连用户配置的 OpenAI 兼容 `/chat/completions` 接口，无隐藏路由或内置凭据。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
import httpx

from . import budget

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = ROOT / ".env"
_CFG_FILE = ROOT / "web" / ".model_cfg.json"

DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

# 运行时覆盖（来自设置页），空串表示回退到环境变量或默认值。
OVERRIDE_BASE: str = ""
OVERRIDE_MODEL: str = ""
OVERRIDE_KEY: str = ""
OVERRIDE_REASONING: str = ""
OVERRIDE_MAX_TOKENS: int = 0

# 实盘流式钩子：设为 callable(piece:str, kind:str) 时，chat_stream() 边收边推。
# kind: "reasoning"(思考) / "content"(正文)。回测时为 None（走非流式）。
STREAM_SINK = None

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504, 524}


def _load_dotenv(path: Path = _ENV_FILE) -> None:
    """轻量读取根目录 .env（不覆盖进程已有的环境变量）。"""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ[key] = val


def normalize_base_url(base: str) -> str:
    """规范化 API Base URL：去除首尾空格、末尾斜杠和误贴的 /chat/completions。"""
    url = (base or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[:-len("/chat/completions")].rstrip("/")
    return url


def _env_base() -> str:
    raw = os.environ.get("OPENAI_BASE_URL") or os.environ.get("AI_BASE_URL") or DEFAULT_BASE
    return normalize_base_url(raw) or DEFAULT_BASE


def _env_model() -> str:
    return (os.environ.get("OPENAI_MODEL") or os.environ.get("AI_MODEL") or DEFAULT_MODEL).strip()


def _env_key() -> str:
    return (os.environ.get("OPENAI_API_KEY") or os.environ.get("AI_API_KEY") or "").strip()


def _env_reasoning_effort() -> str:
    return os.environ.get("OPENAI_REASONING_EFFORT", "").strip()


def _load_overrides() -> None:
    """启动时从本地文件载入用户填的 base/model/key/reasoning/max_tokens。"""
    global OVERRIDE_BASE, OVERRIDE_MODEL, OVERRIDE_KEY, OVERRIDE_REASONING, OVERRIDE_MAX_TOKENS
    try:
        d = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            return
        OVERRIDE_BASE = normalize_base_url(d.get("base") or "")
        OVERRIDE_MODEL = (d.get("model") or "").strip()
        OVERRIDE_KEY = (d.get("key") or "").strip()
        OVERRIDE_REASONING = (d.get("reasoning_effort") or "").strip()
        try:
            OVERRIDE_MAX_TOKENS = max(0, int(d.get("max_tokens") or 0))
        except (TypeError, ValueError):
            OVERRIDE_MAX_TOKENS = 0
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass


def set_overrides(base: str | None = None, model: str | None = None,
                  key: str | None = None, *,
                  reasoning_effort: str | None = None,
                  max_tokens: int | None = None) -> None:
    """更新并持久化模型覆盖配置。

    安全规则：当切换到一个不同的 API Base URL 且本次未同时提供新 Key 时，
    清空已保存的本地 Key，防止把旧服务商的密钥误发给新接口。
    """
    global OVERRIDE_BASE, OVERRIDE_MODEL, OVERRIDE_KEY, OVERRIDE_REASONING, OVERRIDE_MAX_TOKENS
    previous_base = _base()
    if base is not None:
        OVERRIDE_BASE = normalize_base_url(base)
        if _base() != previous_base and not (key and key.strip()):
            OVERRIDE_KEY = ""
    if model is not None:
        OVERRIDE_MODEL = model.strip()
    if key is not None and key.strip():  # 留空 = 保持现有 key
        OVERRIDE_KEY = key.strip()
    if reasoning_effort is not None:
        OVERRIDE_REASONING = reasoning_effort.strip().lower()
    if max_tokens is not None:
        try:
            OVERRIDE_MAX_TOKENS = max(0, int(max_tokens))
        except (TypeError, ValueError):
            OVERRIDE_MAX_TOKENS = 0
    _CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CFG_FILE.with_suffix(".json.tmp")
    payload = {
        "base": OVERRIDE_BASE,
        "model": OVERRIDE_MODEL,
        "key": OVERRIDE_KEY,
        "reasoning_effort": OVERRIDE_REASONING,
        "max_tokens": OVERRIDE_MAX_TOKENS,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _CFG_FILE)


def _mask(k: str) -> str:
    """脱敏回显：sk-abcd...wxyz -> sk-****wxyz。"""
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return k[:3] + "****" + k[-4:]


def _base() -> str:
    return OVERRIDE_BASE or _env_base()


def _model() -> str:
    return OVERRIDE_MODEL or _env_model()


def _resolve_key(base: str) -> str:
    if OVERRIDE_KEY:
        return OVERRIDE_KEY
    # 环境变量 Key 仅在未切换到其他自定义地址（或地址与环境变量一致）时使用
    if not OVERRIDE_BASE or normalize_base_url(base) == _env_base():
        return _env_key()
    return ""


def _key(base: str) -> str:
    value = _resolve_key(base)
    if not value:
        raise RuntimeError(
            "未配置 API Key：请在设置页填写 API Key，或在 .env / 环境变量中设置 OPENAI_API_KEY"
        )
    return value


def model_config() -> dict:
    """返回当前生效的模型配置（脱敏，供设置页展示）。"""
    base = _base()
    key = _resolve_key(base)
    effort = OVERRIDE_REASONING or _env_reasoning_effort()
    return {
        "base": base,
        "model": _model(),
        "key_mask": _mask(key),
        "has_key": bool(key),
        "is_custom": bool(OVERRIDE_BASE or OVERRIDE_MODEL or OVERRIDE_KEY),
        "env_configured": bool(_env_key()),
        "reasoning_effort": effort,
        "max_tokens": OVERRIDE_MAX_TOKENS,
    }


def _build_headers(base: str) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    key = _key(base)
    if key:
        headers["authorization"] = f"Bearer {key}"
    return headers


def _build_payload(system: str, user: str, *, max_tokens: int | None,
                   temperature: float, reasoning_effort: str | None,
                   stream: bool) -> dict:
    payload: dict = {
        "model": _model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
    }
    effective_max = max_tokens if max_tokens is not None else (OVERRIDE_MAX_TOKENS or None)
    if effective_max is not None:
        payload["max_tokens"] = effective_max
    effort = reasoning_effort if reasoning_effort is not None else (OVERRIDE_REASONING or _env_reasoning_effort())
    if effort:
        low_eff = effort.lower()
        if low_eff in ("off", "disabled"):
            payload["thinking"] = {"type": "disabled"}
        elif low_eff != "none":
            payload["reasoning_effort"] = low_eff
    if stream:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    return payload


def _parse_chat_response(data: dict) -> tuple[str, dict, str | None, int]:
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("模型响应缺少 choices 字段")
    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    return content, data.get("usage") or {}, choice.get("finish_reason"), len(reasoning)


def chat(system: str, user: str, max_tokens: int | None = 2048,
         temperature: float = 0.7, reasoning_effort: str | None = None,
         retries: int = 3, *, diagnostics: dict | None = None,
         candidate_parser=None) -> tuple[str, dict]:
    """非流式调用 OpenAI 兼容 /chat/completions，返回 (正文文本, usage)。"""
    _ = candidate_parser  # 保留参数签名兼容上层调用
    budget.check_budget()
    base = _base()
    headers = _build_headers(base)
    payload = _build_payload(
        system, user,
        max_tokens=max_tokens,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        stream=False,
    )
    last = None
    for attempt in range(max(1, retries)):
        try:
            r = httpx.post(f"{base}/chat/completions", headers=headers,
                           json=payload, timeout=120)
            if r.status_code == 200:
                content, usage, finish, reasoning_chars = _parse_chat_response(r.json())
                budget.record_usage(usage)
                if diagnostics is not None:
                    diagnostics.update(
                        finish_reason=finish,
                        termination="response",
                        reasoning_chars=reasoning_chars,
                        content_chars=len(content),
                    )
                return content, usage
            last = f"HTTP {r.status_code}: {r.text[:240]}"
            # 部分兼容端点不支持 reasoning_effort / thinking，400 时自动去掉重发一次
            if r.status_code == 400 and ("reasoning_effort" in payload or "thinking" in payload):
                payload = dict(payload)
                payload.pop("reasoning_effort", None)
                payload.pop("thinking", None)
                continue
            if r.status_code in _RETRYABLE_STATUS:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(last)
        except httpx.RequestError as e:
            last = f"网络错误: {e}"
            if attempt + 1 < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"调用失败（重试{retries}次）: {last}")


def _stream_once(base: str, headers: dict, payload: dict, sink,
                 diag: dict) -> tuple[str, dict]:
    content: list[str] = []
    usage: dict = {}
    diag.update(finish_reason=None, reasoning_chars=0, content_chars=0,
                termination="error")
    with httpx.stream("POST", f"{base}/chat/completions", headers=headers,
                      json=payload, timeout=180) as r:
        if r.status_code != 200:
            body = r.read()[:240].decode("utf-8", errors="replace")
            raise _StreamHTTPError(r.status_code, f"HTTP {r.status_code}: {body}")
        for line in r.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                diag["termination"] = "done"
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get("usage"):
                usage = chunk["usage"]
            for ch in chunk.get("choices") or []:
                if ch.get("finish_reason") is not None:
                    diag["finish_reason"] = ch["finish_reason"]
                delta = ch.get("delta") or {}
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if rc:
                    diag["reasoning_chars"] += len(rc)
                    if sink:
                        sink(rc, "reasoning")
                c = delta.get("content")
                if c:
                    diag["content_chars"] += len(c)
                    content.append(c)
                    if sink:
                        sink(c, "content")
        else:
            diag["termination"] = "eof"
    return "".join(content), usage


class _StreamHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def chat_stream(system: str, user: str, max_tokens: int | None = 2048,
                temperature: float = 0.3, reasoning_effort: str | None = None,
                on_piece=None, retries: int = 2, *,
                diagnostics: dict | None = None,
                candidate_parser=None) -> tuple[str, dict]:
    """流式调用 OpenAI 兼容 /chat/completions，返回 (正文文本, usage)。"""
    _ = candidate_parser
    budget.check_budget()
    sink = on_piece or STREAM_SINK
    base = _base()
    headers = _build_headers(base)
    payload = _build_payload(
        system, user,
        max_tokens=max_tokens,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        stream=True,
    )
    diag = diagnostics if diagnostics is not None else {}
    last = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            text, usage = _stream_once(base, headers, payload, sink, diag)
            budget.record_usage(usage)
            return text, usage
        except _StreamHTTPError as exc:
            last = str(exc)
            # 某些兼容代理或本地服务（如部分 Ollama/vLLM 网关）不接受 stream_options / reasoning_effort / thinking
            if exc.status_code == 400 and (
                "stream_options" in payload or "reasoning_effort" in payload or "thinking" in payload
            ):
                payload = dict(payload)
                payload.pop("stream_options", None)
                payload.pop("reasoning_effort", None)
                payload.pop("thinking", None)
                continue
            if exc.status_code in _RETRYABLE_STATUS and attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(last) from None
        except httpx.RequestError as exc:
            last = f"网络错误: {exc}"
            if attempt + 1 < attempts and diag.get("content_chars", 0) == 0:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(last) from None
    raise RuntimeError(f"流式调用失败: {last}")


def test_connection() -> dict:
    """发送一条极短测试请求，验证当前 API URL / 模型名 / API Key 是否可用。"""
    started = time.monotonic()
    try:
        txt, usage = chat(
            "You are a connectivity check assistant.",
            'Reply with strict JSON only: {"ok": true}',
            max_tokens=32,
            temperature=0.0,
            retries=1,
        )
        ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": True,
            "base": _base(),
            "model": _model(),
            "latency_ms": ms,
            "reply": txt.strip()[:120],
            "usage": usage,
        }
    except Exception as exc:
        ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "base": _base(),
            "model": _model(),
            "latency_ms": ms,
            "error": str(exc)[:300],
        }


def extract_json(text: str) -> dict:
    """从可能混有思考或 Markdown 代码块的正文里截第一个 { 到最后一个 }，解析为 dict。
    容忍末尾被 max_tokens 截断：尝试补齐引号/括号再解析。"""
    if not text:
        raise ValueError("模型返回空内容")
    s = text.find("{")
    if s == -1:
        raise ValueError(f"输出里找不到 JSON:\n{text[:300]}")
    e = text.rfind("}")
    frag = text[s:e + 1] if e > s else text[s:]
    frag = frag.replace("```json", "").replace("```", "")
    for candidate in (frag, _repair(frag)):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    raise ValueError(f"JSON 解析失败:\n{text[:300]}")


def _repair(frag: str) -> str:
    """对被截断的 JSON 做最小修补：闭合未结束的字符串和花括号。"""
    f = frag.rstrip().rstrip(",")
    if f.count('"') % 2 == 1:
        f += '"'
    opens = f.count("{") - f.count("}")
    if opens > 0:
        f += "}" * opens
    return f


_load_dotenv()
_load_overrides()


if __name__ == "__main__":
    print(json.dumps(test_connection(), ensure_ascii=False, indent=2))
