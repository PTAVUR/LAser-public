"""`/api/conversations` 相关路由。"""
from __future__ import annotations

import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException

from . import as_bool as _as_bool
from .. import state
from ..config import CONFIG
from ..conversation import CID_RE, Conversation

router = APIRouter()


def _context_info(conv) -> dict:
    """这段对话占了窗口多少。底部那个圆环只认这一份数据。

    窗口跟着**当前模型**走（Gemini 1M / Claude 200K / 插件自报），
    不是 `.env` 里那个固定值 —— 详见 `app/context_window.py` 开头的说明。
    """
    from ..context_window import info

    return info(CONFIG, conv)


def _conv_or_404(cid: str) -> Conversation:
    """按编号取会话：格式不对 400，找不到 404。

    这四个接口（读 / 跳转 / 设主支 / 回退）开头原本各抄了一遍同样的三行 ——
    改一句提示语要改四处，漏一处新旧文案就并存了。
    """
    if not CID_RE.match(cid):
        raise HTTPException(400, "会话编号格式不对")
    conv = state.CONVS.get(cid)
    if conv is None:
        raise HTTPException(404, "会话不存在或已被清理")
    return conv


@router.get("/api/conversations")
def list_conversations(limit: int = 20, q: str = ""):
    """最近会话列表（界面左侧那一栏）。按最后活动时间倒序。

    顺手把"这段正在跑"标出来（`running`）：切到别的对话之后，
    用户就靠左侧那个蓝点知道原来那段还在跑。

    `q` 是搜索词：命中标题**或**任意一轮的正文就算。会话攒到几十条以后，
    只靠滚动找旧记录很难受，而数据本来就在磁盘上，多扫一遍不值钱。
    """
    keyword = (q or "").strip().lower()
    items = state.CONVS.recent(500 if keyword else limit)
    if keyword:
        hits = []
        for it in items:
            title = str(it.get("title") or "")
            if keyword in title.lower():
                hits.append(it)
                continue
            conv = state.CONVS.get(it.get("id") or "")
            if conv is None:
                continue
            if any(keyword in str(t.task or "").lower()
                   or keyword in str(t.reply or "").lower()
                   for t in conv.turns):
                hits.append(it)
        items = hits[:limit]
    for it in items:
        it["running"] = state.live_run(it.get("id") or "")
    return {"conversations": items}


@router.get("/api/conversation/{cid}")
def get_conversation(cid: str):
    """读一个会话的全部轮次（刷新页面 / 从历史栏接回时用）。"""
    conv = _conv_or_404(cid)
    data = conv.public()
    # 这一轮还没落盘（跑完才写进 turns），所以"正在跑"必须从内存里补 ——
    # 界面据此决定接回后要不要把那条 SSE 接上，接着看进度。
    data["running"] = state.live_run(conv.id)
    data["context"] = _context_info(conv)
    return data


@router.post("/api/conversation/{cid}/head")
def set_conversation_head(cid: str, payload: dict):
    """跳到某个节点。语义就一句：把 head 挪过去，下一句话会成为它的子节点。

    两种模式（用户 12:40 要求分开）：
      · `mode="view"`（默认）：从分支树点过来，**只是看**。界面会把这一支后面的
        轮次一并显示（`view` 字段），不会在目标那一轮下面留一大片空白；
      · `mode="branch"`：点某一轮下面的「分支」，**在这儿开新分支**，显示截断到这一轮。
    """
    conv = _conv_or_404(cid)
    payload = payload or {}
    node_id = payload.get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        raise HTTPException(400, "node_id 必须是字符串")
    node_id = (node_id or "").strip()
    if not node_id:
        raise HTTPException(400, "缺少 node_id")
    mode = payload.get("mode")
    if mode is not None and not isinstance(mode, str):
        raise HTTPException(400, "mode 必须是字符串")
    mode = (mode or "view").strip().lower()
    if mode not in ("view", "branch"):
        raise HTTPException(400, "mode 只能是 view 或 branch")
    if not conv.set_head(node_id, peek=(mode != "branch")):
        raise HTTPException(404, "这一轮不存在（可能已被清理）")
    data = conv.public()
    # 跑着的时候也能切（用户 21:16 要求）。切过去之后界面要判断"这一支上还有没有
    # 在跑的那一轮"：`running.node` 就是它的出发节点，在 path 里就接着显示进度，
    # 不在就说明用户切到别的支线看去了 —— 别把那一轮的进度画到这一支上。
    data["running"] = state.live_run(conv.id)
    return data


