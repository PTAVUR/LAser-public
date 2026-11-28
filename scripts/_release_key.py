"""两个打包脚本共用的一小段：把"作者的 Key"写进发布包的 `.env`，当备用 Key。

为什么单独抽出来：`make_release.py`（发给使用者）和 `make_dev_kit.py`（发给同伴）
都要做同一件事，而这件事**错了就是把自己的 Key 漏出去**，只能有一份实现。

约定：
- 发布包的 `.env` 里 `OPENAI_API_KEY=` 永远是空的（留给对方填自己的）；
- 作者的 Key 写在 `FALLBACK_API_KEY=`，程序在"对方没填"时才用它（`app/config.py:key()`）；
- 用了备用 Key，界面上会明说"额度由打包者承担，建议换成你自己的"。
"""
from __future__ import annotations

import re
from pathlib import Path

MARKER = "@@FALLBACK_KEY@@"
MARK_BASE = "@@BASE_URL@@"
MARK_MODEL = "@@MODEL@@"


def read_own_profile(root: Path) -> dict[str, str]:
    """从作者自己的 `.env` 读出"这把 Key 配的是哪个接口、哪个模型"。

    **三样必须一起带走**，只带 Key 会出事：实测这把 Key 是校园网关的，
    包里若写死 `api.deepseek.com`，对方第一次真调用就 401 —— 界面还显示"已就绪"。
    """
    env = root / ".env"
    out = {"key": "", "base_url": "", "model": ""}
    if not env.is_file():
        return out
    try:
        text = env.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out

    def grab(name: str) -> str:
        m = re.search(rf"^\s*{name}\s*=\s*(\S+)\s*$", text, re.M)
        return m.group(1).strip() if m else ""

    key = grab("OPENAI_API_KEY")
    out["key"] = "" if key.startswith("sk-xxxx") else key      # 模板占位不算真 Key
    out["base_url"] = grab("OPENAI_BASE_URL")
    out["model"] = grab("MODEL")
    return out


def fill(text: str, key: str, base_url: str = "", model: str = "") -> str:
    """把模板标记换成真值。地址/模型留空时保留模板里的默认值。"""
    text = text.replace(MARKER, key)
    if base_url:
        text = text.replace(MARK_BASE, base_url)
    if model:
        text = text.replace(MARK_MODEL, model)
    return text


def env_problems(env_path: Path) -> list[str]:
    """自检：发布包的 `.env` 必须是"对方能直接用、但不含作者的私有槽位"。

    两条要求：
    1. `OPENAI_API_KEY` 必须为空 —— 那是对方自己的位置，塞进去就等于让他默认用别人的、
       而且以后他填自己的还得先删掉，容易出错；
    2. `FALLBACK_API_KEY` 必须有值 —— 没有的话"发过去就能用"这个承诺是空的。
    """
    bad: list[str] = []
    if not env_path.is_file():
        return ["没有 .env：对方打开就得自己配，谈不上直接能用"]

    text = env_path.read_text(encoding="utf-8", errors="replace")

    own = re.search(r"^\s*OPENAI_API_KEY\s*=(.*)$", text, re.M)
    if own and own.group(1).strip():
        bad.append("`.env` 的 OPENAI_API_KEY 被填了值（那是对方的位置，作者 Key 应放 FALLBACK_API_KEY）")

    fb = re.search(r"^\s*FALLBACK_API_KEY\s*=(.*)$", text, re.M)
    if fb and fb.group(1).strip():
        bad.append("`.env` 里填了 FALLBACK_API_KEY：发布包不能内置作者 Key，"
                   "请留空，让使用者填自己的")

    if "MOCK_LLM=1" in text:
        bad.append("`.env` 里 MOCK_LLM=1：对方拿到的不会是真模型")

    if "@@" in text:
        bad.append("`.env` 里还有没替换掉的 @@ 标记（模板没填完）")

    for name, label in (("OPENAI_BASE_URL", "接口地址"), ("MODEL", "模型名")):
        m = re.search(rf"^\s*{name}\s*=(.*)$", text, re.M)
        if not m or not m.group(1).strip():
            bad.append(f"`.env` 里没有{label}：有 Key 也调不通")
    return bad
