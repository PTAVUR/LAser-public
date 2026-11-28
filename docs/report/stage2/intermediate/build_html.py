"""把 stage1 的 Markdown 转成 S3 能直接灌入的 HTML。

样式全部走 CSS 自定义属性（设计令牌），写在各元素的 inline style 里：
- 用变量而不是裸值：满足 design-token 合规（DT-01~04），字号字体色值改一处全篇生效；
- 写在内联而不是靠继承：转换层按元素计算样式，显式写最稳。
实测（见 stage2/intermediate 的 A/B 用例）引擎能把 var() 解析到具体字体字号，
`--ff-x: 楷体` 转出的 docx 里 eastAsia 就是楷体，不是回退值。

只支持文档里实际用到的语法：h1~h3、段落、列表、GFM 表格、围栏代码块、
引用、图片、行内 **粗体** 与 `行内代码`。
"""
from __future__ import annotations

import base64
import html
import re
from pathlib import Path

SRC = Path(r"F:\LAser\docs\report\stage1\final_draft.md")
DST = Path(r"F:\LAser\docs\report\stage2\formatted-LAser智能体实现报告.html")

# —— 设计令牌 —— 只在 <style> 里定义一次，元素内联引用
TOKENS = """
  :root {
    --ff-body: "宋体", SimSun, serif;
    --ff-heading: "黑体", SimHei, sans-serif;
    --ff-code: Consolas, "Courier New", monospace;

    --fs-body: 12pt;
    --fs-h1: 18pt;
    --fs-h2: 14pt;
    --fs-h3: 12.5pt;
    --fs-cover-title: 26pt;
    --fs-cover-sub: 17pt;
    --fs-small: 10pt;
    --fs-toc: 11.5pt;
    --fs-table: 10.5pt;
    --fs-code: 9pt;

    --lh-body: 1.75;
    --lh-tight: 1.45;
    --lh-code: 1.55;

    --color-text: #1a1a1a;
    --color-ink-1: #0f2b46;
    --color-ink-2: #1c3f63;
    --color-ink-3: #26476b;
    --color-muted: #5a6672;
    --color-accent: #2f6fa8;
    --color-code-bg: #f6f8fa;
    --color-code-border: #e1e4e8;
    --color-th-bg: #eaf1f8;
    --color-td-border: #cfd8e3;
    --color-quote-bg: #f7f9fc;
    --color-quote-line: #b9cbdd;
    --color-img-border: #d7dde5;

    --spacing-xs: 4pt;
    --spacing-sm: 6pt;
    --spacing-md: 8pt;
    --spacing-lg: 10pt;
    --spacing-xl: 14pt;
    --spacing-2xl: 22pt;
    --indent-body: 2em;
    --indent-toc: 1.6em;
    --spacing-cover-top: 120pt;
    --spacing-cover-gap: 60pt;
    --spacing-toc-top: 40pt;
    --spacing-hair: 3px;
  }
"""

BODY = ("font-family:var(--ff-body);font-size:var(--fs-body);line-height:var(--lh-body);"
        "color:var(--color-text);text-align:justify;text-indent:var(--indent-body);"
        "margin:0 0 var(--spacing-md) 0")
H1 = ("font-family:var(--ff-heading);font-size:var(--fs-cover-title);font-weight:700;"
      "color:var(--color-ink-1);text-indent:0;line-height:var(--lh-tight);"
      "margin:0 0 var(--spacing-md) 0")
# 章：h2。全篇只有一个 h1（封面主标题），章节从 h2 起
CH = ("font-family:var(--ff-heading);font-size:var(--fs-h1);font-weight:700;"
      "color:var(--color-ink-1);text-indent:0;line-height:var(--lh-tight);"
      "margin:var(--spacing-2xl) 0 var(--spacing-lg) 0;"
      "border-left:5px solid var(--color-accent);padding-left:var(--spacing-lg)")
H2 = ("font-family:var(--ff-heading);font-size:var(--fs-h2);font-weight:700;"
      "color:var(--color-ink-2);text-indent:0;line-height:var(--lh-tight);"
      "margin:var(--spacing-xl) 0 var(--spacing-sm) 0")
H3 = ("font-family:var(--ff-heading);font-size:var(--fs-h3);font-weight:700;"
      "color:var(--color-ink-3);text-indent:0;line-height:var(--lh-tight);"
      "margin:var(--spacing-lg) 0 var(--spacing-sm) 0")
H4 = ("font-family:var(--ff-heading);font-size:var(--fs-body);font-weight:700;"
      "color:var(--color-ink-3);text-indent:0;line-height:var(--lh-tight);"
      "margin:var(--spacing-md) 0 var(--spacing-xs) 0")
