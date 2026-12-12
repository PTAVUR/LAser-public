"""`/api/runs` 相关路由。"""


from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from .. import log, media_preview, restore as restore_mod, state
from ..atomic import atomic_write_json
from ..config import BASE_DIR, CONFIG, RESOURCE_DIR, snapshot_config
from ..executor import _remember_turn
from ..executor_loop import run_agent
from ..model_check import OrchestratorConfigError
from ..preview import preview_html
from ..remote_policy import LEASE
from ..runtime import RunSession
from ..sandbox import Sandbox, SandboxError
from .remote import desktop_authorized, desktop_ok

router = APIRouter()


def _run_meta(run_id: str) -> dict:
    """读一条运行的 meta.json；文件坏了按空字典处理，列表/鉴权要能继续。"""
    try:
        return json.loads((CONFIG.runs_dir / run_id / "meta.json")
                          .read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _remote_run_allowed(request: Request | None, run_id: str) -> bool:
    """远程只能碰自己发起的轮次；桌面（回环 + Cookie）不受限。
    
    本机的任务原文、底账和产物 zip 不该因为“手机配对过”就全部可见。
    """




    if request is None or desktop_authorized(request):
        return True
    if bool(_run_meta(run_id).get("remote")):
        return True
    session = state.RUNS.get(run_id)
    return bool(session is not None and getattr(session, "remote_run", False))


def _assert_run_visible(request: Request | None, run_id: str) -> None:
    """远程请求只能看自己发起的 run；本机桌面（回环 + Cookie）不受限。"""
    if not _remote_run_allowed(request, run_id):
        raise HTTPException(403, "这条运行是在电脑本机发起的，远程会话不能查看")


_LAUNCH_LOCK = threading.Lock()


def _register_session(session: RunSession, conv, enforce_cap: bool = True) -> None:
    """原子地检查并发上限/同会话冲突并登记 session。
    
    `MAX_SESSIONS` 是**同时未结束**的硬上限：已结束但还在等页面重连的
    session 不占名额（它们由 sweep 按时间回收）。超限用 429 明确告诉调用方
    “稍后再发”，而不是让运行线程无限堆积。插件 `/命令` 是一问一答的短路径
    （不占模型/工具名额），传 `enforce_cap=False` 跳过并发上限，只查会话冲突。
    """







    with _LAUNCH_LOCK:
        state._sweep_runs()
        
        
        # 复制一份再遍历：scheduler/其它请求可能同时在回收 RUNS。
        active = sum(1 for other in list(state.RUNS.values()) if not other.finished)
        if enforce_cap and active >= state.MAX_SESSIONS:
            raise HTTPException(
                429, f"同时运行的会话已达上限（{state.MAX_SESSIONS}）。等一轮结束或先停止一个再发。")

        for other in list(state.RUNS.values()):
            if other.conv_id == conv.id and not other.finished:
                raise HTTPException(409, "这段对话还有一轮在跑（可能是另一个窗口）。等它结束，或先点停止再发。")

        state.RUNS[session.run_id] = session


_RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4,32}$")


