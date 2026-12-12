"""会话：把同一串对话的轮次记住，让"再改一下"接得上。

## 为什么不能只靠前端传上下文

原来前端每次把最近 3 轮的 `{task, summary}` 塞进请求里。三个问题：

1. **信息太薄**：`summary` 只有"状态 done，3 步，成品 xxx.html"。用户说"改成 5 天"，
   模型不知道上一轮的出发地、日期、偏好是什么，只能重新问一遍 —— 而用户已经说过两遍了。
2. **刷新就丢**：上下文存在页面内存里，一刷新等于失忆；从历史栏点开一条旧记录也接不上。
3. **客户端说了算**：模型看到什么上下文由前端决定，换个客户端（`app/cli.py`）就没了。

所以会话状态改由服务端持有：谁发起的都走同一份记忆，落盘在
`workspace/conversations/<id>.json`，进程重启也能接着聊。

## 一轮里记什么

| 字段 | 用途 |
|---|---|
| `task` | 用户这一句原话 |
| `reply` | 我们回的正文（截断），闲聊轮也要记 —— 那里面往往有"你从哪出发？"这种追问 |
| `facts` | 这一步步调用了什么工具、传了什么参数、拿到什么结果（截断），**这是"调整"能成立的关键** |
| `artifacts` | 产物清单（虚拟路径），下一轮可以直接引用/改写 |

`facts` 之所以要记参数而不只记摘要：用户说"把刚才那个改成 5 天"，模型得知道
上一轮用的是 `to_city=成都, date=2026-11-04, days=3`，才能只改一个字段重跑。

## 为什么是树，而不是一条线（2026-10-30）

用户要"回退"和"分支"：一句话说得不对，想退回去换一种问法；或者想保留两种方向各试一次。
一条线的列表做不到 —— 退回去就把后面删了，或者没法同时存在。

现在每轮是个**节点**：`id` + `parent`（空 = 根），`Conversation.head` 指向"现在停在哪"。

```
t1 ── t2 ── t3          ← 当前路径（head = t3）
        └── t4          ← 从 t2 分出去的另一条（用户点过"分支"）
```

- **当前路径** = 从 head 沿 `parent` 一路回溯到根。对话区、右侧轮次条、给模型的记忆，
  三处都只认这条路径。
- **回退**：`head` 移到父节点。被退掉的那轮**不删**，它变成一条旁支，随时能点回去
  （这和"卸载技能进回收站"是同一个思路：宁可留着，也别让人一按就没了）。
- **分支**：`head` 移到任意一个节点，下一句话在它下面新建**兄弟**节点。原来那个孩子
  还在，于是两条并存。
- **记忆只取当前路径**：回退之后模型绝不能还看得见被退掉的那轮，否则等于没回退。
  这也是 `memory_text()` 从"最后 N 轮"改成"路径最后 N 轮"的原因。
"""
from __future__ import annotations

import functools
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .resume import memory_block as resume_block

CID_RE = re.compile(r"^[a-zA-Z0-9-]{6,40}$")

# 会话落盘失败只提示一次：磁盘满的时候每轮都写会刷爆日志
_SAVE_WARNED = False

MAX_TURNS = 2000        # 保留全文的轮数；更早的只留结构（见 _trim）。
                        # 120 轮在正常长会话里太容易触发，会把用户半年前的约束静默清空；
                        # 上下文由 compaction 管，磁盘上的全文尽量留。
                        # 80 → 120（2026-11-02）：压缩在"占窗口 80%"时才把旧轮次换成摘要，
                        # 而 128K 窗口的 80% 大约就是一百轮上下。原文先被 _trim 折叠掉的话，
                        # 压缩拿不到正文，只能把 upto 往前挪 —— 等于什么都没留下。
MEMORY_TURNS = 4        # 拼进提示词的轮数（预算不够/没有压缩信息时的默认）
MAX_REPLY = 600         # 每轮回复存多少字
MAX_FACT = 220          # 每条工具记录存多少字
MAX_FACTS = 6           # 每轮最多记几条工具


@dataclass
class Turn:
    """一轮 = 用户一句 + 我们的一次回答。树里的一个节点。"""

    run_id: str = ""
    task: str = ""
    kind: str = "task"                 # task | chat
    status: str = "done"
    reply: str = ""
    facts: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    ts: str = ""
    # ── 树结构 ──
    id: str = ""                       # t1 / t2 …（由 add() 发号，旧文件迁移时补上）
    parent: str = ""                   # 父节点 id，空 = 这条对话的第一轮
    # 早期轮次只留结构、正文已清空。树还在（能回退、能在浮窗里看见"有过这么一轮"），
    # 但不能删节点本身 —— 删一个中间节点会把它的子树变成孤儿。
    faded: bool = False
    # 这一轮**没做完**时的进度指针（见 app/resume.py）：
    #   {run_id, task, total, done, remaining_n, remaining:[{id,title}], status, note, ts}
    # 只存这几项，不放计划全文 —— 计划在 runs/<run_id>/resume.json 里，
    # 会话文件要长期留着，不能因为一次长任务涨出几十 KB。
    resume: dict = field(default_factory=dict)

    def public(self) -> dict:
        return {
            "run_id": self.run_id,
            "task": self.task,
            "kind": self.kind,
            "status": self.status,
            "reply": self.reply,
            "facts": list(self.facts),
            "artifacts": list(self.artifacts),
            "ts": self.ts,
            "id": self.id,
            "parent": self.parent,
            "faded": self.faded,
            "resume": dict(self.resume or {}),
        }


def _locked(fn):
    """把"读-改-写"整段串起来（见 `_lock` 字段的注释）。

    用装饰器而不是在函数体里缩进一层：这几个方法都挺长，整段重排容易改出
    一个缩进错位，而那种错只有跑到那一行才会暴露。
    """

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


