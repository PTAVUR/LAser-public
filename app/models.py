"""模型库：按提供商分组的多套接入配置，随时切换。

## 为什么不是把 .env 拆成几份

`.env` 的语义是**单值**：`OPENAI_API_KEY` 只有一个。而"我有几个能用的模型"
是个**集合**。硬塞进 .env（`MODEL_1=` `MODEL_2=`）等于把结构化的东西压进扁平键值对，
删一条要重排编号、改一条要跨行匹配 —— 随便一个手滑整份就乱。

所以分工是：

| 文件 | 存什么 | 谁写 |
|---|---|---|
| `models.json` | **库**：提供商、模型、地址、Key、显示名 | 设置页 / 右下角切换器 |
| `.env` | **现在用哪一条**（三个键） | `apply_settings`（原有的热更新那套） |

切模型 = 把库里某一条写进 `.env`。这样所有读 `CONFIG.model` 的老代码一行都不用改，
"保存后立刻生效"的行为也和以前完全一致。

## 提供商 / 模型的两层结构

`models.json` 仍然是一个扁平的 `items` 数组（兼容旧文件），但每条带：

- `provider_id` / `provider_name` / `provider_order`：同一网关、同一把 Key 的模型归一组；
- `enabled`：是否出现在右下角模型选择器里；
- `name`：用户可改的显示名；
- `model`：网关探测到的注册名，**界面不允许改**。

这样旧版 `models.json` 不需要搬文件：读的时候按 `base_url + api_key` 归组，
第一次写操作时把提供商字段补回去。

## Key 是明文

和 `.env` 一样放在程序目录里。这是有意的：这套程序本来就要求用户把 Key 存在本机。
但要知道两件事 —— 别把它提交进任何仓库；要把程序目录发给别人之前先删掉这个文件。

## 一条不变量

**库里至少有一条，且 `active` 永远指向存在且启用的那一条。** 删到最后一条会拒绝，
删掉当前生效的那条会自动切到第一条启用的模型。少了这条保证，界面会出现
"没有任何模型可选"的状态，而用户没法从界面上恢复。
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import re
import secrets
import threading
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

from .context_window import clamp_window, limit_for, resolve_limit

MODELS_FILE = "models.json"
SCHEMA_VERSION = 2

# 读-改-写要串起来：三个接口都可能被并发调用（两个窗口同时改），
# 不加锁会丢条目 —— 后写的那份把前一份整个覆盖掉，而两边都显示"保存成功"。
# 用 RLock：upsert 内部会调 activate，activate 自己也要拿这把锁。
_LOCK = threading.RLock()


class ModelError(RuntimeError):
    """模型库操作失败。message 直接给用户看。"""


def _cfg_path(cfg) -> Path:
    """库文件放哪：跟着 .env 走（打包后就是 exe 旁边）。

    为什么不放 workspace：workspace 是**给模型读写的工作区**，用户可以整个换掉、
    也可能被清空。模型配置跟着工作区走，换一次工作区就"模型全没了"。
    """
    raw = str(getattr(cfg, "env_path", "") or "").strip()
    if raw and raw != ".":
        return Path(raw).expanduser().parent / MODELS_FILE
    from .config import BASE_DIR

    return BASE_DIR / MODELS_FILE


def _new_id() -> str:
    return "m_" + secrets.token_hex(4)


def _new_provider_id() -> str:
    return "p_" + secrets.token_hex(4)


def _clean(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _provider_id(base_url: str, api_key: str) -> str:
    """旧条目归组用：同一网关 + 同一把 Key 是同一个提供商。

    新加的提供商会另发 `p_xxx`，这样同一个网关可以用两把 Key（两个提供商）。
    """
    raw = f"{_clean(base_url, 300).lower()}\n{str(api_key or '').strip()}"
    return "p_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _provider_name(base_url: str) -> str:
    base = _clean(base_url, 300)
    if base.startswith("kernel://"):
        return base[len("kernel://"):] or "插件模型"
    host = urlparse(base).hostname
    return host or "自定义提供商"


def _derive_provider(base_url: str, api_key: str) -> tuple[str, str]:
    return _provider_id(base_url, api_key), _provider_name(base_url)


def _next_provider_order(items: list[dict]) -> int:
    orders = [int(it.get("provider_order", -1)) for it in items
              if int(it.get("provider_order", -1)) >= 0]
    return (max(orders) + 1) if orders else 0


def _from_config(cfg) -> dict:
    """把 .env 里当前那份配置变成库里的一条。"""
    model = _clean(getattr(cfg, "model", ""), 120) or "默认模型"
    base = _clean(getattr(cfg, "base_url", ""), 300)
    key = str(getattr(cfg, "own_key", lambda: "")() or "").strip()
    pid, pname = _derive_provider(base, key)
    return {
        "id": _new_id(),
        "name": model,
        "base_url": base,
        "model": model,
        "api_key": key,
        "note": "",
        "added": time.strftime("%Y-%m-%d"),
        "context_window": 0,
        "provider_id": pid,
        "provider_name": pname,
        "provider_order": 0,
        "enabled": True,
        "provider_enabled": True,
    }


def _normalize_item(raw: dict, cfg) -> dict:
    item = raw if isinstance(raw, dict) else {}
    model = _clean(item.get("model"), 120) or _clean(getattr(cfg, "model", ""), 120)
    base = _clean(item.get("base_url"), 300) or "https://api.deepseek.com/v1"
    key = str(item.get("api_key") or "").strip()
    pid = _clean(item.get("provider_id"), 40)
    if not pid:
        pid = _provider_id(base, key)
    try:
        porder = int(item.get("provider_order"))
    except (TypeError, ValueError):
        porder = -1
    enabled = item.get("enabled")
    if not isinstance(enabled, bool):
        enabled = True
    p_enabled = item.get("provider_enabled")
    if not isinstance(p_enabled, bool):
        p_enabled = True
    return {
        "id": _clean(item.get("id"), 40) or _new_id(),
        "name": _clean(item.get("name"), 80) or model or "未命名模型",
        "base_url": base,
        "model": model or "deepseek-chat",
        "api_key": key,
        "note": _clean(item.get("note"), 200),
        "added": _clean(item.get("added"), 40) or time.strftime("%Y-%m-%d"),
        # 这条是从哪儿来的：空 = 用户自己加的；`plugin:xxx` = 插件注册的，
        # 插件卸载/更新时由 reconcile 收拾，不会跟用户手填的混在一起。
        "source": _clean(item.get("source"), 80),
        # 这条模型的实际上下文窗口。0 = 不知道，交给内置名表/兜底去推。
        "context_window": clamp_window(item.get("context_window")),
        "manual": bool(item.get("manual", False)),
        "provider_id": pid,
        "provider_name": _clean(item.get("provider_name"), 80) or _provider_name(base),
        "provider_order": porder,
        "enabled": enabled,
        # 提供商级开关：停用后保留 Key/模型，只是不参与选择与调用。
        "provider_enabled": p_enabled,
    }


def _effective(item: dict) -> bool:
    """模型和它所属的提供商都启用，才真正参与选择/调用。"""
    return (bool(item.get("enabled", True))
            and bool(item.get("provider_enabled", True)))


def _repair_data(data: dict) -> bool:
    """把提供商顺序/名称、启用状态、active 收成一致的一份。

    只在内存里修，不落盘：旧版 models.json 读进来也能正常显示；等用户下一次
    增删改时，`save()` 会把补好的提供商字段一起写回去。
    """
    items = data.get("items") or []
    changed = False
    groups: dict[str, list[dict]] = {}
    first_seen: dict[str, int] = {}
    for idx, it in enumerate(items):
        pid = it["provider_id"]
        groups.setdefault(pid, []).append(it)
        first_seen.setdefault(pid, idx)

    def _order(group: list[dict]) -> int:
        vals = [int(x.get("provider_order", -1)) for x in group
                if int(x.get("provider_order", -1)) >= 0]
        return min(vals) if vals else 10 ** 9

    active_id = data.get("active")
    active_pid = next((x["provider_id"] for x in items if x["id"] == active_id), None)
    # 老库没有 provider_order 时把**当前生效的提供商**排在最前，
    # 否则激活的学校网关会被 24 条插件模型压到选择器第二屏。
    has_explicit_order = any(int(x.get("provider_order", -1)) >= 0 for x in items)
    if has_explicit_order:
        ordered = sorted(groups.items(), key=lambda kv: (_order(kv[1]), first_seen[kv[0]]))
    else:
        ordered = sorted(groups.items(), key=lambda kv: (
            0 if kv[0] == active_pid else 1, first_seen[kv[0]]))
    for order, (_pid, group) in enumerate(ordered):
        pname = next((x["provider_name"] for x in group if x.get("provider_name")), "")
        pname = pname or _provider_name(group[0]["base_url"])
        # 同组共用一个提供商开关；旧库缺字段时默认开。
        p_enabled = all(x.get("provider_enabled", True) for x in group)
        for x in group:
            if x.get("provider_order") != order:
                x["provider_order"] = order
                changed = True
            if x.get("provider_name") != pname:
                x["provider_name"] = pname
                changed = True
            if x.get("provider_enabled", True) != p_enabled:
                x["provider_enabled"] = p_enabled
                changed = True

    if items and not any(_effective(x) for x in items):
        items[0]["enabled"] = True
        items[0]["provider_enabled"] = True
        changed = True

    by_id = {x["id"]: x for x in items}
    active = data.get("active")
    if active not in by_id or not _effective(by_id[active]):
        first = next((x for x in items if _effective(x)), None)
        if first is not None and data.get("active") != first["id"]:
            data["active"] = first["id"]
            changed = True
    return changed


def load(cfg) -> dict:
    """读库。文件不存在或坏了 → 按当前 .env 造一条，保证"永远至少有一个模型"。

    坏文件不抛异常：模型库坏了最坏的情况是"回到只有当前模型"，
    而不是程序起不来 —— 后者会让用户连设置页都进不去，没法自救。

    但**重建之前一定先把坏文件挪走**：这个文件里是明文 Key，用户手改一个逗号
    就整库覆盖、还找不回来的话，代价太大。挪成 `models.json.bad-<时间戳>`，
    设置页能提示，用户也能自己捡回 Key。
    """
    path = _cfg_path(cfg)
    broken = False
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, list) and items:
                clean = [_normalize_item(it, cfg) for it in items if isinstance(it, dict)]
                if clean:
                    active = _clean(data.get("active"), 40)
                    out = {"version": SCHEMA_VERSION, "active": active, "items": clean}
                    if active not in {it["id"] for it in clean}:
                        out["active"] = clean[0]["id"]
                    _repair_data(out)
                    return out
            broken = True          # 解析成功但结构不对：同样是"坏了"
    except (OSError, ValueError):
        broken = True

    item = _from_config(cfg)
    data = {"version": SCHEMA_VERSION, "active": item["id"], "items": [item]}
    if broken:
        _quarantine(path)
    save(cfg, data)
    return data


def _quarantine(path: Path) -> None:
    """把读不出来的模型库挪到一边，保留用户手写的 Key。"""
    from . import log

    bak = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        path.replace(bak)
    except OSError as e:
        log.warn("models/quarantine", f"坏掉的模型库挪不走（{path}）：{e}")
        return
    log.warn("models/quarantine", f"模型库读不出来，已备份到 {bak.name}，按 .env 重建了一条")


def _locked(fn):
    """把"读-改-写"整段串起来。装饰器写法比在每个函数里缩进一层更好读。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)

    return wrapper


