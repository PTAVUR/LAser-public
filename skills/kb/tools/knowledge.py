"""本地知识库检索（RAG）：把读区里的文档切块建索引，按问题检索出证据片段。

这是「检索增强」的那一半。模型不知道你公司的售后细则，也不知道上周才定的
差旅标准；与其让它照着常识编，不如先把相关原文找出来放进上下文，再让它照着说。

## 三条取舍，改代码前先读

1. **索引只放内存**。语料是十几份文档的量级，全量重建不到 100ms；落盘索引要
   额外处理失效、版本、并发写三件事，收益不抵成本。失效判断用
   `(路径, mtime, size)` 指纹 —— 文档改一个字就自动重建。

2. **检索走两路再融合**。BM25 吃精确词（型号、编号、专有名词），TF-IDF 向量吃
   「换了说法也能对上」；中文短查询单用一路都会漏。融合用 RRF 按**名次**投票，
   而不是把两路分数加权相加 —— BM25 分数无上界、余弦在 [0,1]，加权就得调一个
   没人解释得清的系数，换个语料又得重调。

3. **向量是本地字符 n-gram TF-IDF，不调 embedding 接口**。离线可用、零依赖、
   每一维都说得清是哪两个字。代价是语义泛化弱于神经向量（"退款"对不上"退钱"），
   这一块交给 BM25 的字符重叠兜底。要换神经向量只需替换 `_Vectors`，
   `search()` 的接口不用动。
"""
from __future__ import annotations

import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field

from app.registry import Tool, ToolContext
from app.schemas import ToolResult

# 只在读区里找文档。data/kb 是约定目录，用户也可以把资料直接丢在 data/ 下别处
SUFFIXES = {".md", ".markdown", ".txt"}
DEFAULT_DIR = "data/kb"

MAX_CHARS = 640          # 单块正文上限（字）。约 400 token，四块刚好塞满上下文
OVERLAP = 100            # 相邻块重叠字数，防止答案正落在切口上
MIN_CHUNK = 24           # 短于这个字数的块直接丢（多半是标题下的空行）
EVIDENCE_BUDGET = 1900   # 一组证据的总字数预算，按 top_k 均分给每一段

# 中文按二元组、英文按整词、数字按整串。见 tokenize 的说明。
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_+\-.]*|\d+(?:\.\d+)?|[\u4e00-\u9fff]+")

# 建好的索引按「目录 + 指纹」缓存在进程里。桌面端一次会话里反复追问同一批
# 资料是常态，每次都重建纯属浪费。
_CACHE: dict[str, "_Index"] = {}
_LOCK = threading.Lock()


# ---------------------------------------------------------------- 分词与切块

def tokenize(text: str) -> list[str]:
    """英文按整词、数字按整串、中文按二元组。

    为什么中文不按单字：单字里一半是「的、是、在」，IDF 压不住噪声，而且
    「退货」被拆成「退」「货」以后，和「换货」就区分不开了。二元组在短查询上
    命中率明显更高，代价是词表大一倍 —— 这个量级不在乎。
    """
    out: list[str] = []
    for m in _TOKEN_RE.finditer(text.lower()):
        seg = m.group()
        if seg[0].isascii():
            out.append(seg)
        elif len(seg) == 1:
            out.append(seg)
        else:
            out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return out


@dataclass
class Chunk:
    """一块证据。doc/heading 是给用户看的溯源信息，text 是给模型看的正文。"""

    doc: str                 # 相对知识库根的路径，如 售后政策.md
    heading: str             # 标题链，如 第二章 退货 › 七天无理由
    text: str
    seq: int                 # 在所属文档里的第几块，引用时能定位

    @property
    def label(self) -> str:
        return f"{self.doc} › {self.heading}" if self.heading else self.doc


