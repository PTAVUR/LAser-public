"""把各家网关的 usage 归一成 LAser 的字段（2026-12-05）。

OpenAI 兼容网关并不都按同一套字段返回：

- OpenAI：`prompt_tokens` / `completion_tokens` / `prompt_tokens_details.cached_tokens`
- Anthropic：`input_tokens` / `output_tokens` / `cache_read_input_tokens`
- DeepSeek：`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`
- 有的网关把数字写成字符串，或把 usage 再套一层 `usage` / `token_usage`
- 有的只给 `total_tokens` 或只给缓存命中率

这里做一次宽松归一：不认识就返回 0，绝不因为 usage 形状奇怪让一次调用失败。
"""
from __future__ import annotations

import json
import re
from typing import Any

_INPUT = {
    "prompttokens", "inputtokens", "prompt", "input",
    "requesttokens", "inputtokencount", "prompttokencount",
}
_OUTPUT = {
    "completiontokens", "outputtokens", "completion", "output",
    "generatedtokens", "completiontokencount", "outputtokencount",
}
_TOTAL = {"totaltokens", "total", "totaltoken"}
_CACHED = {
    "cachedtokens", "cachereadinputtokens", "cachereadtokens",
    "promptcachehittokens", "cachehittokens", "prompttokenscached",
    "cached",
}
_CACHE_WRITE = {
    "cachecreationinputtokens", "cachewritetokens", "promptcachemisstokens",
    "cachemisstokens", "cachecreationtokens",
}
_REASONING = {"reasoningtokens", "reasoning", "thinkingtokens",
              "reasoningtokencount"}
_RATE = {"cachehitrate", "cacherate", "cachedratio", "cachehitratio",
         "cachehitpercent"}
_ALL = _INPUT | _OUTPUT | _TOTAL | _CACHED | _CACHE_WRITE | _REASONING | _RATE


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(key or "").lower())


def _as_dict(obj: Any) -> dict:
    """把 dict / pydantic / 普通对象都摊成 dict，并带上 model_extra。"""
    if isinstance(obj, dict):
        return dict(obj)
    data: dict = {}
    for method in ("model_dump", "to_dict", "dict"):
        fn = getattr(obj, method, None)
        if not callable(fn):
            continue
        try:
            got = fn()
        except Exception:  # noqa: BLE001
            continue
        if isinstance(got, dict):
            data.update(got)
            break
    raw = getattr(obj, "__dict__", None)
    if isinstance(raw, dict):
        data.update(raw)
    extra = getattr(obj, "model_extra", None)
    if not isinstance(extra, dict):
        extra = getattr(obj, "__pydantic_extra__", None)
    if isinstance(extra, dict):
        data.update(extra)
    # 普通对象/测试桩可能把字段放在类属性上（instance __dict__ 是空的），
    # 所以再扫一遍公开属性。跳过方法和私有字段，属性读取失败就忽略。
    for name in dir(obj):
        if name.startswith("_") or name in data:
            continue
        try:
            value = getattr(obj, name)
        except Exception:  # noqa: BLE001
            continue
        if not callable(value):
            data[name] = value
    return data


def _num(value: Any) -> int:
    try:
        if isinstance(value, bool):
            return 0
        if isinstance(value, str):
            value = value.strip().replace(",", "").replace("_", "")
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _ratio(value: Any) -> float:
    try:
        if isinstance(value, bool):
            return 0.0
        percent = isinstance(value, str) and "%" in value
        n = float(str(value).strip().replace("%", "") if percent else value)
        if percent or n > 1.0:
            n /= 100.0
        return max(0.0, min(1.0, n))
    except (TypeError, ValueError):
        return 0.0


def normalize_usage(u: Any) -> dict:
    """返回统一字段；拿不到就是 0，不抛异常。"""
    empty = {"prompt": 0, "completion": 0, "total": 0, "cached": 0,
             "cache_write": 0, "reasoning": 0, "cache_seen": False,
             "breakdown": False}
    if u is None:
        return empty
    if isinstance(u, str):
        try:
            u = json.loads(u)
        except (TypeError, ValueError):
            return empty
    if isinstance(u, list):
        u = u[0] if u else None

    found: dict[str, Any] = {}

    def walk(obj: Any, depth: int = 0) -> None:
        if obj is None or depth > 4:
            return
        data = _as_dict(obj)
        if not data:
            return
        for key, value in data.items():
            nk = _norm_key(key)
            if nk in _ALL and nk not in found:
                found[nk] = value
            if isinstance(value, (dict, list)) or hasattr(value, "__dict__"):
                if isinstance(value, list):
                    for item in value[:4]:
                        walk(item, depth + 1)
                else:
                    walk(value, depth + 1)

    walk(u)
    if not found:
        return empty

    def first(keys: set[str]) -> int:
        for key in keys:
            if key in found:
                return _num(found[key])
        return 0

    has_prompt = any(k in found for k in _INPUT)
    has_completion = any(k in found for k in _OUTPUT)
    prompt = first(_INPUT)
    completion = first(_OUTPUT)
    total = first(_TOTAL)
    cached = first(_CACHED)
    cache_write = first(_CACHE_WRITE)
    reasoning = first(_REASONING)

    # 只给了 hit/miss 时，输入 tokens 就是两者之和。
    if not has_prompt and (cached or cache_write):
        prompt = cached + cache_write
    if total and not has_prompt and has_completion:
        prompt = max(0, total - completion)
    elif total and not has_completion and has_prompt:
        completion = max(0, total - prompt)

    # 只给命中率时，用输入 tokens 反推命中量。
    cache_present = any(k in found for k in (_CACHED | _CACHE_WRITE | _RATE))
    if not cached and cache_present:
        rate = 0.0
        for key in _RATE:
            if key in found:
                rate = _ratio(found[key])
                break
        if rate and prompt:
            cached = int(round(prompt * rate))

    if not total:
        total = prompt + completion
    return {
        "prompt": prompt,
        "completion": completion,
        "total": max(total, prompt + completion),
        "cached": cached,
        "cache_write": cache_write,
        "reasoning": reasoning,
        "cache_seen": bool(cache_present),
        "breakdown": bool(has_prompt or has_completion),
    }
