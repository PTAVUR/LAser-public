"""模型库：一个程序里存多套接入配置，随时切换。

## 为什么不是把 .env 拆成几份

`.env` 的语义是**单值**：`OPENAI_API_KEY` 只有一个。而"我有几个能用的模型"
是个**集合**。硬塞进 .env（`MODEL_1=` `MODEL_2=`）等于把结构化的东西压进扁平键值对，
删一条要重排编号、改一条要跨行匹配 —— 随便一个手滑整份就乱。

所以分工是：

| 文件 | 存什么 | 谁写 |
|---|---|---|
| `models.json` | **库**：每条的名字、地址、Key、模型名 | 设置页 / 右下角切换器 |
| `.env` | **现在用哪一条**（三个键） | `apply_settings`（原有的热更新那套） |

切模型 = 把库里某一条写进 `.env`。这样所有读 `CONFIG.model` 的老代码一行都不用改，
"保存后立刻生效"的行为也和以前完全一致。

## Key 是明文

和 `.env` 一样放在程序目录里。这是有意的：这套程序本来就要求用户把 Key 存在本机。
但要知道两件事 —— 别把它提交进任何仓库；要把程序目录发给别人之前先删掉这个文件。

## 一条不变量

**库里至少有一条，且 `active` 永远指向存在的那一条。** 删到最后一条会拒绝，
删掉当前生效的那条会自动切到第一条。少了这条保证，界面会出现"没有任何模型可选"
的状态，而用户没法从界面上恢复。
"""
from __future__ import annotations

import functools
import json
import re
import secrets
import threading
import time
from pathlib import Path

from .context_window import clamp_window, limit_for, resolve_limit

MODELS_FILE = "models.json"
SCHEMA_VERSION = 1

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


