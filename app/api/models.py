"""`/api/models`：模型库的增删改与切换。

和 `/api/settings` 的分工要说清楚，否则两边会打架：

- `/api/settings` 管**当前这一条**（Key / 地址 / 模型名），写 .env；
- `/api/models` 管**库**（有几条、叫什么、切哪条），写 models.json。

在设置页里直接改 Key 时，两处都要动 —— `api/settings.py` 保存后已在
服务端顺手 `sync_active()` 把 .env 的新值回写给"正在用的那一条"，
不需要前端再补一发（2026-11-22 审查时确认：曾经的 `POST /api/models/sync`
路由没有任何调用方，已删；`sync_active` 函数仍被 settings 使用）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..config import CONFIG
from ..models import ModelError
from ..models import activate as model_activate
from ..models import delete as model_delete
from ..models import public as model_public
from ..models import upsert as model_upsert

router = APIRouter()


@router.get("/api/models")
def list_models():
    """库里的全部模型 + 当前生效的那条。Key 只给打码。"""
    return model_public(CONFIG)


@router.post("/api/models")
def save_model(payload: dict):
    """新增（不带 id）或修改（带 id）一条。

    `api_key` 不传 = 保持原值；传空串 = 清空（改用它自己的备用 Key）。
    """
    try:
        data = model_upsert(CONFIG, payload or {})
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    # 新增的那条要不要立刻切过去由用户决定，所以这里把 settings 一起给出去：
    # 前端拿到就能同步头部徽章和设置页表单，不用再请求一次。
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

    返回里带 `settings`（CONFIG.public()）：界面顶部的模型徽章、设置页的
    Key/地址/模型三个输入框都要跟着变，不带就得再请求一次。
    """
    mid = str((payload or {}).get("id") or "").strip()
    if not mid:
        raise HTTPException(400, "没说是哪一条")
    try:
        data = model_activate(CONFIG, mid)
    except ModelError as e:
        raise HTTPException(400, str(e)) from e
    return {**data, "settings": CONFIG.public()}