def _run_thread(session: RunSession, task: str, context: list[dict],
                conversation=None, home_node: str = "") -> None:
    """线程入口：兜住 run_agent 里没预料到的异常。
    
    不加这一层的话，run_agent 抛异常 → 线程静默死掉 → session 永远不 finish，
    前端会一直停在"运行中"，而内存里那个会话也永远不满足淘汰条件。
    """





    
    started = time.time()
    try:
        
        
        
        
        cfg = snapshot_config()
        
        
        
        
        
        
        
        sandbox = Sandbox(cfg.read_dirs, cfg.write_dirs, cfg.runs_dir,
                          own_roots=(BASE_DIR, RESOURCE_DIR))
        
        
        
        if getattr(cfg, "agent_arch", "classic") == "orchestrator":
            from ..orchestrator_loop import run_agent as run_agent_orch

            run_agent_orch(session, task, cfg, state.REGISTRY, sandbox,
                           context, conversation, home_node)
        else:
            run_agent(session, task, cfg, state.REGISTRY, sandbox, context,
    # 异常收尾要用到真实耗时；放在 try 之前，任何一行崩掉都能算出 duration。
    
                      conversation, home_node)
        # 这一轮用**开始那一刻的配置快照**：CONFIG 是全局单例，用户在第 3 步时保存设置
        # （换模型 / 换 Key / 换地址）会让这一轮后半段突然换模型 —— 前半段 deepseek、后半段
        # 另一个模型，甚至新地址配旧 Key 直接 401。运行线程只该看自己开始时的这一份。
        # 快照也放进 try：快照失败同样要给 session 收尾，不能留下永远 running 的会话。
    except BaseException as e:  
        # 每个运行用**自己的** Sandbox 实例（2026-11-23）：原件保护的 guard 挂在实例上，
        # 两个任务并发时不会再互相接管（后开的那个把前一个的保护顶掉）。
        # 路径解析与全局 `state.SANDBOX` 完全同源，只是运行期状态隔离；
        # 界面/预览/打包/还原这些只读接口继续用全局那个。
        #
        # 构造放在 try **里面**：read/write 都为空时它会抛（用户在设置里把目录删光了），
        # 落在外面的异常会让线程静默死掉、会话永远不 finish —— 正是本函数要兜住的那类。
        
        
        # 多机器人（2026-11-22）：切到 orchestrator 架构时，新一轮走新主循环。
        # 懒加载 + 单点切换：不开这个模式就不 import `app/orchestrator`，
        # 老的 `executor.run_agent` 路径一行没动，想退回去把开关关了就行。
        
        
        
        
        
        
        
        
        
        
        
        if isinstance(e, OrchestratorConfigError):
        
        
        
            log.warn(f"run_agent/{session.run_id}", "多机器人配置错误："+ str(e))
            msg = "多机器人配置错误："+ str(e)
        else:
            log.exc(f"run_agent/{session.run_id}", e, note="运行线程异常终止")
            msg = f"运行异常终止：{type(e).__name__}: {e}"
        node = ""
        # 配置类错误不甩栈：它本来就是用户能修的选择问题，栈只会吓人。
        # 其它逃逸异常照旧进日志，否则"到底是哪一行炸的"当场就丢了。
        try:
            
            
        
        
            if conversation is not None and not any(
                    t.run_id == session.run_id for t in conversation.turns):
                node = _remember_turn(conversation, session.run_id, task, "task", "error",
                                      msg, [], [], parent=home_node)
        except Exception:  
            pass
        duration_ms = int((time.time() - started) * 1000)
        try:
            # 没走到 _finish 就崩了：给会话补一条失败节点，别让用户那句话
            # 刷新后凭空消失。已经记过（run_id 已存在）就不重复记。
            
            
            session.emit({"type": "run_finished", "run_id": session.run_id,
                          "parent": home_node,
                          "status": "error",
                          "kind": "task", "message": msg, "node_id": node,
                          "duration_ms": duration_ms,
                          "artifacts": [], "replans": 0, "steps": 0,
                          "modified_originals": []})
        except Exception:
            pass
        finally:
            session.finish()
        
        
        
        meta = CONFIG.runs_dir / session.run_id / "meta.json"
        try:
            meta.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
            data.update({
        # meta 也改掉，否则磁盘上会留下一条永远 running 的记录。
        # 预检失败发生在 Orchestrator 建 run_dir 之前，这里必须先建目录；
        # 新目录没有旧 meta 时也要写全字段，历史栏才看得出“跑了什么、为什么失败”。
        
        
        
                "run_id": session.run_id,
                "task": session.task,
                "status": "error",
                "kind": data.get("kind") or "task",
                "message": msg,
                "duration_ms": duration_ms,
                "conversation_id": data.get("conversation_id") or session.conv_id,
                "artifacts": data.get("artifacts") or [],
                "replans": 0,
                "steps": 0,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            atomic_write_json(meta, data, indent=1)
        except (OSError, ValueError):
            pass
    finally:
        
        
        
        session.finish()
        if session.conv_id:
        # **正常返回也要收尾**：run_agent 里"规划失败"那条 early return 不会调 finish，
        # 少了这一句 session.finished 永远 False —— 结束哨兵不入队（SSE 一直挂着）、
        # 会话永远不满足淘汰条件、这条记录永远显示 running、删也删不掉。finish() 是幂等的。
        
        
        
            
            
            
            
            # 同一会话可能已经开了下一轮：只有确认没有其它未结束 session 才
            # 摘保护，否则旧线程会把新一轮的保护删掉。
            with _LAUNCH_LOCK:
                busy = any(
                    other is not session and other.conv_id == session.conv_id
                    and not other.finished
                    for other in list(state.RUNS.values())
                )
                if not busy:
                    state.CONVS.unprotect(session.conv_id)


def _plugin_command(task: str) -> tuple[str, str] | None:
    """任务是 `/命令` 且这个命令已被插件注册 → 直接执行，不进模型。
    
    为什么给一条捷径：这类命令（查状态、清缓存）本来就不需要推理，花一次模型调用
    是纯浪费；而且它必须是**确定**的 —— 用户敲 `/acp` 要的是插件报的实时状态，
    不是模型看完工具结果再复述一遍。
    
    认不出来的一律返回 None，照常走模型：`/` 开头也可能只是用户想问"/ 是什么用法"。
    """








    text = str(task or "").strip()
    if not text.startswith("/") or len(text) < 2:
        return None
    name, _, arg = text[1:].partition(" ")
    name = name.strip()
    if not name:
        return None
    from ..plugins import HOST

    out = HOST.run_command(name, arg.strip())
    return None if out is None else (name, out)


@router.post("/api/run")
async def create_run(payload: dict, request: Request):
    raw_task = payload.get("task")
    if not isinstance(raw_task, str):
        raise HTTPException(400, "task 必须是字符串")
    task = raw_task.strip()
    if not task:
        raise HTTPException(400, "任务不能为空")
    if len(task) > 2000:
        raise HTTPException(400, "任务过长（最多 2000 字）")
    is_command = task.startswith("/")
    
    
    remote = not desktop_ok(request)
    if is_command and remote and not LEASE.active():
        raise HTTPException(403, "远程执行插件命令需要先在电脑开启 30 分钟临时写入。")
    
    if not is_command:
        ok, msg = CONFIG.ready()
        if not ok:
            raise HTTPException(400, msg)

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    state._sweep_runs()          
    
    
    context = payload.get("context")
    if not isinstance(context, list):
        context = []
    conv = state.CONVS.get_or_create(payload.get("conversation_id"))

    
    
    
    
    for other in list(state.RUNS.values()):
        if other.conv_id == conv.id and not other.finished:
            raise HTTPException(409, "这段对话还有一轮在跑（可能是另一个窗口）。等它结束，或先点停止再发。")


    
    
    
    
    
    
    
    hit = await asyncio.to_thread(_plugin_command, task) if is_command else None
    # 远程判定只认桌面 Cookie：本机反代不带 X-Forwarded-* 时 peer_local()
    # 也是 True，不能拿它给远程请求发桌面权限。
    
    
    if hit:
    # 普通任务要先能调模型；`/命令` 不走模型，等插件命令判定之后再查 Key。
        name, text_out = hit
        started = time.time()
    
        session = RunSession(run_id, loop, task, CONFIG.mock, CONFIG.model, conv_id=conv.id)
        
        session.remote_run = remote
        session.remote_write_allowed = (not remote) or LEASE.active()
        session.home_node = conv.head
    # 会话：带了 id 就接着聊（服务端有记忆），没带就新开一个。
    # 前端传来的 `context` 只在没有会话时兜底（老客户端 / 命令行）。
        _register_session(session, conv, enforce_cap=False)
        session.emit({"type": "run_started", "task": task, "mock": CONFIG.mock,
                      "model": f"插件命令 /{name}", "tools": [], "parallel": False,
    
    
    # 同一会话**不许并发跑两轮**：两个窗口接着同一段历史各发一句时，
    # `_next_id` 会撞号（两个 t5）、head 互相覆盖，最后丢掉一轮。
    # 与其在事后合并，不如当场拒绝 —— 前端本来也会把输入框禁用。
    # 插件 `/命令` 也受这条保护：它同样会往会话树里加节点、移动 head。
                      "sub_model": "", "kind": "command"})
        session.emit({"type": "assistant_reply", "text": text_out})
        
        node = _remember_turn(conv, run_id, task, "chat", "done", text_out, [], [],
                              parent=conv.head)
    # 插件注册的 `/命令`：不进模型、不占并发名额，一问一答立刻收尾。
    # 它同样走 RunSession：前端那套"订阅 SSE 拿事件"的逻辑一行都不用改，
    # 而且这一轮会落进会话历史 —— 用户回头还能看见"我当时敲了什么、它回了什么"。
    #
    # **必须丢进线程跑**：这个端点是 async，而插件命令是同步的、且可能很慢
    # （`/acp` 要问它自己的本地代理，别的插件可能还要发网络请求）。
    # 直接在事件循环里调，一条慢命令会把所有请求一起卡住 —— 界面看起来是"整个程序死了"。
    
    
    
    
        session.emit({"type": "run_finished", "run_id": run_id,
                      "parent": session.home_node,
                      "status": "done", "kind": "chat",
                      "message": text_out, "node_id": node,
        # 插件命令也属于这一轮；远程发起时后续的确认/策略不能按桌面算。
                      "duration_ms": int((time.time() - started) * 1000),
    
    
    
    
    
    
    
                      "artifacts": [], "replans": 0, "steps": 0,
                      "modified_originals": []})
        # 钉住出发节点：运行中用户可能切走，命令回复不能跟到别人的支线上
        session.finish()
        return {"run_id": run_id, "conversation_id": conv.id,
                "turn": len(conv.active()) + 1, "node_id": node}
        

    
    
    if is_command:
        ok, msg = CONFIG.ready()
        if not ok:
            raise HTTPException(400, msg)

        
    return _launch(conv, task, context, loop, run_id, remote=remote)


def _launch(conv, task: str, context: list[dict], loop, run_id: str = "",
            remote: bool = False) -> dict:
    """起一个运行线程。HTTP 请求和定时任务共用这一条路 —— 两处各写一遍，
    迟早有一边忘了设 home_node 或忘了保护会话不被淘汰。"""


    run_id = run_id or (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12])
    
    
    # `/命令` 没命中插件命令时才会走到这里：它没有走上面的模型就绪检查，
    # 现在需要按普通任务处理，所以在这里补一次。
    
    
    
    
    state._sweep_runs()
    session = RunSession(run_id, loop, task, CONFIG.mock, CONFIG.model, conv_id=conv.id)
    session.remote_run = remote
    session.remote_write_allowed = (not remote) or LEASE.active()
    
    
    session.home_node = conv.head
    try:
        
        
        state.CONVS.protect(conv.id)
        _register_session(session, conv)

        threading.Thread(
            target=_run_thread,
            args=(session, task, context[:5], conv, session.home_node),
            daemon=True,
            name=f"agent-{run_id}",
        ).start()
    except Exception:
        
        
        state.RUNS.pop(run_id, None)
        state.CONVS.unprotect(conv.id)
        if not getattr(conv, "turns", None):
            try:
                state.CONVS.purge(conv.id)
            except Exception:  
                pass
        raise
    return {"run_id": run_id, "conversation_id": conv.id,
            
            "turn": len(conv.active()) + 1, "node_id": conv.head}
    # 定时任务/后台调用没有 create_run 那次 sweep；统一在这里回收旧会话，
    # 否则已结束的 session 会堆到上限后把新运行全挡成 429。
    # 并发硬上限（MAX_SESSIONS）在 _register_session 的锁内检查，插件命令
    # 那条捷径也走同一个入口，超限统一返回 429。
    
    
    
    
    # 出发点在**发起请求这一刻**定下来：线程晚几毫秒才起来，而分支树在跑的时候
    # 也能用 —— 用户完全可能在这几毫秒里切走，那时再读 head 就是别人的支线了。


def start_task(task: str, source: str = "", on_start=None,
               remote: bool | None = None) -> dict:
    
    
    """给"不是 HTTP 请求"的调用方用（目前只有定时任务）。
    
    每次**开一段新会话**：每日任务跑一个月就是 30 轮，堆在同一个会话里既难看，
    上下文也会越滚越贵。用户想找的话，历史栏里按时间能找到。
    `on_start` 在真正启动运行线程前拿到 conversation_id，供调度器登记验收。
    `remote` 为 None 时看当前请求上下文；定时线程必须显式传持久化的标记，
    不能让远程创建的定时任务在半夜按桌面权限写盘。
    """








    loop = state.MAIN_LOOP
    if loop is None:
        raise RuntimeError("服务还没就绪（主事件循环还没拿到）")
            # 轮次按**当前路径**算：回退后再说话是新的一轮，不是"第 5 轮"还挂在第 6 位
    if remote is None:
        remote = bool(state.REQUEST_REMOTE.get(False))
    conv = state.CONVS.create()
    
    
    conv.source = source or ""
            
    conv.save()
    if on_start is not None:
        on_start(conv.id)
    info = _launch(conv, task, [], loop, remote=bool(remote))
    info["source"] = source
    return info


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.get("/api/run/{run_id}/plan")
def read_run_plan(run_id: str, request: Request = None):
    """这一轮断点里还剩哪几步 —— 给「改计划」那张面板用。
    
    只读快照，不碰正在跑的运行：能改的只有"已经停下来"的那一轮，
    跑到一半去改计划会把执行器手里的 steps 和市场里的快照搞成两份。
    """
    _assert_run_visible(request, run_id)
    p = _resume_path(run_id)
    data = _read_resume(p)
    steps = (data.get("plan") or {}).get("steps") or []
    done = {str(x) for x in (data.get("done") or [])}
    left = [{"id": str(s.get("id") or ""),
             "title": str(s.get("title") or s.get("tool") or ""),
             "tool": str(s.get("tool") or "")}
            for s in steps if str(s.get("id")) not in done]
    if state.RUNS.get(run_id) is not None and not state.RUNS[run_id].finished:
        raise HTTPException(409, "这一轮还在跑，等它停下来再改")
    return {"run_id": run_id, "task": str(data.get("task") or ""),
            "done": len(done), "steps": left}


@router.post("/api/run/{run_id}/plan")
def edit_run_plan(run_id: str, payload: dict, request: Request = None):
    """从断点计划里删掉几步，然后说「继续」就按新的步骤接着跑。
    
    为什么是"删"而不是"随便改"：删一步是用户真正常做的决定（"这张图不用画"），
    改一步的 args 等于替模型重写计划，前端做不出比模型更好的编辑界面，
    硬做只会让人填一堆 JSON。要换做法就说一句新的 —— 那会重新规划。
    """






    if state.RUNS.get(run_id) is not None and not state.RUNS[run_id].finished:
        raise HTTPException(409, "这一轮还在跑，等它停下来再改计划")
    _assert_run_visible(request, run_id)
    p = _resume_path(run_id)
    data = _read_resume(p)
    raw_drop = payload.get("drop") or []
    if not isinstance(raw_drop, list):
        raise HTTPException(400, "drop 必须是步骤编号数组")
    drop = {str(x) for x in raw_drop if str(x)}
    plan = data.get("plan") or {}
    steps = plan.get("steps") or []
    done = {str(s.get("id")) for s in steps if str(s.get("id")) in
            {str(x) for x in (data.get("done") or [])}}
    if drop & done:
        raise HTTPException(400, "已经跑完的步骤不能删（续跑要靠它的结果）")
    kept = [s for s in steps if str(s.get("id")) not in drop]
    from ..planner import _arg_refs

    for s in kept:
        # 依赖指向被删掉的那几步：一起摘掉，否则并行调度会一直等一个永远不会完成的步骤
        deps = [d for d in (s.get("depends_on") or []) if str(d) not in drop]
        if deps != (s.get("depends_on") or []):
            s["depends_on"] = deps

        # args 里的 source/from_step 也是依赖。直接摘掉值会让步骤参数残缺、
        # 续跑时才报“没有 s2 的结果”；这里明确拒绝，让用户先决定怎么改。
        bad = _arg_refs(s.get("args") or {}) & drop
        if bad:
            sid = str(s.get("id") or "")
            raise HTTPException(
                400, f" {sid}  {', '.join(sorted(bad))}")

    plan["steps"] = kept
    data["plan"] = plan
    data["total"] = len(kept)
    _write_resume(p, data)
    left = [{"id": str(s.get("id") or ""),
             "title": str(s.get("title") or s.get("tool") or "")}
            for s in kept if str(s.get("id")) not in done]
    return {"ok": True, "dropped": len(drop), "steps": left}


def _resume_path(run_id: str) -> Path:
    if not _RUN_ID_RE.match(run_id or ""):
        raise HTTPException(400, "运行编号不合法")
    p = CONFIG.runs_dir / run_id / "resume.json"
    if not p.is_file():
        raise HTTPException(404, "这一轮没有断点记录（可能已经跑完了）")
    return p


def _read_resume(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"断点文件读不出来：{e}") from e


def _write_resume(p: Path, data: dict) -> None:
    try:
        from ..atomic import atomic_write_json
        atomic_write_json(p, data, indent=1)
    except OSError as e:
        raise HTTPException(500, f"断点文件写不进去：{e}") from e


@router.get("/api/run/{run_id}/events")
async def events(run_id: str, request: Request):
    session = state.RUNS.get(run_id)
    if session is None:
        raise HTTPException(404, "运行不存在或已过期")
    
    if not desktop_authorized(request) and not bool(getattr(session, "remote_run", False)):
        raise HTTPException(403, "这一轮由电脑本机发起，远程不能查看它的过程")

    async def gen():
        # 订阅到**自己那条队列**上：多标签页同时看时各拿完整一份，
        # 且"补发历史"和"实时事件"在 start 那条线上切开，交界处不会重复。
        feed, start = session.attach()
        try:
            for ev in list(session.history)[:start]:
                yield _sse(ev)
            if session.finished and start >= len(session.history):
                yield ": end\n\n"
                return
            while True:
                try:
                    ev = await asyncio.wait_for(feed.get(), timeout=20)
                except asyncio.TimeoutError:
                    # 心跳用真实 data 事件（注释帧不会触发前端 onmessage，
                    # 前端就无法用"多久没消息"判断 SSE 是否还活着）。
                    yield 'data: {"type":"ping"}\n\n'
                    continue
                if ev is None:
                    yield ": end\n\n"
                    break
                # attach 与 emit 并发时，交界处的那条事件可能既在 history
                # 补发里、又进了自己的队列；按 seq 去重，前端不会看到两遍。
                if isinstance(ev.get("seq"), int) and ev["seq"] < start:
                    continue
                yield _sse(ev)
        finally:
            session.detach(feed)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                 "Connection": "keep-alive"},
    )