def _split_blocks(text: str) -> list[tuple[str, str]]:
    """把正文切成 (标题链, 段落) 序列。

    按 Markdown 标题维护一个层级栈，所以「第二章 退货 › 七天无理由」这种
    完整路径能一路带下去 —— 检索结果里只写「七天无理由」，用户不知道它在
    说什么的上下文里。
    """
    heading: list[tuple[int, str]] = []
    buf: list[str] = []
    blocks: list[tuple[str, str]] = []

    def chain() -> str:
        # 只留最后两级。一级标题通常是文档名（「星海科技 · 差旅与费用报销管理办法」），
        # 每块都重复一遍纯属噪声；「第三章 交通与住宿标准 › 3.2 住宿标准」才是能定位的信息。
        return " › ".join(t for _, t in heading[-2:])

    def flush() -> None:
        if buf:
            para = "\n".join(buf).strip()
            if para:
                blocks.append((chain(), para))
            buf.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        m = re.match(r"^(#{1,6})\s+(.+)$", line)
        if m:
            flush()
            lv = len(m.group(1))
            while heading and heading[-1][0] >= lv:
                heading.pop()
            heading.append((lv, m.group(2).strip()))
            continue
        if not line.strip():
            flush()
            continue
        buf.append(line)
    flush()
    return blocks


def _hard_split(text: str, limit: int) -> list[str]:
    """单段就超过上限时按句末标点硬切；再切不开就按字数切。

    不按字数直接切的原因：切在句子中间，向量那边会把半句话当成一个语义单元，
    检索出来读着也别扭。
    """
    if len(text) <= limit:
        return [text]
    out: list[str] = []
    buf = ""
    for sent in re.split(r"(?<=[。！？；!?;\n])", text):
        if not sent:
            continue
        if len(sent) > limit:               # 长表格行、无标点的清单
            if buf:
                out.append(buf)
                buf = ""
            out.extend(sent[i:i + limit] for i in range(0, len(sent), limit))
            continue
        if len(buf) + len(sent) > limit and buf:
            out.append(buf)
            buf = ""
        buf += sent
    if buf:
        out.append(buf)
    return out


def chunk_document(text: str, doc: str) -> list[Chunk]:
    """按「标题换块、段落装满、超长硬切」切成 500~700 字的块。

    overlap 只在同一标题下顺延；换标题时**不带**上一块的尾巴 —— 跨主题的
    重叠会把两段不相干的内容缝在一起，检索命中后模型容易张冠李戴。
    """
    chunks: list[Chunk] = []
    head = ""
    cur: list[str] = []
    cur_len = 0

    def emit(carry: bool = True) -> None:
        nonlocal cur, cur_len
        body = "\n".join(cur).strip()
        if body:
            chunks.append(Chunk(doc=doc, heading=head, text=body, seq=len(chunks)))
            tail = body[-OVERLAP:] if carry and len(body) > OVERLAP else ""
        else:
            tail = ""
        cur = [tail] if tail else []
        cur_len = len(tail)

    for heading, para in _split_blocks(text):
        if heading != head:
            emit(carry=False)
            head = heading
        for piece in _hard_split(para, MAX_CHARS - OVERLAP):
            if cur_len + len(piece) > MAX_CHARS and cur_len > OVERLAP:
                emit()
            cur.append(piece)
            cur_len += len(piece)
    emit()

    keep = [c for c in chunks if len(c.text.strip()) >= MIN_CHUNK]
    for i, c in enumerate(keep):
        c.seq = i
    return keep


# ---------------------------------------------------------------- 两路检索

class _BM25:
    """标准 BM25（k1=1.5, b=0.75）。

    k1 控制词频饱和：一个词出现 10 次不该比出现 1 次重要 10 倍。
    b 控制长度归一：长块天然更容易命中任何词，得压一压。
    这两个值取自 Robertson 的常用档，语料再小也不至于调它。
    """

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.n = len(docs)
        self.lens = [len(d) for d in docs]
        self.avg = (sum(self.lens) / self.n) if self.n else 0.0
        self.tfs = [Counter(d) for d in docs]
        df: Counter[str] = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        self.idf = {
            t: math.log(1 + (self.n - c + 0.5) / (c + 0.5)) for t, c in df.items()
        }

    def scores(self, query: list[str]) -> list[float]:
        out = [0.0] * self.n
        if not self.n:
            return out
        for t in set(query):
            idf = self.idf.get(t)
            if idf is None:          # 查询里的词在语料里一次都没出现过
                continue
            for i, tf in enumerate(self.tfs):
                f = tf.get(t, 0)
                if not f:
                    continue
                dl = self.lens[i] or 1
                out[i] += idf * f * (self.k1 + 1) / (
                    f + self.k1 * (1 - self.b + self.b * dl / self.avg)
                )
        return out