@_locked
def save(cfg, data: dict) -> None:
    # 最后一道闸：任何调用方都不许把模型库写成空数组。空库会让界面失去
    # "当前模型"，用户只能手改 models.json 才能恢复；插件批量删除尤其容易踩到。
    if not isinstance(data.get("items"), list) or not data["items"]:
        raise ModelError("模型库不能保存为空：至少保留一条可用模型")
    path = _cfg_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 统一原子写：并发/多进程不会再共用固定 `.tmp`。
        from .atomic import atomic_write_json
        atomic_write_json(path, data, indent=2)
    except OSError as e:
        raise ModelError(f"写不进模型库（{path}）：{e}") from e


@_locked
def sync_from_plugin(cfg, plugin_id: str, provider: str, models: list[dict]) -> int:
    """把插件注册的模型同步进模型库。返回库里现在有多少条属于它。

    三个约定：

    1. **地址存符号名**（`kernel://<插件id>`），不存 `127.0.0.1:端口` ——
       内核端口是每次启动由系统分的，存死地址的话程序一重启这些模型就全废了。
    2. **只增删自己那批**（`source == plugin:<id>`），用户手填的一条都不碰。
    3. **不改成当前模型**：装了插件就自动切走，用户会莫名其妙发现自己换了模型。
    """
    data = load(cfg)
    _repair_data(data)          # 旧库先把默认顺序（当前生效的提供商在前）定下来
    mine = f"plugin:{plugin_id}"
    wanted = {}
    for m in models:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        wanted[f"{provider}/{mid}"] = m

    base = f"kernel://{plugin_id}"
    pid = _provider_id(base, "")
    existing_provider = next((it for it in data["items"] if it.get("provider_id") == pid), None)
    pname = (existing_provider or {}).get("provider_name") or _provider_name(base)
    porder = (existing_provider or {}).get("provider_order")
    if porder is None or int(porder) < 0:
        porder = _next_provider_order(data["items"])

    kept = []
    changed = False
    for item in data["items"]:
        if item.get("source") != mine:
            kept.append(item)
            continue
        if item["model"] in wanted:
            # 插件每次启动都会重新声明窗口：升级后变大/变小要跟上，
            # 老库里这条还是 0 的也要补上（否则只能等用户重装插件）。
            win = clamp_window((wanted.get(item["model"]) or {}).get("contextWindow"))
            if win and win != item.get("context_window"):
                item["context_window"] = win
                changed = True
            if item.get("provider_id") != pid:
                item["provider_id"] = pid
                changed = True
            if item.get("provider_name") != pname:
                item["provider_name"] = pname
                changed = True
            if item.get("provider_order") != porder:
                item["provider_order"] = porder
                changed = True
            kept.append(item)
            wanted.pop(item["model"])
        else:
            changed = True            # 插件不再提供这个模型了，删掉

    for model_id, m in wanted.items():
        kept.append({
            "id": _new_id(),
            "name": str(m.get("name") or model_id)[:80],
            "base_url": base,
            "model": model_id,
            "api_key": "",
            "note": f"由插件 {plugin_id} 提供",
            "added": time.strftime("%Y-%m-%d"),
            "source": mine,
            # 插件在 `defineModel` 里声明的窗口。拿不到就是 0，界面/圆环会按名推断。
            "context_window": clamp_window(m.get("contextWindow")),
            "provider_id": pid,
            "provider_name": pname,
            "provider_order": porder,
            "enabled": True,
            "provider_enabled": True,
        })
        changed = True

    old_active = data.get("active")
    if changed:
        if not kept:
            kept = [_fallback_item(cfg)]
        data["items"] = kept
        _repair_data(data)
        save(cfg, data)
        _activate_if_changed(cfg, old_active)
    return sum(1 for i in data["items"] if i.get("source") == mine)