@router.post("/api/conversation/{cid}/meta")
def set_conversation_meta(cid: str, payload: dict):
    """改名 / 置顶。只动这两样，不碰任何一轮内容。

    `title` 传空串 = 恢复成"用第一句任务当标题"，传 null/不传 = 不改。
    """
    conv = _conv_or_404(cid)
    payload = payload or {}
    title = payload.get("title", None)
    pinned = payload.get("pinned", None)
    archived = payload.get("archived", None)
    if title is not None and not isinstance(title, str):
        raise HTTPException(400, "title 必须是字符串")
    for key, value in (("pinned", pinned), ("archived", archived)):
        if value is not None and not isinstance(value, (bool, str)):
            raise HTTPException(400, f"{key} 必须是布尔值")
    if title is None and pinned is None and archived is None:
        raise HTTPException(400, "没有要改的字段")
    conv.set_meta(title=title,
                  pinned=None if pinned is None else _as_bool(pinned),
                  archived=None if archived is None else _as_bool(archived))
    data = conv.public()
    data["running"] = state.live_run(conv.id)
    return data


@router.post("/api/conversation/{cid}/main")
def set_conversation_main(cid: str, payload: dict):
    """把某一支定为主支（分支树里右键用得着）。

    主支决定**树的形态**：它占中间那条车道，分支从它身上往两边甩。
    不指定就是"第一轮那条链"（默认），所以同一段对话的树不随"你现在停在哪条支线"变形。
    `node_id` 传空串 = 恢复默认。
    """
    conv = _conv_or_404(cid)
    payload = payload or {}
    node_id = payload.get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        raise HTTPException(400, "node_id 必须是字符串")
    node_id = (node_id or "").strip()
    if not conv.set_main(node_id):
        raise HTTPException(404, "这一轮不存在（可能已被清理）")
    return conv.public()


@router.post("/api/conversation/{cid}/rollback")
def rollback_conversation(cid: str, payload: dict | None = None):
    """回退一轮：那一轮的 head 挪回父节点。

    只退**当前这一轮**。中间那些轮次不退 —— 退它们等于换支线，那是"分支"的事，
    两件事混在一个接口里，用户永远搞不清自己点的是哪个。

    `node_id`（可选）：要退哪一轮。不传就退 head。界面上的回退按钮挂在"你看到的
    最后一轮"下面，`peek` 状态（从分支树点进来查看）时那一轮并不是 head，
    所以必须由前端指名道姓，否则会退错轮次。
    """
    conv = _conv_or_404(cid)
    body = payload or {}
    node_id = body.get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        raise HTTPException(400, "node_id 必须是字符串")
    node_id = (node_id or "").strip()
    why = conv.rollback(node_id)
    if why:
        raise HTTPException(409, why)
    return conv.public()


@router.delete("/api/conversation/{cid}")
def drop_conversation(cid: str):
    """忘掉这段对话 —— 进回收站，不是真删（见 `ConversationStore.drop`）。"""
    if not CID_RE.match(cid):
        raise HTTPException(400, "会话编号格式不对")
    if state.live_run(cid):
        raise HTTPException(409, "这段对话还在跑，先停止或等它结束再删除")
    if not state.CONVS.drop(cid):
        raise HTTPException(404, "这段对话不存在（可能已经被删除）")
    return {"ok": True}


@router.get("/api/conversations/trash")
def list_trash():
    """最近删掉的那几段。给「回收站」弹窗用。"""
    return {"items": state.CONVS.trash()}


@router.post("/api/conversations/{cid}/restore")
def restore_conversation(cid: str):
    """把删掉的那段捡回来。会话文件还在，恢复就是把它挪回原位。"""
    if not CID_RE.match(cid):
        raise HTTPException(400, "会话编号格式不对")
    if not state.CONVS.restore(cid):
        raise HTTPException(404, "这段不在回收站里（可能已经被彻底删掉，或同名会话已经存在）")
    return {"ok": True, "id": cid}