@router.post("/api/run/{run_id}/cancel")
def cancel_run(run_id: str, request: Request):
    """点"停止"：只置一个标记，让执行器在下一个步骤边界自己收尾。

    不做线程强杀 —— 那会在文件写到一半时把进程留在不一致的状态
    （产出的报告是残的、meta 永远停在 running），比多等几秒糟得多。

    正在等授权的弹窗也会被立刻放行，不用干等 120 秒超时。
    """






    session = state.RUNS.get(run_id)
    if session is None:
        raise HTTPException(404, "运行不存在或已结束")
    if not desktop_authorized(request) and not bool(getattr(session, "remote_run", False)):
        raise HTTPException(403, "这一轮由电脑本机发起，远程不能停止它")
    if not session.cancel():
        raise HTTPException(409, "这次运行已经结束了")
    return {"ok": True, "run_id": run_id}
                
                


@router.post("/api/run/{run_id}/confirm")
def confirm(run_id: str, payload: dict, request: Request):
    session = state.RUNS.get(run_id)
    if session is None:
        raise HTTPException(404, "运行不存在")
    confirm_id = str(payload.get("confirm_id") or "").strip()
    if session._confirm_id and not confirm_id:
        raise HTTPException(400, "缺少 confirm_id，确认已过期")
    desktop = desktop_authorized(request)
    pending = getattr(session, "pending", None) or {}
    # 本机发起的那一轮，确认框属于电脑前的人：远程即使有租约也不能替他点，
    # 否则本地正在等确认的覆盖/联网会被另一台设备抢先批准。
    if not desktop and not bool(getattr(session, "remote_run", False)):
        raise HTTPException(403, "这一轮由电脑本机发起，确认只能在电脑上操作")

    high_risk = {"shell", "make_tool", "overwrite"}
    if not desktop and str(pending.get("kind") or "") in high_risk and not LEASE.active():
        raise HTTPException(
            403,
            "远程确认覆盖文件需要先开启 30 分钟临时写入",
        )
    choice = payload.get("choice")
    if (isinstance(choice, str) and choice.strip().lower() == "always"
            and not desktop):
        raise HTTPException(403, "「以后都允许」会把策略永久写入配置，只能在电脑上选择")
    # 租约可能在这几行之间刚好到期：真正回答前再看一眼当前这一步的风险等级。
    pending = getattr(session, "pending", None) or pending
    if (not desktop and str(pending.get("kind") or "") in high_risk
            and not LEASE.active()):
        raise HTTPException(
            403,
            "远程确认覆盖文件需要先开启 30 分钟临时写入",
        )
    if isinstance(choice, str) and choice.strip():
        accepted = session.answer(choice, confirm_id)          
    else:
        approved = payload.get("approved")
        if not isinstance(approved, bool):
            raise HTTPException(400, "approved 必须是布尔值")
        accepted = session.answer(approved, confirm_id)
    if not accepted:
        raise HTTPException(409, "这个确认已经过期，请按当前弹窗重新回答")
    return {"ok": True}