@dataclass
class Conversation:
    id: str
    created_at: str = ""
    turns: list[Turn] = field(default_factory=list)   # 全部节点（含旁支）
    head: str = ""                                     # 当前停在哪个节点
    # 主支：指定哪个节点所在的"那一支"是主干（空 = 第一轮那条链）。
    # 树的形态只认它，不认 head —— 点哪条支线都不该让整棵树重排。
    main: str = ""
    # 显示模式：True = head 之后**接着往下显示到这一支的末尾**（只用于"看"），
    # False = 截断在 head（head 就是可续写的末端，回退/分支都用它）。
    # 用户 12:40 要求：从分支树跳过去只是看那一段对话，不是为了在那儿开分支，
    # 截断在目标那一轮下面就是大片空白；要开分支时点那一轮的「分支」，那时才截断。
    peek: bool = False
    # AI 看过第一句之后起的名字（由执行器在规划阶段生成）。
    # 为什么要它：第一句常是"帮我看看这个"，截断 28 字还是一句废话；
    # 归纳成"华东区销量分析"才认得出这是哪件事。
    auto_title: str = ""
    # 用户自己起的名字（空 = 用 auto_title，再空才用第一句任务当标题）。
    # 会话攒到几十条以后，"第一句任务截断 28 字"根本认不出哪段是哪段。
    custom_title: str = ""
    # 置顶：列表里排最前。长期用的那几段（比如"每天的数据汇报"）不必每次翻。
    pinned: bool = False
    # 谁开的这段对话：空 = 用户自己发的，`schedule` = 定时任务到点跑的。
    # 侧栏据此打一个「定时」标签 —— 半夜跑出来的那几段，事后得能一眼认出来。
    source: str = ""
    # 这段对话累计烧掉多少 token。每轮收尾时累加，列表直接读，
    # 不必为了显示一个数字去扫整份 usage.jsonl。
    tokens: int = 0
    # 归档：留档但不想占地方的那几段（比如一次性排查）。
    # 和"删除"的区别是可逆，和"置顶"的区别是默认不显示。
    archived: bool = False
    # 会话压缩（2026-11-02）：把前面若干轮换成一段摘要，**仍在原会话里**接着聊。
    # 结构：{upto, text, kind, rounds, at, src_tokens, dropped}
    #   upto      摘要覆盖到哪个节点（含）—— 它及之前的轮次不再逐条喂给模型
    #   text      摘要正文（可能为空：全是寒暄时直接截断，不留文字）
    #   kind      time（隔太久）/ window（占窗口太多）/ total（整段总结）
    #   rounds    这段会话一共压过几次（给界面和日志看）
    # 为什么只存一条而不是列表：多次压缩要合并，摘要链越接越长等于没压。
    # 每次都是"旧摘要 + 新一段"重新写成一条，长度有上限。
    compaction: dict = field(default_factory=dict)
    path: Path | None = None
    # 同一段对话可能被两个线程同时写：插件命令是"一问一答"、任务跑在独立线程里，
    # 两者最后都走 add()。不发号就会撞（两个 t5），分支树从此错乱且不可恢复。
    # 用 RLock：add() 内部会调 save()，两处都拿这把锁。
    _lock: object = field(default_factory=threading.RLock, repr=False, compare=False)

    # ---------- 树 ----------
    def node(self, nid: str) -> Turn | None:
        for t in self.turns:
            if t.id == nid:
                return t
        return None

    def children(self, nid: str) -> list[Turn]:
        return [t for t in self.turns if t.parent == nid and t.id != nid]

    def active(self) -> list[Turn]:
        """当前路径：从 head 沿 parent 回溯到根，再正过来。

        防环与悬空：旧文件里 parent 可能指向已不存在的节点（手工改过、或早先裁剪过），
        走到头就停，绝不因为一条坏链接让整个会话打不开。
        """
        if not self.turns:
            return []
        cur = self.node(self.head) if self.head else None
        if cur is None:                        # head 丢了/是脏值：退回最后一个节点
            cur = self.turns[-1]
        out: list[Turn] = []
        seen: set[str] = set()
        while cur is not None and cur.id not in seen:
            seen.add(cur.id)
            out.append(cur)
            if not cur.parent:
                break
            nxt = self.node(cur.parent)
            if nxt is None:
                break
            cur = nxt
        return list(reversed(out))

    def active_ids(self) -> list[str]:
        return [t.id for t in self.active()]

    def head_turn(self) -> Turn | None:
        """当前路径的最后一轮 —— 下一句话要接在它下面，续跑也只看它。

        为什么不直接看 `turns[-1]`：树里的最后一个节点可能是旁支，
        而"接着说的话"永远接在 head 那条路径上。
        """
        act = self.active()
        return act[-1] if act else None

    def _next_id(self) -> str:
        """发号：t1、t2…（取现有最大号 +1）。给的是"人看着顺"的短 id。"""
        biggest = 0
        for t in self.turns:
            m = re.fullmatch(r"t(\d+)", t.id or "")
            if m:
                biggest = max(biggest, int(m.group(1)))
        return f"t{biggest + 1}"

    # ---------- 写入 ----------
    @_locked
    def add(self, turn: Turn, parent: str | None = None) -> str:
        """把一轮挂到当前 head 下面，并把 head 移过去。返回新节点 id。

        父节点默认由这里决定（= 加入时的 head），调用方别自己填：
        否则"回退后再说话"就会接到错误的父节点上，分支也就乱了。

        `parent` 只有一个正当用途：**正在跑的那一轮**（见 executor）。
        它跑着的时候用户可能切到别的支线去看，head 早就不是出发时那个了；
        这一轮的结果仍然要回到它出发的节点下面，不能跟着 head 跑到别人支线上。
        """
        turn.ts = turn.ts or _now()
        turn.reply = (turn.reply or "")[:MAX_REPLY]
        turn.facts = [str(f)[:MAX_FACT] for f in (turn.facts or [])][:MAX_FACTS]
        turn.id = turn.id or self._next_id()
        pin = parent if (parent and self.node(parent)) else ""
        if pin:
            base = pin
        else:
            base = self.head if self.node(self.head) else ""
            if self.peek:
                # 从分支树跳过来"看"某一段时，人看到的是这一支**一直到底**的对话；
                # 这时候接着说话，理所当然接在**看到的末尾**，而不是接在他点的那一轮下面
                # 另开一支。想从某一轮开支，点那一轮下面的「分支」（那时 peek 已经是 False）。
                shown = self.view_ids()
                if shown:
                    base = shown[-1]
        turn.parent = base
        self.turns.append(turn)
        # 只有"用户还停在这一轮该落的那条支线上"时才把 head 挪过去。
        # 已经切走就别把人拽回来 —— 他正看着另一支，画面不该突然跳过去。
        if not pin or self.head == pin:
            self.head = turn.id
            self.peek = False      # 新的末尾就是它，不需要再"往下看"
        self._trim()
        self.save()
        return turn.id

    @_locked
    def set_auto_title(self, text: str) -> bool:
        """AI 归纳的标题。**不覆盖用户改过的名字** —— 那个优先级永远最高。

        长度卡在 24 字：侧栏一行放得下，超过就会被省略号吃掉，
        等于白让模型多说几个字。
        """
        # 先削句末标点，再剥**成对**的引号。
        # 为什么强调成对：模型常回 `「华东区销量分析」。`（很好办），
        # 也常回 `关于「12306 换乘方案」`（括号在中间）。无脑 strip 字符集
        # 会把后者的结尾 」 削掉，标题里就剩一个开着的括号 —— 比不剥更难看。
        title = " ".join(str(text or "").split()).strip()
        title = title.rstrip("。．.！!？?，,：:；; ")
        for left, right in (("「", "」"), ("《", "》"), ("『", "』"),
                            ("“", "”"), ('"', '"'), ("'", "'")):
            if len(title) >= 2 and title.startswith(left) and title.endswith(right):
                title = title[1:-1].strip().rstrip("。．.！!？?，,：:；; ")
                break
        if not title:
            return False
        title = title[:24]
        if title == self.auto_title:
            return False
        self.auto_title = title
        self.save()
        return True

    def context_tokens(self) -> int:
        """估算这段对话现在占了多少 token。

        为什么是估算：真正的 token 数要 tokenizer 才算得准，而这里只要一个
        "离窗口还有多远"的量级 —— 中文字符按 1.6 字/token 折，够用了。

        算的是**模型实际看得到的**：被摘要覆盖的前缀只算摘要正文，不再算那几轮
        原文（否则压缩完了圆环还停在 85%，用户看不出发生了什么）。
        路径用 active_ids：这是"下一句话真的会带上的"那条链。`peek` 时屏幕上
        虽然还显示后面的轮次，但那是"看"，不是"要接着写" —— 不算进占用。
        """
        comp = self.compaction or {}
        ids = self.active_ids()
        upto = str(comp.get("upto") or "")
        cut = ids.index(upto) + 1 if upto in ids else 0
        # 摘要只在"它盖住的那几轮还在当前路径上"时才替代原文。
        # cut=0 说明压缩点不在当前支线上（用户回退/切支线了），这时摘要不算、
        # 原文照算 —— 否则同一段内容会被计两遍，圆环数字虚高。
        chars = len(str(comp.get("text") or "")) if cut else 0
        for i in ids[cut:]:
            t = self.node(i)
            if t is not None:
                chars += len(str(t.task or "")) + len(str(t.reply or ""))
                # 工具记录也会拼进记忆（"用过的工具：…"），不算进来会低估：
                # 每轮最多 6 条 × 220 字，几十轮下来是好几万 token。
                chars += sum(len(str(f)) for f in (t.facts or []))
        return int(chars / 1.6)

    def compact_cut(self) -> int:
        """当前可续写路径上，前多少轮已经被摘要覆盖。"""
        upto = str((self.compaction or {}).get("upto") or "")
        if not upto:
            return 0
        ids = self.active_ids()
        return ids.index(upto) + 1 if upto in ids else 0

    @staticmethod
    def turn_tokens(turn: "Turn") -> int:
        """一轮在提示词里大约占多少 token（任务 + 回复 + 工具记录）。

        公式的**唯一正本**在 `compaction.turn_tokens`（2026-11-22 起两份合一：
        以前这里和那边各抄一份逐字相同的实现，口径一改就要同步两处、必漂）。
        保留同名静态方法只是为了让 `self.turn_tokens(t)` 的老调用点不用动。
        """
        from .compaction import turn_tokens as _tt

        return _tt(turn)

    @_locked
    def add_tokens(self, n: int) -> int:
        """累加本段用量。返回累加后的总数（调用方拿去发事件）。"""
        try:
            add = int(n or 0)
        except (TypeError, ValueError):
            add = 0
        if add <= 0:
            return int(self.tokens or 0)
        self.tokens = int(self.tokens or 0) + add
        return self.tokens

    @_locked
    def set_meta(self, title: str | None = None, pinned: bool | None = None,
                 archived: bool | None = None) -> bool:
        """改标题 / 置顶。只动这两样，不碰任何一轮内容。

        `title` 传空串 = 恢复成"用第一句任务当标题"；传 None = 这项不改。
        """
        if title is not None:
            self.custom_title = " ".join(str(title).split())[:40]
        if pinned is not None:
            self.pinned = bool(pinned)
        if archived is not None:
            self.archived = bool(archived)
        self.save()
        return True

    @_locked
    def set_head(self, nid: str, peek: bool = True) -> bool:
        """跳到某个节点（分支树里点一条 / 分支按钮）。返回是否成功。

        `peek=True`（默认）= 只是跳过去看：head 之后接着往下显示（`view_ids`），
        页面上不会在目标那一轮下面留一大片空白。
        `peek=False` = 在这儿开分支：截断到这一轮，下一句话接在它下面。
        """
        if self.node(nid) is None:
            return False
        self.head = nid
        self.peek = bool(peek)
        self.save()
        return True

    def view_ids(self) -> list[str]:
        """界面上**要画出来的**路径：根 → head，再顺着这一支往下接到末端。

        和 `active_ids()` 的区别就这一句：`active_ids` 是"我能从哪儿接着说"，
        `view_ids` 是"这一段对话原来长什么样"。给模型看的记忆必须用前者
        （head 之后的轮次还没发生，喂给模型等于让它预知未来）；
        给眼睛看的用后者。

        往下走时每个岔口取**最早创建**的孩子 —— 和 `main_ids()` 同一条规则：
        最早的那条才是"原对话"，后来的都是从它上面岔出去的。
        """
        ids = self.active_ids()
        if not self.peek or not ids:
            return ids
        order = {t.id: i for i, t in enumerate(self.turns)}
        seen = set(ids)
        cur = self.node(ids[-1])
        while cur is not None:
            nxt = [t for t in self.children(cur.id) if t.id not in seen]
            if not nxt:
                break
            nxt.sort(key=lambda t: order.get(t.id, 0))
            cur = nxt[0]
            seen.add(cur.id)
            ids.append(cur.id)
        return ids

    # ---------- 主支 ----------
    def _first_root(self) -> Turn | None:
        for t in self.turns:
            if not t.parent or self.node(t.parent) is None:
                return t
        return self.turns[0] if self.turns else None

    def main_ids(self) -> list[str]:
        """主支 = 从根通到叶的那条"主干"，默认是**第一轮那条链**。

        为什么要有显式的主支（2026-10-30 用户要求）：树的样子不能跟着"我现在停在哪"
        变 —— 同一段对话，点开哪条支线都不该让整棵树重排。所以主干由这里定死，
        只有用户在浮窗里右键「设为主支」才会改。

        传进来的是一个节点：从它**往上**走到根是主支的上半段，从它**往下**走
        （每个岔口取最早创建的那个孩子）是下半段 —— 也就是"这一支"整条变主干。
        指定节点不在了（被折叠/手改文件）就退回默认，绝不让树画不出来。
        """
        if not self.turns:
            return []
        order = {t.id: i for i, t in enumerate(self.turns)}
        start = self.node(self.main) if self.main else None
        if start is None:
            start = self._first_root()
        if start is None:
            return []
        seen: set[str] = set()
        up: list[str] = []
        cur: Turn | None = start
        while cur is not None and cur.id not in seen:   # 往根走（防环）
            seen.add(cur.id)
            up.append(cur.id)
            if not cur.parent:
                break
            cur = self.node(cur.parent)
        chain = list(reversed(up))
        cur = start
        while cur is not None:                           # 往下走：每个岔口取最早的孩子
            nxt = [t for t in self.children(cur.id) if t.id not in seen]
            if not nxt:
                break
            nxt.sort(key=lambda t: order.get(t.id, 0))
            cur = nxt[0]
            seen.add(cur.id)
            chain.append(cur.id)
        return chain

    @_locked
    def set_main(self, nid: str) -> bool:
        """把某一支定为主支；传空串 = 恢复默认（第一轮那条链）。"""
        if nid and self.node(nid) is None:
            return False
        self.main = nid or ""
        self.save()
        return True

    @_locked
    def rollback(self, node_id: str = "") -> str:
        """回退一轮：那一轮的 head 回到父节点。返回空串表示成功，否则是给用户看的原因。

        只允许退**当前这一轮**：`node_id` 省略时就是 head 本身。

        `node_id` 存在的理由（2026-10-30 修补）：`peek` 状态下 head 停在"从分支树
        点进来的那一轮"，但界面显示的是**从它一直往下到底**（`view_ids`），
        用户眼里"最后一轮"是那个末端，回退按钮也挂在那儿。以前这里固定退 head，
        按钮和实际退掉的轮次不是同一个 —— 点了会莫名其妙少掉好几轮。
        现在退谁由调用方说清楚，并校验它确实在当前显示的路径上。
        """
        target = (node_id or "").strip() or self.head
        cur = self.node(target)
        if cur is None:
            return "这一轮找不到了（会话文件可能被改动过）。"
        if not cur.parent:
            return "已经回到最早一轮了，没有再可回退的。"
        # 只退"眼前这条路径上"的轮次：head 自己，或 peek 时显示在 head 后面的那段。
        # 别的支线想切过去，那是「分支」按钮的事，两件事不能混。
        if target != self.head and target not in self.view_ids():
            return "这一轮不在当前显示的对话里，想切到那条支线请点它下面的「分支」。"
        parent = self.node(cur.parent)
        if parent is None:
            return "上一轮找不到了（会话文件可能被改动过），没法回退。"
        self.head = parent.id
        self.peek = False          # 回退要能看到"少了一轮"，不能还显示被退回的那轮
        self.save()
        return ""

    def _trim(self) -> None:
        """轮次太多时，把**最旧的**那几轮正文清空（只留结构）。

        为什么不像以前那样直接丢掉旧轮次：现在是树，删一个中间节点会把它下面的
        整棵子树变成孤儿（parent 指向不存在的 id），树就断了；删路径上的更糟，
        对话会从中间裂开。所以改成"折叠"—— 节点、父子关系、时间、状态都留着，
        只把 task / reply / facts / artifacts 清掉。文件大小照样封顶，
        浮窗里还能看见"早期确实有过这么几轮"，只是点进去没有正文。

        保留全文的是**最新的** MAX_TURNS 个节点（按时间），不分主支旁支：
        用户刚分出去的那条支线不能被折叠，否则点回去是一片空白。
        """
        order = sorted(self.turns, key=lambda t: (t.ts or "", t.id))
        for t in order[:-MAX_TURNS] if len(order) > MAX_TURNS else []:
            if t.faded:
                continue
            t.task, t.reply, t.facts, t.artifacts = "", "", [], []
            t.faded = True

    @_locked
    def save(self) -> None:
        if self.path is None:
            return
        data = {
            "id": self.id,
            "created_at": self.created_at,
            "updated_at": _now(),
            "head": self.head,
            "main": self.main,
            "peek": self.peek,
            "custom_title": self.custom_title,
            "auto_title": self.auto_title,
            "pinned": self.pinned,
            "source": self.source,
            "archived": self.archived,
            "tokens": self.tokens,
            "compaction": dict(self.compaction or {}),
            "turns": [t.public() for t in self.turns],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 统一走带 pid/thread 后缀的原子写，避免两个进程/线程共用 `.tmp`。
            from .atomic import atomic_write_json
            atomic_write_json(self.path, data, indent=1)
        except OSError as e:
            # 会话记忆写不进去不该打断对话，但**必须留一行日志**：
            # 磁盘满/目录只读时所有轮次都在静默丢，事后完全查不到原因。
            global _SAVE_WARNED
            if not _SAVE_WARNED:
                _SAVE_WARNED = True
                try:
                    from . import log as _log
                    _log.warn("conversation/save", f"会话写不进去（{self.path}）：{e}")
                except Exception:  # noqa: BLE001
                    pass

    # ---------- 列表用 ----------
    @property
    def title(self) -> str:
        """会话标题 = 当前路径第一轮用户说的话。

        不用最后一轮：用户往往从"帮我看下这批数据"开始，后面才是各种追问，
        按最后一轮命名会变成"再加一列"，反而不认识这是哪件事。
        也不随分支变：同一段对话的几条支线该共用一个标题。
        用户改过名就用他改的 —— 自己起的名永远比截断的任务句好认。
        AI 归纳的名字排在用户之后、原文之前：它比截断的任务句好认，
        但绝不能盖掉用户亲手起的那个。
        """
        if self.custom_title:
            return self.custom_title
        if self.auto_title:
            return self.auto_title
        for t in self.active():
            task = " ".join(str(t.task or "").split())
            if task:
                return task[:28] + ("…" if len(task) > 28 else "")
        return "新会话"

    def summary(self) -> dict:
        # 用 view_ids：跳过去"看"的时候界面显示的是整条支线，左侧列表的轮数也得跟它一致，
        # 否则屏幕上摆着 4 轮、列表写着"3 轮"，看着像没跳成功。
        path = [self.node(i) for i in self.view_ids()]
        path = [t for t in path if t is not None]
        last = path[-1] if path else None
        # 左侧列表要在一行里看出"这段会话顺不顺"：最后一轮是什么状态、
        # 有没有哪一轮失败过。只给轮次数不够 —— 用户记得的是"那次没跑成"。
        failed = sum(1 for t in path if t.status in ("failed", "error", "cancelled"))
        off_path = len(self.turns) - len(path)
        return {
            "id": self.id,
            "title": self.title,
            "custom_title": self.custom_title,
            "turns": len(path),                 # 当前这条分支的轮数
            "branches": off_path if off_path > 0 else 0,
            "updated_at": last.ts if last else self.created_at,
            "created_at": self.created_at,
            "artifacts": len(self.recent_artifacts()),
            "last_status": last.status if last else "",
            "pinned": bool(self.pinned),
            "source": self.source,
            "archived": bool(self.archived),
            "tokens": int(self.tokens or 0),
            "failed": failed,
            "last_task": (last.task or "")[:80] if last else "",
        }

    # ---------- 给规划器看的记忆 ----------
    def memory_text(self, limit: int = MEMORY_TURNS, budget: int = 0) -> str:
        """只取**当前路径**的最后几轮；`budget` > 0 时按 token 预算尽量多取。

        回退之后被退掉的那轮绝不能出现：它还在树里（旁支可以点回去），
        但对"现在要回答的这句话"来说，它就是没发生过。

        `budget=0`（默认）保持老行为：最后 4 轮。执行器会传预算 —— 128K 的模型
        该多吃几轮，8K 的少拿几轮。已经被压缩的前缀不再逐条列，换成开头那段摘要。
        """
        # 用 view_ids 而不是 active()：从分支树跳过来看着这一支往下说的那几句时，
        # 规划器必须也知道它们 —— 否则用户说"接着说"，模型只看到 head 之前的部分。
        # peek 为 False 时两者完全一样。
        ids = self.view_ids()
        total = len(ids)
        cut = self.compact_cut()
        turns: list[Turn] = []
        for nid in ids[cut:]:
            t = self.node(nid)
            if t is not None and t.task:
                turns.append(t)

        if budget > 0 and turns:
            # 从最近往前装，装不下就停 —— 保留的永远是"离现在最近"的那几轮。
            # 至少留 1 轮：哪怕它本身就超预算，也不能让模型完全不知道上一句是什么。
            picked: list[Turn] = []
            used = 0
            for t in reversed(turns):
                used += self.turn_tokens(t)
                if picked and used > budget:
                    break
                picked.append(t)
            turns = list(reversed(picked))
        else:
            turns = turns[-limit:]

        comp = self.compaction or {}
        head_lines = [
            f"【会话上下文】这是同一会话的第 {total + 1} 轮，前面已经聊过 {total} 轮。"
        ]
        if cut and comp.get("text"):
            head_lines.append(
                f"【早期对话摘要】前面 {cut} 轮已经整理成下面这段，"
                "不再逐条列出；里面的目标、参数、文件路径都当作已经确认过：\n"
                + str(comp["text"]).strip()
            )
        elif cut:
            head_lines.append(
                f"【早期对话】前 {cut} 轮都是简短寒暄，没有留下结论，已经略过。"
            )

        blocks: list[str] = []
        for t in turns:
            stamp = _short_ts(t.ts)
            head = f"- 用户：{_clip(t.task, 160)}" + (f"（{stamp}）" if stamp else "")
            bits = [head]
            label = "你回" if t.kind == "chat" else "结果"
            if t.reply:
                bits.append(f"  {label}：{_clip(t.reply, 200)}")
            elif t.kind != "chat":
                bits.append(f"  结果：{t.status}")
            if t.facts:
                bits.append("  用过的工具：" + "；".join(t.facts))
            blocks.append("\n".join(bits))

        lines = ["\n".join(head_lines)]
        if blocks:
            lines.append("\n".join(blocks))
        if not blocks and not comp.get("text"):
            return ""

        arts = self.recent_artifacts()
        if arts:
            lines.append(
                "【上一轮的产物】（都在写区，可直接作为 source 引用，也能继续改写）\n"
                + "\n".join(f"- {a['path']}（{a.get('kind', '')}）" for a in arts)
            )

        # 这段规则踩过坑：原来写的是"已经给过的信息（出发地、日期、天数…）直接沿用，
        # 不要重新追问"，结果用户上一轮说"从北京到新疆玩一周"，下一轮只说
        # "我想去新疆玩"——模型把出发地北京和 7 天一起从记忆里抄了下来，
        # 用户看到的就是"它自己默认我从北京出发"。沿用和越界之间必须有条线：
        # **换目的地的同时，出发地/天数也一起作废**，这两项永远不能"推"出来。
        # 上一轮被打断时补一段"交接单"：模型很容易把"继续"当新任务重新规划，
        # 先说清"别重做"，它才会接着往下走（见 app/resume.py 的注释）。
        # 全部轮次都被压缩时，交接单仍挂在**路径最后一轮**上 —— 还没做完的那件事
        # 恰恰是最不该因为压缩而消失的东西。
        last = turns[-1] if turns else (self.node(ids[-1]) if ids else None)
        pending = resume_block(getattr(last, "resume", {}) or {})
        if pending:
            lines.append(pending.rstrip())

        lines.append(
            "【续聊规则】先判断用户这句话属于哪一类，再决定上面的历史信息怎么用：\n"
            "A. **调整同一趟行程**（换成高铁 / 多玩两天 / 换个日期 / 再查一次 / 就这样）：\n"
            "   没提到的参数沿用上面的值，不要重新追问，也别从头再算。\n"
            "B. **开了新计划**（目的地变了、出发地变了、换了数据文件、"
            "说「我想去 X 玩」「重新来一份」）：\n"
            "   上面的旧参数**一律作废**。其中这三项**必须由用户明确说出**，绝不能从上面抄：\n"
            "   **出发地、天数、出行日期**。用户没说就先问（或让工具返回 NEED_DEPARTURE），"
            "不要自己填一个。\n"
            "判断不了就当 B —— 宁可多问一句，也别拿旧参数顶上。\n"
            "本轮沿用了历史里的任何信息，都要在回复第一句点明「沿用上次的 X」，让用户能一眼看出来。"
            + (
                # 有摘要时才加这一句：摘要天生是有损的，精确参数不能靠"印象"。
                "\nC. **摘要里的精确值**（日期 / 天数 / 文件名 / 数字口径）："
                "【早期对话摘要】是压缩过的，条款里的这些值如果没在最近的对话里再次确认，"
                "先问一句再动手，不要按摘要的印象填。"
                if cut else ""
            )
        )
        return "\n\n".join(lines) + "\n\n"

    def recent_artifacts(self, limit: int = 6) -> list[dict]:
        """当前路径上最近一轮的产物（没有就往前找一层）。"""
        for t in reversed(self.active()):
            if t.artifacts:
                return t.artifacts[:limit]
        return []

    def public(self) -> dict:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "head": self.head,
            "path": self.active_ids(),        # 续写位置（head 就是下一轮的父节点）
            "view": self.view_ids(),          # 界面画什么：peek 时往下接到这一支的叶
            "peek": self.peek,
            "main": self.main_ids(),          # 主支（从根到叶），树的形态只认它
            "main_set": self.main,            # 用户指定过的主支节点（空 = 默认）
            "title": self.title,
            "pinned": bool(self.pinned),
            "tokens": int(self.tokens or 0),
            # 压缩信息给界面用：圆环的 title 里要能说"前面 N 轮已经压成摘要"，
            # 否则用户看到百分比突然从 85% 掉到 20%，会以为统计坏了。
            "compaction": {
                "rounds": int((self.compaction or {}).get("rounds") or 0),
                "kind": str((self.compaction or {}).get("kind") or ""),
                "cut": self.compact_cut(),
                "chars": len(str((self.compaction or {}).get("text") or "")),
            },
            "turns": [t.public() for t in self.turns],
        }


