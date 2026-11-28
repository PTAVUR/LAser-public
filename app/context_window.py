"""上下文窗口：这段对话离**这个模型**的窗口还有多远。

## 为什么不能再用一个固定数

以前 `limit` 直接读 `CONFIG.context_window`（`.env` 里的 `CONTEXT_WINDOW`，
默认 128000）。可模型库里现在同时躺着 Gemini（1M）、Claude（200K）、
插件声明的各家模型 —— 拿 128000 去除它们，圆环显示的百分比全是错的：
Gemini 上明明只用了 5%，界面说 40%；换成 8K 的小模型，早就该开新会话了，
界面还在说"还早"。所以窗口必须跟着**当前这条模型**走。

## 取值顺序（越靠前越"实际"）

1. 模型库这一条自己填的 `context_window`（用户/插件同步进来的真值）；
2. 内核模型（`kernel://…`）：插件 bridge 实时声明的 `contextWindow`
   —— 老库里没存这个字段，但插件跑着就一直在，不必等下一次同步；
3. 按模型名查内置表（deepseek/claude/gemini…），只收厂商文档写死的值；
4. `.env` 的 `CONTEXT_WINDOW` —— 兜底，也是"这个模型我不认识"时的默认。

内置表拿不准的一律不写：猜大了比不猜更危险（用户以为还宽裕，其实已经该换会话）。

## token 怎么数

`context_tokens()` 数的是对话本身；工具 schema 和技能提示词每轮都随请求发出去，
不算进去的话九轮对话也才 300 token（128K 窗口下 0.2%），圆环等于没有信息。
所以这里把 `base_tokens()` 一起加上，缓存 60 秒（重建注册表后按工具数失效）。
"""
from __future__ import annotations

import re

# 未知模型的窗口：`CONTEXT_WINDOW` 没配时的最后一道默认。
DEFAULT_WINDOW = 128_000

# 合法区间：小于 1K 的窗口没有实用价值（连系统提示都装不下），
# 大于 10M 的多半是单位写错了（把字符数当 token 填了）。
MIN_WINDOW = 1_000
MAX_WINDOW = 10_000_000

# 顺序即优先级：先具体后笼统。键按"分词边界"匹配，见 `_hit`。
_BUILTIN: tuple[tuple[str, int], ...] = (
    ("gemini", 1_000_000),
    ("claude", 200_000),
    ("gpt-4.1", 1_047_576),
    ("gpt-4o", 128_000),
    ("gpt-4-turbo", 128_000),
    ("gpt-4-32k", 32_768),
    ("gpt-3.5", 16_385),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
    ("deepseek", 128_000),
    ("qwen", 131_072),
    ("glm", 128_000),
    ("kimi", 262_144),
    ("moonshot", 262_144),
    ("grok", 131_072),
    ("llama", 131_072),
    ("mistral", 131_072),
)


def clamp_window(raw) -> int:
    """把各种输入（int / "128000" / "128k" / 空）变成合法窗口，认不出就是 0。"""
    if isinstance(raw, bool) or raw is None:
        return 0
    text = str(raw).strip().lower().replace(",", "").replace("_", "")
    if not text:
        return 0
    mult = 1
    if text.endswith("k"):
        mult, text = 1_000, text[:-1]
    elif text.endswith("m"):
        mult, text = 1_000_000, text[:-1]
    try:
        n = int(float(text) * mult)
    except (TypeError, ValueError):
        return 0
    if n < MIN_WINDOW or n > MAX_WINDOW:
        return 0
    return n


def _hit(model: str, key: str) -> bool:
    """`key` 是否出现在模型名的某个分词位置上。

    不用裸 `in`：`o1` 会命中 `audio1` 之类的尾巴，`glm` 会命中奇怪的自定义名。
    模型名常见的分隔符就是 `- / _ . :` 这几种，按它们切词足够。
    """
    return re.search(r"(?:^|[/_.:\-])" + re.escape(key), model) is not None


def builtin_window(model: str) -> int:
    """按模型名查内置表。认不出来返回 0（交给兜底，不猜）。"""
    name = str(model or "").strip().lower()
    if not name:
        return 0
    # `provider/model` 只看模型本身，但保留全串匹配也没坏处
    for key, window in _BUILTIN:
        if _hit(name, key):
            return window
    return 0


def resolve_limit(item_window, model: str, fallback) -> tuple[int, str]:
    """纯函数：条目窗口 → 内置名表 → 兜底。返回 (窗口, 来源)。

    来源给界面和日志看：`model` 表示这条模型自己声明的，`builtin` 是按名字
    认出来的，`config` 是最后一档兜底 —— 后两种意味着"不一定是真的"。
    """
    win = clamp_window(item_window)
    if win:
        return win, "model"
    win = builtin_window(model)
    if win:
        return win, "builtin"
    fb = clamp_window(fallback)
    return (fb or DEFAULT_WINDOW), "config"