def _delete_tree(path: Path) -> bool:
    """递归删除，逐条容错。
    
    不用 `shutil.rmtree`：一是它遇到个别文件被占用会整体失败，
    二是某些环境会给 rmtree 挂钩子（拦截批量删除），失败时抛的是 BaseException，
    请求会直接 500。这里自己走一遍，删不掉的跳过并返回 False。
    """
    from ..links import is_link

    ok = True
    try:
        if is_link(path):
            
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
            return True
        if path.is_file():
            path.unlink(missing_ok=True)
            return True
        with os.scandir(path) as it:
            entries = list(it)
    except OSError:
        return False

    for entry in entries:
        child = Path(entry.path)
        try:
            if is_link(child):
                if child.is_dir() and not child.is_symlink():
                    child.rmdir()
                else:
                    child.unlink(missing_ok=True)
            elif entry.is_dir(follow_symlinks=False):
                ok = _delete_tree(child) and ok
            else:
                child.unlink(missing_ok=True)
        except OSError:
            try:
                child.rmdir()
            except OSError:
                ok = False
    try:
        path.rmdir()
    except OSError:
        ok = False
    return ok


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


@router.get("/api/run/{run_id}/manifest")
def read_manifest(run_id: str, request: Request = None):
    """这次运行的底账：输入文件指纹、每步状态、产物哈希。
    
    给"这份结果能不能复算""重跑差在哪"用。旧记录没有这个文件（功能上线前跑的），
    返回 404 让前端安静地跳过，不要补写 —— 补出来的底账是假的。
    """





    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    from .. import manifest

    data = manifest.load(CONFIG.runs_dir / run_id)
    if not data:
        raise HTTPException(404, "这次运行没有底账（可能是较早的记录）")
    return data


