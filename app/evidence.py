"""证据标记：把回答里的数字挂回产生它的那一步。

模型在收尾时会给关键结论标 `[[ev:s2]]`（可以多个：`[[ev:s2,s3]]`），前端把它渲染成
一个可点的小胶囊，点开就展开对应步骤卡的入参和返回 —— 用户不必再"信我"，
可以自己看这组数字是怎么算出来的。

**为什么解析要放在后端**：
1. 存进会话记录前必须**清掉**标记。旧会话再打开时步骤卡已经没了，留着
   `[[ev:s2]]` 只会显示成一串乱码；
2. 前端也要用同一套规则，两边各写一份正则迟早会漂（一边认 `ev:`、一边认 `EV:`）；
   所以真值在这里，前端只是照抄格式。

标记只认**编号**（s1、s2…），不认工具名：编号是界面上看得见、点得开的东西。
"""
from __future__ import annotations

import re

# 允许逗号/空格分隔多个 id：`[[ev:s2,s3]]`、`[[ev:s2 s3]]`
_PAT = re.compile(r"\[\[ev:([A-Za-z0-9_\-]{1,40}(?:[,，\s]+[A-Za-z0-9_\-]{1,40})*)\]\]")


def refs(text: str) -> list[str]:
    """一段文字里引用了哪些步骤 id（按出现顺序、去重）。"""
    out: list[str] = []
    for m in _PAT.finditer(str(text or "")):
        for part in re.split(r"[,，\s]+", m.group(1)):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def strip(text: str) -> str:
    """去掉标记，给"落盘/历史记录"用。

    顺带收掉标记留下的多余空格：`增长 12%` 后面跟一个标记，删掉后会变成
    `增长 12% `（尾随空格）；句中的则可能留下两个空格。只压缩空格，不动换行。
    中文标点前的那一格也要收掉 —— "最高是 A 。" 读起来像打字没打完。
    """
    cleaned = _PAT.sub("", str(text or ""))
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([，。；：、！？）】」』%])", r"\1", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()


# 执行记录每一行的开头是 `[s3] 标题：摘要`。这段前缀是给模型"引用"用的，
# 直接摆到界面上就是一行 `[s3] 生成了报告…` —— 用户不知道那是什么。
_LEAD_ID = re.compile(r"^\s*\[[A-Za-z0-9_\-]{1,40}\]\s*")


def plain(text: str) -> str:
    """去掉开头的步骤编号前缀，再清标记。用于"把某一步的摘要直接当回答"的场合。"""
    return strip(_LEAD_ID.sub("", str(text or ""), count=1))