@router.delete("/api/conversations/trash/{cid}")
def purge_trash(cid: str):
    """彻底删掉回收站里的一条。不可恢复 —— 界面要二次确认。"""
    if not CID_RE.match(cid):
        raise HTTPException(400, "会话编号格式不对")
    if not state.CONVS.purge(cid):
        raise HTTPException(404, "回收站里没有这条记录（可能已经被彻底删除）")
    return {"ok": True}


_UNSAFE = re.compile(r"[^\w\u4e00-\u9fa5.\- ]+")


def _free_path(folder: Path, name: str) -> Path:
    """同名不覆盖：补 -2、-3。和上传那条路一个规矩（覆盖是不可逆的）。"""
    target = folder / name
    if not target.exists():
        return target
    stem, suffix = Path(name).stem, Path(name).suffix
    for i in range(2, 1000):
        cand = folder / f"{stem}-{i}{suffix}"
        if not cand.exists():
            return cand
    raise HTTPException(409, "同名文件太多了，先清理一下再导出")


@router.post("/api/conversation/{cid}/export")
def export_conversation(cid: str):
    """把这段对话导成一份 Markdown，落在写区（成品目录）。

    为什么落盘、而不是前端拼个 Blob 直接下载：
    ① 导出物本来就该和其他成品放在一起，之后还能在「成品」里找回来；
    ② WebView2 的「另存为」默认目录不可控，用户经常不知道文件存哪去了。
    只导当前看到的那条线（view），旁支单独提一句数量 —— 把旁支也塞进来，
    读起来就是两条时间线交错，谁也看不懂。
    """
    conv = _conv_or_404(cid)
    data = conv.public()
    by_id = {t["id"]: t for t in data.get("turns") or []}
    order = [by_id[i] for i in (data.get("view") or []) if i in by_id]
    if not order:
        order = [t for t in (data.get("turns") or []) if not t.get("parent")]

    title = (data.get("title") or "对话").strip() or "对话"
    stamp = time.strftime("%Y%m%d-%H%M")
    if not CONFIG.write_dirs:
        # 配置被清空时裸取 [0] 是 IndexError → 通用 500，用户只看到"服务器内部错误"
        raise HTTPException(500, "还没有配置写区目录，导出的文件没地方放")
    folder = CONFIG.write_dirs[0]
    folder.mkdir(parents=True, exist_ok=True)
    safe = _UNSAFE.sub("_", title)[:40].strip() or "对话"
    target = _free_path(folder, f"对话-{safe}-{stamp}.md")

    lines = [f"# {title}", "",
             f"- 会话：`{conv.id}`",
             f"- 导出时间：{time.strftime('%Y-%m-%d %H:%M')}",
             f"- 共 {len(order)} 轮"]
    branches = len(data.get("turns") or []) - len(order)
    if branches > 0:
        lines.append(f"- 另有 {branches} 轮在旁支，未导出（在分支树里能看）")
    lines += ["", "---", ""]

    for i, t in enumerate(order, 1):
        when = str(t.get("ts") or "")
        status = str(t.get("status") or "done")
        label = {"done": "", "failed": "失败", "error": "出错",
                 "cancelled": "已停止", "interrupted": "已中断"}.get(status, status)
        lines.append(f"## 第 {i} 轮{' · ' + when if when else ''}")
        lines.append("")
        lines.append("**你**")
        lines.append("")
        lines.append(f"> {(t.get('task') or '（没有记录文字）').strip()}")
        lines.append("")
        lines.append(f"**LAser**{'（' + label + '）' if label else ''}")
        lines.append("")
        if t.get("faded"):
            body = "_这一轮太早，正文已被折叠，只留了记录。_"
        else:
            body = (t.get("reply") or "（这一轮没有文字结论）").strip()
        lines.append(body)
        arts = t.get("artifacts") or []
        if arts:
            lines.append("")
            lines.append("产物：" + "、".join(f"`{a.get('name') or a.get('path')}`" for a in arts))
        lines += ["", "---", ""]

    try:
        target.write_text("\n".join(lines), encoding="utf-8")
    except OSError as e:
        raise HTTPException(500, f"写不进去：{e}") from e
    return {"ok": True, "name": target.name, "path": str(target),
            "rel": target.relative_to(folder).as_posix(), "turns": len(order)}