def _fallback_item(cfg) -> dict:
    """插件模型被摘光时留一条可编辑的普通模型，别把库写成空数组。"""
    item = _from_config(cfg)
    if str(item.get("base_url") or "").startswith("kernel://"):
        item.update(name="deepseek-chat", model="deepseek-chat",
                    base_url="https://api.deepseek.com/v1", api_key="")
    return item


def _activate_if_changed(cfg, old_active: str) -> None:
    """当前生效的插件模型被删除/改走后，把 .env 切到新的 active。"""
    data = load(cfg)
    active = str(data.get("active") or "")
    if not active or active == str(old_active or ""):
        return
    try:
        activate(cfg, active)
    except (ModelError, OSError):
        # 切换失败不把插件同步整个带崩；下一次保存/启动还会再试。
        pass


@_locked
def drop_from_plugin(cfg, plugin_id: str) -> None:
    """插件停了/卸了：把它那批模型从库里摘掉。

    为什么不留在库里当"离线占位"：那些条目点一下会报"插件没运行"，
    而用户在列表里根本区分不出它和一条真的坏配置。
    """
    data = load(cfg)
    old_active = data.get("active")
    mine = f"plugin:{plugin_id}"
    kept = [i for i in data["items"] if i.get("source") != mine]
    if len(kept) == len(data["items"]):
        return
    if not kept:
        kept = [_fallback_item(cfg)]
    data["items"] = kept
    _repair_data(data)
    save(cfg, data)
    _activate_if_changed(cfg, old_active)


def _public_item(it: dict, cfg) -> dict:
    from .config import mask_key

    key = it.get("api_key") or ""
    eff, eff_src = resolve_limit(it.get("context_window"), it["model"],
                                 getattr(cfg, "context_window", 0))
    return {
        "id": it["id"],
        "name": it["name"],
        "base_url": it["base_url"],
        "model": it["model"],
        "note": it.get("note", ""),
        "added": it.get("added", ""),
        "has_key": bool(key),
        "key_masked": mask_key(key) if key else "",
        "is_plugin": str(it["base_url"]).startswith("kernel://"),
        "source": it.get("source", ""),
        "manual": bool(it.get("manual", False)),
        "context_window": it.get("context_window", 0),
        "context_window_effective": eff,
        "context_window_source": eff_src,
        "provider_id": it["provider_id"],
        "provider_name": it["provider_name"],
        "provider_order": it["provider_order"],
        "enabled": _effective(it),
        "model_enabled": bool(it.get("enabled", True)),
        "provider_enabled": bool(it.get("provider_enabled", True)),
    }


def public(cfg) -> dict:
    """给界面看的版本：**不返回明文 Key**，只给打码和"有没有 Key"。"""
    data = load(cfg)
    items = [_public_item(it, cfg) for it in data["items"]]
    by_provider: dict[str, list[dict]] = {}
    for it in items:
        by_provider.setdefault(it["provider_id"], []).append(it)
    providers = []
    for pid, group in by_provider.items():
        first = group[0]
        providers.append({
            "id": pid,
            "name": first["provider_name"],
            "base_url": first["base_url"],
            "order": first["provider_order"],
            "has_key": first["has_key"],
            "key_masked": first["key_masked"],
            "enabled": all(x["provider_enabled"] for x in group),
            "model_count": len(group),
            "enabled_count": sum(1 for x in group if x["enabled"]),
            "models": group,
        })
    providers.sort(key=lambda x: (x["order"], x["name"].lower()))
    active = next((x for x in items if x["id"] == data["active"]), None)
    active_win, active_src = limit_for(cfg)
    return {
        "active": data["active"],
        "items": items,
        "providers": providers,
        "current": active,
        "path": str(_cfg_path(cfg)),
        # 底部圆环一打开就要显示"窗口多大"，不必等第一次请求/打开会话
        "active_context_window": active_win,
        "active_context_source": active_src,
    }


def _find(data: dict, mid: str) -> dict:
    for it in data["items"]:
        if it["id"] == mid:
            return it
    raise ModelError(f"模型库里没有 {mid} 这一条（可能在另一个窗口删掉了）")


