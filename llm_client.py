"""Zero-dependency HTTP LLM client (Gemini 3.5 Flash-Lite primary) with LRU cache, header auth, and safe pacing."""
from __future__ import annotations

import collections
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_CACHE_LOCK = threading.RLock()
_RESPONSE_CACHE: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
_MAX_CACHE_ENTRIES = 2000
_MAX_RESPONSE_BYTES = 262_144  # 256 KB cap on upstream LLM response bodies
_MAX_PROMPT_CHARS = 32_000

_STATS_LOCK = threading.Lock()
_STATS: dict[str, Any] = {
    "calls": 0,
    "cache_hits": 0,
    "successes": 0,
    "failures": 0,
    "last_error_code": None,
}

_RATE_LOCK = threading.Lock()
_NEXT_ALLOWED_TS = 0.0

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_OPENAI_COMPAT_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
}
_DEFAULT_MODELS = {
    "gemini": "gemini-3.5-flash-lite",
    "openai": "gpt-4o-mini",
    "groq": "llama-3.3-70b-versatile",
    "deepseek": "deepseek-chat",
}


def _safe_float_env(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(lo, min(val, hi))


def get_llm_config() -> dict[str, Any]:
    use_llm = os.getenv("USE_LLM", "true").strip().lower() not in {"0", "false", "no", "off"}
    provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    if provider == "gemini":
        api_key = (
            os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
            or os.getenv("LLM_API_KEY", "").strip()
        )
    elif provider == "openai":
        api_key = os.getenv("OPENAI_API_KEY", "").strip() or os.getenv("LLM_API_KEY", "").strip()
    elif provider == "groq":
        api_key = os.getenv("GROQ_API_KEY", "").strip() or os.getenv("LLM_API_KEY", "").strip()
    elif provider == "deepseek":
        api_key = os.getenv("DEEPSEEK_API_KEY", "").strip() or os.getenv("LLM_API_KEY", "").strip()
    else:
        api_key = ""

    raw_model = os.getenv("LLM_MODEL", "").strip()
    if raw_model and not _MODEL_NAME_RE.match(raw_model):
        raw_model = ""
    model = raw_model or _DEFAULT_MODELS.get(provider, "")
    thinking_level = os.getenv("GEMINI_THINKING_LEVEL", "MINIMAL").strip().upper()
    if thinking_level not in {"MINIMAL", "LOW", "MEDIUM", "HIGH"}:
        thinking_level = "MINIMAL"

    return {
        "enabled": bool(use_llm and api_key and provider in _DEFAULT_MODELS and model),
        "provider": provider,
        "api_key": api_key,
        "model": model,
        "thinking_level": thinking_level,
        "timeout": _safe_float_env("LLM_TIMEOUT_SECONDS", 8.0, 2.0, 12.0),
        "min_gap": _safe_float_env("LLM_MIN_GAP_SECONDS", 0.05, 0.02, 2.0),
    }


def get_llm_stats() -> dict[str, Any]:
    with _STATS_LOCK:
        return dict(_STATS)


def _record_stat(key: str, error_code: str | None = None) -> None:
    with _STATS_LOCK:
        _STATS[key] = _STATS.get(key, 0) + 1
        if error_code is not None:
            _STATS["last_error_code"] = error_code[:64]


def _log_warn(msg: str) -> None:
    if os.getenv("LLM_QUIET", "false").strip().lower() not in {"1", "true", "yes"}:
        print(f"[llm_client] {msg}", file=sys.stderr, flush=True)


def _pace_request(min_gap: float, deadline: float) -> bool:
    """Reserve the next request slot under lock, then sleep outside the lock."""
    global _NEXT_ALLOWED_TS
    if min_gap <= 0:
        return deadline - time.monotonic() > 0.6
    with _RATE_LOCK:
        now = time.monotonic()
        scheduled = max(now, _NEXT_ALLOWED_TS)
        if deadline - scheduled <= 0.6:
            return False
        _NEXT_ALLOWED_TS = scheduled + min_gap
        wait = scheduled - now
    if wait > 0:
        time.sleep(wait)
    return deadline - time.monotonic() > 0.6


def _extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch == "{":
            try:
                parsed, _ = decoder.raw_decode(cleaned, idx)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _read_bounded(resp: Any, limit: int = _MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response_too_large")
    return data


def _build_gemini_generation_config(
    model_name: str,
    use_thinking_config: bool = True,
    max_output_tokens: int = 2048,
    thinking_level: str = "MINIMAL",
) -> dict[str, Any]:
    low = model_name.lower()
    cfg: dict[str, Any] = {
        "maxOutputTokens": max_output_tokens,
        "responseMimeType": "application/json",
    }
    if "gemini-3" in low:
        if use_thinking_config:
            level = thinking_level if thinking_level in {"MINIMAL", "LOW", "MEDIUM", "HIGH"} else "MINIMAL"
            cfg["thinkingConfig"] = {"thinkingLevel": level}
    else:
        cfg["temperature"] = 0.0
        if use_thinking_config and "gemini-2.5" in low:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


def _call_gemini(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
    min_gap: float,
    max_output_tokens: int = 2048,
    thinking_level: str = "MINIMAL",
) -> str:
    models_to_try = [model]
    if model == "gemini-3.5-flash-lite":
        models_to_try.append("gemini-2.5-flash")
    elif model == "gemini-2.5-flash":
        models_to_try.append("gemini-3.5-flash-lite")

    deadline = time.monotonic() + timeout
    last_err_code: str | None = None

    for candidate_model in models_to_try:
        if not _MODEL_NAME_RE.match(candidate_model):
            continue
        encoded_model = urllib.parse.quote(candidate_model, safe="")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{encoded_model}:generateContent"
        use_thinking = True
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0.8:
                break
            gen_cfg = _build_gemini_generation_config(
                candidate_model,
                use_thinking_config=use_thinking,
                max_output_tokens=max_output_tokens,
                thinking_level=thinking_level,
            )
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if not _pace_request(min_gap, deadline):
                break
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                req_timeout = max(0.8, min(deadline - time.monotonic(), timeout))
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    data = json.loads(_read_bounded(resp).decode("utf-8"))
                if not isinstance(data, dict):
                    break
                candidates = data.get("candidates")
                if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
                    _log_warn(f"{candidate_model} returned no candidates")
                    break
                content = candidates[0].get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if not isinstance(parts, list):
                    break
                text = "".join(
                    str(p.get("text", ""))
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought")
                )
                if text.strip():
                    return text
                finish_reason = candidates[0].get("finishReason")
                _log_warn(f"{candidate_model} returned empty text (finishReason={finish_reason})")
                break
            except urllib.error.HTTPError as exc:
                last_err_code = f"HTTP_{exc.code}"
                retry_after_raw = exc.headers.get("Retry-After") if exc.headers else None
                exc.close()
                if exc.code == 400 and use_thinking and "thinkingConfig" in gen_cfg:
                    use_thinking = False
                    _log_warn(f"{candidate_model} rejected thinkingConfig (HTTP 400); retrying without it")
                    continue
                if exc.code == 429:
                    _log_warn(f"{candidate_model} rate limited (HTTP 429) attempt={attempt + 1}")
                    retry_after = 1.0 * (attempt + 1)
                    if retry_after_raw:
                        try:
                            retry_after = float(retry_after_raw)
                        except ValueError:
                            pass
                    sleep_s = min(retry_after, max(0.0, deadline - time.monotonic() - 1.2))
                    if attempt == 0 and sleep_s >= 0.35:
                        time.sleep(sleep_s)
                        continue
                    raise RuntimeError(last_err_code)
                if exc.code in {400, 404}:
                    _log_warn(f"{candidate_model} HTTP {exc.code}; trying fallback model if available")
                    break
                _log_warn(f"{candidate_model} HTTP {exc.code}")
                break
            except Exception as exc:
                last_err_code = type(exc).__name__
                _log_warn(f"{candidate_model} error: {last_err_code}")
                break
    if last_err_code:
        raise RuntimeError(last_err_code)
    return ""


def _call_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float,
    min_gap: float,
    max_output_tokens: int = 1200,
) -> str:
    deadline = time.monotonic() + timeout
    if not _pace_request(min_gap, deadline):
        raise TimeoutError("pacing_budget_exhausted")
    payload = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": min(max_output_tokens, 1600),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    req_timeout = max(0.8, min(deadline - time.monotonic(), timeout))
    try:
        with urllib.request.urlopen(req, timeout=req_timeout) as resp:
            data = json.loads(_read_bounded(resp).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise RuntimeError(f"HTTP_{code}")
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    if choices[0].get("finish_reason") == "length":
        _log_warn(f"{model} truncated response (finish_reason=length)")
    message = choices[0].get("message")
    return str(message.get("content") or "") if isinstance(message, dict) else ""


def generate_json(
    system_prompt: str,
    user_prompt: str,
    timeout: float | None = None,
    max_output_tokens: int = 2048,
) -> dict[str, Any] | None:
    """Call configured LLM deterministically and return parsed JSON dict or None on failure."""
    cfg = get_llm_config()
    if not cfg["enabled"]:
        return None
    if len(system_prompt) + len(user_prompt) > _MAX_PROMPT_CHARS:
        _record_stat("failures", "prompt_too_large")
        _log_warn("Prompt exceeded max allowed size; falling back deterministically")
        return None

    cache_material = json.dumps(
        [cfg["provider"], cfg["model"], cfg["thinking_level"], max_output_tokens, system_prompt, user_prompt],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    cache_key = hashlib.sha256(cache_material.encode("utf-8")).hexdigest()
    with _CACHE_LOCK:
        cached = _RESPONSE_CACHE.get(cache_key)
        if cached is not None:
            _RESPONSE_CACHE.move_to_end(cache_key)
            _record_stat("cache_hits")
            return copy.deepcopy(cached)

    eff_timeout = timeout if timeout is not None else cfg["timeout"]
    _record_stat("calls")
    try:
        provider = cfg["provider"]
        if provider == "gemini":
            raw = _call_gemini(
                cfg["api_key"], cfg["model"], system_prompt, user_prompt,
                eff_timeout, cfg["min_gap"], max_output_tokens=max_output_tokens,
                thinking_level=cfg["thinking_level"],
            )
        elif provider in _OPENAI_COMPAT_URLS:
            raw = _call_openai_compat(
                _OPENAI_COMPAT_URLS[provider], cfg["api_key"], cfg["model"],
                system_prompt, user_prompt, eff_timeout, cfg["min_gap"],
                max_output_tokens=max_output_tokens,
            )
        else:
            _record_stat("failures", "unsupported_provider")
            return None
    except Exception as exc:
        err_code = str(exc) if isinstance(exc, RuntimeError) and str(exc).startswith("HTTP_") else type(exc).__name__
        _record_stat("failures", err_code)
        return None

    parsed = _extract_json_object(raw)
    if parsed is not None:
        _record_stat("successes")
        with _CACHE_LOCK:
            _RESPONSE_CACHE[cache_key] = copy.deepcopy(parsed)
            _RESPONSE_CACHE.move_to_end(cache_key)
            while len(_RESPONSE_CACHE) > _MAX_CACHE_ENTRIES:
                _RESPONSE_CACHE.popitem(last=False)
        return parsed
    _record_stat("failures", "invalid_json_output")
    _log_warn("Model returned non-JSON or empty output")
    return None


def clear_cache() -> None:
    with _CACHE_LOCK:
        _RESPONSE_CACHE.clear()
    with _STATS_LOCK:
        _STATS.update({"calls": 0, "cache_hits": 0, "successes": 0, "failures": 0, "last_error_code": None})