class _Vectors:
    """TF-IDF 稀疏向量 + 余弦。用 dict 存，避免为了这点计算引入 numpy。

    归一化在入库时做掉，查询时只做一次；余弦退化成点积。
    """

    def __init__(self, docs: list[list[str]]) -> None:
        n = len(docs)
        df: Counter[str] = Counter()
        for d in docs:
            df.update(set(d))
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}
        self._default = math.log(n + 2) + 1
        self.vecs = [self._mk(d) for d in docs]

    def _mk(self, tokens: list[str]) -> dict[str, float]:
        tf = Counter(tokens)
        v = {t: (1 + math.log(c)) * self.idf.get(t, self._default) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def query(self, tokens: list[str]) -> dict[str, float]:
        return self._mk(tokens)

    @staticmethod
    def cosine(a: dict[str, float], b: dict[str, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        return sum(w * b.get(t, 0.0) for t, w in a.items())


def _rrf(rankings: list[list[int]], k: int = 60) -> dict[int, float]:
    """Reciprocal Rank Fusion：只按名次投票，躲开两路分数量纲不一致的问题。

    k=60 是原论文的经验值：压住「第一名通吃」，又让双路都命中的块明显胜出。
    """
    fused: dict[int, float] = {}
    for ranking in rankings:
        for rank, idx in enumerate(ranking):
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (k + rank + 1)
    return fused


# ---------------------------------------------------------------- 索引

@dataclass
class _Index:
    root: Path
    fingerprint: tuple = ()
    chunks: list[Chunk] = field(default_factory=list)
    bm25: _BM25 | None = None
    vec: _Vectors | None = None
    doc_chunks: dict[str, int] = field(default_factory=dict)


def _collect(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in SUFFIXES and not p.name.startswith("."):
            files.append(p)
    return files


def _fingerprint(files: list[Path]) -> tuple:
    out = []
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((str(p), st.st_mtime_ns, st.st_size))
    return tuple(out)


def build(root: Path) -> _Index:
    files = _collect(root)
    idx = _Index(root=root, fingerprint=_fingerprint(files))
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()
        got = chunk_document(text, rel)
        if got:
            idx.chunks.extend(got)
            idx.doc_chunks[rel] = len(got)
    if idx.chunks:
        # 标题里的词重复计入（相当于 BM25F 的字段加权）：问「住宿标准」时，
        # 「3.2 住宿标准」必须排在「3.3 特殊情形」前面 —— 后者正文里也提了好几次
        # 「住宿费」，不靠标题加权压不住。只加权、不单独建索引，够用且好解释。
        toks = [
            tokenize(c.text) + tokenize(c.heading) * 2 for c in idx.chunks
        ]
        idx.bm25 = _BM25(toks)
        idx.vec = _Vectors(toks)
    return idx


def load(root: Path) -> _Index:
    """取索引：指纹没变就复用，变了就重建。"""
    key = str(root)
    files = _collect(root)
    fp = _fingerprint(files)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit.fingerprint == fp:
            return hit
    idx = build(root)
    with _LOCK:
        _CACHE[key] = idx
    return idx


def search(idx: _Index, query: str, top_k: int, doc: str = "") -> list[dict]:
    """两路召回 → RRF 融合 → 取前 top_k。返回带两路命中的明细，便于解释排序。"""
    if not idx.chunks or idx.bm25 is None or idx.vec is None:
        return []
    allowed = None
    if doc.strip():
        want = doc.strip().lower()
        allowed = {i for i, c in enumerate(idx.chunks) if want in c.doc.lower()}
        if not allowed:
            return []

    qt = tokenize(query)
    if not qt:
        return []
    bm = idx.bm25.scores(qt)
    qv = idx.vec.query(qt)
    cos = [idx.vec.cosine(qv, v) for v in idx.vec.vecs]

    def rank(scores: list[float]) -> list[int]:
        cand = [i for i in range(len(scores)) if scores[i] > 0]
        if allowed is not None:
            cand = [i for i in cand if i in allowed]
        cand.sort(key=lambda i: -scores[i])
        return cand[:40]

    bm_rank = rank(bm)
    vec_rank = rank(cos)
    fused = _rrf([bm_rank, vec_rank])
    if not fused:
        return []
    order = sorted(fused, key=lambda i: -fused[i])[:max(1, top_k)]
    out = []
    for i in order:
        c = idx.chunks[i]
        out.append({
            "index": i,
            "doc": c.doc,
            "heading": c.heading,
            "seq": c.seq,
            "text": c.text,
            "score": round(fused[i], 4),
            "bm25": round(bm[i], 3),
            "cosine": round(cos[i], 3),
            "both": (bm[i] > 0) and (cos[i] > 0),
        })
    return out


# ---------------------------------------------------------------- 工具

class KbIndexArgs(BaseModel):
    path: str = Field(default=DEFAULT_DIR, description="知识库目录，默认 data/kb")
    rebuild: bool = Field(default=False, description="强制重建索引（默认按文件改动自动判断）")


class KbSearchArgs(BaseModel):
    query: str = Field(description="要查的问题，写完整的自然语言句子比堆关键词命中率高")
    top_k: int = Field(default=4, ge=1, le=8, description="返回几段证据，默认 4")
    doc: str = Field(default="", description="只在这份文档里查（写文件名的一部分即可），留空=全库")
    path: str = Field(default=DEFAULT_DIR, description="知识库目录，默认 data/kb")


def _resolve_root(ctx: ToolContext, path: str) -> Path:
    root = ctx.sandbox.resolve(path or DEFAULT_DIR, must_exist=True)
    if not root.is_dir():
        raise ValueError(f"{path} 不是目录")
    return root


def _kb_index(ctx: ToolContext, path: str = DEFAULT_DIR, rebuild: bool = False) -> ToolResult:
    try:
        root = _resolve_root(ctx, path)
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            ok=False,
            error_code="NOT_FOUND",
            error=f"知识库目录不可用：{e}。把要检索的 md / txt 放进 data/kb/ 再试。",
        )

    if rebuild:
        with _LOCK:
            _CACHE.pop(str(root), None)
    idx = load(root)

    if not idx.chunks:
        files = _collect(root)
        if not files:
            return ToolResult(
                ok=False,
                error_code="KB_EMPTY",
                error=f"{ctx.sandbox.rel(root)} 里没有 md / txt 文档。"
                      f"先把资料放进去，或换一个目录。",
            )
        return ToolResult(
            ok=False,
            error_code="KB_EMPTY",
            error=f"{ctx.sandbox.rel(root)} 里有 {len(files)} 个文件，"
                  f"但都没切出有效内容（可能全是空文件或单行标题）。",
        )

    total = sum(len(c.text) for c in idx.chunks)
    docs = sorted(idx.doc_chunks.items(), key=lambda kv: -kv[1])
    lines = [f"【知识库】{ctx.sandbox.rel(root)}：{len(docs)} 篇、{len(idx.chunks)} 块、{total:,} 字"]
    for name, n in docs:
        lines.append(f"  · {name}（{n} 块）")
    return ToolResult(
        ok=True,
        data={
            "root": ctx.sandbox.rel(root),
            "docs": {k: v for k, v in docs},
            "chunks": len(idx.chunks),
            "chars": total,
        },
        summary="\n".join(lines),
    )


def _kb_search(ctx: ToolContext, query: str = "", top_k: int = 4,
               doc: str = "", path: str = DEFAULT_DIR) -> ToolResult:
    q = (query or "").strip()
    if not q:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="query 不能为空")

    try:
        root = _resolve_root(ctx, path)
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            ok=False,
            error_code="NOT_FOUND",
            error=f"知识库目录不可用：{e}。把要检索的 md / txt 放进 data/kb/ 再试。",
        )

    idx = load(root)
    if not idx.chunks:
        return ToolResult(
            ok=False, error_code="KB_EMPTY",
            error=f"{ctx.sandbox.rel(root)} 里没有可检索的内容（需要 md / txt 文档）。",
        )

    hits = search(idx, q, top_k, doc)
    if not hits:
        return ToolResult(
            ok=False,
            error_code="KB_NO_MATCH",
            error=f"知识库里没有与「{q}」相关的内容"
                  + (f"（限定在 {doc}）" if doc else "")
                  + "。换个说法，或先 kb_index 看看库里有什么。",
        )

    # 证据块按「资料1 资料2」编号。为什么不用 [1][2]：执行器给步骤编号用的是
    # `[[ev:s1]]` 这种方括号语法，两套方括号摆在一起，模型会把资料编号写成步骤编号
    # （实测出现过只跑了一步却标 [[ev:s2]]）。换成"资料N"就分得开了。
    #
    # 每段的字数按 top_k 均分（总预算 EVIDENCE_BUDGET）：证据是要整段进提示词的，
    # 拼完再让下游按 1800 字硬截，会出现"前两段完整、第三段只剩半句"——
    # 实测问"哪些情况不保修"，恰恰是第三段被砍掉，模型只能答"进液等，已截断"。
    per = max(260, EVIDENCE_BUDGET // max(len(hits), 1))
    blocks = []
    for n, h in enumerate(hits, 1):
        head = f"资料{n}｜{h['doc']}"
        if h["heading"]:
            head += f" › {h['heading']}"
        path_hint = " · 双路命中" if h["both"] else ""
        text = h["text"]
        if len(text) > per:
            text = text[:per].rstrip() + "…（本段较长，已截取前半）"
        blocks.append(f"{head}（第 {h['seq'] + 1} 块{path_hint}）\n{text}")
    body = "\n\n".join(blocks)

    top = hits[0]
    summary = (
        f"从 {len(idx.doc_chunks)} 篇文档里检出 {len(hits)} 段证据，"
        f"最相关的是「{top['doc']} › {top['heading'] or '正文'}」"
        f"（RRF {top['score']:.3f}）。证据原文见 data，回答时按「资料N」标注来源。"
    )

    # 相关度太低要告警：这是"库里有但没有真正对得上的内容"，
    # 让重规划去换个说法再查，或者改用 web_search，而不是硬着头皮编。
    if top["score"] < 0.012 or (not top["both"] and top["bm25"] <= 0):
        return ToolResult(
            ok=True, data={"query": q, "hits": hits, "evidence": body},
            summary=summary,
            warnings=[f"检索相关度偏低（最高 RRF {top['score']:.3f}），"
                      f"这些片段可能答不了「{q}」，需要换关键词或换信息源"],
        )

    return ToolResult(ok=True, data={"query": q, "hits": hits, "evidence": body},
                      summary=summary)


TOOLS = [
    Tool(
        name="kb_index",
        description="查看本地知识库里有哪些文档、各切成几块；可强制重建索引",
        category="read",
        args_model=KbIndexArgs,
        fn=_kb_index,
    ),
    Tool(
        name="kb_search",
        description=("在本地知识库（data/kb 下的 md/txt）里检索证据片段："
                     "BM25 关键词 + TF-IDF 向量双路召回，返回带编号的原文，"
                     "回答内部规定、产品参数、流程细则这类问题前先用它"),
        category="read",
        args_model=KbSearchArgs,
        fn=_kb_search,
    ),
]