def config_for_id(cfg, mid: str):
    """把模型库里的一条解析成可用的 Config（Key / 地址 / 模型 / 窗口）。

    只换凭据和模型，沙箱、上限、超时、并行开关等仍用主配置 —— 规划模型和
    执行模型共用同一套运行边界，不能因为换了个模型就把 MAX_STEPS 也换掉。
    空 id 由调用方处理（表示沿用主模型 / SUB_* 的旧规则），这里不做兜底。
    """
    data = load(cfg)
    mid = str(mid or "").strip()
    item = _find(data, mid)
    if not item.get("provider_enabled", True):
        raise ModelError("这个模型所属的提供商已停用，先在设置里启用该提供商")
    if not item.get("enabled", True):
        raise ModelError("这个模型已停用，先在设置里启用它")
    win = resolve_limit(item.get("context_window"), item["model"],
                        getattr(cfg, "context_window", 0))[0]
    # 只有同一条网关才继承随包备用 Key：自定义 base_url + 空 Key 的条目
    # 不能把主配置的备用 Key 发到另一个网关。
    key = str(item.get("api_key") or "").strip()
    same_gateway = ((item.get("base_url") or "").rstrip("/").lower()
                    == (getattr(cfg, "base_url", "") or "").rstrip("/").lower())
    fallback = ("" if key or not same_gateway
                else str(getattr(cfg, "fallback_api_key", "") or "").strip())
    return replace(
        cfg,
        api_key=key,
        fallback_api_key=fallback,
        base_url=item["base_url"],
        model=item["model"],
        context_window=win,
        mock=False,
    )


@_locked
def upsert(cfg, payload: dict) -> dict:
    """新增或修改一条。`id` 为空就是新增。

    这是**旧版扁平接口**，保留给兼容调用；界面上的提供商/模型管理走下面那组
    函数，不会用它改注册名。

    `api_key` 的两种"没填"要分清：
    - 不传（None）→ 保持原值（编辑时前端不回填 Key，这是常态）
    - 传空串（""）→ 明确表示"清空，改用它自己的备用 Key"
    """
    data = load(cfg)
    _repair_data(data)          # 旧库先把默认提供商顺序定下来，新增的排到最后
    mid = _clean((payload or {}).get("id"), 40)
    model = _clean((payload or {}).get("model"), 120)
    if not model:
        raise ModelError("模型名称不能为空")

    raw_key = (payload or {}).get("api_key")

    if mid:
        item = _find(data, mid)
        old_model = item["model"]
        # name 不传 = 保持用户自定义显示名；只有显式传了才改。
        if "name" in (payload or {}):
            item["name"] = _clean((payload or {}).get("name"), 80) or model
        item["model"] = model
        # 换了模型名又没显式给窗口：原来那个数已经不成立，交回给推断。
        if model != old_model and (payload or {}).get("context_window") is None:
            item["context_window"] = 0
        base = _clean((payload or {}).get("base_url"), 300) or item["base_url"]
        key = item["api_key"] if raw_key is None else str(raw_key).strip()
        new_pid, new_pname = _derive_provider(base, key)
        if new_pid != item["provider_id"]:
            item["provider_id"] = new_pid
            item["provider_name"] = new_pname
            item["provider_order"] = _next_provider_order(data["items"])
        item["base_url"] = base
        item["api_key"] = key
        # note 和 api_key 一样分"没传"与"传空"：编辑表单不带 note 时不能把
        # 插件写的"由插件 xxx 提供"抹成空串（source 却还留着，数据自相矛盾）。
        if (payload or {}).get("note") is not None:
            item["note"] = _clean((payload or {}).get("note"), 200)
        # 窗口：不传（None）就保持原值 —— 编辑表单从不回填它，
        # 每次保存都当成"没填"会把插件同步来的真值抹成 0。
        if (payload or {}).get("context_window") is not None:
            item["context_window"] = clamp_window((payload or {}).get("context_window"))
    else:
        base = _clean((payload or {}).get("base_url"), 300) or "https://api.deepseek.com/v1"
        key = str(raw_key or "").strip()
        pid, pname = _derive_provider(base, key)
        item = {
            "id": _new_id(),
            "name": _clean((payload or {}).get("name"), 80) or model,
            "model": model,
            "base_url": base,
            "api_key": key,
            "note": _clean((payload or {}).get("note"), 200),
            "added": time.strftime("%Y-%m-%d"),
            "context_window": clamp_window((payload or {}).get("context_window")),
            "provider_id": pid,
            "provider_name": pname,
            "provider_order": _next_provider_order(data["items"]),
            "enabled": True,
            "provider_enabled": True,
        }
        data["items"].append(item)

    _repair_data(data)
    save(cfg, data)
    # 改的是正在用的那条 → 立刻生效（否则用户改完发现"没变"，以为存错了）
    if data["active"] == item["id"]:
        result = activate(cfg, item["id"])
    else:
        result = public(cfg)
    # `saved` 让前端知道"刚存进去的是哪一条"，新增后可以直接切过去，
    # 不用靠"列表最后一条"这种会随排序变化的猜测。
    result["saved"] = item["id"]
    return result


@_locked
def delete(cfg, mid: str) -> dict:
    data = load(cfg)
    if len(data["items"]) <= 1:
        raise ModelError("这是最后一条模型，删掉就没得用了。想换的话先添加一条新的。")
    item = _find(data, mid)
    old_data = copy.deepcopy(data)
    data["items"] = [x for x in data["items"] if x["id"] != item["id"]]
    switched = False
    if data["active"] == item["id"]:
        first = next((x for x in data["items"] if x.get("enabled", True)), data["items"][0])
        data["active"] = first["id"]
        switched = True
    _repair_data(data)
    try:
        save(cfg, data)
        if switched:
            activate(cfg, data["active"])
    except Exception:
        # 切 .env 失败：把库恢复成删除前，避免"界面上删了、实际还在用"。
        # 如果 activate 已经写过 .env，它自己的回滚会先还原旧值。
        try:
            save(cfg, old_data)
        except Exception as e:  # noqa: BLE001 —— 原错误比回滚错误更值得抛出
            from . import log

            log.warn("models/delete", f"删除失败后回滚模型库也失败：{e}")
        raise
    return public(cfg)


@_locked
def activate(cfg, mid: str) -> dict:
    """切换：把库里这一条写进 .env，并热更新内存里的配置。

    走 `apply_settings` 而不是自己改 .env：那套已经有"保存后立刻生效"、
    "不覆盖 .env 其它行"、"Key 打码"等一堆约定，重写一遍只会多一处不一致。
    """
    from .config import apply_settings

    data = load(cfg)
    item = _find(data, mid)
    if not item.get("provider_enabled", True):
        raise ModelError("这个模型所属的提供商已停用，先在设置里启用该提供商")
    if not item.get("enabled", True):
        raise ModelError("这个模型已停用，先在设置里启用它")
    # 先记下切换前的 .env 值：save(data) 若失败，.env 已经改了，
    # 不还原的话会出现"库里 active 还是旧的、实际请求已经用新 Key"的半套状态。
    prev = (str(getattr(cfg, "api_key", "") or ""),
            str(getattr(cfg, "base_url", "") or ""),
            str(getattr(cfg, "model", "") or ""),
            bool(getattr(cfg, "mock", False)))
    try:
        apply_settings(item["api_key"], item["base_url"], item["model"], mock=False)
    except OSError as e:
        raise ModelError(f"写入配置失败（{_cfg_path(cfg).parent / '.env'}）：{e}") from e

    data["active"] = item["id"]
    try:
        save(cfg, data)
    except Exception:
        try:
            apply_settings(prev[0], prev[1], prev[2], mock=prev[3])
        except Exception as e:  # noqa: BLE001 —— 还原失败只能记日志，原错误更重要
            from . import log

            log.warn("models/activate", f"切换失败后还原 .env 也失败：{e}")
        raise
    return public(cfg)