@router.get("/api/run/{run_id}/params")
def read_run_params(run_id: str, request: Request = None):
    """这次运行实际用的分析参数（分组/指标/算法/Top/数据源），外加一句可改的任务。
    
    给成品区的「改参数重算」用：改的是人话，不是 JSON ——
    用户想改的是"品类→区域"，不该被要求填参数表。
    """





    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    from .. import manifest, params

    data = manifest.load(CONFIG.runs_dir / run_id)
    if not data:
        raise HTTPException(404, "这次运行没有底账，抽不出参数")
    out = params.extract(data)
    out["run_id"] = run_id
    return out


@router.get("/api/run/{run_id}/compare/{other_id}")
def compare_runs(run_id: str, other_id: str, request: Request = None):
    """两次运行差在哪。run_id 是新的，other_id 是旧的。
    
    只比**底账**里有的东西：输入文件（内容哈希）、产物（哈希）、每步状态。
    不去猜"数字为什么变了" —— 那是模型该在回答里说的事，不是这里编。
    """





    if not (_RUN_ID_RE.match(run_id) and _RUN_ID_RE.match(other_id)):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    _assert_run_visible(request, other_id)
    from .. import manifest

    new = manifest.load(CONFIG.runs_dir / run_id)
    old = manifest.load(CONFIG.runs_dir / other_id)
    if not new or not old:
        raise HTTPException(404, "这两次运行里有一次没有底账，没法对比")
    return manifest.compare(old, new)


