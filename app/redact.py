"""模型请求出网前的脱敏：把能定位到人的东西换成代号，回来再还原。

为什么放在 `llm.py` 这一层而不是各个工具里：所有模型请求最后都要经过这里，
漏一个入口就等于漏一条数据。工具层负责"能不能读"，这一层负责"能不能发出去"——
两件事分开，读得到不等于发得出去。

**这不是加密，也不假装是**：映射只活在一次请求的内存里，请求结束就没了；
磁盘上没有映射表。它挡的是"用户数据被顺手带进云端日志"，挡不住
"本地进程被完整抓走"—— 那是另一类威胁，说清楚了才不误导人。

认哪些：
- 身份证（18 位，校验位要对得上，光看长度会误伤订单号）
- 手机号（1[3-9] 开头的 11 位）
- 银行卡（16~19 位且过 Luhn 校验 —— 这一步能滤掉绝大多数订单号/流水号）
- 邮箱
- 你自己那张敏感词表（`REDACT_EXTRA` 指的文件，一行一个；客户名、公司名放这儿）

**不认**金额、日期、普通姓名 —— 前两个是分析的对象，脱了就没法算；
姓名没有可靠的正则，硬猜只会把正文改得面目全非。
"""
from __future__ import annotations

import re
from pathlib import Path

# 一次请求最多换多少个值：再多说明这段文本本身就很反常，换下去只会把提示词撑爆
MAX_ITEMS = 200
MIN_WORD = 2

# 一段连续的数字（允许末尾 X，身份证要用）；前后不能贴着字母数字
_RUN = re.compile(r"(?<![0-9A-Za-z])([0-9]{11,19}[Xx]?)(?![0-9A-Za-z])")
_MAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"1[3-9]\d{9}")

_ID_W = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_M = "10X98765432"
# 错误日志/工具输出里可能带出 API Key 或 Bearer token：出网前一并换成代号。
_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{12,}|"
    r"(?i:api[_-]?key)\s*[:=]\s*[^\s,;]{8,})")


def _id_ok(s: str) -> bool:
    """身份证校验位。只看 18 位会把「202601011234567890」这种号也当成身份证。"""
    if len(s) != 18 or not s[:17].isdigit() or s[17].upper() not in "0123456789X":
        return False
    try:
        total = sum(int(c) * _ID_W[i] for i, c in enumerate(s[:17]))
    except ValueError:
        return False
    return _ID_M[total % 11] == s[17].upper()


def _luhn(s: str) -> bool:
    """银行卡 Luhn 校验。订单号/流水号基本过不了，这是最好的廉价过滤器。"""
    total = 0
    for i, ch in enumerate(reversed(s)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _classify(token: str) -> str:
    if len(token) == 18 and _id_ok(token):
        return "身份证"
    if len(token) == 11 and _PHONE.fullmatch(token):
        return "手机号"
    if 16 <= len(token) <= 19 and token.isdigit() and _luhn(token):
        return "银行卡"
    return ""


_words_cache: dict = {"at": 0.0, "path": "", "words": ()}
# 累计换过多少个值。执行器拿它算"这次运行脱敏了多少处"，在界面上说一句 ——
# 不说的话用户根本不知道这层存在，等于白做。
_HITS = {"n": 0}


def hits() -> int:
    return int(_HITS["n"])


def extra_words(path: str) -> tuple[str, ...]:
    """敏感词表：一行一个，# 开头是注释。按 mtime 缓存 —— 改完不用重启。"""
    if not path:
        return ()
    p = Path(path)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return ()
    if _words_cache["path"] == str(p) and _words_cache["at"] == mtime:
        return _words_cache["words"]
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except OSError:
        return ()
    words = []
    for line in raw.splitlines():
        w = line.strip()
        if not w or w.startswith("#") or len(w) < MIN_WORD:
            continue
        words.append(w)
    # 长的先换：否则「北京华信科技有限公司」会先被「华信」切走一半
    words.sort(key=len, reverse=True)
    _words_cache.update(at=mtime, path=str(p), words=tuple(words))
    return tuple(words)


class Guard:
    """一次请求的脱敏+还原。别跨请求复用：映射带着上一轮的原文，越积越大。"""

    def __init__(self, words: tuple[str, ...] = ()):
        self._map: dict[str, str] = {}   # 原文 → 代号
        self._back: dict[str, str] = {}  # 代号 → 原文
        self._words = words
        self._buf = {"reason": "", "content": ""}

    # ---------- 出网 ----------
    def _put(self, original: str) -> str:
        if original in self._map:
            return self._map[original]
        if len(self._map) >= MAX_ITEMS:
            # 不能再把原文放出去：超限说明这段文本里敏感值异常多，
            # 统一换成一个不可还原的占位符，宁可让模型看到"有更多脱敏项"。
            return "<P_OVERFLOW>"
        key = f"<P{len(self._map) + 1}>"
        self._map[original] = key
        self._back[key] = original
        return key

    def _text(self, s: str) -> str:
        if not s:
            return s
        if self._words:
            for w in self._words:
                if w in s:
                    s = s.replace(w, self._put(w))
        s = _MAIL.sub(lambda m: self._put(m.group(0)), s)
        s = _SECRET.sub(lambda m: self._put(m.group(0)), s)

        def num(m: re.Match) -> str:
            tok = m.group(1)
            return self._put(tok) if _classify(tok) else tok

        return _RUN.sub(num, s)

    def apply(self, messages: list[dict]) -> list[dict]:
        """深拷贝一份把文字换掉；**不改入参** —— 调用方可能还要拿原文记账。"""
        out: list[dict] = []
        for msg in messages or []:
            item = dict(msg)
            content = item.get("content")
            if isinstance(content, str):
                item["content"] = self._text(content)
            elif isinstance(content, list):
                parts = []
                for part in content:
                    p = dict(part) if isinstance(part, dict) else part
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        p["text"] = self._text(p["text"])
                    parts.append(p)
                item["content"] = parts
            out.append(item)
        _HITS["n"] += len(self._map)
        return out

    def active(self) -> bool:
        return bool(self._back)

    def reset_stream(self) -> None:
        self._buf = {"reason": "", "content": ""}

    # ---------- 回来 ----------
    def restore(self, text: str) -> str:
        if not text or not self._back:
            return text
        for key, original in self._back.items():
            if key in text:
                text = text.replace(key, original)
        return text

    def feed(self, kind: str, delta: str) -> str:
        """流式增量还原。

        难点是占位符可能被切成两半（`<P` + `1>`）。这里把可能是半个占位符的尾巴
        扣住不发，等下一块到了再拼 —— 只扣 `<` 之后最多 5 个字符，不会拖慢体感。
        """
        if not delta:
            return ""
        if not self._back:
            return delta
        buf = self._buf.get(kind, "") + delta
        cut = len(buf)
        idx = buf.rfind("<")
        if idx != -1 and len(buf) - idx <= 5 and ">" not in buf[idx:]:
            cut = idx
        self._buf[kind] = buf[cut:]
        return self.restore(buf[:cut])

    def flush(self, kind: str) -> str:
        rest = self._buf.get(kind, "")
        self._buf[kind] = ""
        return self.restore(rest)