@_locked
def sync_active(cfg) -> dict:
    """把 .env 当前的值同步进"生效的那一条"。

    设置页里直接改 Key/地址/模型时走这里 —— 用户以为自己在改"当前模型"，
    而界面上的模型列表也应该跟着变。不这么做，两边会各说各话：
    头部显示 A，列表里那条还是 B。
    """
    data = load(cfg)
    item = _find(data, data["active"])
    # 插件条目的 base/model 由插件同步维护；设置页的 .env 改动不能把它
    # 改成普通 HTTP 条目（否则 source 还写着 plugin，元数据自相矛盾）。
    if str(item.get("source") or "").startswith("plugin:"):
        return public(cfg)
    old_model = item["model"]
    old_base = item["base_url"]
    base = _clean(getattr(cfg, "base_url", ""), 300) or item["base_url"]
    model = _clean(getattr(cfg, "model", ""), 120) or item["model"]
    own = str(getattr(cfg, "own_key", lambda: "")() or "").strip()
    source = getattr(cfg, "key_source", lambda: "none")()
    if own:
        item["api_key"] = own
    elif (source in ("fallback", "none")
          or base.rstrip("/").lower() != str(old_base or "").rstrip("/").lower()):
        # 用回备用 Key、明确清空 Key，或把地址换到另一个网关：
        # 旧条目里的 Key 不能继续用（否则切换回来会悄悄复活一把已删除的 Key）。
        item["api_key"] = ""
    key = item["api_key"]
    new_pid, new_pname = _derive_provider(base, key)
    if new_pid != item["provider_id"]:
        item["provider_id"] = new_pid
        item["provider_name"] = new_pname
        item["provider_order"] = _next_provider_order(data["items"])
    item["base_url"] = base
    item["model"] = model
    if item["model"] != old_model and not item.get("source"):
        # 模型换了，旧窗口就不成立了（deepseek 128K → gemini 1M 差 8 倍）。
        # 清零交给按名字推断，而不是把上一个模型的窗口带过来。
        item["context_window"] = 0
    # 名字是不是"自动跟着模型名走"的，要看**改之前**的模型名。
    # 拿改之后的值去比没意义（那个瞬间两者必然相等或都不相等），结果就是
    # 用户在设置页把模型从 A 改成 B，列表里那条还叫 A。
    if not item.get("name") or item["name"] == old_model:
        item["name"] = item["model"]
    _repair_data(data)
    save(cfg, data)
    return public(cfg)


# ── 提供商 / 模型管理（新版界面） ──────────────────────────────


def _provider_ids(data: dict) -> list[str]:
    seen = []
    for it in sorted(data["items"], key=lambda x: int(x.get("provider_order", 0))):
        pid = it["provider_id"]
        if pid not in seen:
            seen.append(pid)
    return seen


# `/models` 的上下文窗口字段各家不统一：
#   - OpenRouter：context_length
#   - vLLM：max_model_len
#   - 学校网关这类：max_input_tokens + max_output_tokens（网站上的 256K
#     是输入 240K + 输出 16K 的合计，不能只看 input）
# 有的网关还会放在 limits / top_provider / metadata 里。
_CONTEXT_TOTAL_KEYS = (
    "context_length", "context_window", "context_window_size", "context_size",
    "max_context_length", "max_context_tokens", "max_model_len",
    "context_window_tokens", "context",
    "contextLength", "contextWindow", "contextWindowSize", "maxContextLength",
    "maxModelLen",
)
_CONTEXT_INPUT_KEYS = (
    "max_input_tokens", "input_token_limit", "max_input_length",
    "maxInputTokens", "inputTokenLimit", "maxInputLength",
)
_CONTEXT_OUTPUT_KEYS = (
    "max_output_tokens", "max_output_length",
    "maxOutputTokens", "maxOutputLength", "max_completion_tokens",
)
_CONTEXT_CONTAINERS = (
    "metadata", "meta", "limits", "capabilities", "top_provider",
    "model_info", "config", "context",
)


def _window_from_model_entry(entry: dict) -> int:
    """从 `/models` 的一条记录里找上下文窗口；找不到返回 0。

    优先级：
      1. 明确的 total（context_length / max_model_len …）；
      2. 网关把输入、输出分开报时，总窗口 = 输入 + 输出
         （学校网关 245760 + 16384 = 262144 = 256K）；
      3. 只有输入上限时用输入上限；
      4. 都没有就留 0，交给上层按模型名/默认值兜底。

    `max_tokens` 多数是**输出上限**的旧叫法，不能直接当窗口，否则会把
    8K 输出的模型误标成 8K 上下文。
    """
    totals: list[int] = []
    inputs: list[int] = []
    outputs: list[int] = []

    def collect(obj, depth: int = 0) -> None:
        if not isinstance(obj, dict) or depth > 2:
            return
        for key in _CONTEXT_TOTAL_KEYS:
            win = clamp_window(obj.get(key))
            if win:
                totals.append(win)
        for key in _CONTEXT_INPUT_KEYS:
            win = clamp_window(obj.get(key))
            if win:
                inputs.append(win)
        for key in _CONTEXT_OUTPUT_KEYS:
            win = clamp_window(obj.get(key))
            if win:
                outputs.append(win)
        for key in _CONTEXT_CONTAINERS:
            child = obj.get(key)
            if isinstance(child, dict):
                collect(child, depth + 1)

    collect(entry)
    if totals:
        return totals[0]
    if inputs:
        return inputs[0] + (outputs[0] if outputs else 0)
    return 0


_MODEL_ID_KEYS = ("id", "model_id", "modelId", "slug", "model",
                  "model_name", "modelName", "name")
_MODEL_LIST_KEYS = (
    "data", "models", "items", "result", "results", "list", "rows",
    "records", "model_list", "modelList", "available_models",
    "availableModels", "model_names", "modelNames", "model_ids", "modelIds",
)
_MODEL_META_KEYS = {
    "object", "success", "error", "message", "total", "count", "limit",
    "page", "next", "previous", "status", "code", "detail", "detail_msg",
}