class ConversationStore:
    """内存 + 磁盘。会话很小（几十 KB），全部驻留内存没有压力。"""

    def __init__(self, root: Path, keep: int = 32):
        self.root = Path(root)
        self.keep = keep
        self._items: dict[str, Conversation] = {}
        # 正在跑任务的会话：淘汰时跳过。被踢出内存后同一段对话会出现两个实例
        # （一个在运行线程手里、一个从磁盘读进来），各自 save() 互相覆盖，丢轮次。
        self.protected: set[str] = set()
        # 建/取/删都要串起来：两个请求同时打开同一段对话时，各自从磁盘读一份
        # → 内存里两个实例 → 各写各的，谁后写谁赢，另一边的轮次就没了。
        self._lock = threading.RLock()
        # 列表摘要缓存：key = 文件名，value = (mtime, size, summary)。
        # 左侧列表每次刷新都要读几十个会话文件，不缓存的话每次都在解析整份 JSON。
        self._summary_cache: dict[str, tuple[int, int, dict]] = {}

    @_locked
    def get(self, cid: str) -> Conversation | None:
        # 会话 id 会被拼成文件名，`..` / `\` 都必须在进这里之前挡掉。
        # 上层（api）大多校验过，但定时任务的持久化配置里可能是脏数据。
        if not cid or not CID_RE.match(str(cid)):
            return None
        cid = str(cid)
        item = self._items.get(cid)
        if item is not None:
            return item
        path = self.root / f"{cid}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        conv = Conversation(id=str(data.get("id") or cid),
                            created_at=str(data.get("created_at") or ""),
                            path=path)
        conv.turns = _turns_from(data.get("turns"))
        conv.head = _head_from(conv.turns, str(data.get("head") or ""))
        main = str(data.get("main") or "")
        conv.main = main if any(t.id == main for t in conv.turns) else ""
        conv.peek = bool(data.get("peek"))
        conv.custom_title = str(data.get("custom_title") or "")
        conv.auto_title = str(data.get("auto_title") or "")
        conv.tokens = _as_int(data.get("tokens"))
        comp = data.get("compaction")
        conv.compaction = dict(comp) if isinstance(comp, dict) else {}
        conv.archived = bool(data.get("archived"))
        conv.pinned = bool(data.get("pinned"))
        conv.source = str(data.get("source") or "")
        self._items[cid] = conv
        self._evict(skip=cid)
        return conv

    @_locked
    def protect(self, cid: str) -> None:
        """把正在跑的会话 pin 住；和 `_evict` 共用 store 锁，避免保护前被淘汰。"""
        if cid:
            self.protected.add(str(cid))

    @_locked
    def unprotect(self, cid: str) -> None:
        if cid:
            self.protected.discard(str(cid))

    @_locked
    def create(self) -> Conversation:
        # 原来用"毫秒 % 1000"，同一毫秒建两段会话会撞号，后建的那段直接**覆盖**先建的
        # （文件同名）。改成随机后缀 + 撞了就重发号，宁可贵几微秒。
        cid = ""
        for _ in range(20):
            cid = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
            if cid not in self._items and not (self.root / f"{cid}.json").exists():
                break
        conv = Conversation(id=cid, created_at=_now(), path=self.root / f"{cid}.json")
        self._items[cid] = conv
        conv.save()
        self._evict(skip=cid)
        return conv

    @_locked
    def get_or_create(self, cid: str | None) -> Conversation:
        if cid and CID_RE.match(cid):
            found = self.get(cid)
            if found is not None:
                return found
        return self.create()

    def recent(self, limit: int = 20) -> list[dict]:
        """最近会话列表：按最后活动时间倒序。

        直接扫磁盘而不是只用内存里的：进程重启后内存是空的，但用户的会话还在，
        列表该照常显示（点开时再按需把整段读进来）。
        """
        # 搜索要能翻到更早的会话：调用方会传 500，不能再被 50 卡住。
        # 上限仍然保留，避免一个异常的大数字把整棵目录读进来。
        limit = max(1, min(int(limit), 5000))
        items: list[dict] = []
        if not self.root.is_dir():
            return items
        for path in self.root.glob("*.json"):
            try:
                st = path.stat()
            except OSError:
                continue
            cached = self._summary_cache.get(path.name)
            if (cached and cached[0] == int(st.st_mtime_ns)
                    and cached[1] == int(st.st_size)):
                items.append(dict(cached[2]))
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue          # 坏文件不该让整个列表消失
            if not isinstance(data, dict):
                continue          # 合法 JSON 但不是对象（列表/字符串）：同样是坏文件
            raw_list = data.get("turns") or []
            turns = _turns_from(raw_list)
            if raw_list and not turns:
                continue          # 文件里有轮次但一条都读不出来：跳过，别显示成"新会话"
            head = _head_from(turns, str(data.get("head") or ""))
            tmp = Conversation(id=str(data.get("id") or path.stem),
                               created_at=str(data.get("created_at") or ""),
                               turns=turns, head=head,
                               # 带上 peek：列表里的"几轮"要和打开后看到的一致
                               # （跳过去"看"整条支线时，屏幕上可能有 4 轮、列表却写 3 轮）
                               peek=bool(data.get("peek")),
                               custom_title=str(data.get("custom_title") or ""),
                               auto_title=str(data.get("auto_title") or ""),
                               tokens=_as_int(data.get("tokens")),
                               archived=bool(data.get("archived")),
                               pinned=bool(data.get("pinned")),
                               source=str(data.get("source") or ""))
            s = tmp.summary()
            s["updated_at"] = str(data.get("updated_at") or s["updated_at"] or "")
            self._summary_cache[path.name] = (int(st.st_mtime_ns), int(st.st_size), dict(s))
            items.append(s)
        # 先按时间倒序，再把置顶的稳定地挪到前面（两次排序比自定义 key 好懂：
        # 时间戳是 "YYYY-MM-DD HH:MM:SS" 字符串，直接比就是对的）
        items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
        items.sort(key=lambda x: 0 if x.get("pinned") else 1)
        return items[:limit]

    @_locked
    def drop(self, cid: str) -> bool:
        """忘掉这段对话 —— 挪进回收站，不是真删。返回是否真的挪走了。

        为什么改掉 unlink：删除是**不可逆**的，而用户点那个「×」经常只是想清一下列表。
        挪进 `_trash/` 之后能反悔，代价只是磁盘上多留几份文件（最多 10 段）。
        """
        self._items.pop(cid, None)
        self._summary_cache.pop(f"{cid}.json", None)
        src = self.root / f"{cid}.json"
        if not src.is_file():
            return False
        trash = self.root / "_trash"
        try:
            trash.mkdir(parents=True, exist_ok=True)
            src.replace(trash / f"{cid}.json")      # 同一目录树内，原子
        except OSError:
            return False
        self._trim_trash()
        return True

    def trash(self, limit: int = 10) -> list[dict]:
        """回收站里有什么。删除时间用文件 mtime —— 不必往里塞新字段。"""
        folder = self.root / "_trash"
        if not folder.is_dir():
            return []
        out: list[dict] = []
        for p in folder.glob("*.json"):
            # 文件名不是合法会话编号（从外面拷进来的、旧版本留下的）就别列：
            # `restore()` / `purge()` 两头都按 CID_RE 校验，列出来点下去只会
            # 得到一句"会话编号格式不对"——能看不能用的按钮比不显示更糟。
            if not CID_RE.match(p.stem):
                continue
            try:
                mtime = p.stat().st_mtime
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            title = str(data.get("custom_title") or data.get("auto_title") or "").strip()
            if not title:
                for t in (data.get("turns") or []):
                    task = " ".join(str(t.get("task") or "").split())
                    if task:
                        title = task[:28] + ("…" if len(task) > 28 else "")
                        break
            out.append({
                "id": p.stem,
                "title": title or "（没有标题）",
                "turns": len(data.get("turns") or []),
                "deleted_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
            })
        out.sort(key=lambda x: x["deleted_at"], reverse=True)
        return out[:limit]

    @_locked
    def restore(self, cid: str) -> bool:
        """从回收站捡回来。同名会话已经存在时不动手（免得覆盖新内容）。"""
        if not CID_RE.match(cid or ""):
            return False
        src = self.root / "_trash" / f"{cid}.json"
        dst = self.root / f"{cid}.json"
        if not src.is_file() or dst.exists():
            return False
        try:
            src.replace(dst)
        except OSError:
            return False
        self._items.pop(cid, None)          # 下次 get 从磁盘重读
        self._summary_cache.pop(f"{cid}.json", None)
        return True

    @_locked
    def purge(self, cid: str) -> bool:
        """彻底删掉回收站里的那一条。只有用户明确说"这个不要了"才走这里。"""
        if not CID_RE.match(cid or ""):
            return False
        p = self.root / "_trash" / f"{cid}.json"
        if not p.is_file():
            return False
        try:
            p.unlink()
            return True
        except OSError:
            return False

    def _trim_trash(self, keep: int = 10) -> None:
        """回收站最多留 10 条，超了删最旧的 —— 它是"后悔药"，不是归档柜。"""
        folder = self.root / "_trash"
        if not folder.is_dir():
            return
        files: list[tuple[float, Path]] = []
        for p in folder.glob("*.json"):
            try:
                files.append((p.stat().st_mtime, p))
            except OSError:
                continue
        files.sort(reverse=True)
        for _, p in files[keep:]:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _evict(self, skip: str = "") -> None:
        overflow = len(self._items) - self.keep
        if overflow <= 0:
            return
        # 先丢内存里最久没动过的（磁盘文件保留，下次用到再读回来）。
        # protected 里的是正在跑任务的，一律不动 —— 宁可在内存里多留几段
        # （每段几十 KB），也不能让运行中的会话变成两份。
        #
        # skip：刚 get/create 的那段绝不能在这一轮被踢掉。新建会话没有 turns，
        # 排序键是空串，恰好最容易被选中；读进来的旧会话也可能因为最后一条
        # 时间早而被立刻淘汰 —— 两种都会让内存/磁盘出现两个实例。
        order = sorted(self._items.items(),
                       key=lambda kv: kv[1].turns[-1].ts if kv[1].turns else "")
        for cid, _ in order:
            if overflow <= 0:
                break
            if cid == skip or cid in self.protected:
                continue
            self._items.pop(cid, None)
            overflow -= 1


