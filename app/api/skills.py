"""`/api/skills` 相关路由。"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException

from .. import state
from ..config import (CONFIG, apply_skills)
from ..skills import (SkillError, purge_trash, remove_skill,
                      restore_skill, skill_list, trash_items)

router = APIRouter()



@router.get("/api/skills")
def get_skills():
    """技能清单：有哪些、开没开、能不能用（不可用会带原因）。

    返回的不只是"用户勾了什么" —— 停用的技能也在列表里，否则界面上
    重新启用时就没有东西可点。
    """
    skills = skill_list(CONFIG)
    return {
        "root": str(CONFIG.skills_root),
        "exists": CONFIG.skills_root.is_dir(),
        "skills": skills,
        "trash": trash_items(CONFIG),
        "enabled": [s["id"] for s in skills if s["enabled"] and s["available"]],
        "tools": [n for s in skills if s["enabled"] and s["available"] for n in s["tools"]],
    }


@router.post("/api/skills")
def save_skills(payload: dict):
    """启用/停用技能：校验 → 补依赖 → 写 .env → 重建注册表，**立刻生效**。

    正在跑的任务不受影响（它握着旧的注册表），下一次运行就用新的。
    """
    ids = payload.get("enabled")
    if not isinstance(ids, list):
        raise HTTPException(400, "enabled 必须是技能 id 数组")
    try:
        final, added = apply_skills([str(i) for i in ids])
    except SkillError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e

    reg = state.rebuild_registry()
    return {
        "ok": True,
        "enabled": final,
        "auto_enabled": added,      # 依赖被自动带上的，界面要提示一句
        "skills": skill_list(CONFIG),
        "trash": trash_items(CONFIG),
        "exists": CONFIG.skills_root.is_dir(),
        "root": str(CONFIG.skills_root),
        "tools": reg.names(),
    }


@router.post("/api/skills/remove")
def remove_skill_api(payload: dict):
    """卸载技能：把目录移进 `skills/.trash/`，**不直接删**。

    两种粒度：
    - `{"id": "travel"}`：整个技能；
    - `{"id": "teach", "sub": "cpp"}`：只卸载教学里的一门课（那门课是子目录）。

    卸载后同步把 `.env` 的 `SKILLS` 里对应项去掉 —— 否则下次启动会去找一个
    已经不存在的技能，界面上还会挂着一条"不可用"。
    """
    sid = str(payload.get("id") or "").strip()
    sub = str(payload.get("sub") or "").strip()
    if not sid:
        raise HTTPException(400, "id 不能为空")
    try:
        info = remove_skill(CONFIG, sid, sub)
    except SkillError as e:
        raise HTTPException(400, str(e)) from e

    try:
        final, _added = apply_skills(info["specs"])
    except OSError as e:
        raise HTTPException(500, f"目录已移入回收站，但写配置失败（{CONFIG.env_path}）：{e}") from e
    except SkillError as e:
        raise HTTPException(500, f"目录已移入回收站，但重算启用状态失败：{e}") from e

    reg = state.rebuild_registry()
    return {
        "ok": True,
        "exists": CONFIG.skills_root.is_dir(),
        "root": str(CONFIG.skills_root),
        "removed": {"id": info["id"], "sub": info["sub"], "title": info["title"]},
        "trash_name": info["trash"],
        "enabled": final,
        "skills": skill_list(CONFIG),
        "trash": trash_items(CONFIG),
        "tools": reg.names(),
    }


@router.post("/api/skills/restore")
def restore_skill_api(payload: dict):
    """从回收站还原。还原后**不自动启用** —— 先让用户看到它回来了，再自己勾。"""
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name 不能为空")
    try:
        info = restore_skill(CONFIG, name)
    except SkillError as e:
        raise HTTPException(400, str(e)) from e
    reg = state.rebuild_registry()
    return {
        "ok": True,
        "exists": CONFIG.skills_root.is_dir(),
        "root": str(CONFIG.skills_root),
        "restored": info,
        "skills": skill_list(CONFIG),
        "trash": trash_items(CONFIG),
        "tools": reg.names(),
    }


@router.post("/api/skills/purge")
def purge_trash_api(payload: dict):
    """彻底删除回收站里的东西。**这一步不可恢复**，所以必须显式带 confirm=true。"""
    if payload.get("confirm") is not True:
        raise HTTPException(400, "彻底删除需要确认：请传 confirm=true")
    name = str(payload.get("name") or "").strip()
    try:
        n = purge_trash(CONFIG, name)
    except SkillError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "deleted": n, "trash": trash_items(CONFIG)}


def _count_files(root: Path, cap: int = 5000) -> int:
    """读区里有多少文件（浅层统计，够给用户一个"有没有东西"的反馈就行）。"""
    try:
        n = 0
        for _, _, files in os.walk(root):
            n += len(files)
            if n >= cap:
                return n
        return n
    except OSError:
        return 0
