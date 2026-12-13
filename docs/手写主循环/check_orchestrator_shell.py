# -*- coding: utf-8 -*-
r"""检查手写外壳是否跟得上生产 Orchestrator。

用法：

    cd <LAser 仓库>
    python docs\手写主循环\check_orchestrator_shell.py
    python docs\手写主循环\check_orchestrator_shell.py app\orchestrator_loop.py

不传路径时：如果 `app/orchestrator_loop.py` 已存在就检查它，否则检查
`docs/手写主循环/orchestrator_shell.py`。复制到 app 后要先检查 app 那份。

检查内容：

1. 入口 `run_agent` 的签名与 `app/executor.py`、`app/orchestrator.py` 完全一致；
   外壳里的函数体也必须与生产一致（含模型预检和 `ORCH_PLANNER=0` 回退）；
2. `orchestrator_shell.py` 的方法一个不少、方法签名/返回注解/staticmethod
   与 `app/orchestrator.py` 一致；
3. 类常量名和值一个不少；提示词必须同步，选项按钮的 label 允许自定义（value/结构必须一致）；
4. 生命周期骨架 `execute` / `_finish_fallback` 与生产一致（防止改回简化版）。

生产代码改方法签名后，这个脚本会失败 —— 那时先更新外壳，再继续手写，
否则你填完的循环会在 `app/api/runs.py` 接线时因为参数对不上而炸掉。
"""

from __future__ import annotations

import ast
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD = ROOT / "app" / "orchestrator.py"
EXECUTOR = ROOT / "app" / "executor.py"
DOC_SHELL = Path(__file__).resolve().parent / "orchestrator_shell.py"
APP_SHELL = ROOT / "app" / "orchestrator_loop.py"


def pick_shell() -> Path:
    """默认检查 docs 外壳；一旦复制到 app/orchestrator_loop.py，就检查那份。

    手写时通常会把外壳复制到 app/ 再填，如果还检查 docs 原壳，等于没检查。
    也支持显式传路径：python check_orchestrator_shell.py app/orchestrator_loop.py
    """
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
    """把常量节点转成值；_TITLE_SYSTEM = TITLE_SYSTEM 这种先去别的模块找名字。"""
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


def entry_dump(fn: ast.FunctionDef) -> str:
    """run_agent 对比时允许 ORCH_PLANNER=0 的回退从 executor 换到 executor_loop。"""
    clone = copy.deepcopy(fn)
    for node in ast.walk(clone):
        if isinstance(node, ast.ImportFrom) and node.module in ("executor", "executor_loop"):
            node.module = "worker_loop"
    return ast.dump(clone)


def main() -> int:
    prod_tree = parse(PROD)
    exec_tree = parse(EXECUTOR)
    shell_tree = parse(SHELL)

    failures: list[str] = []
    try:
        shown = SHELL.relative_to(ROOT)
    except ValueError:
        shown = SHELL
    print(f"[0] 检查外壳：{shown}")

    # ── 1. 入口签名 ──────────────────────────────────────────
    prod_entry_fn = find_func(prod_tree, "run_agent")
    exec_entry_fn = find_func(exec_tree, "run_agent")
    shell_entry_fn = find_func(shell_tree, "run_agent")
    prod_entry = sig_of(prod_entry_fn)
    exec_entry = sig_of(exec_entry_fn)
    shell_entry = sig_of(shell_entry_fn)
    if prod_entry != exec_entry:
        failures.append(f"生产入口不一致：\n  executor:     {exec_entry}\n  orchestrator: {prod_entry}")
    if shell_entry != prod_entry:
        failures.append(f"外壳入口不一致：\n  生产: {prod_entry}\n  外壳: {shell_entry}")
    print(f"[1] run_agent 签名：{'一致' if not failures else '不一致'}")

    # ── 2. 方法清单与签名 ────────────────────────────────────
    prod_cls = find_class(prod_tree, "Orchestrator")
    shell_cls = find_class(shell_tree, "Orchestrator")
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
                f"{name} 装饰器不同：生产 {decorators_of(p)} / 外壳 {decorators_of(s)}"
            )
    if bad_sig:
        failures.append("方法签名不一致：\n  " + "\n  ".join(bad_sig))
    print(
        f"[2] 方法：生产 {len(prod_methods)} 个 / 外壳 {len(shell_methods)} 个；"
        f"签名{'一致' if not bad_sig else '不一致'}"
    )

    # ── 3. 类常量 ────────────────────────────────────────────
    prod_consts = constants_of(prod_cls)
    shell_consts = constants_of(shell_cls)
    lost = sorted(prod_consts - shell_consts)
    if lost:
        failures.append("外壳缺少常量：" + ", ".join(lost))
    print(f"[3] 常量：生产 {len(prod_consts)} 个 / 外壳 {len(shell_consts)} 个")

    # ── 4. run_agent 不能只对齐签名，预检/规划器关闭回退也要一致 ──────
    entry_same = entry_dump(prod_entry_fn) == entry_dump(shell_entry_fn)
    if not entry_same:
        failures.append(
            "外壳 run_agent 与生产不一致：会丢模型预检或 ORCH_PLANNER=0 的回退。"
            "请从 app/orchestrator.py 复制 run_agent，不要只写 new+execute。")
    print(f"[4] run_agent 行为：{'一致' if entry_same else '不一致'}")

    # ── 5. 常量值：提示词留空会静默改变标题/复核行为 ────────────────
    # 选项按钮的 label 是界面文案，允许按产品需要改写；value/结构必须一致。
    ui_label_consts = {"_PLAN_CHOICES", "_FAIL_CHOICES"}
    bad_values: list[str] = []
    checked = 0
    for name in sorted(prod_consts & shell_consts):
        pv = const_value(const_node(prod_cls, name), (exec_tree,))
        sv = const_value(const_node(shell_cls, name))
        if pv is None or sv is None:
            continue
        checked += 1
        if name in ui_label_consts and isinstance(pv, list) and isinstance(sv, list):
            pshape = [{k: v for k, v in x.items() if k != "label"} for x in pv if isinstance(x, dict)]
            sshape = [{k: v for k, v in x.items() if k != "label"} for x in sv if isinstance(x, dict)]
            same = pshape == sshape
        else:
            same = pv == sv
        if not same:
            bad_values.append(f"{name}: 生产={pv!r} / 外壳={sv!r}")
    if bad_values:
        failures.append(
            "常量值与生产不一致（提示词/参数不能留空，必须同步；"
            "选项 label 可以自定义，但 value/结构必须一致）：\n  "
            + "\n  ".join(x[:260] for x in bad_values))
    print(f"[5] 常量值：比对 {checked} 个，"
          f"{'一致' if not bad_values else '不一致'}（选项文案允许自定义）")

    # ── 6. 生命周期骨架：execute / fallback 已给正确版本，别再改回简化版 ──
    lifecycle_bad: list[str] = []
    for name in ("execute", "_finish_fallback"):
        p = prod_methods[name]
        s = shell_methods[name]
        if ast.dump(p) != ast.dump(s):
            lifecycle_bad.append(name)
    if lifecycle_bad:
        failures.append(
            "生命周期骨架被改动了：" + ", ".join(lifecycle_bad)
            + "。这两段已按生产给好（state_ready/crashed/fallback），"
              "如确实要改，先确认能过全部自测。")
    print(f"[6] 生命周期骨架：{'一致' if not lifecycle_bad else '被改动'}")

    if failures:
        print("\nFAIL")
        for item in failures:
            print(" -", item)
        return 1

    print("\nPASS：外壳与生产 Orchestrator 的入口、方法、常量对齐。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