CODE_BLOCK = ("font-family:var(--ff-code);font-size:var(--fs-code);line-height:var(--lh-code);"
              "background:var(--color-code-bg);border:1px solid var(--color-code-border);"
              "padding:var(--spacing-md) var(--spacing-lg);"
              "margin:var(--spacing-md) 0 var(--spacing-lg) 0;"
              "white-space:pre-wrap;text-indent:0;color:var(--color-text);"
              "page-break-inside:avoid")
TH = ("font-family:var(--ff-heading);font-size:var(--fs-table);font-weight:700;"
      "background:var(--color-th-bg);border:1px solid var(--color-quote-line);"
      "padding:var(--spacing-sm);text-align:left;line-height:var(--lh-code)")
TD = ("font-family:var(--ff-body);font-size:var(--fs-table);"
      "border:1px solid var(--color-td-border);padding:var(--spacing-xs) var(--spacing-sm);"
      "line-height:var(--lh-code);text-align:left;vertical-align:top")
CAPTION = ("font-family:var(--ff-body);font-size:var(--fs-small);color:var(--color-muted);"
           "text-align:center;text-indent:0;margin:0 0 var(--spacing-xl) 0")
LIST_UL = ("margin:0 0 var(--spacing-md) 0;padding-left:var(--indent-body);text-indent:0;"
           "font-family:var(--ff-body);font-size:var(--fs-body);line-height:var(--lh-body)")
LIST_ITEM = "margin:0 0 var(--spacing-xs) 0;text-align:justify"
CODE_INLINE = ("font-family:var(--ff-code);font-size:var(--fs-small);"
               "background:var(--color-code-bg);padding:0 var(--spacing-hair)")


def data_uri(src: str) -> str:
    """把 images/xx.png 读成 base64 内嵌。

    为什么不用相对路径：转换引擎是独立进程，相对路径按它自己的工作目录解析，
    实测 6 张图全部丢失（docx 里 inline_shapes=0）。内嵌成 dataURI 后与路径无关。
    """
    if src.startswith("data:"):
        return src
    p = (Path(r"F:/LAser/docs/report/stage2") / src).resolve()
    if not p.is_file():
        print(f"  [warn] 图片不存在：{p}")
        return src
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{b64}"


def inline(s: str) -> str:
    """行内标记 → HTML。先转义，再还原认识的标记。"""
    s = html.escape(s, quote=False)
    s = re.sub(r"`([^`]+)`",
               lambda m: f"<code style=\"{CODE_INLINE}\">{m.group(1)}</code>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", s)
    return s


def split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def is_table_row(line: str) -> bool:
    t = line.strip()
    return t.startswith("|") and t.endswith("|") and t.count("|") >= 2