@router.delete("/api/runs/{run_id}")
def delete_run(run_id: str, force: bool = False, request: Request = None):
    """删除一次运行**记录**（trace/meta），成品文件保留。
    
    新产物布局是 `output/docs/pptx/…`，不再有 `output/<run_id>/`；按 run_id
    猜写区目录会误删用户自己的同名文件夹。所以这里只删 `runs/<id>`，成品仍可
    从「成品」面板按文件删除。run_id 先过格式校验，再加落点必须在 runs/ 内
    的检查 —— 这个接口要删目录，未校验的路径参数就是一次任意删除。
    """







    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    if request is not None and not desktop_authorized(request):
        raise HTTPException(403, "删除运行记录只能在本机桌面窗口操作")
    _assert_run_visible(request, run_id)
    live = state.RUNS.get(run_id)
    if live is not None and not live.finished:
        raise HTTPException(409, "这次对话还在进行中，等它结束再删")
    runs_dir = CONFIG.runs_dir
    target = runs_dir / run_id
    if not _under(target, runs_dir):
        raise HTTPException(400, "运行目录不合法")
    if not target.exists():
        raise HTTPException(404, "没有这条记录")
    
    
    backup = target / "backup"
    has_backup = False
    try:
        has_backup = backup.is_dir() and any(backup.iterdir())
    except OSError:
        has_backup = False
    if has_backup and not force:
        raise HTTPException(
            409, "这轮改写过原件，运行目录里还有可还原的备份；删除记录会一并删掉它。确认要继续就带 force=true。")

    if not _delete_tree(target):
        raise HTTPException(409, "删除失败，文件可能正被占用")
    state.RUNS.pop(run_id, None)
    return {"ok": True, "run_id": run_id, "removed": [run_id],
            "artifacts_kept": True, "backup_removed": bool(has_backup)}


def _purge_run_dirs(root: Path, skip: set[str] | None = None,
                    require_meta: bool = True,
                    only: set[str] | None = None) -> int:
    """删掉 root 下**名字像运行 id** 的子目录，返回删了几个。
    
    抽成函数有两个原因：一是有单测，二是这条规则太容易写漏 —— 写区是用户自己配的
    （可以指到 `D:////项目`），见目录就删等于把人家自己的文件夹清空。
    """




    # 只拦"还在跑"的：会话结束后对象还会在内存里留 10 分钟供刷新重连，
    # 拿 run_id in state.RUNS 当"进行中"会让刚跑完的记录一律删不掉。
    
    

    skip = skip or set()
    if not root.exists():
        return 0
    n = 0
    for d in list(root.iterdir()):
        if not d.is_dir() or not _RUN_ID_RE.match(d.name) or d.name in skip:
            continue
        if only is not None and d.name not in only:
            continue
        # runs/ 以 meta.json 为运行目录的凭据；写区里没有 meta，由调用方
        # 只传“已确认存在的 run id”进来，避免误删用户自己的同名文件夹。
        if require_meta and not (d / "meta.json").is_file():
            continue
        if _delete_tree(d):
            n += 1
    return n


@router.delete("/api/runs")
def clear_runs(force: bool = False, request: Request = None):
    """清空全部对话记录：删 runs/ 里名字像运行 id 的目录（成品保留）。
    
    和单条删除保持同一语义：**删记录不删成品**。旧布局可能有过
    `output/<run_id>/` 目录，但按名字去写区猜删有误伤用户同名目录的风险，
    因此这里不再遍历写区；成品仍从「成品」面板按文件删除。
    `runs/` 是程序自己的目录，没有 meta.json 的崩溃残留也应该一起清掉，
    否则“清空全部”之后历史栏还会剩几条。
    """








    if request is not None and not desktop_authorized(request):
        raise HTTPException(403, "清空运行记录只能在本机桌面窗口操作")
    runs_root = CONFIG.runs_dir
    cleared: set[str] = set()
    
    
    with _LAUNCH_LOCK:
        active = {rid for rid, s in state.RUNS.items() if not s.finished}
        pending: list = []
        if runs_root.exists():
            for d in list(runs_root.iterdir()):
                if (not d.is_dir() or not _RUN_ID_RE.match(d.name)
                        or d.name in active):
                    continue
                backup = d / "backup"
                try:
                    has_backup = backup.is_dir() and any(backup.iterdir())
                except OSError:
                    has_backup = False
                if has_backup and not force:
                    raise HTTPException(
                        409, "有运行记录改写过原件、还留着复原备份；清空会一并删掉这些备份。确认要继续就带 force=true。")

                pending.append(d)
        for d in pending:
            if _delete_tree(d):
                cleared.add(d.name)
        count = len(cleared)
    
    for rid in cleared:
        state.RUNS.pop(rid, None)
    return {"ok": True, "removed": count}


@router.get("/api/file")
def get_file(path: str, download: bool = True):
    """取产物文件。`download=false` 时用于"在页面里直接看"。
    
    这里踩过一个坑：原来不分场合一律 `Content-Disposition: attachment`，
    于是 iframe 里放 HTML/SVG 时浏览器把它当下载，预览区一片空白 —— 用户只能
    "新窗口打开"，其实是同一个 URL 只是浏览器换了种处理方式。
    现在由调用方决定：预览用 `inline`，点"下载"才用 `attachment`。
    """







    try:
        target = state.SANDBOX.resolve(path, must_exist=True)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    if not target.is_file():
        raise HTTPException(404, "不是文件")
    
    
    MEDIA = {
        ".html": "text/html; charset=utf-8",
        ".svg": "image/svg+xml",
        ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    # 按后缀给 Content-Type：联网抓取会把正文存成 .md，
    # 全部按 svg 返回的话，浏览器会把 markdown 渲染成一堆乱码。
    media = (MEDIA.get(target.suffix.lower())
             or media_preview.mime_of(target)
             or "application/octet-stream")
    resp = FileResponse(target, media_type=media)
    
    
    
    if not download and target.suffix.lower() in (".html", ".svg"):
        resp.headers["Content-Security-Policy"] = "sandbox allow-scripts"
        resp.headers["X-Content-Type-Options"] = "nosniff"
    
    
    
    
    
    disp = "attachment" if download else "inline"
    try:
        ascii_name = target.name.encode("ascii").decode("ascii")
    except UnicodeEncodeError:
        ascii_name = "download" + target.suffix.lower()
    ascii_name = re.sub(r'[\\/:*"<>|]', "_", ascii_name) or "download"
    resp.headers["Content-Disposition"] = (
        f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(target.name)}'
    )
    return resp