def _clean_model_id(raw) -> str:
    if not isinstance(raw, str):
        return ""
    mid = raw.strip().strip("\"'")
    if not mid or len(mid) > 200:
        return ""
    if mid.lower() in {"none", "null", "undefined", "true", "false"}:
        return ""
    return mid


def _entry_model_id(entry, depth: int = 0) -> str:
    """从一个模型条目里取注册名；兼容 id/model/name/slug 等字段。"""
    if isinstance(entry, str):
        return _clean_model_id(entry)
    if not isinstance(entry, dict) or depth > 2:
        return ""
    for key in _MODEL_ID_KEYS:
        if key not in entry:
            continue
        value = entry.get(key)
        if isinstance(value, str):
            mid = _clean_model_id(value)
            if mid:
                return mid
        elif isinstance(value, dict):
            mid = _entry_model_id(value, depth + 1)
            if mid:
                return mid
    return ""


def _collect_model_pairs(node, out: list[tuple[str, int]], depth: int = 0) -> None:
    """把各种非标准 `/models` JSON 形状统一成 (模型名, 上下文窗口)。

    除了标准 `{"data": [{"id": ...}]}`，还认：
      - 根直接是数组；
      - data / models / items / result / rows 等常见容器；
      - 容器里再套一层 data/models；
      - `{"models": {"qwen-plus": {...}}}` 这种 id->元数据映射；
      - 单个模型对象、纯字符串列表、逗号/换行分隔的模型名。
    只做有限层级递归，避免恶意大对象把探测拖死。
    """
    if depth > 4 or len(out) >= 10000:
        return
    if isinstance(node, str):
        for part in re.split(r"[,;\n\r]+", node):
            mid = _clean_model_id(part)
            if mid:
                out.append((mid, 0))
        return
    if isinstance(node, list):
        for item in node:
            _collect_model_pairs(item, out, depth + 1)
        return
    if not isinstance(node, dict):
        return

    # 先找常见容器。只要某个容器给出了模型，就不再把这个对象本身
    # 当成模型/映射，避免把 "object": "list" 之类的元数据误识别成模型。
    found_container = False
    for key in _MODEL_LIST_KEYS:
        if key not in node:
            continue
        before = len(out)
        value = node.get(key)
        if isinstance(value, (list, dict, str)):
            _collect_model_pairs(value, out, depth + 1)
        if len(out) > before:
            found_container = True
    if found_container:
        return

    # 单个模型对象：{"id": "qwen-plus", ...}
    mid = _entry_model_id(node)
    if mid:
        out.append((mid, _window_from_model_entry(node)))
        return

    # id -> 元数据映射：{"qwen-plus": {"context_length": ...}}
    for key, value in node.items():
        if key.lower() in _MODEL_META_KEYS:
            continue
        key_id = _clean_model_id(key)
        if not key_id:
            continue
        if isinstance(value, dict):
            entry = dict(value)
            entry.setdefault("id", key_id)
            out.append((_entry_model_id(entry) or key_id,
                        _window_from_model_entry(entry)))
        elif isinstance(value, str):
            out.append((key_id, 0))


def _model_pairs_from_payload(payload) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    _collect_model_pairs(payload, out)
    return out


def _model_endpoint_candidates(base: str) -> list[str]:
    """从用户填的 base_url 推导可能提供模型列表的端点。

    不同网关把 `/models` 放在不同层级：标准 OpenAI 在 `/v1/models`，
    有的在根 `/models`，千问兼容模式可能在 `/compatible-mode/models`，
    Ollama 在 `/api/tags`。按由近到远排列，找到就停。
    """
    base = (base or "").rstrip("/")
    if not base:
        return []
    if base.endswith("/models"):
        return [base]
    urls: list[str] = []

    def add(url: str) -> None:
        url = (url or "").rstrip("/")
        if url and url not in urls:
            urls.append(url)

    add(base + "/models")
    if not base.endswith("/v1"):
        add(base + "/v1/models")

    parsed = urlparse(base)
    if parsed.scheme and parsed.netloc:
        root = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path.rstrip("/")
        # 站点根目录的 `/models` 往往才是真正暴露模型列表的地方。
        add(root + "/models")
        add(root + "/v1/models")
        # 千问这类网关常见 `/compatible-mode/v1`，模型列表可能在
        # `/compatible-mode/models`。
        for prefix in ("/compatible-mode", "/openai", "/api/v1", "/api"):
            if path.startswith(prefix):
                rest = path[len(prefix):]
                add(root + prefix + "/models")
                add(root + prefix + "/v1/models")
                if rest:
                    add(root + rest + "/models")
                    if not rest.endswith("/v1"):
                        add(root + rest + "/v1/models")
        add(root + "/api/models")
        add(root + "/api/v1/models")
        add(root + "/api/tags")          # Ollama
    return urls[:10]


