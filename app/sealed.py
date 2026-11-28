"""封存的内置凭据：修错助手用那把免费 GLM 的 Key。

## 为什么单独一个文件

界面上这两项是**只读**的（地址固定、Key 打码），所以不能放在 `.env` 里 ——
那是用户可编辑的文件，一改就"看得见、改得动"。

## 遮蔽（不是加密，要把话说清楚）

这里的做法是：Key 用固定盐派生的密钥流做异或、再 base64，代码里看不到明文，
`.env`、接口、界面里也不会出现完整 Key。但**这不是加密**：

- 这个程序是本地 Python/打包 exe，任何拿到 exe 的人都能解包并用同一段代码还原出 Key；
- 也就是说，它挡的是"随手一看就看见"，挡不住"有心人专门去取"。

所以这把 Key 应该是**专门为分发准备的、额度有限的那把**，而不是你的主 Key。
真要收回，去 open.bigmodel.cn 后台删掉它，重发一把再打一次包即可。

## 怎么写入

    python scripts/seal_fix_key.py 你的key
    # 或 set LASER_FIX_KEY=xxx && python scripts/seal_fix_key.py

脚本会把 `_BLOB` 那一行改成本文件末尾的那种形式，然后重新打包 exe。
"""
from __future__ import annotations

import base64
import hashlib

# 由 scripts/seal_fix_key.py 写入；空串 = 还没封存
_BLOB = ""

_SALT = b"LAser.fix.bigmodel.v1"


def _stream(n: int) -> bytes:
    """按盐派生足够长的密钥流（sha256 链式展开）。"""
    out = b""
    seed = _SALT
    while len(out) < n:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return out[:n]


def seal(key: str) -> str:
    """把 Key 变成 blob（脚本写入时用）。"""
    raw = (key or "").strip().encode("utf-8")
    if not raw:
        return ""
    # strict=True：密钥流是按 raw 的长度生成的，必须一一对应。
    # 少一个字节就会把 Key 解出乱码（而且不报错），所以这里必须严格。
    data = bytes(b ^ k for b, k in zip(raw, _stream(len(raw)), strict=True))
    return base64.b64encode(data).decode("ascii")


def unseal(blob: str) -> str:
    """把 blob 还原成 Key。blob 为空或不合法时返回空串（不抛异常）。"""
    blob = (blob or "").strip()
    if not blob:
        return ""
    try:
        raw = base64.b64decode(blob)
        # strict=True：密钥流是按 raw 的长度生成的，必须一一对应。
        # 少一个字节就会把 Key 解出乱码（而且不报错），所以这里必须严格。
        data = bytes(b ^ k for b, k in zip(raw, _stream(len(raw)), strict=True))
        return data.decode("utf-8").strip()
    except Exception:  # noqa: BLE001  坏数据就当没有
        return ""


def fix_key() -> str:
    """内置的免费模型 Key（没封存就是空串）。"""
    return unseal(_BLOB)
