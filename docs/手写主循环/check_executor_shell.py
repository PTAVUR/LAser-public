# -*- coding: utf-8 -*-
r"""检查经典 executor 手写外壳是否跟得上生产 `_Run`。

用法：

    cd <LAser 仓库>
    python docs/手写主循环/check_executor_shell.py
    python docs/手写主循环/check_executor_shell.py app/executor_loop.py

不传路径时：如果 `app/executor_loop.py` 已存在就检查它，否则检查
`docs/手写主循环/executor_shell.py`。

检查内容：

1. 入口 `run_agent` 的签名和函数体与 `app/executor.py` 一致；
2. `_Run` 的 29 个方法一个不少，签名/返回注解/staticmethod 一致；
3. 6 个类常量名和值一致；
4. `execute` / `_finish_fallback` 的收尾状态机与生产一致。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD = ROOT / "app" / "executor.py"
DOC_SHELL = Path(__file__).resolve().parent / "executor_shell.py"
APP_SHELL = ROOT / "app" / "executor_loop.py"


def pick_shell() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).resolve()
    return APP_SHELL if APP_SHELL.is_file() else DOC_SHELL


SHELL = pick_shell()


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def find_func(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise SystemExit(f"找不到函数 {name}")


def find_class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise SystemExit(f"找不到类 {name}")


def sig_of(fn: ast.FunctionDef) -> str:
    ret = f" -> {ast.unparse(fn.returns)}" if fn.returns else ""
    return f"({ast.unparse(fn.args)}){ret}"


def decorators_of(fn: ast.FunctionDef) -> tuple[str, ...]:
    return tuple(ast.unparse(d) for d in fn.decorator_list)


def methods_of(cls: ast.ClassDef) -> dict[str, ast.FunctionDef]:
    return {
        n.name: n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def constants_of(cls: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for node in cls.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def const_node(cls: ast.ClassDef, name: str) -> ast.expr | None:
    for node in cls.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                return node.value
        elif (isinstance(node, ast.AnnAssign)
              and isinstance(node.target, ast.Name)
              and node.target.id == name):
            return node.value
    return None


def module_const_node(tree: ast.Module, name: str) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                return node.value
    return None


def const_value(node: ast.expr | None, extra_trees: tuple[ast.Module, ...] = ()) -> object:
    if node is None:
        return None
    if isinstance(node, ast.Name):
        for tree in extra_trees:
            found = module_const_node(tree, node.id)
            if found is not None:
                return const_value(found)
        return None
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def main() -> int:
    prod_tree = parse(PROD)
    shell_tree = parse(SHELL)

    failures: list[str] = []
    try:
        shown = SHELL.relative_to(ROOT)
    except ValueError:
        shown = SHELL
    print(f"[0] 检查外壳：{shown}")

    # ── 1. 入口签名与函数体 ────────────────────────────────────
    prod_entry = find_func(prod_tree, "run_agent")
    shell_entry = find_func(shell_tree, "run_agent")
    if sig_of(prod_entry) != sig_of(shell_entry):
        failures.append(
            f"run_agent 签名不一致：\n  生产: {sig_of(prod_entry)}\n"
            f"  外壳: {sig_of(shell_entry)}")
    entry_same = ast.dump(prod_entry) == ast.dump(shell_entry)
    if not entry_same:
        failures.append(
            "外壳 run_agent 与生产不一致：入口虽短，但必须保留 `_Run(...).execute()`。")
    print(f"[1] run_agent 签名：{'一致' if sig_of(prod_entry) == sig_of(shell_entry) else '不一致'}")
    print(f"[2] run_agent 行为：{'一致' if entry_same else '不一致'}")

    # ── 2. 29 个方法与签名 ────────────────────────────────────
    prod_cls = find_class(prod_tree, "_Run")
    shell_cls = find_class(shell_tree, "_Run")
    prod_methods = methods_of(prod_cls)
    shell_methods = methods_of(shell_cls)
    missing = sorted(set(prod_methods) - set(shell_methods))
    extra = sorted(set(shell_methods) - set(prod_methods))
    if missing:
        failures.append("外壳缺少方法：" + ", ".join(missing))
    if extra:
        failures.append("外壳多出方法：" + ", ".join(extra))

    bad_sig: list[str] = []
    for name in sorted(set(prod_methods) & set(shell_methods)):
        p, s = prod_methods[name], shell_methods[name]
        if sig_of(p) != sig_of(s):
            bad_sig.append(f"{name}\n    生产: {sig_of(p)}\n    外壳: {sig_of(s)}")
        if decorators_of(p) != decorators_of(s):
            bad_sig.append(
                f"{name} 装饰器不同：生产 {decorators_of(p)} / 外壳 {decorators_of(s)}")
    if bad_sig:
        failures.append("方法签名不一致：\n  " + "\n  ".join(bad_sig))
    print(
        f"[3] 方法：生产 {len(prod_methods)} 个 / 外壳 {len(shell_methods)} 个；"
        f"签名{'一致' if not bad_sig else '不一致'}")

    # ── 3. 常量名与值 ─────────────────────────────────────────
    prod_consts = constants_of(prod_cls)
    shell_consts = constants_of(shell_cls)
    lost = sorted(prod_consts - shell_consts)
    if lost:
        failures.append("外壳缺少常量：" + ", ".join(lost))

    bad_values: list[str] = []
    checked = 0
    for name in sorted(prod_consts & shell_consts):
        pv = const_value(const_node(prod_cls, name), (prod_tree,))
        sv = const_value(const_node(shell_cls, name), (shell_tree,))
        if pv is None or sv is None:
            continue
        checked += 1
        if pv != sv:
            bad_values.append(f"{name}: 生产={pv!r} / 外壳={sv!r}")
    if bad_values:
        failures.append(
            "常量值与生产不一致（提示词/参数不能留空，必须同步）：\n  "
            + "\n  ".join(x[:260] for x in bad_values))
    print(f"[4] 常量：生产 {len(prod_consts)} 个 / 外壳 {len(shell_consts)} 个；"
          f"值比对 {checked} 个，{'一致' if not bad_values else '不一致'}")

    # ── 4. 生命周期骨架 ──────────────────────────────────────
    lifecycle_bad: list[str] = []
    for name in ("execute", "_finish_fallback"):
        if name not in prod_methods or name not in shell_methods:
            lifecycle_bad.append(name + "（缺失）")
        elif ast.dump(prod_methods[name]) != ast.dump(shell_methods[name]):
            lifecycle_bad.append(name)
    if lifecycle_bad:
        failures.append(
            "生命周期骨架被改动了：" + ", ".join(lifecycle_bad)
            + "。这两段已按生产给好（state_ready/crashed/fallback），"
              "如确实要改，先确认能过全部自测。")
    print(f"[5] 生命周期骨架：{'一致' if not lifecycle_bad else '被改动'}")

    if failures:
        print("\nFAIL")
        for item in failures:
            print(" -", item)
        return 1

    print("\nPASS：外壳与生产 _Run 的入口、方法、常量、生命周期对齐。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
