"""OpenDesign 桥接设置接口。

这些接口只允许本机桌面窗口访问（在 app/server.py 的 desktop-only 列表里）。
原因很直接：关联动作会执行用户选中的本机程序，不能由手机远程触发。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .. import opendesign
from .remote import desktop_authorized

router = APIRouter()


def _require_desktop(request: Request) -> None:
    """中间件之外再查一次：这些接口会执行本机程序，不能只靠单点门禁。"""
    if not desktop_authorized(request):
        raise HTTPException(403, "OpenDesign 只允许在电脑桌面窗口操作")


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, opendesign.OpenDesignError):
        return HTTPException(400, str(e))
    return HTTPException(500, f"{type(e).__name__}: {e}")


@router.get("/api/opendesign/status", dependencies=[Depends(_require_desktop)])
async def status(refresh: int = 0):
    try:
        return await run_in_threadpool(opendesign.status, bool(refresh))
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.post("/api/opendesign/connect", dependencies=[Depends(_require_desktop)])
async def connect(payload: dict):
    folder = str((payload or {}).get("folder") or "").strip()
    if not folder:
        raise HTTPException(400, "请选择 OpenDesign 安装目录")
    try:
        return await run_in_threadpool(opendesign.connect, folder)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.post("/api/opendesign/test", dependencies=[Depends(_require_desktop)])
async def test():
    try:
        return await run_in_threadpool(opendesign.test)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.post("/api/opendesign/call", dependencies=[Depends(_require_desktop)])
async def call(payload: dict):
    body = payload or {}
    tool = str(body.get("tool") or "").strip()
    if not tool:
        raise HTTPException(400, "缺少 tool")
    arguments = body.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise HTTPException(400, "arguments 必须是 JSON 对象")
    timeout = body.get("timeout", 120)
    try:
        timeout = max(1.0, min(600.0, float(timeout)))
    except (TypeError, ValueError):
        raise HTTPException(400, "timeout 必须是数字") from None
    try:
        return await run_in_threadpool(
            opendesign.call, tool, arguments, timeout)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.get("/api/opendesign/resources", dependencies=[Depends(_require_desktop)])
async def resources(kind: str = ""):
    try:
        items = await run_in_threadpool(opendesign.resources, kind)
        return {"resources": items, "count": len(items)}
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.post("/api/opendesign/resource", dependencies=[Depends(_require_desktop)])
async def resource(payload: dict):
    uri = str((payload or {}).get("uri") or "").strip()
    if not uri:
        raise HTTPException(400, "缺少 uri")
    try:
        max_chars = int((payload or {}).get("max_chars") or 20000)
    except (TypeError, ValueError):
        raise HTTPException(400, "max_chars 必须是数字") from None
    try:
        return await run_in_threadpool(opendesign.read_resource, uri, max_chars)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e


@router.post("/api/opendesign/disconnect", dependencies=[Depends(_require_desktop)])
async def disconnect():
    try:
        return await run_in_threadpool(opendesign.disconnect)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from e