@router.get("/api/run/{run_id}/zip")
def download_run_zip(run_id: str, request: Request = None):
    """把某一轮的全部产物打成一个 zip。
    
    产物多的时候（一份报告 + 几张图 + 一个表）一个个点太烦，尤其用户只是想
    "把这个任务的东西全拿走"。路径照旧过沙箱，越界的直接跳过。
    """
    
    





    import tempfile
    import zipfile

    from starlette.background import BackgroundTask

    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    meta_path = CONFIG.runs_dir / run_id / "meta.json"
    if not meta_path.is_file():
        raise HTTPException(404, "这条记录不存在（可能已被清理）")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    # 预览 HTML/SVG 时把它关进不透明源（sandbox）：脚本还能跑（图表交互），
    # 但拿不到本应用的 Cookie / 同源 API。产物可能是模型生成或从网上下载的，
    # 直接同源打开等于把 /api/file、/api/run 全交到它手里；远程访问下更危险。
    except (OSError, ValueError):
        raise HTTPException(500, "记录读不出来") from None
    
    # 文件名**两个都给**：
    # · `filename*=UTF-8''…`（RFC 5987）才是中文名的正解，浏览器优先用它；
    # · `filename="…"` 是 ASCII 兜底 —— WebView2 的下载器（桌面端）只认这一种，
    #   只给 filename* 的话它会退回拿 URL 末段当文件名，存下来叫 "file"、还没有后缀。
    # 中文名没法直接塞进 ASCII 兜底里（会变乱码），所以退回 download.<后缀>。
    
    

    
    
    
    
    
    
    
    fd, tmp_name = tempfile.mkstemp(prefix="laser-run-", suffix=".zip")
    os.close(fd)
    tmp = Path(tmp_name)
    used: set[str] = set()
    added = 0
    total = 0
    max_files, max_bytes = 500, 512 * 1024 * 1024
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in meta.get("artifacts") or []:
                raw = str((item or {}).get("path") or "")
                if not raw:
                    continue
                try:
                    target = state.SANDBOX.resolve(raw, must_exist=True)
                except SandboxError:
                    continue
                if not target.is_file():
                    continue
                if added >= max_files:
                    raise HTTPException(413, f"产物太多，单次最多打包 {max_files} 个文件")
                size = target.stat().st_size
                if total + size > max_bytes:
                    raise HTTPException(413, "产物总大小超过 512MB，请单个下载")
                name = Path(str(item.get("name") or target.name)).name
                if not name or name in (".", ".."):
                    name = target.name
                
                base = name
                n = 2
                # 重名（两张都叫 chart.png）时补个序号，别在 zip 里互相覆盖
                while name in used:
                    stem, dot, ext = base.rpartition(".")
                    name = f"{stem or base}({n}){'.' + ext if dot else ''}"
                    n += 1
                used.add(name)
                try:
                    zf.write(target, arcname=name)
                    total += size
                    added += 1
                except OSError:
                    continue
        if not added:
            raise HTTPException(404, "这一轮没有可打包的产物")
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    # 大产物不再整块塞进内存：写临时文件，交给 FileResponse 流式发送。
    # 同时限制文件数/总字节，防止远程把几十 GB 的产物打进一个 zip。
    
    
    def _cleanup():
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

    return FileResponse(
        tmp, media_type="application/zip", filename=f"LAser-{run_id}.zip",
        background=BackgroundTask(_cleanup))


