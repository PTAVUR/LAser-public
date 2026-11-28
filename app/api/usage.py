"""`/api/usage`：用量台账（这一轮之外的"这段会话 / 这周用了多少"）。

数据来自 `app/usage.py` 记的 JSONL。这里只读不写 —— 记一条是在执行器收尾时做的，
权限和"谁都能查"分开：查用量是纯读接口，不涉及任何凭据。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import usage as usage_log

router = APIRouter()


@router.get("/api/usage/summary")
def usage_summary(days: int = 7, conv: str = ""):
    """近 N 天的合计 + 按天 + 按模型；带 `conv` 就只看那一段会话。"""
    try:
        return usage_log.summary(days=days, conv_id=conv)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"读不到用量记录：{e}") from e
