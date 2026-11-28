"""`/api/music` 相关路由。"""
from __future__ import annotations


from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import music
from ..music import MusicError

router = APIRouter()



def _music_fail(e: MusicError) -> HTTPException:
    """音乐错误统一成 4xx/5xx + 结构化 detail，前端好按码给不同提示。"""
    return HTTPException(e.status, detail={"code": e.code, "message": e.message})


@router.get("/api/music/recommend")
def music_recommend(limit: int = 12):
    try:
        return {"items": music.recommend(limit)}
    except MusicError as e:
        raise _music_fail(e) from e


@router.get("/api/music/search")
def music_search(q: str = "", limit: int = 12):
    """搜歌。纯数字时按歌曲 id 直接查 —— 用户手里有 186016 这种号时不必再搜名字。"""
    keyword = (q or "").strip()
    if not keyword:
        raise HTTPException(400, "要搜点什么？歌名、歌手或歌曲 id 都行")
    try:
        if keyword.isdigit():
            item = music.detail(int(keyword))
            return {"mode": "id", "items": [item]}
        return {"mode": "keyword", "items": music.search(keyword, limit)}
    except MusicError as e:
        raise _music_fail(e) from e


@router.get("/api/music/stream")
def music_stream(id: str, request: Request):
    """把音频流转给浏览器：透传 Range，播放地址在服务端现取。

    前端在真正播放前会先探一次（Range: bytes=0-0），
    所以"VIP / 已下架 / 站点异常"能变成一句人话，而不是 <audio> 的一声闷响。
    """
    try:
        resp, ctype = music.open_stream(id, request.headers.get("range"))
    except MusicError as e:
        raise _music_fail(e) from e
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    for key in ("Content-Range", "Content-Length"):
        value = resp.headers.get(key)
        if value:
            headers[key] = value
    return StreamingResponse(
        music.chunk(resp),
        status_code=getattr(resp, "status", 200) or 200,
        media_type=ctype,
        headers=headers,
    )
