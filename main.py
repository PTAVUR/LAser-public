"""统一入口。

源码运行：  python main.py
打包入口：  PyInstaller 以本文件为入口（见 laser.spec）

单独放一个入口文件，是因为 `app/desktop.py` 内部用的是相对导入（`from .config import ...`），
直接拿它当脚本跑会失败；从根目录 import 才符合包的结构。
"""
from __future__ import annotations

import sys


def main() -> int:
    try:
        from app.desktop import main as desktop_main

        return desktop_main()
    except Exception as e:  # noqa: BLE001
        # 打包成窗口程序后没有控制台，异常会静默消失。
        # 这里兜一层，至少让用户看到"启动失败了 + 去哪看日志"。
        if getattr(sys, "frozen", False):
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"LAser 启动失败：\n{type(e).__name__}: {e}\n\n"
                    "详细信息见程序目录下的 laser.log",
                    "LAser",
                    0x10,
                )
            except Exception:
                pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
