"""Sonicake Pocket Master `.prst` ↔ JSON / CSV 的命令行小工具。

用法：

    python scripts/prst_tool.py verify 预设.prst
    python scripts/prst_tool.py decode 预设.prst 预设.json [--csv 预设.csv]
    python scripts/prst_tool.py encode 预设.json 预设.prst

`decode` 出来的 JSON 可以手改（音量、BPM、某个模块的参数值），再用 `encode`
写回 `.prst`。改完一定要跑一次 `verify` —— 它会做"JSON → .prst → 再解析"的往返，
确认没有字段在中间被丢掉。
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import prst  # noqa: E402


def _csv(path: Path, model: dict) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["槽位", "模块", "参数序号", "参数值"])
        for mod in model["modules"]:
            for i, v in enumerate(mod["params"]):
                w.writerow([mod["slot"], mod["role"], i, v])


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd, args = argv[1], argv[2:]
    if cmd == "verify":
        data = Path(args[0]).read_bytes()
        r = prst.verify(data)
        for c in r["checks"]:
            print(f"[{'ok' if c['ok'] else '!!'}] {c['name']}：{c['detail']}")
        print(f"结论：{'通过' if r['ok'] else '有问题'}  sha256={r['sha256']}")
        return 0 if r["ok"] else 1

    if cmd == "decode":
        data = Path(args[0]).read_bytes()
        r = prst.verify(data)
        model = r["model"]
        Path(args[1]).write_text(
            json.dumps(prst.to_json(model), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        if "--csv" in args:
            _csv(Path(args[args.index("--csv") + 1]), model)
        print(f"已写出 {args[1]}（{len(data)} 字节 → JSON）；"
              f"预设 {model['preset_name']!r}，{len(model['modules'])} 个模块")
        return 0

    if cmd == "encode":
        d = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        data = prst.build(prst.from_json(d))
        Path(args[1]).write_bytes(data)
        r = prst.verify(data)
        print(f"已写出 {args[1]}（{len(data)} 字节）；自检："
              + ("通过" if r["ok"] else "不通过"))
        return 0 if r["ok"] else 1

    print(f"不认识的命令：{cmd}")
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