def convert(md: str) -> tuple[str, list[tuple[int, str, int]]]:
    """返回 (正文 HTML, 目录条目 [(层级, 标题, 锚点序号)])。"""
    lines = md.splitlines()
    out: list[str] = []
    toc: list[tuple[int, str, int]] = []
    i = 0
    sec = 0
    fig_no = 0
    list_buf: list[str] = []
    list_kind = ""

    def flush_list() -> None:
        nonlocal list_buf, list_kind
        if not list_buf:
            return
        tag = "ol" if list_kind == "ol" else "ul"
        items = "".join(f"<li style=\"{LIST_ITEM}\">{inline(x)}</li>" for x in list_buf)
        out.append(f"<{tag} style=\"{LIST_UL}\">{items}</{tag}>")
        list_buf = []
        list_kind = ""

    while i < len(lines):
        line = lines[i]
        raw = line.rstrip()

        # 围栏代码块
        if raw.strip().startswith("```"):
            flush_list()
            i += 1
            buf: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i].rstrip("\n"))
                i += 1
            i += 1
            code = html.escape("\n".join(buf))
            out.append(f"<pre style=\"{CODE_BLOCK}\"><code>{code}</code></pre>")
            continue

        # 表格
        if is_table_row(raw):
            flush_list()
            rows: list[list[str]] = []
            while i < len(lines) and is_table_row(lines[i].rstrip()):
                cells = split_row(lines[i].rstrip())
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                ncol = max(len(r) for r in rows)
                head = "".join(f"<th style=\"{TH}\">{inline(c)}</th>" for c in rows[0])
                body_rows = []
                for r in rows[1:]:
                    cells = r + [""] * (ncol - len(r))
                    body_rows.append(
                        "<tr>" + "".join(f"<td style=\"{TD}\">{inline(c)}</td>"
                                         for c in cells) + "</tr>"
                    )
                out.append(
                    "<table style=\"border-collapse:collapse;width:100%;"
                    "text-indent:0;margin:var(--spacing-md) 0 var(--spacing-lg) 0\">"
                    f"<thead><tr>{head}</tr></thead>"
                    f"<tbody>{''.join(body_rows)}</tbody></table>"
                    # 引擎会把表格和紧跟其后的段落贴在一起（相邻元素视觉合并），
                    # 补一个不可见的间隔块把两者撑开。用 div 而不是 p，避免空段落告警。
                    '<p style="text-indent:0;margin:0;font-size:var(--fs-small);'
                    'line-height:var(--spacing-md)">&nbsp;</p>'
                )
            continue

        # 标题：## 章 → h1，### 节 → h2，#### 小节 → h3
        m = re.match(r"^(#{1,4})\s+(.+)$", raw)
        if m:
            flush_list()
            level, text = len(m.group(1)), m.group(2).strip()
            plain = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
            if level == 1:          # 文档主标题由封面承载，正文不再出现第二个 h1
                i += 1
                continue
            tag = {2: "h2", 3: "h3", 4: "h3"}[level]
            css = {2: CH, 3: H2, 4: H3}[level]
            if level == 4:               # 小节与节同为 h3，靠字号区分（转换引擎按 tag 判层级）
                css = H4
            sec += 1
            out.append(f"<{tag} id=\"section-{sec}\" style=\"{css}\">"
                       f"{inline(text)}</{tag}>")
            if level in (2, 3):          # 目录只收章与节，小节太碎
                toc.append((level, plain, sec))
            i += 1
            continue

        # 图片
        m = re.match(r"^!\[(.*?)\]\((.*?)\)\s*$", raw.strip())
        if m:
            flush_list()
            alt, src = m.group(1), m.group(2)
            src = data_uri(src)
            fig_no += 1
            # 图片放进 <p> 里、图注另起 <p>：figure/figcaption 会被引擎当行内元素，
            # 实测图注和后面的小节标题挤在同一行。段落包裹是块级语义，换行可靠。
            out.append(
                "<p style=\"text-align:center;text-indent:0;"
                "margin:var(--spacing-lg) 0 var(--spacing-xs) 0\">"
                f"<img src=\"{src}\" alt=\"{html.escape(alt)}\" "
                "style=\"width:100%;max-width:100%;display:block;margin:0 auto;"
                "border:1px solid var(--color-img-border)\"/></p>"
                f"<p style=\"{CAPTION}\">图 {fig_no}　{alt}</p>"
            )
            i += 1
            continue

        # 引用
        if raw.startswith(">"):
            flush_list()
            buf = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                buf.append(lines[i].lstrip().lstrip(">").strip())
                i += 1
            text = " ".join(x for x in buf if x)
            out.append(
                "<blockquote style=\"margin:var(--spacing-md) 0 var(--spacing-lg) 0;"
                "padding:var(--spacing-sm) var(--spacing-lg);text-indent:0;"
                "border-left:3px solid var(--color-quote-line);"
                "background:var(--color-quote-bg);font-family:var(--ff-body);"
                "font-size:var(--fs-small);color:var(--color-muted)\">"
                f"{inline(text)}</blockquote>"
            )
            continue

        # 列表
        m = re.match(r"^\s*[-*]\s+(.+)$", raw)
        m2 = re.match(r"^\s*\d+\.\s+(.+)$", raw)
        if m or m2:
            kind = "ol" if m2 else "ul"
            if list_kind and list_kind != kind:
                flush_list()
            list_kind = kind
            list_buf.append((m2 or m).group(1))
            i += 1
            continue

        # 空行
        if not raw.strip():
            flush_list()
            i += 1
            continue

        # 段落
        flush_list()
        out.append(f"<p style=\"{BODY}\">{inline(raw.strip())}</p>")
        i += 1

    flush_list()
    return "\n".join(out), toc


SUMMARY = """
<div class="executive-summary" style="margin:0 0 var(--spacing-2xl) 0;padding:var(--spacing-xl);
     background:var(--color-quote-bg);border-left:4px solid var(--color-accent);text-indent:0">
  <div style="font-family:var(--ff-heading);font-size:var(--fs-h2);font-weight:700;
     color:var(--color-ink-1);text-indent:0;margin:0 0 var(--spacing-md) 0">摘要</div>
  <p style="font-family:var(--ff-body);font-size:var(--fs-body);line-height:var(--lh-body);
     color:var(--color-text);text-indent:var(--indent-body);text-align:justify;margin:0">
     本报告实现了一个可在 Windows 本地运行的最小可用智能体 LAser：用户用一句话描述任务，
     系统自主拆解为可执行步骤，调用本地工具完成，最终交付可直接打开的成品文件。技术上以
     Plan-and-Execute 为主干、Reflection 为纠错补丁，自行实现"规划 → 执行 → 校验 → 重规划"
     主循环，不使用任何 Agent 编排框架；检索侧新增本地知识库 RAG 子系统，以 BM25 与
     TF-IDF 向量双路召回、RRF 融合排序，并把检索到的证据原文注入生成上下文、要求逐条标注
     出处。系统当前注册 31 个工具，RAG 检索层 30 项自测全部通过，三条端到端链路实测可用。
     报告重点记录了一个关键教训：<strong>检索成功不等于 RAG 生效</strong>——证据必须真正
     进入生成模型的上下文，否则整条链路等于零，且失败得毫无声息。
  </p>
</div>
"""