def _turns_from(raw_list) -> list[Turn]:
    """把磁盘上的 turns 读成节点，并给**老文件**补上 id/parent。

    2026-10-30 之前存的是纯列表，没有树。迁移规则就是"当时它本来就是一条线"：
    按顺序串成 t1 → t2 → …，head 由 `_head_from` 取最后一个。
    这样旧会话照样能打开，一打开就具备回退/分支能力。
    """
    out: list[Turn] = []
    for raw in raw_list or []:
        if not isinstance(raw, dict):
            continue
        fields = {k: raw.get(k) for k in (
            "run_id", "task", "kind", "status", "reply", "facts", "artifacts",
            "ts", "id", "parent", "faded", "resume") if raw.get(k) is not None}
        try:
            out.append(Turn(**fields))
        except TypeError:
            continue
    # 老文件补号：按出现顺序串成一条链
    prev = ""
    for i, t in enumerate(out, 1):
        if not t.id:
            t.id = f"t{i}"
        if not t.parent and prev and t is not out[0]:
            t.parent = prev
        prev = t.id
    # 有可能重号（手改文件）：兜一层，后面的改成顺延号
    seen: set[str] = set()
    for t in out:
        if t.id in seen:
            t.id = f"t{len(seen) + 1}x"
        seen.add(t.id)
    return out


def _head_from(turns: list[Turn], head: str) -> str:
    """确定当前停在哪：文件里有就用它，否则落到最后一个节点。"""
    if head and any(t.id == head for t in turns):
        return head
    return turns[-1].id if turns else ""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _as_int(v, default: int = 0) -> int:
    """会话文件是用户能直接打开改的，`"tokens": "12k"` 不该把整个列表打成 500。"""
    try:
        return int(v or default)
    except (TypeError, ValueError):
        return default


def _clip(text: str, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _short_ts(ts: str) -> str:
    """`2026-11-02 18:50:00` → `11-02 18:50`。给模型看的记忆里带个时间，
    它才知道"这是六个小时前说的"还是"刚刚说的"。解析不了就不带。"""
    t = str(ts or "").strip()
    if len(t) >= 16 and t[4] == "-" and t[7] == "-":
        return t[5:16]
    return ""
