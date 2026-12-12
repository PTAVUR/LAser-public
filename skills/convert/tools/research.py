"""格式侦察：这是个什么文件、有没有现成方案、两个私有格式怎么对上语义。

这是「格式转换」技能里**先想清楚再动手**的那一块。和 `format.py` 的分工：

    research（这里）             format.py
    ─────────────────            ──────────────────
    这是谁的变体？                从样本学 spec
    网上有没有人做过？            按 spec 编解码
    两个格式的字段怎么对应？      私有 ↔ 通用 ↔ 私有
    转完怎么算"效果一致"？        自证（解→编逐字节）

四条工具各管一件事，不合并：模型需要"只查不做"的余地。很多格式
（压缩、带账号校验、加密）查完就该停手，不该硬拆。

## 一条硬规矩

**先说依据，再说结论。** 每条结论都带 urls / 偏移 / 字段名这类可核对的东西；
认不出来、查不到、对不上，都直说。宁可交一份"只认出容器、里面解不开"的报告，
也不要编一个看起来完整、装进目标软件就崩的 spec。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from app import format_kb, formats, identify, offline, semantics, tlv
from app.config import CONFIG
from app.registry import Tool, ToolContext
from app.schemas import ToolResult

# 抓页面时只认这些行：格式文档里真正有用的信息长什么样。
# 别把 "format" 单独放进来 —— 导航栏、页脚、"在线转换格式" 全都会命中，
# 抓回来一堆 "Print MaestroMail Freeware" 这种噪声。
_HINT_PAT = re.compile(
    r"(magic|header|offset|struct\.|0x[0-9a-fA-F]{2,}|aes|rc4|xor|encrypt|decrypt|"
    r"zlib|gzip|偏移|文件头|密钥|加密|解密|字段|字节|结构|解析)", re.I)


class IdentifyArgs(BaseModel):
    paths: list[str] = Field(min_length=1, description="要认的文件，一个或多个")


class LookupArgs(BaseModel):
    topic: str = Field(description="格式名/扩展名/特征，例如 `ncm 网易云 音乐`、`.pfs 私有格式`")
    target: str = Field(default="", description="目标格式（可选），会额外查「A 转 B」的现成方案")
    max_pages: int = Field(default=2, description="抓几个页面的正文，1-3，越多越慢")


class SemanticsArgs(BaseModel):
    spec: str = Field(description="已登记的私有格式名（format_kinds 里能看到）")
    samples: list[str] = Field(default_factory=list, description="该格式的样本文件，用于统计取值范围")


class MapArgs(BaseModel):
    source: str = Field(description="源格式名（已登记的私有格式）")
    target: str = Field(description="目标格式名（已登记的私有格式）")
    samples: list[str] = Field(min_length=1, description="源格式的样本（最好和要转的文件不是同一批）")
    target_samples: list[str] = Field(default_factory=list,
                                      description="目标格式的样本：有它才能逐值对上、算出单位换算")
    convert: str = Field(default="", description="要转的文件；留空只出映射表、不动文件")
    out: str = Field(default="", description="成品文件名；留空自动起名")
    override: dict = Field(default_factory=dict,
                           description=('人工指定映射：{"目标字段": "源字段"} 或 '
                                        '{"目标字段": {"source": "源字段", "scale": 0.01}}'))


class RegistryArgs(BaseModel):
    action: str = Field(default="list", description="list=看全部；get=查一条；remember=记一条；route=记一条转换路线")
    name: str = Field(default="", description="格式 id 或名字（get/remember）")
    title: str = Field(default="", description="人看的标题")
    kind: str = Field(default="", description="fixed-record / tlv2+records / encrypted-container …")
    magic: str = Field(default="", description="开头特征；二进制用 hex:<十六进制>")
    ext: list[str] = Field(default_factory=list, description="扩展名，如 ['.prst']")
    structure: str = Field(default="", description="结构的一句话说明")
    handler: dict = Field(default_factory=dict,
                          description='处理器，如 {"type":"module","module":"app.prst"}')
    sources: list[dict] = Field(default_factory=list, description="资料出处 [{url, what}]")
    unknowns: list[str] = Field(default_factory=list, description="还没解开的点")
    notes: str = Field(default="", description="备注")
    from_id: str = Field(default="", description="路线：源格式 id")
    to_id: str = Field(default="", description="路线：目标格式 id")
    route_handler: str = Field(default="", description="路线：用哪个工具/函数")
    route_note: str = Field(default="", description="路线说明")
    verified: bool = Field(default=False, description="这次是否已跑通验证")
    path: str = Field(default="", description="要查的文件路径（get 时可代替 name）")


class TlvArgs(BaseModel):
    action: str = Field(default="decode", description="decode=拆成 JSON；encode=JSON 编回去；verify=只检查")
    path: str = Field(description="文件路径（decode/verify 用原文件，encode 用 JSON）")
    name: str = Field(default="", description="登记成什么名字；留空用文件名")
    out: str = Field(default="", description="输出文件名；留空自动")


class ReverseArgs(BaseModel):
    paths: list[str] = Field(min_length=1, description="要逆向的文件，同一格式给多份最好")
    goal: str = Field(default="", description="想达到什么效果，例如「转成 csv」「让另一个软件能读」")
    target: str = Field(default="", description="目标格式名（可选）")
    target_samples: list[str] = Field(
        default_factory=list,
        description="目标格式的样本（同一批数据由另一个软件导出），用于定映射与单位换算")


class VerifyArgs(BaseModel):
    left: str = Field(description="原文件（或参考文件）")
    right: str = Field(description="转出来的文件")


def _read(ctx: ToolContext, raw: str) -> tuple[Path, str]:
    p = ctx.sandbox.resolve(str(raw).strip(), must_exist=True)
    return p, ctx.sandbox.rel(p)


def _blob(p: Path, limit: int = 64 << 20) -> bytes:
    """样本要整份做统计，先挡住"一个几十 GB 的假样本"。"""
    try:
        size = p.stat().st_size
    except OSError as e:
        raise formats.FormatError(f"{p.name} 读不到：{e}", code="UNREADABLE") from e
    if size > limit:
        raise formats.FormatError(
            f"{p.name} 有 {size / 1048576:.1f}MB，超过 {limit // 1048576}MB，"
            "不能整份读入", code="TOO_BIG")
    return p.read_bytes()


def _identify(ctx: ToolContext, paths: list[str]) -> ToolResult:
    out = []
    fails = []
    # 内置档案只登记一次：以前在循环里调，N 个文件就重扫 N 遍 spec 目录
    try:
        format_kb.ensure_builtins()
    except Exception:  # noqa: BLE001 —— 档案库坏了不该让"认文件"失败
        pass
    for raw in [str(x).strip() for x in paths if str(x).strip()]:
        try:
            p, rel = _read(ctx, raw)
        except Exception as e:  # noqa: BLE001
            fails.append(f"{raw}：读不到（{type(e).__name__}）")
            continue
        try:
            info = identify.identify(p)
        except Exception as e:  # noqa: BLE001
            fails.append(f"{rel}：认不出来（{type(e).__name__}）")
            continue
        info["file"] = rel
        try:
            # 只读前 64 字节：`p.read_bytes()[:64]` 会把整份文件读进内存，
            # 一个 2GB 的视频候选文件就这么被读了两遍。
            with p.open("rb") as fh:
                head64 = fh.read(64)
            rec = format_kb.match(prefix=head64, ext=p.suffix)
        except Exception:  # noqa: BLE001 —— 档案库坏了不该让"认文件"失败
            rec = None
        if rec:
            info["known"] = {"id": rec["id"], "title": rec.get("title", ""),
                             "kind": rec.get("kind", ""),
                             "handler": rec.get("handler") or {},
                             "verified": rec.get("verified") or {}}
        out.append(info)

    if not out:
        return ToolResult(ok=False, error_code="IDENTIFY_FAILED",
                          error="这些文件都没认出来：" + "；".join(fails[:3]),
                          warnings=["先确认路径在读区里；确实认不出来时，用 read_text / 十六进制看开头"])

    lines = []
    for i in out:
        line = f"{i['file']}：{i['conclusion']}"
        if i.get("detail", {}).get("subtype"):
            line += f"（{i['detail']['subtype']}，{i['detail'].get('entries', 0)} 个条目）"
        if i.get("embedded"):
            first = i["embedded"][0]
            line += f"，偏移 {first['offset']} 处还有 {first['kind']} 特征"
        if i.get("notes"):
            line += "；" + "；".join(i["notes"][:1])
        if i.get("known"):
            k = i["known"]
            h = (k.get("handler") or {}).get("module") or (k.get("handler") or {}).get("type", "")
            line += f"；**已登记**（{k['id']}，处理器 {h or '—'}"
            if (k.get("verified") or {}).get("at"):
                line += f"，验证于 {k['verified']['at']}"
            line += "）"
        lines.append(line)
    summary = "；".join(lines[:3])
    if len(lines) > 3:
        summary += f"；另有 {len(lines) - 3} 个"
    if fails:
        summary += "；失败：" + "；".join(fails[:2])
    return ToolResult(ok=True, summary=summary,
                      data={"files": out, "failed": fails},
                      warnings=[] if not fails else [f"{len(fails)} 个文件没认出来"])


def _plan_queries(topic: str, target: str = "") -> list[str]:
    """四问：这是什么、有没有人做过、源码在哪、能不能直接转过去。

    `site:github.com` 这一条是必需的：普通搜索前十名全是"在线转换"广告站，
    只看那些会得出"没有现成实现"的错误结论（实测过一次，确实错了）。
    """
    t = (topic or "").strip()
    # 短关键词：Bing 对"一长串中文 + site:"很迟钝，实测搜不到 GitHub；
    # 只留第一个词（通常是扩展名或格式名）反而准。
    short = (t.split()[0].lstrip(".") if t.split() else t).strip()
    qs = [
        f"{t} 文件格式 结构 解析",
        f"{short} 解密 格式 site:github.com",
        f"{short} parser github",
    ]
    if target:
        qs.append(f"{t} 转 {target} 工具 开源")
    return qs


def _hints_from(text: str, limit: int = 10) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if len(line) < 8 or len(line) > 200:
            continue
        if _HINT_PAT.search(line):
            out.append(line)
        if len(out) >= limit:
            break
    return out


def _github_repos(query: str, limit: int = 5) -> tuple[list[dict], str]:
    """查 GitHub 仓库。比搜索引擎可靠得多 —— 搜索引擎前十名常全是"在线转换"广告站，
    而且同一批查询连着发几次，Bing 会开始返回不相干的通用页（实测）。"""
    import json

    from app.tools.web import _http_get

    url = ("https://api.github.com/search/repositories?q="
           + urllib.parse.quote_plus(query) + f"&per_page={max(1, min(limit, 8))}")
    try:
        _final, _ctype, body = _http_get(url, timeout=15, allow_fake_ip=True)
        data = json.loads(body)
    except Exception as e:  # noqa: BLE001
        return [], f"github：{type(e).__name__}"
    out = []
    for it in (data.get("items") or [])[:limit]:
        out.append({
            "repo": it.get("full_name", ""),
            "url": it.get("html_url", ""),
            "stars": int(it.get("stargazers_count") or 0),
            "lang": it.get("language") or "",
            "desc": (it.get("description") or "")[:160],
            "pushed": (it.get("pushed_at") or "")[:10],
        })
    return out, ""


def _repo_readme(repo: str, max_chars: int = 6000) -> str:
    """抓仓库 README 正文。README 里常直接写着魔数、密钥、"格式说明"小节。"""
    from app.tools.web import _http_get

    for name in ("README.md", "readme.md", "README.rst", "README.txt"):
        url = f"https://raw.githubusercontent.com/{repo}/HEAD/{name}"
        try:
            _final, ctype, body = _http_get(url, timeout=12, allow_fake_ip=True)
        except Exception:  # noqa: BLE001
            continue
        if "text" in ctype.lower() or "markdown" in ctype.lower():
            return body[:max_chars]
    return ""


_CODE_EXT = (".c", ".cc", ".cpp", ".h", ".hpp", ".py", ".js", ".ts", ".go",
             ".rs", ".cs", ".java", ".kt", ".swift", ".m", ".mm")
_CODE_NAME = re.compile(r"(ncm|crypt|decrypt|encode|decode|format|parse|codec|meta|key)", re.I)


def _repo_code_hints(repo: str, max_files: int = 2) -> list[dict]:
    """从仓库源码里捞结构线索。

    README 通常只讲"怎么用"，真正有用的是 `ncmcrypt.cpp` 里那几行：
    魔数、AES 密钥、XOR 常量、分块大小。这一步就是把它们捞出来，
    让模型有据可依，而不是"听说这格式是 AES"。
    """
    import json

    from app.tools.web import _http_get

    try:
        _f, _c, body = _http_get(f"https://api.github.com/repos/{repo}/contents/", timeout=15,
                                 allow_fake_ip=True)
        items = json.loads(body)
    except Exception:  # noqa: BLE001
        return []

    cands: list[dict] = []
    for it in items if isinstance(items, list) else []:
        if it.get("type") == "dir" and it.get("name", "").lower() in (
                "src", "source", "lib", "core", "ncmdump"):
            try:
                _f, _c, b2 = _http_get(
                    f"https://api.github.com/repos/{repo}/contents/{it['name']}", timeout=15,
                    allow_fake_ip=True)
                cands.extend(json.loads(b2))
            except Exception:  # noqa: BLE001
                continue
        elif it.get("type") == "file":
            cands.append(it)
    picks = [c for c in cands
             if str(c.get("name", "")).lower().endswith(_CODE_EXT)
             and _CODE_NAME.search(str(c.get("name", "")))]
    picks.sort(key=lambda c: (0 if re.search(r"(crypt|decrypt|ncm)", c["name"], re.I) else 1,
                              len(c.get("name", ""))))

    out: list[dict] = []
    for c in picks[:max(1, max_files)]:
        try:
            _f, ctype, text = _http_get(
                f"https://raw.githubusercontent.com/{repo}/HEAD/{c['path']}", timeout=15,
                allow_fake_ip=True)
        except Exception:  # noqa: BLE001
            continue
        hints = _hints_from(text, 8)
        if hints:
            out.append({"file": c["path"], "hints": hints, "chars": len(text)})
    return out


def _lookup(ctx: ToolContext, topic: str, target: str = "", max_pages: int = 2) -> ToolResult:
    """先查「有没有现成方案」，再补「结构线索」。

    顺序是刻意的：先 GitHub（能直接用），再搜索引擎（文档/博客），
    最后抓 README 找魔数/密钥这类能省掉逆向的信息。
    """
    if not ctx.network_allowed:
        return ToolResult(ok=False, error_code="NET_BLOCKED",
                          error="这次运行没有联网许可，查不了现成方案",
                          warnings=["让用户允许联网后重试；或直接按本地特征逆向"])

    from app.tools.web import _check_public_url, _http_get, html_to_text, search_web

    t = (topic or "").strip()
    short = (t.split()[0].lstrip(".") if t.split() else t).strip()
    errors: list[str] = []
    pages: list[dict] = []

    # ① GitHub：现成实现
    repos: list[dict] = []
    seen_repo: set[str] = set()
    for q in (f"{short} {target}".strip(), short, f"{short} format parser"):
        got, err = _github_repos(q, 5)
        if err:
            errors.append(err)
            continue
        for r in got:
            if r["repo"] and r["repo"] not in seen_repo:
                seen_repo.add(r["repo"])
                repos.append(r)
        if len(repos) >= 6:
            break
    # 相关性：搜 "ncm" 会带出 ncmpcpp（ncurses MPD 客户端）这种只是前缀撞上的项目。
    # 名字最后一段等于关键词、或描述里真的提到它，才算相关。
    def relevant(r: dict) -> bool:
        hay = f"{r['repo']} {r['desc']}".lower()
        if re.search(rf"(?<![a-z0-9]){re.escape(short.lower())}(?![a-z0-9])", hay):
            return True
        return any(k in r["desc"] for k in ("网易", "转换", "解密", "convert", "decrypt"))

    repos = [r for r in repos if relevant(r)] or repos
    # 会做"转换/解密"的排在只会"读取"的前面，再按 star
    repos.sort(key=lambda r: (0 if re.search(r"(convert|decrypt|dump|转|解密)", 
                                             r["repo"] + r["desc"], re.I) else 1, -r["stars"]))

    # ② README / 源码：结构线索（魔数、密钥、偏移）
    for r in repos[:max(0, min(int(max_pages or 0), 2))]:
        text = _repo_readme(r["repo"])
        hints = _hints_from(text, 10) if text else []
        if hints:
            r["hints"] = hints
            r["hint_from"] = "README.md"
            pages.append({"url": r["url"] + "#readme", "chars": len(text), "hints": hints})
        # README 只讲用法的项目占多数，真正的结构在源码里
        code = _repo_code_hints(r["repo"])
        if code:
            r["code_hints"] = code
            r["hint_from"] = "、".join(x["file"] for x in code)
            pages.extend({"url": f"{r['url']}/blob/HEAD/{x['file']}",
                          "chars": x["chars"], "hints": x["hints"]} for x in code)

    # ③ 搜索引擎：文档、博客、别人踩过的坑（限流时可能返回不相干结果，当补充用）
    queries = _plan_queries(t, target)
    web_hits: list[dict] = []
    seen_url: set[str] = set()
    for q in queries[:2]:
        try:
            results, _provider = search_web(q, 6, ctx.cfg)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{q}：{type(e).__name__}")
            continue
        for r in results:
            url = r.get("url") or ""
            if url and url not in seen_url and not any(url.startswith(x["url"]) for x in repos):
                seen_url.add(url)
                web_hits.append({"title": r.get("title", "")[:120], "url": url,
                                 "snippet": (r.get("snippet") or "")[:200]})

    # ④ 抓一个网页正文（只在 README 线索不够时）
    if not pages:
        for h in web_hits[:1]:
            try:
                _check_public_url(h["url"], allow_local=False)
                _final, ctype, page = _http_get(h["url"], timeout=12, allow_fake_ip=True)
            except Exception as e:  # noqa: BLE001
                pages.append({"url": h["url"], "error": type(e).__name__})
                continue
            if "html" not in ctype.lower() and "text" not in ctype.lower():
                pages.append({"url": h["url"], "error": f"不是网页（{ctype}）"})
                continue
            text = html_to_text(page)
            pages.append({"url": h["url"], "chars": len(text), "hints": _hints_from(text, 8)})

    if not repos and not web_hits:
        return ToolResult(ok=False, error_code="NO_RESULT",
                          error="没搜到结果" + ("（" + "；".join(errors[:2]) + "）" if errors else ""),
                          warnings=["换个说法再试：只留扩展名 + 「格式」"])

    if repos:
        head = (f"找到 {len(repos)} 个开源实现，最相关的是 {repos[0]['repo']}"
                f"（★{repos[0]['stars']}"
                + (f"，{repos[0]['lang']}" if repos[0]["lang"] else "") + "）"
                + (f"：{repos[0]['desc'][:60]}" if repos[0]["desc"] else ""))
        with_hints = [r for r in repos if r.get("hints") or r.get("code_hints")]
        if with_hints:
            where = with_hints[0].get("hint_from") or "README"
            head += (f"；已在 {where} 里抓到结构线索"
                     f"（魔数/密钥/偏移这类，可直接照它写解析）")
        else:
            head += "；README 和主要源码里都没直接看到魔数，得再往里翻"
    else:
        head = ("这一轮**没有**搜到开源实现（不代表不存在）：搜索引擎返回 "
                f"{len(web_hits)} 条网页，都在讲怎么用、没讲怎么做")

    data = {
        "queries": queries, "repos": repos[:6], "web": web_hits[:8],
        "pages": pages,
        "judgement": ("有现成实现：先看它的解析顺序和密钥来源，能直接用就别自己逆向"
                      if repos else
                      "没搜到现成实现：下一步用 format_reverse 做离线体检"
                      "（它会给出已确定的结构和还缺哪些信息）"),
    }
    return ToolResult(ok=True, summary=head, data=data, warnings=errors[:2])


def _semantics(ctx: ToolContext, spec: str, samples: list[str]) -> ToolResult:
    sp = formats.find(spec)
    if not sp:
        names = "、".join(s["name"] for s in formats.load_all()) or "（还没有）"
        return ToolResult(ok=False, error_code="NO_SPEC",
                          error=f"没有叫 {spec} 的格式，已登记的有：{names}")
    blobs = []
    try:
        for raw in samples or []:
            p, _rel = _read(ctx, raw)
            blobs.append(_blob(p))
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          warnings=[e.hint] if e.hint else [])
    d = semantics.describe(sp, blobs)
    if not d["fields"]:
        return ToolResult(ok=False, error_code="NO_FIELD", error="这个 spec 里没有记录字段")
    lines = []
    for f in d["fields"]:
        bit = f"{f['name']}（{f['type']}，偏移 {f['offset']}）"
        if "min" in f:
            bit += f" 取值 {f['min']}~{f['max']}"
        if f["guesses"]:
            bit += "，" + "、".join(f["guesses"])
        if f["examples"]:
            bit += f"，例：{f['examples'][:2]}"
        lines.append(bit)
    summary = f"{sp['title']}：{d['rows']} 条记录，{len(d['fields'])} 个字段 —— " + "；".join(lines[:4])
    if len(lines) > 4:
        summary += f"；还有 {len(lines) - 4} 个字段"
    if d.get("note"):
        summary += "。" + d["note"]
    return ToolResult(ok=True, summary=summary, data=d,
                      warnings=[d["note"]] if d.get("note") else [])


def _apply_override(mapping: dict, override: dict) -> list[str]:
    """人工映射优先于算法猜的。返回被改过的目标字段名。"""
    changed: list[str] = []
    # 源格式里真实存在的字段名：override 写错了要提示，
    # 否则那一列会静默变成空值（apply_mapping 找不到该字段就跳过）。
    src_names = {f["name"] for f in
                 (((mapping.get("fields") or {}).get("source") or {}).get("fields") or [])}
    for tname, spec in (override or {}).items():
        item = next((m for m in mapping["mapping"] if m["target"] == tname), None)
        if item is None:
            continue
        if isinstance(spec, str):
            item["source"], item["confidence"], item["why"] = spec, 1.0, "人工指定"
        elif isinstance(spec, dict):
            item["source"] = str(spec.get("source") or item.get("source") or "")
            if "scale" in spec:
                try:
                    item["scale"] = float(spec["scale"])
                    item["scale_why"] = "人工指定换算倍数"
                except (TypeError, ValueError):
                    # 写错的倍数不能当 1 用（会静默改值），也不能让整次映射崩掉
                    item.pop("scale", None)
                    item.pop("scale_why", None)
                    mapping.setdefault("notes", []).append(
                        f"override 里 {tname} 的 scale={spec['scale']!r} 不是数字，已忽略")
            item["confidence"], item["why"] = 1.0, "人工指定"
        if src_names and item.get("source") and item["source"] not in src_names:
            mapping.setdefault("notes", []).append(
                f"override 里 {tname} 指定的来源 {item['source']!r} 不在源格式的字段里")
        changed.append(tname)
    return changed


def _map(ctx: ToolContext, source: str, target: str, samples: list[str],
         target_samples: list[str] | None = None, convert: str = "",
         out: str = "", override: dict | None = None) -> ToolResult:
    src = formats.find(source)
    dst = formats.find(target)
    if not src or not dst:
        missing = source if not src else target
        names = "、".join(s["name"] for s in formats.load_all()) or "（还没有）"
        return ToolResult(ok=False, error_code="NO_SPEC",
                          error=f"没有叫 {missing} 的格式，已登记的有：{names}",
                          warnings=["没登记就先 format_learn，或手工写 formats/<名字>.json"])
    try:
        src_blobs = [_blob(_read(ctx, x)[0]) for x in samples]
        dst_blobs = [_blob(_read(ctx, x)[0]) for x in (target_samples or [])]
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          warnings=[e.hint] if e.hint else [])

    m = semantics.suggest_mapping(src, dst, src_blobs, dst_blobs or None)
    changed = _apply_override(m, override or {})

    # 置信度低的地方必须点名，让模型去问用户，而不是自己拍板
    warnings = []
    if m["uncovered"]:
        warnings.append("目标字段没有来源：" + "、".join(m["uncovered"][:5]))
    if m["weak"]:
        warnings.append("低置信度映射（需确认）：" + "、".join(
            f"{x['target']}←{x['source']}" for x in m["mapping"]
            if x["target"] in m["weak"])[:180])
    for n in m["notes"]:
        warnings.append(n)

    data: dict = {"mapping": m, "overridden": changed}
    if not convert:
        lines = [f"{x['source'] or '—'} → {x['target']}"
                 + (f" ×{x['scale']}" if x.get("scale") not in (None, 1.0) else "")
                 + f"（{x['confidence']}）" for x in m["mapping"]]
        summary = f"{source} → {target} 的映射：" + "；".join(lines[:6])
        if len(lines) > 6:
            summary += f"；还有 {len(lines) - 6} 个"
        return ToolResult(ok=True, summary=summary, data=data, warnings=warnings)

    src_path, rel = _read(ctx, convert)
    try:
        raw = _blob(src_path)            # 转换和核对都用这一份，别读两遍
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          data=data, warnings=warnings)
    try:
        converted = semantics.apply_mapping(m, src, dst, raw)
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          data=data, warnings=warnings)
    name = (out or "").strip() or f"{src_path.stem}_{target}" + (
        dst["ext"][0] if dst.get("ext") else ".bin")
    dest = Path(ctx.out_path(name))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(converted)

    ref = dst_blobs[0] if dst_blobs else None
    try:
        # 产物再解一遍：解不开说明 spec 和写出来的字节对不上，这种情况必须直说，
        # 不能让 FormatError 冒成"程序内部错误"。
        check = semantics.compare_rows(m, src, dst, raw, converted, dst_ref=ref)
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code,
                          error=f"产物写出来了，但按目标 spec 再解一遍失败：{e.message}",
                          data={**data, "out": ctx.sandbox.rel(dest), "bytes": len(converted)},
                          artifacts=[ctx.sandbox.rel(dest)],
                          warnings=["目标 spec 的字段定义可能和实际写出的字节不一致"])
    data.update({"out": ctx.sandbox.rel(dest), "bytes": len(converted), "check": check})
    if check["ok"]:
        if check.get("self_proof"):
            summary = (f"{rel} → {dest.name}：{len(converted)} 字节，"
                       f"逐值核对通过 —— 但这是**自证**（源×换算 == 产物），"
                       f"没有目标样本，证明不了字段映射本身对")
        else:
            summary = (f"{rel} → {dest.name}：{len(converted)} 字节，"
                       f"与目标样本逐值一致（{check['checked']} 个值）")
    else:
        summary = (f"{rel} → {dest.name}：{len(converted)} 字节，"
                   f"但核对有 {len(check['mismatches'])} 处对不上")
        warnings.append("；".join(x["detail"] for x in check["mismatches"][:2]))
    return ToolResult(ok=check["ok"], summary=summary, data=data,
                      artifacts=[data["out"]], warnings=warnings)


def _reverse(ctx: ToolContext, paths: list[str], goal: str = "",
             target: str = "", target_samples: list[str] | None = None) -> ToolResult:
    """离线体检：不联网、不执行目标程序，先看看能自己走到哪一步。

    这是「搜不到现成方案」之后的入口，也是没有网络时的唯一入口。
    失败时**不是**直接向用户要样本：先让模型用 `format_lookup` 重新查一轮
    （加密算法/密钥可能随版本更新）；lookup 也没有，才要样本或说无法继续。
    它一定会说清楚两件事：**已确定什么**（带偏移/步长/往返比例）、
    **还缺什么**（具体到"再导一份条数不同的"，不是"数据不够"）。
    """
    good: list[Path] = []
    rels: list[str] = []
    fails: list[str] = []
    for raw in [str(x).strip() for x in paths if str(x).strip()]:
        try:
            p, rel = _read(ctx, raw)
        except Exception as e:  # noqa: BLE001
            fails.append(f"{raw}：读不到（{type(e).__name__}）")
            continue
        good.append(p)
        rels.append(rel)
    if not good:
        return ToolResult(ok=False, error_code="NO_FILE",
                          error="这些文件都读不到：" + "；".join(fails[:3]))

    tps: list[Path] = []
    for raw in target_samples or []:
        try:
            tps.append(_read(ctx, str(raw))[0])
        except Exception:  # noqa: BLE001 —— 目标样本读不到就按"没给"处理，别整体失败
            fails.append(f"{raw}：目标样本读不到")

    result = offline.triage(good, goal=goal, target=target, target_paths=tps)
    # 文件在结果里换成沙箱相对路径，模型念给用户听时更短。
    # 按**路径**对应，不能按顺序 zip：多个格式混着传时，顺序和分组对不上会把名字配错。
    rel_by_path = {str(p): rel for p, rel in zip(good, rels)}
    for g in result.get("groups") or []:
        for f in g.get("files") or []:
            f["name"] = rel_by_path.get(str(f.get("path")), f.get("name"))
    summary = offline.summary(result)
    if fails:
        summary += "\n（" + "；".join(fails[:2]) + "）"
    warns = []
    if result.get("asks"):
        warns.append(f"还缺 {len(result['asks'])} 项信息，已在返回里逐条列出，"
                     f"**要原样转告用户**，不要自己猜或跳过")
    if not result.get("ok") or result.get("asks"):
        # 加密算法/密钥可能随版本更新；逆向失败或还缺关键信息时，先别急着
        # 向用户要更多样本。把具体线索留给模型，让它先重新查一轮现成方案。
        suffixes = sorted({Path(r).suffix.lower() for r in rels if Path(r).suffix})
        topic = " ".join(x for x in (
            "/".join(suffixes) or "未知格式", goal, target,
            "加密 解密 新版 算法更新",
        ) if x.strip())
        result["next_action"] = "format_lookup"
        result["lookup_topic"] = topic
        warns.append(
            "逆向没有完全成功。**先不要向用户要更多样本**：加密算法可能更新了，"
            f"先调用 format_lookup(topic={topic!r}, target={target!r})，"
            "确认网上有没有新版解密方案；只有 lookup 也没有结果，才向用户要样本/算法。"
        )
    return ToolResult(ok=bool(result.get("ok")), summary=summary, data=result,
                      warnings=warns)


def _verify(ctx: ToolContext, left: str, right: str) -> ToolResult:
    a, rel_a = _read(ctx, left)
    b, rel_b = _read(ctx, right)
    res = semantics.verify_pair(a, b)
    lines = [f"{c['name']}：{'一致' if c['ok'] else '不一致'}（{c['detail']}）"
             for c in res["checks"]]
    summary = f"{rel_a} vs {rel_b} —— " + "；".join(lines)
    if res.get("notes"):
        summary += "。" + "；".join(res["notes"][:2])
    return ToolResult(ok=bool(res["ok"]), summary=summary, data=res,
                      warnings=[] if res["ok"] else ["效果不一致，别急着交付"])


def _registry(ctx: ToolContext, action: str = "list", name: str = "", title: str = "",
              kind: str = "", magic: str = "", ext: list[str] | None = None,
              structure: str = "", handler: dict | None = None,
              sources: list[dict] | None = None, unknowns: list[str] | None = None,
              notes: str = "", from_id: str = "", to_id: str = "",
              route_handler: str = "", route_note: str = "",
              verified: bool = False, path: str = "") -> ToolResult:
    """格式档案：先查，别重复研究。"""
    act = str(action or "list").strip().lower()
    format_kb.ensure_builtins()

    if act == "list":
        db = format_kb.load()
        return ToolResult(
            ok=True, summary=format_kb.summary(),
            data={"formats": list(db["formats"].values()), "routes": db["routes"]})

    if act == "get":
        rec = format_kb.get(name) if name else None
        if not rec and path:
            p, _rel = _read(ctx, path)
            with p.open("rb") as fh:
                head64 = fh.read(64)     # 别为 64 字节把整份文件读进内存
            rec = format_kb.match(prefix=head64, ext=p.suffix)
        if not rec:
            return ToolResult(ok=False, error_code="NOT_FOUND",
                              error=f"档案里没有 {name or path}",
                              warnings=["用 format_identify 认一下，再用 remember 记进来"])
        return ToolResult(ok=True,
                          summary=f"{rec['id']}：{rec.get('title', '')}；"
                                  f"处理器 {(rec.get('handler') or {}).get('module') or (rec.get('handler') or {}).get('type')}；"
                                  f"路线 {len(format_kb.routes_for(rec['id']))} 条",
                          data={"record": rec, "routes": format_kb.routes_for(rec["id"])})

    if act == "remember":
        rid = (name or "").strip()
        if not rid:
            return ToolResult(ok=False, error_code="BAD_ARGS", error="remember 需要 name（格式 id）")
        rec = format_kb.upsert({
            "id": rid, "title": title, "kind": kind, "magic": magic,
            "ext": ext or [], "structure": structure, "handler": handler or {},
            "sources": sources or [], "unknowns": unknowns or [], "notes": notes,
            **({"verified": {"at": datetime.now().date().isoformat(),
                             "roundtrip": bool(verified)}} if verified else {}),
        })
        return ToolResult(ok=True, summary=f"已记下 {rid}（{rec.get('title', '')}）",
                          data={"record": rec})

    if act == "route":
        if not (from_id and to_id and route_handler):
            return ToolResult(ok=False, error_code="BAD_ARGS",
                              error="route 需要 from_id / to_id / route_handler")
        r = format_kb.add_route(from_id, to_id, route_handler, route_note, verified)
        return ToolResult(ok=True,
                          summary=f"已记下路线 {from_id} → {to_id}（{route_handler}）"
                                  + ("，已验证" if verified else ""),
                          data={"route": r})

    return ToolResult(ok=False, error_code="BAD_ARGS",
                      error=f"action 只能是 list / get / remember / route，收到 {action!r}")


def _tlv(ctx: ToolContext, action: str = "decode", path: str = "",
         name: str = "", out: str = "") -> ToolResult:
    """通用块/记录结构：不用写代码，探测一次、存成 JSON，以后照着编。"""
    act = str(action or "decode").strip().lower()
    p, rel = _read(ctx, path)

    if act in ("decode", "verify"):
        try:
            data = _blob(p, 16 << 20)
        except formats.FormatError as e:
            return ToolResult(ok=False, error_code=e.code, error=e.message,
                              warnings=[e.hint] if e.hint else [])
        # 走 tlv.verify：探测 + 编回 + 比对是一件事，别在这里再写一遍
        checked = tlv.verify(data)
        model = checked.get("model")
        if not model:
            return ToolResult(ok=False, error_code="NO_TLV",
                              error=f"{rel} 没有探测出块/记录结构",
                              warnings=["可能不是 TLV，或块之间有对齐填充；"
                                        "退回 format_identify / format_probe 手工看"])
        rebuilt_len = int(checked.get("rebuilt") or 0)
        ok = bool(checked.get("ok"))
        if act == "verify":
            return ToolResult(ok=ok, summary=f"{rel}：{tlv.describe(model)}；"
                                             f"往返{'一致' if ok else '不一致'}",
                              data={"model": model, "rebuilt": rebuilt_len},
                              warnings=[] if ok else ["编回去和原文件不一样，别拿去写回"])
        # 默认用**扩展名**起名（prst_tlv），不用文件名：
        # 同一个格式的第二个文件不该在档案里多出一条 `P02-xxx`。
        name = format_kb._slug(
            name or (p.suffix.lstrip(".") + "_tlv")
        )
        dest = Path(ctx.out_path((out or "").strip() or f"{p.stem}.tlv.json"))
        payload = json.dumps(model, ensure_ascii=False, indent=2) + "\n"
        dest.write_text(payload, encoding="utf-8")
        # 布局也存进 workspace/formats，下次同结构直接照它编
        spec_dir = (Path(CONFIG.workspace) / "formats").resolve()
        spec_dir.mkdir(parents=True, exist_ok=True)
        spec = (spec_dir / f"{name}.tlv.json").resolve()
        try:
            spec.relative_to(spec_dir)
        except ValueError:
            return ToolResult(
                ok=False,
                error_code="BAD_NAME",
                error="格式名不合法：不能写到 workspace/formats 之外",
            )
        spec.write_text(payload, encoding="utf-8")
        try:
            format_kb.upsert({
                "id": name, "title": f"{name}（自动探测的块/记录结构）",
                "ext": [p.suffix.lower()], "kind": "tlv2+records",
                "handler": {"type": "tlv", "path": str(spec),
                            "decode": "tlv.detect", "encode": "tlv.build"},
                "structure": tlv.describe(model),
                "unknowns": ["字段语义未标注；块/记录类型是按形态猜的"],
                "verified": {"at": datetime.now().date().isoformat(), "roundtrip": ok},
                "notes": "由 format_tlv decode 自动登记；换同结构文件不用再写代码",
            })
        except Exception:  # noqa: BLE001 —— 登记失败不影响这次转换
            pass
        return ToolResult(
            ok=ok, summary=f"{rel} → {dest.name}：{tlv.describe(model)}；"
                           f"往返{'一致' if ok else '不一致'}；已按 {name} 登记布局",
            data={"json": ctx.sandbox.rel(dest), "model": model,
                  "spec": str(spec), "rebuilt": rebuilt_len},
            artifacts=[ctx.sandbox.rel(dest)],
            warnings=[] if ok else ["编回去和原文件不一样，别拿去写回"])

    if act == "encode":
        try:
            model = json.loads(_blob(p, 16 << 20).decode("utf-8-sig"))
        except formats.FormatError as e:
            return ToolResult(ok=False, error_code=e.code, error=e.message,
                              warnings=[e.hint] if e.hint else [])
        except ValueError as e:
            return ToolResult(ok=False, error_code="BAD_JSON",
                              error=f"JSON 读不了：{e}",
                              warnings=["确认这份 JSON 没被截断、也没手改坏"])
        data = tlv.build(model)
        dest = Path(ctx.out_path((out or "").strip() or f"{p.stem}.bin"))
        dest.write_bytes(data)
        ok = bool(tlv.verify(data).get("ok"))
        return ToolResult(ok=ok, summary=f"{rel} → {dest.name}：{len(data)} 字节，"
                                         f"再解析{'通过' if ok else '失败'}",
                          data={"out": ctx.sandbox.rel(dest), "bytes": len(data)},
                          artifacts=[ctx.sandbox.rel(dest)],
                          warnings=[] if ok else ["编出来的结构再解析失败，检查 JSON 是否被改坏"])

    return ToolResult(ok=False, error_code="BAD_ARGS",
                      error=f"action 只能是 decode / encode / verify，收到 {action!r}")


TOOLS = [
    Tool(
        name="format_identify",
        description=("认一个文件到底是什么：格式、架构、熵、容器里套着什么（ncm→mp3、"
                     "zip→xlsx/apk）、有没有内嵌别的格式。判「是谁的变体」先用它"),
        category="compute",
        args_model=IdentifyArgs,
        fn=_identify,
    ),
    Tool(
        name="format_lookup",
        description=("联网查这个格式：有没有公开结构文档、有没有现成的开源实现、"
                     "能不能直接转成目标格式。返回链接、摘要和页面里的结构线索"),
        category="net",
        args_model=LookupArgs,
        fn=_lookup,
        # 必须登记成联网工具：执行器的授权门只看这个标记。不标的话
        # ① `ctx.network_allowed` 永远是 False，工具每次都返回"没有联网许可"；
        # ② 万一前面某步授权过，它会绕开"这一步要联网"的询问和并行调度。
        network=True,
    ),
    Tool(
        name="format_semantics",
        description=("看一个已登记私有格式的字段语义：取值范围、基数、单调性、"
                     "像时间戳/枚举/经纬度/金额的证据，以及样例值"),
        category="compute",
        args_model=SemanticsArgs,
        fn=_semantics,
    ),
    Tool(
        name="format_map",
        description=("两个私有格式之间建字段映射并可选直接转：按 同名→逐值相等→同义→形态"
                     "→位置 匹配，自动算单位换算，转完与目标样本逐值核对"),
        category="compute",
        args_model=MapArgs,
        fn=_map,
        write=True,
    ),
    Tool(
        name="format_registry",
        description=("格式档案：先查有没有登记过（避免重复搜集资料/重复写解析器），"
                     "也可以把新格式和转换路线记进去"),
        category="compute",
        args_model=RegistryArgs,
        fn=_registry,
        write=True,
    ),
    Tool(
        name="format_reverse",
        description=("**不联网**的逆向体检：这个文件能自己推到哪一步、缺什么信息才能继续。"
                     "给出已确定的结构（块数/步长/往返比例）和一份**具体**的信息清单"
                     "（再导一份条数不同的样本、目标格式样本、字段名…）。"
                     "搜不到现成方案或没有网络时先用它；**失败后先调用 format_lookup "
                     "查加密算法是否更新，再向用户要样本**"),
        category="compute",
        args_model=ReverseArgs,
        fn=_reverse,
    ),
    Tool(
        name="format_tlv",
        description=("通用块/记录结构：自动探测 [tag][len][payload] 分块，拆成 JSON、"
                     "编回去、并登记布局。TLV 类格式不用再写解析器"),
        category="compute",
        args_model=TlvArgs,
        fn=_tlv,
        write=True,
    ),
    Tool(
        name="format_verify",
        description=("核对两个文件「效果是否一致」：音频比时长/声道/采样率，表格比逐格，"
                     "图片比尺寸。转完交付前跑一次"),
        category="compute",
        args_model=VerifyArgs,
        fn=_verify,
    ),
]