def probe_models_info(base_url: str, api_key: str = "") -> list[dict]:
    """探测 OpenAI 兼容网关的 `/models`，返回注册名 + 上下文窗口。

    只做一次 GET；不写库。`base_url` 末尾是 `/v1` 就拼 `/models`，
    否则先试 `/models` 再试 `/v1/models`（deepseek 这种根地址也能用）。

    上下文窗口按网关返回的元数据解析；网关没给就留 0，由上层按模型名/默认值
    兜底。**不能**把 `max_tokens` 当上下文窗口，它通常是输出上限。
    """
    try:
        import httpx2 as httpx
    except ImportError:          # 兼容装了标准 httpx 的环境
        import httpx

    base = _clean(base_url, 300).rstrip("/")
    if not base:
        raise ModelError("请先填写网关地址")
    urls = _model_endpoint_candidates(base)

    headers = {"Accept": "application/json"}
    key = str(api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
        if "azure.com" in base.lower():
            headers["api-key"] = key

    auth_error = ""
    last_http_error = ""
    saw_response = False
    started = time.monotonic()
    budget = 35.0
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            for url in urls:
                left = budget - (time.monotonic() - started)
                if left <= 1:
                    break
                try:
                    r = client.get(url, headers=headers, timeout=min(10.0, left))
                except httpx.TimeoutException as e:
                    raise ModelError("连接网关超时，请检查地址和网络") from e
                except httpx.HTTPError as e:
                    raise ModelError(f"连不上网关：{e}") from e
                if r.status_code == 404:
                    continue
                saw_response = True
                if r.status_code in (401, 403):
                    auth_error = f"Key 无效或没有权限（HTTP {r.status_code}）"
                    continue
                if r.status_code >= 400:
                    snippet = re.sub(r"\s+", " ", r.text or "").strip()[:180]
                    last_http_error = f"网关返回 HTTP {r.status_code}：{snippet or '无说明'}"
                    continue
                try:
                    payload = r.json()
                except ValueError:
                    # 有些网关把模型名直接按纯文本/换行列表返回；不是 HTML 就试一下。
                    body = (r.text or "").strip()
                    if not body or "<html" in body[:500].lower():
                        continue
                    payload = body
                found: dict[str, int] = {}
                for mid, win in _model_pairs_from_payload(payload):
                    mid = _clean_model_id(mid)
                    if not mid:
                        continue
                    if mid not in found or win > found[mid]:
                        found[mid] = win
                if not found:
                    # 这个 URL 是 200 但解析不到模型，继续试下一个候选 URL。
                    continue
                return [{"id": mid, "context_window": found[mid]}
                        for mid in sorted(found, key=lambda s: s.lower())]
    except ModelError:
        raise
    except Exception as e:  # noqa: BLE001 —— 探测失败要变成人话，不把栈甩给界面
        raise ModelError(f"探测模型失败：{e}") from e
    if auth_error:
        raise ModelError(auth_error)
    if last_http_error:
        raise ModelError(last_http_error)
    if saw_response:
        raise ModelError("网关返回了响应，但没有可识别的模型列表；可以手动填写模型名")
    raise ModelError("这个网关没有 /models 接口，无法自动探测模型；可以手动填写模型名")


def probe_models(base_url: str, api_key: str = "") -> list[str]:
    """只要注册名列表的旧接口；新代码用 `probe_models_info` 拿窗口。"""
    return [x["id"] for x in probe_models_info(base_url, api_key)]


def _validate_manual_model(cfg, base: str, key: str, mid: str) -> None:
    """手动添加时用一次极短的聊天请求验证模型名/地址/Key。

    不走 `/models`，所以 Qwen 这类只有 chat 接口的网关也能添加。
    """
    from .llm import LLM, LLMError

    tmp = replace(cfg, api_key=key, fallback_api_key="", base_url=base,
                  model=mid, mock=False)
    try:
        LLM(tmp).ping(timeout=20, allow_empty=True)
    except LLMError as e:
        raise ModelError(f"模型 {mid} 验证失败：{e}") from e


def add_provider(cfg, name: str, base_url: str, api_key: str,
                 models: list[str], manual: bool = False) -> dict:
    """添加提供商：能探测就探测；网关没有 `/models` 时允许手动模型名。

    **网络探测必须在全局锁外做**：`probe_models` 可能等 20 秒（网关慢/超时），
    拿 `_LOCK` 等它会把另一个窗口的模型列表/切换一起卡死。

    `manual=True` 时不再要求 `/models` 返回模型列表：逐个用 `/chat/completions`
    做极小探活，验证通过才落库。这样不会把"只有聊天接口"的网关挡在门外。
    """
    base = _clean(base_url, 300)
    if not base:
        raise ModelError("请先填写网关地址")
    key = str(api_key or "").strip()
    picked: list[str] = []
    for m in models or []:
        mid = str(m or "").strip()
        if mid and mid not in picked:
            picked.append(mid)

    detected: dict[str, int] = {}
    if manual:
        if not key:
            raise ModelError("手动添加模型需要填写 API Key")
        if not picked:
            raise ModelError("请填写至少一个模型名")
        for mid in picked:
            _validate_manual_model(cfg, base, key, mid)
    else:
        info = probe_models_info(base, key)
        detected = {x["id"]: x.get("context_window", 0) for x in info}
        picked = [mid for mid in picked if mid in detected]
        if not picked:
            raise ModelError("没有选择任何可用的模型")
    with _LOCK:
        data = load(cfg)
        _repair_data(data)      # 老库先按当前生效提供商排好，再把新提供商放到最后
        pid = _new_provider_id()
        pname = _clean(name, 80) or _provider_name(base)
        porder = _next_provider_order(data["items"])
        for mid in picked:
            data["items"].append({
                "id": _new_id(),
                "name": mid,
                "base_url": base,
                "model": mid,
                "api_key": key,
                "note": "手动添加（网关没有模型列表）" if manual else "",
                "added": time.strftime("%Y-%m-%d"),
                "context_window": detected.get(mid, 0),
                "manual": bool(manual),
                "provider_id": pid,
                "provider_name": pname,
                "provider_order": porder,
                "enabled": True,
                "provider_enabled": True,
                "source": "",
            })
        _repair_data(data)
        save(cfg, data)
        result = public(cfg)
        result["saved_provider"] = pid
        return result


def refresh_providers(cfg, provider_id: str = "") -> dict:
    """重新探测已有提供商，把网关新出现的模型补进库。

    只增不删：网关偶尔少返回一条（限流/灰度）时，删掉用户已经改名、启停过的
    模型代价太大；下线的模型用户可以在卡片上自己删。

    与 add_provider 一样，**网络探测不能放在 `_LOCK` 里**：一次探测最多
    20 秒，期间别的窗口连模型列表都读不了。先在锁内取快照，锁外探测，
    再回锁内按最新库内容合并（期间别的窗口增删照样安全）。
    """
    with _LOCK:
        data = load(cfg)
        _repair_data(data)
        groups: dict[str, list[dict]] = {}
        for it in data["items"]:
            groups.setdefault(it["provider_id"], []).append(it)

        pid = str(provider_id or "").strip()
        if pid:
            if pid not in groups:
                raise ModelError("没找到这个提供商")
            targets = [pid]
        else:
            targets = list(groups)

        snapshot = []
        for target in targets:
            group = groups[target]
            snapshot.append({
                "id": target,
                "name": group[0]["provider_name"],
                "base": group[0]["base_url"],
                "key": group[0].get("api_key") or "",
                "order": group[0]["provider_order"],
                "manual": all(bool(x.get("manual")) for x in group),
            })

    refreshed: list[dict] = []
    detected_by_target: dict[str, list[dict]] = {}
    for target in snapshot:
        base = target["base"]
        if str(base).startswith("kernel://"):
            refreshed.append({"id": target["id"], "name": target["name"],
                              "added": 0, "error": "",
                              "skipped": "插件模型由插件同步"})
            continue
        if target.get("manual"):
            # 手动添加的提供商本来就没有 /models；自动刷新不要反复打它。
            refreshed.append({"id": target["id"], "name": target["name"],
                              "added": 0, "error": "",
                              "skipped": "手动模型，跳过 /models 探测"})
            continue
        if not str(base).strip():
            refreshed.append({"id": target["id"], "name": target["name"],
                              "added": 0, "error": "网关地址为空"})
            continue
        try:
            detected_by_target[target["id"]] = probe_models_info(base, target["key"])
        except ModelError as e:
            refreshed.append({"id": target["id"], "name": target["name"],
                              "added": 0, "error": str(e)})
            continue
        refreshed.append({"id": target["id"], "name": target["name"],
                          "added": 0, "error": ""})

    changed = False
    with _LOCK:
        data = load(cfg)
        _repair_data(data)
        by_id = {row["id"]: row for row in refreshed}
        for target in snapshot:
            detected = detected_by_target.get(target["id"])
            if detected is None:
                continue
            group = [x for x in data["items"]
                     if x["provider_id"] == target["id"]]
            if not group:
                continue                # 探测期间被另一个窗口删了
            by_model = {x["model"]: x for x in group}
            added = 0
            for row in detected:
                mid = row["id"]
                win = int(row.get("context_window") or 0)
                item = by_model.get(mid)
                if item is not None:
                    # 网关这次给了窗口：更新旧卡片上过期/为 0 的值，
                    # 压缩阈值和圆环都按这个数走。
                    if win and item.get("context_window") != win:
                        item["context_window"] = win
                        changed = True
                    continue
                data["items"].append({
                    "id": _new_id(),
                    "name": mid,
                    "base_url": group[0]["base_url"],
                    "model": mid,
                    "api_key": group[0].get("api_key") or "",
                    "note": "",
                    "added": time.strftime("%Y-%m-%d"),
                    "context_window": win,
                    "provider_id": target["id"],
                    "provider_name": group[0]["provider_name"],
                    "provider_order": group[0]["provider_order"],
                    "enabled": True,
                    "provider_enabled": True,
                    "source": "",
                })
                added += 1
                changed = True
            if added:
                row = by_id.get(target["id"])
                if row is not None:
                    row["added"] = added

        if changed:
            _repair_data(data)
            save(cfg, data)
        result = public(cfg)
        result["refreshed"] = refreshed
        return result


@_locked
def rename_model(cfg, mid: str, name: str) -> dict:
    """只改显示名；注册名 `model` 永远不动。"""
    data = load(cfg)
    item = _find(data, mid)
    item["name"] = _clean(name, 80) or item["model"]
    save(cfg, data)
    return public(cfg)


@_locked
def toggle_model(cfg, mid: str, enabled: bool) -> dict:
    data = load(cfg)
    item = _find(data, mid)
    old_data = copy.deepcopy(data)
    enabled = bool(enabled)
    switched = False
    if not enabled:
        others = [x for x in data["items"]
                  if x["id"] != item["id"] and _effective(x)]
        if not others:
            raise ModelError("至少保留一个可用的模型（提供商也要处于启用状态）")
        item["enabled"] = False
        if data["active"] == item["id"]:
            data["active"] = others[0]["id"]
            switched = True
    else:
        if not item.get("provider_enabled", True):
            raise ModelError("这个模型所属的提供商已停用，先启用提供商")
        item["enabled"] = True
    _repair_data(data)
    try:
        save(cfg, data)
        if switched:
            return activate(cfg, data["active"])
    except Exception:
        try:
            save(cfg, old_data)
        except Exception as e:  # noqa: BLE001
            from . import log

            log.warn("models/toggle", f"启停失败后回滚模型库也失败：{e}")
        raise
    return public(cfg)


@_locked
def toggle_provider(cfg, provider_id: str, enabled: bool) -> dict:
    """启用/停用一个提供商：保留 Key 和模型，只是不参与选择/调用。"""
    data = load(cfg)
    group = [x for x in data["items"] if x["provider_id"] == provider_id]
    if not group:
        raise ModelError("没找到这个提供商")
    old_data = copy.deepcopy(data)
    old_active = data.get("active")
    enabled = bool(enabled)
    switched = False
    if not enabled:
        others = [x for x in data["items"]
                  if x["provider_id"] != provider_id and _effective(x)]
        if not others:
            raise ModelError("至少保留一个可用的提供商")
    for x in group:
        x["provider_enabled"] = enabled
    if not enabled and old_active in {x["id"] for x in group}:
        data["active"] = others[0]["id"]
        switched = True
    _repair_data(data)
    if data.get("active") != old_active:
        switched = True
    try:
        save(cfg, data)
        if switched:
            return activate(cfg, data["active"])
    except Exception:
        try:
            save(cfg, old_data)
        except Exception as e:  # noqa: BLE001
            from . import log

            log.warn("models/toggle_provider", f"启停失败后回滚模型库也失败：{e}")
        raise
    return public(cfg)


@_locked
def rename_provider(cfg, provider_id: str, name: str) -> dict:
    data = load(cfg)
    group = [x for x in data["items"] if x["provider_id"] == provider_id]
    if not group:
        raise ModelError("没找到这个提供商")
    pname = _clean(name, 80) or group[0]["provider_name"]
    for x in group:
        x["provider_name"] = pname
    _repair_data(data)
    save(cfg, data)
    return public(cfg)


@_locked
def reorder_providers(cfg, ids: list[str]) -> dict:
    data = load(cfg)
    current = _provider_ids(data)
    want = [str(x or "").strip() for x in (ids or []) if str(x or "").strip()]
    if len(want) != len(current) or set(want) != set(current):
        raise ModelError("提供商顺序和当前列表对不上，请刷新后重试")
    order = {pid: i for i, pid in enumerate(want)}
    for x in data["items"]:
        x["provider_order"] = order[x["provider_id"]]
    _repair_data(data)
    save(cfg, data)
    return public(cfg)


@_locked
def delete_provider(cfg, provider_id: str) -> dict:
    data = load(cfg)
    group = [x for x in data["items"] if x["provider_id"] == provider_id]
    if not group:
        raise ModelError("没找到这个提供商")
    kept = [x for x in data["items"] if x["provider_id"] != provider_id]
    if not kept:
        raise ModelError("这是最后一个提供商，删掉就没得用了")
    if not any(_effective(x) for x in kept):
        raise ModelError("删除后没有可用的模型，请先启用别的提供商的模型")
    removed_ids = {x["id"] for x in group}
    old_data = copy.deepcopy(data)
    switched = data["active"] in removed_ids
    data["items"] = kept
    if switched:
        first = next(x for x in kept if _effective(x))
        data["active"] = first["id"]
    _repair_data(data)
    try:
        save(cfg, data)
        if switched:
            return activate(cfg, data["active"])
    except Exception:
        try:
            save(cfg, old_data)
        except Exception as e:  # noqa: BLE001
            from . import log

            log.warn("models/delete_provider", f"删除失败后回滚模型库也失败：{e}")
        raise
    return public(cfg)
