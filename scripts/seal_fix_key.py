"""把免费 GLM 的 Key 封存进程序里（写 app/sealed.py 的 _BLOB）。

    python scripts/seal_fix_key.py sk-xxxxxxxx
    set LASER_FIX_KEY=sk-xxx && python scripts/seal_fix_key.py
    python scripts/seal_fix_key.py --show     # 只看当前封存的是哪把（打码）

写完之后要重新打包，exe 里才会带上：

    python -m PyInstaller laser.spec --noconfirm

三条纪律：
1. **不落盘明文**：只在内存里异或 + base64，写回去的是 blob；
2. **不进 git**：`app/sealed.py` 里有 blob，`.gitignore` 已忽略它（源码包里带的是空壳）；
3. **不进日志/接口**：界面只显示掩码，`--show` 也只打尾号。
"""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import sealed  # noqa: E402

TARGET = ROOT / "app" / "sealed.py"


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]

    if "--show" in sys.argv:
        cur = sealed.fix_key()
        print(f"当前封存：{'有，尾号 ' + cur[-4:] if cur else '空（还没封存）'}")
        print(f"文件：{TARGET}")
        return 0

    key = args[0].strip() if args else ""
    if not key:
        import os

        key = (os.environ.get("LASER_FIX_KEY") or "").strip()
    if not key:
        print("没给 Key。用法：python scripts/seal_fix_key.py <key>")
        print("      或  set LASER_FIX_KEY=<key> && python scripts/seal_fix_key.py")
        return 2
    if len(key) < 12:
        print("这看着不像 Key（太短）。智谱的 Key 一般以 id.secret 的形式出现，几十个字符。")
        return 2

    blob = sealed.seal(key)
    text = TARGET.read_text(encoding="utf-8")
    new_text, n = re.subn(r'^_BLOB = ".*"$', f'_BLOB = "{blob}"', text, count=1, flags=re.M)
    if n != 1:
        print("没找到 `_BLOB = \"...\"` 这一行 —— app/sealed.py 被改过了？")
        return 1
    TARGET.write_text(new_text, encoding="utf-8")

    print(f"已封存：尾号 {key[-4:]}（{len(key)} 字符 → blob {len(blob)} 字符）")
    print("下一步：python -m PyInstaller laser.spec --noconfirm   # 重新打包才会生效")
    print("注意：这是遮蔽不是加密 —— 拿到 exe 的人仍能还原。请用一把专用、额度有限的 Key。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