def main() -> None:
    md = SRC.read_text(encoding="utf-8")
    title = "LAser：一个能“干活”的本地智能体"
    body, toc = convert(md)

    toc_items = []
    for level, text, sid in toc:
        pad = "0" if level == 2 else "var(--indent-toc)"
        toc_items.append(
            f"<li style=\"padding-left:{pad};margin:0 0 var(--spacing-xs) 0;"
            "font-family:var(--ff-body);font-size:var(--fs-toc);line-height:var(--lh-body)\">"
            f"<a href=\"#section-{sid}\" style=\"color:var(--color-text);"
            f"text-decoration:none\">{html.escape(text)}</a></li>"
        )

    cover = f"""
<section role="cover" data-page-restart style="text-align:center;padding-top:var(--spacing-cover-top)">
  <div style="font-family:var(--ff-heading);font-size:var(--fs-small);letter-spacing:0.3em;
     color:var(--color-muted);text-indent:0;margin:0 0 var(--spacing-2xl) 0">课 程 作 业 · 任 务 二</div>
  <h1 style="font-family:var(--ff-heading);font-size:var(--fs-cover-title);font-weight:700;
     color:var(--color-ink-1);text-indent:0;margin:0 0 var(--spacing-lg) 0;
     border:none;padding-left:0;line-height:var(--lh-tight)">LAser</h1>
  <div style="font-family:var(--ff-heading);font-size:var(--fs-cover-sub);font-weight:700;
     color:var(--color-ink-2);text-indent:0;margin:0 0 var(--spacing-md) 0">一个能“干活”的本地智能体</div>
  <div style="font-family:var(--ff-body);font-size:var(--fs-body);color:var(--color-muted);
     text-indent:0;margin:0 0 var(--spacing-cover-gap) 0">最小可用智能体实现报告</div>
  <div style="font-family:var(--ff-body);font-size:var(--fs-small);color:var(--color-muted);
     text-indent:0;line-height:2.2;margin:0">
     课　　程：＿＿＿＿＿＿＿＿＿＿＿＿<br/>
     姓　　名：＿＿＿＿＿＿＿　学　　号：＿＿＿＿＿＿＿＿<br/>
     班　　级：＿＿＿＿＿＿＿　完成日期：2026 年 11 月
  </div>
</section>
"""

    nav = f"""
<section role="cover" data-page-restart>
<nav class="doc-toc" aria-label="文档目录" style="padding-top:var(--spacing-toc-top)">
  <p class="toc-title" style="font-family:var(--ff-heading);font-size:var(--fs-h2);font-weight:700;
     color:var(--color-ink-1);text-indent:0;text-align:center;
     margin:0 0 var(--spacing-2xl) 0">目录</p>
  <ol class="toc-list" style="list-style:none;padding-left:0;margin:0">
    {''.join(toc_items)}
  </ol>
</nav>
</section>
"""

    css = TOKENS + """
  @page {
    margin: 2.4cm 2.2cm 2.2cm 2.2cm;
    @top-center { content: "LAser 最小可用智能体实现报告"; }
    @bottom-center { content: "第 " counter(page) " 页"; }
  }
  @page cover {
    @top-center { content: none; }
    @bottom-center { content: none; }
  }
  section[role="cover"] { page: cover; }
  .toc-list, .toc-list ol, .toc-list ul { list-style: none; }
  img { max-width: 100%; }
  body { margin: 0; }
"""

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8"/>
<meta name="docx-page-size" content="A4"/>
<title>{title}</title>
<style>{css}</style>
</head>
<body>
{cover}
{nav}
<section role="body" data-page-restart>
{SUMMARY}
{body}
</section>
</body>
</html>
"""
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.write_text(doc, encoding="utf-8")
    print(f"写入 {DST}")
    print(f"  大小 {DST.stat().st_size // 1024} KB，目录条目 {len(toc)} 条")


if __name__ == "__main__":
    main()