def _active_item(cfg) -> dict:
    """模型库里当前生效的那一条。读不到就当没有（别让圆环把接口拖挂）。"""
    try:
        from . import models

        data = models.load(cfg)
        active = str(data.get("active") or "")
        return next((i for i in data.get("items") or [] if i.get("id") == active), {})
    except Exception:  # noqa: BLE001
        return {}


def _plugin_window(cfg, want: str) -> int:
    """内核模型：问插件自己。

    为什么不只靠模型库里的字段：`contextWindow` 是插件在 `defineModel` 时声明的，
    老版本同步进库时没带上它；而且插件升级后窗口可能变大。实时问一次是最省的。
    """
    base = str(getattr(cfg, "base_url", "") or "")
    if not base.startswith("kernel://"):
        return 0
    pid = base[len("kernel://"):].split("/")[0].strip()
    if not pid:
        return 0
    try:
        from .plugins import HOST

        bridge = HOST.bridge(pid)
        if bridge is None:
            return 0
        for provider in bridge.models or []:
            pname = str(provider.get("provider") or pid)
            for m in provider.get("models") or []:
                mid = str(m.get("id") or "")
                if not mid:
                    continue
                if want in (mid, f"{pname}/{mid}"):
                    win = clamp_window(m.get("contextWindow"))
                    if win:
                        return win
    except Exception:  # noqa: BLE001
        return 0
    return 0


def limit_for(cfg) -> tuple[int, str]:
    """当前模型的实际窗口 + 来源。任何异常都退回兜底值。"""
    try:
        item = _active_item(cfg)
        model = str(item.get("model") or getattr(cfg, "model", "") or "")
        current = str(getattr(cfg, "model", "") or "")
        # 库里那条还没跟上 `.env`（设置页保存时写库失败、或用户直接改了 .env）：
        # 这时条目上的窗口属于**上一个模型**，用它会得出错的百分比。
        if current and model and current != model:
            return resolve_limit(0, current, getattr(cfg, "context_window", DEFAULT_WINDOW))
        win = clamp_window(item.get("context_window"))
        if win:
            return win, "model"
        win = _plugin_window(cfg, current or model)
        if win:
            return win, "plugin"
        return resolve_limit(0, model, getattr(cfg, "context_window", DEFAULT_WINDOW))
    except Exception:  # noqa: BLE001
        return DEFAULT_WINDOW, "config"


# 工具定义 + 技能提示词那部分开销：每段会话都一样。
# 键是**工具名组成的元组**而不是数量：数量相同、内容换了一套（停用 A 启用 B）时
# 命中旧值会让圆环百分比和实际提示词开销对不上。
_BASE_CACHE: dict = {"at": 0.0, "key": (), "tokens": 0}


def base_tokens() -> int:
    """系统提示词 + 工具 schema 大约占多少 token。缓存 60 秒。

    为什么按字符折算：真正算准要 tokenizer，这里只要"离窗口还有多远"的量级。
    JSON schema 里英文和符号多，按 3.2 字符/token；中文提示词按 1.6。
    """
    import json
    import time

    from . import state

    try:
        key = tuple(sorted(state.REGISTRY.names()))
        now = time.time()
        if _BASE_CACHE["tokens"] and _BASE_CACHE["key"] == key and now - _BASE_CACHE["at"] < 60:
            return int(_BASE_CACHE["tokens"])
        tools = state.REGISTRY.openai_tools()
        tokens = int(len(json.dumps(tools, ensure_ascii=False)) / 3.2)
        try:
            tokens += int(len(state.REGISTRY.skill_prompt_text() or "") / 1.6)
        except Exception:  # noqa: BLE001
            pass
        _BASE_CACHE.update({"at": now, "key": key, "tokens": tokens})
        return tokens
    except Exception:  # noqa: BLE001
        return 0


def pct_of(tokens: int, limit: int) -> float:
    """占窗口百分之几，封顶 100（超了也只是"满了"，不该显示 130%）。"""
    limit = int(limit or 0)
    if limit <= 0:
        return 0.0
    return min(round(max(0, int(tokens or 0)) / limit * 100, 1), 100.0)


def info(cfg, conv) -> dict:
    """底部圆环只认这一份数据：对话 + 基础开销 / 当前模型窗口。

    和 `usage` 不是一回事：usage 是"一共烧了多少 token"（含旁支、含被回退的），
    这里算的是"模型下一次请求时上下文里装了多少"。
    """
    limit, source = limit_for(cfg)
    tokens = (conv.context_tokens() if conv is not None else 0) + base_tokens()
    data = {"tokens": tokens, "limit": limit, "pct": pct_of(tokens, limit),
            "source": source}
    # 压缩过的会话要能看出来：百分比从 85% 掉到 20% 不是统计坏了，
    # 是前面若干轮换成了摘要（界面在 title 里说明这件事）。
    comp = getattr(conv, "compaction", None) if conv is not None else None
    if comp:
        try:
            data["compacted"] = {"cut": conv.compact_cut(),
                                 "rounds": int(comp.get("rounds") or 0),
                                 "kind": str(comp.get("kind") or "")}
        except Exception:  # noqa: BLE001
            pass
    return data
