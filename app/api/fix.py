"""`/api/fix` 相关路由。"""
from __future__ import annotations


from fastapi import APIRouter, HTTPException

from .. import fixer, fixstore
from ..config import (CONFIG, apply_fix_settings)

router = APIRouter()



@router.get("/api/fix")
def get_fix_config():
    """修错助手的配置（Key 只露尾号）+ 是否可用。"""
    return fixer.public(CONFIG)


@router.post("/api/settings/fix")
def save_fix_config(payload: dict):
    """保存修错模型配置。`clear=true` 显式清空 Key（退回"未配置"）。"""
    mode = str(payload.get("mode") or "free").strip().lower()
    if mode not in ("free", "main", "custom"):
        mode = "free"
    key = str(payload.get("api_key") or "").strip()
    base = str(payload.get("base_url") or "").strip()
    model = str(payload.get("model") or "").strip()

    clear = bool(payload.get("clear"))
    if mode == "free":
        # 免费模式的地址/Key/模型是**内置只读**的：无论前端传了什么，都不落盘。
        # 这样"只读"就不只是界面上的禁用属性，接口层也拦住了。
        base = CONFIG.fix_base_url
        model = CONFIG.fix_model
        if clear:
            key = ""                     # clear=true 必须真的清掉，不能把旧 Key 又留下
        elif not key:
            key = CONFIG.fix_api_key
    elif mode == "custom":
        # custom 缺地址/模型就是配置不完整；不要悄悄回退主配置。
        base = base or (CONFIG.fix_base_url or "").strip()
        model = model or (CONFIG.fix_model or "").strip()
        if not base:
            raise HTTPException(400, "自定义修错模式需要填接口地址")
        if not model:
            raise HTTPException(400, "自定义修错模式需要填模型名")
        if clear:
            key = ""
        elif not key:
            key = CONFIG.fix_api_key
    elif clear:
        key = ""
    elif not key:
        key = CONFIG.fix_api_key        # 表单留空 = 沿用（和主配置一样的手感）

    try:
        apply_fix_settings(key, base, model, mode)
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    return {"ok": True, **fixer.public(CONFIG)}


@router.post("/api/fix/test")
def test_fix_config(payload: dict):
    """拿表单里的值真的发一次请求，不落盘。填错 Key 时能立刻知道。

    不能用 `fixer.ask()` 测：首轮会被跑题拦截，测试语"回一个字"根本到不了
    模型，接口却显示连接成功。这里走 `fixer.ping()`，专做连通性探测。
    """
    tmp = fixer._cfg_for_test(
        CONFIG,
        str(payload.get("api_key") or "").strip(),
        str(payload.get("base_url") or "").strip(),
        str(payload.get("model") or "").strip(),
        str(payload.get("mode") or "").strip(),
    )
    try:
        r = fixer.ping(tmp)
    except fixer.FixConfigError as e:
        return {"ok": False, "error": str(e)}
    except fixer.FixError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "reply": (r.get("reply") or "")[:80], "model": r.get("model", "")}


@router.post("/api/fix/chat")
def fix_chat(payload: dict):
    """修错对话。`messages` 是完整历史，`error` 是触发这次求助的报错原文。"""
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(400, "messages 不能为空")
    if len(messages) > 30:
        messages = messages[-30:]
    total = sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict))
    if total > 40000:
        raise HTTPException(400, "对话太长了，开一个新的修错窗口再说")
    error_text = str(payload.get("error") or "")
    try:
        r = fixer.ask(CONFIG, messages, error_text)
    except fixer.FixConfigError as e:
        # 缺 Key / 地址 / 模型是用户能自己修的配置问题：400，不要报成上游 502。
        raise HTTPException(400, str(e)) from e
    except fixer.FixError as e:
        # 其余（连不上、限额、上游拒绝）才是 502。
        raise HTTPException(502, str(e)) from e

    # 成功的问答才落盘：失败的那些"没配上 Key""连不上"没有回看价值，
    # 还会把同一个指纹的干净记录冲掉。
    fp = ""
    try:
        if not r.get("blocked"):
            convo = [{"role": m.get("role"), "content": m.get("content")}
                     for m in messages if isinstance(m, dict)]
            convo.append({"role": "assistant", "content": r.get("reply", "")})
            fp = fixstore.save(error_text, convo, r.get("model", ""))
    except Exception:  # noqa: BLE001  存不下不该让这次回答失败
        fp = ""
    return {"ok": True, **r, "fingerprint": fp}


@router.get("/api/fix/history")
def get_fix_history(error: str = "", fp: str = ""):
    """按错误原文/指纹取一条记录；都不传就返回最近的列表 + 总数。"""
    if error or fp:
        data = fixstore.load(error_text=error, fp=fp)
        if not data:
            return {"found": False, "fingerprint": fixstore.fingerprint(error) if error else fp}
        return {"found": True, "record": data}
    return {"count": fixstore.count(), "items": fixstore.recent(20)}


@router.post("/api/fix/history/clear")
def clear_fix_history():
    """清空修错记录。只删 workspace/fix_history 里的 json，不碰别的。"""
    return {"ok": True, "deleted": fixstore.clear()}