def _clean(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _from_config(cfg) -> dict:
    """把 .env 里当前那份配置变成库里的一条。"""
    model = _clean(getattr(cfg, "model", ""), 120) or "默认模型"
    return {
        "id": _new_id(),
        "name": model,
        "base_url": _clean(getattr(cfg, "base_url", ""), 300),
        "model": model,
        "api_key": str(getattr(cfg, "own_key", lambda: "")() or "").strip(),
        "note": "",
        "added": time.strftime("%Y-%m-%d"),
        # 0 = 不知道，按模型名推断（见 app/context_window.py）。这里不能抄
        # `.env` 里的 CONTEXT_WINDOW：那是兜底默认，抄进来就变成"这条模型声明了"。
        "context_window": 0,
    }


def _normalize_item(raw: dict, cfg) -> dict:
    item = raw if isinstance(raw, dict) else {}
    model = _clean(item.get("model"), 120) or _clean(getattr(cfg, "model", ""), 120)
    return {
        "id": _clean(item.get("id"), 40) or _new_id(),
        "name": _clean(item.get("name"), 80) or model or "未命名模型",
        "base_url": _clean(item.get("base_url"), 300) or "https://api.deepseek.com/v1",
        "model": model or "deepseek-chat",
        "api_key": str(item.get("api_key") or "").strip(),
        "note": _clean(item.get("note"), 200),
        "added": _clean(item.get("added"), 40) or time.strftime("%Y-%m-%d"),
        # 这条是从哪儿来的：空 = 用户自己加的；`plugin:xxx` = 插件注册的，
        # 插件卸载/更新时由 reconcile 收拾，不会跟用户手填的混在一起。
        "source": _clean(item.get("source"), 80),
        # 这条模型的实际上下文窗口。0 = 不知道，交给内置名表/兜底去推。
        # 为什么存在条目上而不是全局：用户可能接一个 8K 的本地小模型和
        # 一个 1M 的 Gemini，同一个 `.env` 装不下两个窗口。
        "context_window": clamp_window(item.get("context_window")),
    }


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
                    if active not in {it["id"] for it in clean}:
                        active = clean[0]["id"]
                    return {"version": SCHEMA_VERSION, "active": active, "items": clean}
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
    path = _cfg_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        # 缩进写：用户可能自己打开看一眼，一行 JSON 没法读也没法改。
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        tmp.replace(path)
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
    mine = f"plugin:{plugin_id}"
    wanted = {}
    for m in models:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        wanted[f"{provider}/{mid}"] = m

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
            kept.append(item)
            wanted.pop(item["model"])
        else:
            changed = True            # 插件不再提供这个模型了，删掉

    for model_id, m in wanted.items():
        kept.append({
            "id": _new_id(),
            "name": str(m.get("name") or model_id)[:80],
            "base_url": f"kernel://{plugin_id}",
            "model": model_id,
            "api_key": "",
            "note": f"由插件 {plugin_id} 提供",
            "added": time.strftime("%Y-%m-%d"),
            "source": mine,
            # 插件在 `defineModel` 里声明的窗口。拿不到就是 0，界面/圆环会按名推断。
            "context_window": clamp_window(m.get("contextWindow")),
        })
        changed = True

    if changed:
        data["items"] = kept
        if data["active"] not in {i["id"] for i in kept} and kept:
            data["active"] = kept[0]["id"]
        save(cfg, data)
    return sum(1 for i in data["items"] if i.get("source") == mine)


@_locked
def drop_from_plugin(cfg, plugin_id: str) -> None:
    """插件停了/卸了：把它那批模型从库里摘掉。

    为什么不留在库里当"离线占位"：那些条目点一下会报"插件没运行"，
    而用户在列表里根本区分不出它和一条真的坏配置。
    """
    data = load(cfg)
    mine = f"plugin:{plugin_id}"
    kept = [i for i in data["items"] if i.get("source") != mine]
    if len(kept) == len(data["items"]):
        return
    if not kept:
        return                        # 只剩插件模型的极端情况：留着，别把库清空
    data["items"] = kept
    if data["active"] not in {i["id"] for i in kept}:
        data["active"] = kept[0]["id"]
    save(cfg, data)


def public(cfg) -> dict:
    """给界面看的版本：**不返回明文 Key**，只给打码和"有没有 Key"。

    为什么不返回明文：设置页从来不会回填完整 Key（那条规矩是既定的），
    切换器更不需要。明文只在"用户自己打开 models.json"时可见。
    """
    from .config import mask_key

    data = load(cfg)
    items = []
    for it in data["items"]:
        key = it.get("api_key") or ""
        # 生效窗口：条目自己填的 → 按名字推断 → `.env` 兜底。界面上要显示
        # "这条模型到底按多大窗口算"，所以每条都算好一起给。
        eff = resolve_limit(it.get("context_window"), it["model"],
                            getattr(cfg, "context_window", 0))[0]
        items.append({
            "id": it["id"],
            "name": it["name"],
            "base_url": it["base_url"],
            "model": it["model"],
            "note": it.get("note", ""),
            "added": it.get("added", ""),
            "has_key": bool(key),
            "key_masked": mask_key(key) if key else "",
            # 插件提供的模型（kernel://…）本来就没有 Key，界面不该说"未配 Key"
            "is_plugin": str(it["base_url"]).startswith("kernel://"),
            "source": it.get("source", ""),
            "context_window": it.get("context_window", 0),
            "context_window_effective": eff,
        })
    active = next((x for x in items if x["id"] == data["active"]), None)
    active_win, active_src = limit_for(cfg)
    return {"active": data["active"], "items": items,
            "current": active, "path": str(_cfg_path(cfg)),
            # 底部圆环一打开就要显示"窗口多大"，不必等第一次请求/打开会话
            "active_context_window": active_win,
            "active_context_source": active_src}


def _find(data: dict, mid: str) -> dict:
    for it in data["items"]:
        if it["id"] == mid:
            return it
    raise ModelError(f"模型库里没有 {mid} 这一条（可能在另一个窗口删掉了）")


@_locked
def upsert(cfg, payload: dict) -> dict:
    """新增或修改一条。`id` 为空就是新增。

    `api_key` 的两种"没填"要分清：
    - 不传（None）→ 保持原值（编辑时前端不回填 Key，这是常态）
    - 传空串（""）→ 明确表示"清空，改用它自己的备用 Key"
    """
    data = load(cfg)
    mid = _clean((payload or {}).get("id"), 40)
    model = _clean((payload or {}).get("model"), 120)
    if not model:
        raise ModelError("模型名称不能为空")

    raw_key = (payload or {}).get("api_key")

    if mid:
        item = _find(data, mid)
        old_model = item["model"]
        item["name"] = _clean((payload or {}).get("name"), 80) or model
        item["model"] = model
        # 换了模型名又没显式给窗口：原来那个数已经不成立，交回给推断。
        if model != old_model and (payload or {}).get("context_window") is None:
            item["context_window"] = 0
        item["base_url"] = _clean((payload or {}).get("base_url"), 300) or item["base_url"]
        # note 和 api_key 一样分"没传"与"传空"：编辑表单不带 note 时不能把
        # 插件写的"由插件 xxx 提供"抹成空串（source 却还留着，数据自相矛盾）。
        if (payload or {}).get("note") is not None:
            item["note"] = _clean((payload or {}).get("note"), 200)
        if raw_key is not None:
            item["api_key"] = str(raw_key).strip()
        # 窗口：不传（None）就保持原值 —— 编辑表单从不回填它，
        # 每次保存都当成"没填"会把插件同步来的真值抹成 0。
        if (payload or {}).get("context_window") is not None:
            item["context_window"] = clamp_window((payload or {}).get("context_window"))
    else:
        item = {
            "id": _new_id(),
            "name": _clean((payload or {}).get("name"), 80) or model,
            "model": model,
            "base_url": _clean((payload or {}).get("base_url"), 300)
            or "https://api.deepseek.com/v1",
            "api_key": str(raw_key or "").strip(),
            "note": _clean((payload or {}).get("note"), 200),
            "added": time.strftime("%Y-%m-%d"),
            "context_window": clamp_window((payload or {}).get("context_window")),
        }
        data["items"].append(item)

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
    data["items"] = [x for x in data["items"] if x["id"] != item["id"]]
    switched = False
    if data["active"] == item["id"]:
        data["active"] = data["items"][0]["id"]
        switched = True
    save(cfg, data)
    if switched:
        activate(cfg, data["active"])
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
    try:
        apply_settings(item["api_key"], item["base_url"], item["model"], mock=False)
    except OSError as e:
        raise ModelError(f"写入配置失败（{_cfg_path(cfg).parent / '.env'}）：{e}") from e

    data["active"] = item["id"]
    save(cfg, data)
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
    old_model = item["model"]
    item["base_url"] = _clean(getattr(cfg, "base_url", ""), 300) or item["base_url"]
    item["model"] = _clean(getattr(cfg, "model", ""), 120) or item["model"]
    own = str(getattr(cfg, "own_key", lambda: "")() or "").strip()
    if own:
        item["api_key"] = own
    if item["model"] != old_model and not item.get("source"):
        # 模型换了，旧窗口就不成立了（deepseek 128K → gemini 1M 差 8 倍）。
        # 清零交给按名字推断，而不是把上一个模型的窗口带过来。
        item["context_window"] = 0
    # 名字是不是"自动跟着模型名走"的，要看**改之前**的模型名。
    # 拿改之后的值去比没意义（那个瞬间两者必然相等或都不相等），结果就是
    # 用户在设置页把模型从 A 改成 B，列表里那条还叫 A。
    if not item.get("name") or item["name"] == old_model:
        item["name"] = item["model"]
    save(cfg, data)
    return public(cfg)