@router.get("/api/preview")
def preview(path: str, request: Request):
    """产物预览：能转 HTML 的在服务端转一页出来（docx/xlsx/csv/文本），
    PDF 交给浏览器自己的阅读器，其余按原文件返回。"""


    try:
        target = state.SANDBOX.resolve(path, must_exist=True)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    if not target.is_file():
        raise HTTPException(404, "不是文件")

    if target.suffix.lower() == ".pdf":
        resp = FileResponse(target, media_type="application/pdf")
        resp.headers["Content-Disposition"] = (
                
            f"inline; filename*=UTF-8''{quote(target.name)}"
        )
        return resp

    
    page = preview_html(target, path, allow_render=desktop_ok(request))
    if page is None:
        return FileResponse(target, media_type="application/octet-stream")
    
    
    
    
    resp = HTMLResponse(page)
    resp.headers["Content-Security-Policy"] = "sandbox allow-same-origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def _office_slide(path: str, i: int, request: Request):
    try:
        target = state.SANDBOX.resolve(path, must_exist=True)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    try:
        from ..libreoffice import DOC_SUFFIXES, render_office_pages
        from ..preview import _office_guard

        if target.suffix.lower() not in DOC_SUFFIXES and target.suffix.lower() != ".pdf":
            raise HTTPException(404, "不是可渲染的文档")
        
        why = _office_guard(target)
        if why:
            raise HTTPException(413, why)
        
        result = render_office_pages(target, allow_render=desktop_ok(request))
    except HTTPException:
        raise
    except Exception as e:  
        raise HTTPException(503, f"文档内核预览失败：{type(e).__name__}") from e
    if not result:
        if not desktop_ok(request):
            raise HTTPException(
                503, "这份文档还没有在电脑上预览过；远程只读已生成的预览缓存。")
        raise HTTPException(503, "本机没有可用的文档内核（libreoffice-kit）")
    key, images = result
    if i < 1 or i > len(images):
        raise HTTPException(404, "页码超出范围")
    resp = FileResponse(images[i - 1], media_type="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    resp.headers["X-Preview-Key"] = key[:16]
    return resp


@router.get("/api/preview/office-slide")
def preview_office_slide(path: str, request: Request, i: int = 1):
    """Word/Excel/PPT/PDF 逐页预览图（内置 LibreOfficeKit → PDF → JPG）。"""

    return _office_slide(path, i, request)


    # 预览是从用户文件生成的 HTML：保留 sandbox 但不给 allow-scripts，
    # 页面里的脚本仍然跑不起来；加 allow-same-origin 是为了让 Office 逐页
    # 预览图（/api/preview/office-slide）携带同源凭据，否则远程访问时
    # 图片会被登录守卫拦成 401，预览区只剩空白。
    
    
    
    
@router.get("/api/preview/pptx-slide")
def preview_pptx_slide(path: str, request: Request, i: int = 1):
    """旧路径：保留给旧页面缓存/外部调用，行为与 office-slide 相同。"""

    return _office_slide(path, i, request)


@router.get("/api/runs")
def list_runs(request: Request = None, limit: int = 15):
    limit = max(1, min(int(limit or 15), 200))
    remote_only = bool(request is not None and not desktop_authorized(request))
    if not CONFIG.runs_dir.exists():
        return {"runs": []}
    
    
    # 历史列表只列真正的运行目录；runs/ 里还混着 cli-*、bench-*、selftest-*
    # 等测试/调试目录，它们不匹配 run_id，点删除只会得到“编号格式不对”。
    dirs = [d for d in CONFIG.runs_dir.iterdir()
            if d.is_dir() and _RUN_ID_RE.match(d.name)]

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0          
    dirs.sort(key=_mtime, reverse=True)

    out = []
    for d in dirs[:limit]:
        
        meta_path = d / "meta.json"
        if meta_path.exists():
            try:
                m = json.loads(meta_path.read_text(encoding="utf-8"))
                if remote_only and not bool(m.get("remote")):
                    continue          
                status = m.get("status", "unknown")
                # 记录是在运行开始时写的，所以"running"可能来自已经死掉的进程
                # （强杀 / 崩溃 / 上次启动残留）。当前进程里没有这个 session 就判中断，
                # 否则历史栏会永远挂着一条"运行中"。
                if status == "running" and d.name not in state.RUNS:
                    status = "interrupted"
                out.append(
                    {
                        "run_id": d.name,
                        "task": m.get("task", ""),
                        "status": status,
                        "kind": m.get("kind", "task"),
                        "artifacts": m.get("artifacts", []),
                        "duration_ms": m.get("duration_ms", 0),
                        "conversation_id": m.get("conversation_id", ""),
                        # 读区/写区重叠时改过几个原件 —— 有值才显示「还原」按钮
                        "restorable": len(m.get("modified_originals") or []),
                    }
                )
                continue
            except (json.JSONDecodeError, OSError):
                pass  

        if remote_only:
            continue          
        out.append(_run_summary_from_trace(d))
    return {"runs": out}


def _run_summary_from_trace(d: Path) -> dict:
    """兼容没有 meta.json 的旧运行：只读 trace 尾部，不整文件加载。"""

    task = ""
    tf = d / "task.txt"
    if tf.exists():
        task = tf.read_text(encoding="utf-8").strip()

    status, arts, duration = "unknown", [], 0
    trace = d / "trace.jsonl"
    if trace.exists():
        try:
            size = trace.stat().st_size
            with trace.open("rb") as f:
                f.seek(max(0, size - 65536))      
                tail = f.read().decode("utf-8", errors="ignore")
            for line in reversed(tail.splitlines()):
                if not line.strip():
                    continue
                try:
                    # 快路径：executor 落的小元数据，几十字节，不碰 trace
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") == "run_finished":
                    status = ev.get("status", "unknown")
                    arts = ev.get("artifacts", [])
                    duration = ev.get("duration_ms", 0)
                    break
        except OSError:
                
                
                
            pass

    return {"run_id": d.name, "task": task, "status": status, "kind": "task",
            "artifacts": arts, "duration_ms": duration}


@router.get("/api/run/{run_id}/restore")
def read_restore(run_id: str, request: Request = None):
    """这一轮改过哪些原有文件、备份还在不在（给「还原改动」的确认框用）。

    只在读区与写区重叠时才会有内容 —— 那种配置下模型可能改写用户的原文件，
    运行前会把原件备份到 `runs/<id>/backup/`。这个接口让"备份"变成能点的按钮。
    """





    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    d = CONFIG.runs_dir / run_id
    if not d.is_dir():
        raise HTTPException(404, "没有该次运行的记录")
    files = restore_mod.list_targets(d)
    return {"files": files,
            "restorable": sum(1 for f in files if f["backup_ok"])}


@router.post("/api/run/{run_id}/restore")
def do_restore(run_id: str, request: Request = None):
    """把备份覆盖回原件。
    
    写权限、越界、备份缺失都在 `app/restore.py` 里判：目标路径必须仍在本轮写区
    之内（用户后来把工作区改回"读写分离"，这份备份就不该再写回去）。
    还原前还会把**当前内容**再备份一份，所以这一步本身也可反悔。
    """






    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    if request is not None and not desktop_authorized(request):
        raise HTTPException(403, "还原原件只能在本机桌面窗口操作")
    _assert_run_visible(request, run_id)
    if state.RUNS.get(run_id) is not None and not state.RUNS[run_id].finished:
        raise HTTPException(409, "这一轮还在跑，等它停下来再还原")
    d = CONFIG.runs_dir / run_id
    if not d.is_dir():
        raise HTTPException(404, "没有该次运行的记录")
    try:
        return restore_mod.restore(d, state.SANDBOX)
    except Exception as e:  
        log.exc("[restore]", e, note=f"运行 {run_id}")
        raise HTTPException(500, f"还原失败：{type(e).__name__}: {e}") from e


@router.get("/api/run/{run_id}/trace")
def get_trace(run_id: str, request: Request = None):
    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(400, "运行编号格式不对")
    _assert_run_visible(request, run_id)
    p = CONFIG.runs_dir / run_id / "trace.jsonl"
    if not p.exists():
        raise HTTPException(404, "没有该次运行的记录")
    return {"lines": p.read_text(encoding="utf-8").splitlines()}
