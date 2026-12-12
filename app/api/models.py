"""`/api/models`：模型库的增删改与切换。

和 `/api/settings` 的分工要说清楚，否则两边会打架：

- `/api/settings` 管**当前这一条**（Key / 地址 / 模型名），写 .env；
- `/api/models` 管**库**（提供商、模型、开关、排序、切哪条），写 models.json。

在设置页里直接改 Key 时，两处都要动 —— `api/settings.py` 保存后已在
服务端顺手 `sync_active()` 把 .env 的新值回写给"正在用的那一条"，
不需要前端再补一发（2026-11-22 审查时确认：曾经的 `POST /api/models/sync`
路由没有任何调用方，已删；`sync_active` 函数仍被 settings 使用）。

新版界面只走提供商/模型这组接口：探测网关、添加提供商、启停模型、改显示名、
提供商排序。`POST /api/models`（旧版扁平新增/编辑）保留给兼容调用。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..config import CONFIG
from ..models import ModelError
from ..models import activate as model_activate
from ..models import add_provider as model_add_provider
from ..models import delete as model_delete
from ..models import delete_provider as model_delete_provider
from ..models import probe_models_info
from ..models import public as model_public
from ..models import refresh_providers as model_refresh_providers
from ..models import rename_model as model_rename
from ..models import rename_provider as model_rename_provider
from ..models import reorder_providers as model_reorder_providers
from ..models import toggle_model as model_toggle
from ..models import toggle_provider as model_toggle_provider
from ..models import upsert as model_upsert

router = APIRouter()


@router.get("/api/models")
def list_models():
    """库里的全部提供商/模型 + 当前生效的那条。Key 只给打码。"""
    return model_public(CONFIG)


@router.post("/api/models")
def save_model(payload: dict):
    """兼容旧调用：新增（不带 id）或修改（带 id）一条扁平模型。

    `api_key` 不传 = 保持原值；传空串 = 清空（改用它自己的备用 Key）。
    """
    try:
        data = model_upsert(CONFIG, payload or {})
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    # 新增的那条要不要立刻切过去由用户决定，所以这里把 settings 一起给出去：
    # 前端拿到就能同步表单，不用再请求一次。
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/probe")
def probe_models_api(payload: dict):
    """只探测、不落库：添加提供商表单点「探测模型」时走这里。

    返回的 `models` 就是网关给的注册名，后续保存只接受这份清单里的名字。
    """
    try:
        info = probe_models_info(
            str((payload or {}).get("base_url") or ""),
            str((payload or {}).get("api_key") or ""),
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True,
            "models": [x["id"] for x in info],
            # 界面用它显示每个模型的窗口；保存时后端会重新探测一遍并按 id 取值。
            "details": info}


@router.post("/api/models/providers")
def add_provider(payload: dict):
    """添加提供商：后端会再探测一次，确保注册名真的来自网关。"""
    body = payload or {}
    try:
        data = model_add_provider(
            CONFIG,
            str(body.get("name") or ""),
            str(body.get("base_url") or ""),
            str(body.get("api_key") or ""),
            [str(x) for x in (body.get("models") or [])],
            manual=bool(body.get("manual")),
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/providers/refresh")
def refresh_providers(payload: dict):
    """重新探测已有提供商；不传 id 就全部探测（插件提供商自动跳过）。"""
    try:
        data = model_refresh_providers(
            CONFIG, str((payload or {}).get("id") or ""))
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/providers/rename")
def rename_provider(payload: dict):
    body = payload or {}
    try:
        data = model_rename_provider(
            CONFIG,
            str(body.get("id") or ""),
            str(body.get("name") or ""),
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return data


@router.post("/api/models/providers/delete")
def delete_provider(payload: dict):
    body = payload or {}
    try:
        data = model_delete_provider(CONFIG, str(body.get("id") or ""))
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/providers/order")
def reorder_providers(payload: dict):
    body = payload or {}
    try:
        data = model_reorder_providers(
            CONFIG, [str(x) for x in (body.get("ids") or [])])
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return data


@router.post("/api/models/rename")
def rename_model(payload: dict):
    """只改显示名；注册名由网关决定，不在这里改。"""
    body = payload or {}
    try:
        data = model_rename(
            CONFIG,
            str(body.get("id") or ""),
            str(body.get("name") or ""),
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return data


@router.post("/api/models/providers/toggle")
def toggle_provider(payload: dict):
    body = payload or {}
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(400, "enabled 必须是 true/false")
    try:
        data = model_toggle_provider(
            CONFIG,
            str(body.get("id") or ""),
            body["enabled"],
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/toggle")
def toggle_model(payload: dict):
    body = payload or {}
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(400, "enabled 必须是 true/false")
    try:
        data = model_toggle(
            CONFIG,
            str(body.get("id") or ""),
            body["enabled"],
        )
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/delete")
def delete_model(payload: dict):
    mid = str((payload or {}).get("id") or "").strip()
    if not mid:
        raise HTTPException(400, "没说是哪一条")
    try:
        data = model_delete(CONFIG, mid)
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    # 删掉的正好是当前那条时，后端会自动切到第一条 —— 界面要跟着变，
    # 所以这里也把 settings 带上（和 activate 保持同一形状，前端一套代码处理）。
    return {**data, "settings": CONFIG.public()}


@router.post("/api/models/activate")
def activate_model(payload: dict):
    """切到这条：写 .env + 热更新内存配置，**下一条消息就用新模型**。

    返回里带 `settings`（CONFIG.public()）：设置页的 Key/地址/模型三个输入框
    都要跟着变，不带就得再请求一次。
    """
    mid = str((payload or {}).get("id") or "").strip()
    if not mid:
        raise HTTPException(400, "没说是哪一条")
    try:
        data = model_activate(CONFIG, mid)
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}
