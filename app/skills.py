"""技能（skill）：一个技能 = 一个目录，用户可以在设置里挑哪些开着。

## 目录约定

```
skills/
  route/
    skill.json     技能元信息（名字、说明、依赖、工具模块、默认开不开）
    prompt.md      给规划器看的规则：什么时候用它、参数怎么填、有什么禁忌
    tools/
      route.py     工具实现，导出 TOOLS = [Tool(...)]
  travel/
    ...
```

## 为什么技能要拆到程序外面

这些能力（查路线、排旅行计划）本身就依赖外部东西：路线程序是 exe 旁边的一个文件夹，
以后还可能有别的脚本、别的数据源。把它们编进主程序有两个后果：一是用户删掉
`ext/route` 后程序会带着一堆调不通的工具继续跑；二是没装这些依赖的人也被迫看着
一堆用不上的工具。拆成目录之后，"有没有这个能力"变成一眼能看见、能关掉的事。

## 三个必须守住的规则

1. **停用的技能，它的工具不注册、提示词也不进规划器**。只做前者是不够的 ——
   模型仍会照着提示词写一步 `travel_plan`，然后拿到 UNKNOWN_TOOL。
2. **依赖自动补齐**：旅行计划要用路线规划的模块。用户只勾旅行时，路线会被一起打开，
   并把这件事告诉他，而不是在调用时报错。
3. **技能坏了不能拖垮程序**。`skill.json` 写错、模块 import 失败、依赖的目录不在 ——
   都只在技能列表里显示"不可用 + 原因"，主流程照常。

## 外部来源与许可

这套目录约定（`skill.json` + `prompt.md` + `tools/`）是本项目自己定的，**没有**
采用 Anthropic Agent Skills 的 `SKILL.md`+YAML frontmatter，也没有参考任何第三方
插件/技能框架的目录规范或代码。发现、依赖补齐、三态启用、热重载都是本文件自写。
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

class SkillError(ValueError):
    """技能列表不合法（未知 id）。接口层转 400，自测直接断言。"""


MANIFEST = "skill.json"
PROMPT_FILE = "prompt.md"
TOOLS_DIR = "tools"

def _ensure_bundled_route(cfg) -> Path:
    """把 exe 里的 ext/route 代码释放到 exe 旁边（只在默认路径上做）。

    数据/缓存不打包：路线引擎会在自己的目录里按需联网抓。这里只复制代码，
    而且**不覆盖**用户已经改过的文件。源码方式运行时 packed 和 dest 是同一个目录，
    直接返回，不会自己复制自己。
    """
    dest = Path(cfg.route_home)
    try:
        from .config import BASE_DIR, RESOURCE_DIR

        default = (Path(BASE_DIR) / "ext" / "route").resolve()
        if dest.resolve() != default:
            return dest
        packed = Path(RESOURCE_DIR) / "ext" / "route"
    except OSError:
        return dest
    if not (packed / "planner.py").is_file():
        return dest
    if (dest / "planner.py").is_file():
        return dest
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("planner.py", "app.py", "scrape.py", "README.md", "NOTICE.md"):
            src = packed / name
            target = dest / name
            if src.is_file() and not target.exists():
                shutil.copy2(src, target)
    except OSError as e:
        print(f"[LAser] 路线程序释放失败：{e}")
    return dest


def _need_exe(label: str, path, env: str) -> tuple[bool, str]:
    """外部程序检查：只有用户明确配置了路径且文件不存在，才把路径显示出来。

    未配置时返回的是裸文件名（如 `mpv.exe`），不能把某个候选目录当成
    "本机路径"展示给用户 —— 那是开发者机器上的目录，换台电脑就不存在。
    """
    p = Path(path)
    if p.is_file():
        return True, ""
    if str(p.parent) not in ("", "."):
        return False, f"没找到 {label}：{p}（检查 .env 的 {env}）"
    return False, f"没找到 {label}；安装后把路径写进 .env 的 {env}"


# 技能声明的外部依赖 → 怎么判断满不满足。
# 新增一类依赖时在这里加一条，并在 skills/README.md 里写清楚。
_NEED_CHECKS = {
    # 路线程序：ext/route（或 ROUTE_HOME 指到的地方）里必须有 planner.py
    "route_home": lambda cfg: (
        (_ensure_bundled_route(cfg) / "planner.py").is_file(),
        f"没找到路线程序：{cfg.route_home}",
    ),
    # 格式转换：要找到 FlyingMouse Format 的 exe。它是**第三方开源程序**
    # （GitHub LaoFeng-mouse/flyingmouse-format，非商用许可），本项目只调用它的 CLI，
    # 不打包、不修改。找不到时技能显示"不可用"，其余功能一律不受影响。
    "flyingmouse": lambda cfg: _need_exe(
        "格式转换程序", cfg.flyingmouse_exe, "FLYINGMOUSE_EXE"),
    # 音视频处理：mpv 是必需的那一个（探测/裁剪/抓帧全靠它）。
    # foobar2000 只负责"把声音放给用户听"，没装时自动退回 mpv，所以不在这里拦。
    "media_tools": lambda cfg: _need_exe(
        "mpv", cfg.mpv_exe, "MPV_EXE"),
}


@dataclass
class Skill:
    id: str
    name: str
    summary: str = ""
    path: Path | None = None
    prompt: str = ""
    # 路由元数据：让规划器只加载“这次可能用到”的技能规则。
    # route_hint 来自 skill.json，是给人看的一句话能力边界；
    # triggers 是机器用的短词/短语，不写就退回 examples 里自动抽。
    route_hint: str = ""
    triggers: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)
    # 一句话"能干什么"：输入框提示里用来交代能力（可省）
    hint: str = ""
    # 示例话术：界面输入框的占位提示就取这里（勾了这个技能才出现）
    examples: list[str] = field(default_factory=list)
    # 第三方来源与许可（skill.json 的 "credit"）。有这个字段的技能，界面上会多一行
    # "由 X 提供 · 许可 · 仓库"，**不是装饰**：这类技能的能力来自别人写的程序，
    # 用户有权一眼看到是谁的、什么许可、能不能商用。空字典 = 本项目的自有能力。
    credit: dict = field(default_factory=dict)
    order: int = 100
    by_default: bool = True
    # 内置核心技能：工具照常注册，但不出现在技能面板/加号菜单。
    # 与“停用”不同 —— hidden 技能默认强制启用，避免用户保存其它技能时把它关掉。
    hidden: bool = False
    need: str = ""          # 外部依赖名（见 _NEED_CHECKS），空表示没有
    # 按**模块**的外置依赖：{"convert": "flyingmouse"}。
    # 为什么需要这个：一个技能里可能只有一部分能力靠外部程序，另一部分是自带的。
    # 用技能级的 need 会让"没装飞鼠"的人连自带的私有格式工具一起失去 ——
    # 那部分根本不需要它。
    module_needs: dict = field(default_factory=dict)
    # 子技能：一个技能里可以有几个可选的能力块（对应 modules）。
    # skill.json 里用 "subskills" 声明；没声明就按 modules 自动生成，
    # 所以老技能不改文件也能工作 —— 只是子技能名字就是模块名。
    subskills: list[dict] = field(default_factory=list)
    # 运行时状态
    enabled: bool = True
    enabled_subs: set[str] = field(default_factory=set)
    # 已勾选、但工具模块因外部依赖/加载失败而没注册的子项。它们的 prompt
    # 不能再进规划器，否则模型会照着规则调用一个不在工具清单里的工具。
    unavailable_subs: set[str] = field(default_factory=set)
    # 这一轮实际加载的模块（按启用的子项裁过）。build_registry 必须用它，
    # 不能直接用 `modules`，否则停用子项后旧工具仍会被注册。
    active_modules: list[str] = field(default_factory=list)
    available: bool = True
    reason: str = ""
    tools: list[str] = field(default_factory=list)
    error: str = ""

    def public(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "summary": self.summary,
            "route_hint": self.route_hint,
            "triggers": list(self.triggers),
            "requires": list(self.requires),
            "tools": list(self.tools),
            "hint": self.hint,
            "examples": list(self.examples),
            "credit": dict(self.credit or {}),
            "enabled": self.enabled,
            "available": self.available,
            "hidden": self.hidden,
            "reason": self.reason,
            "path": str(self.path) if self.path else "",
            # 界面据此决定：显示不显示那个展开箭头、点开后列哪几项
            "subskills": [
                {
                    "id": x["id"],
                    "name": x["name"],
                    "summary": x.get("summary", ""),
                    "enabled": bool(self.enabled and x["id"] in self.enabled_subs),
                    # 勾了但这次加载不到（缺外部程序/模块坏了）：界面能标灰，
                    # 规划器也会把它的规则排除掉。
                    "unavailable": x["id"] in self.unavailable_subs,
                    # 有独立目录的才能单独卸载；skill.json 里声明的工具模块没有目录，
                    # 界面上就不给它那个按钮 —— 点了也只能报错，不如不显示。
                    "removable": bool(x.get("path")),
                }
                for x in self.subskills
            ],
        }


_MODULES: dict[tuple[str, str], Any] = {}
# 模块文件指纹：改了代码/重新安装后必须重新加载，否则进程里一直用旧工具。
_MODULE_STAMP: dict[tuple[str, str], tuple[int, int]] = {}
_LOCK = threading.Lock()


def skills_root(cfg) -> Path:
    return Path(getattr(cfg, "skills_root", Path("skills")))


def seed_default_skills(cfg) -> list[str]:
    """首次启动：把打包进 exe 的默认技能释放到程序旁边。

    为什么是"拷出来"而不是"直接读包内"：技能是**外置**的 —— 用户要改 prompt、
    自己加课、卸载，这些都得有可写目录。`_MEIPASS` 是只读临时目录、退出即删，
    从那里读等于"改不了、留不住"。

    首次启动整块释放；已有 `skills/` 时只补**缺失的隐藏核心技能**，
    不覆盖用户改过的其它内容（隐藏技能不在 UI 里，用户无法自己恢复）。
    返回释放了哪些技能目录名，日志里好说话。
    """
    import shutil

    root = skills_root(cfg)
    from .config import RESOURCE_DIR        # 延迟导入：config 顶层不依赖 skills

    packed = Path(RESOURCE_DIR) / "skills"
    if not packed.is_dir():
        return []                            # 源码跑、或老包没带技能：照常启动（无技能）
    try:
        seeded: list[str] = []
        if not root.exists():
            root.parent.mkdir(parents=True, exist_ok=True)
            root.mkdir(parents=True, exist_ok=True)
            for child in sorted(packed.iterdir()):
                if not child.is_dir() or child.name.startswith((".", "_", "__")):
                    continue
                dest = root / child.name
                if dest.exists():
                    continue
                shutil.copytree(child, dest,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".trash"))
                seeded.append(child.name)
            return seeded

        # 已有技能目录：不整块覆盖，只补缺失的内置隐藏技能（如 PPT）。
        for child in sorted(packed.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_", "__")):
                continue
            dest = root / child.name
            if dest.exists():
                continue
            try:
                data = _read_manifest(child)
            except Exception:  # noqa: BLE001  坏 manifest 不拖垮启动
                continue
            if not _flag(data.get("hidden", data.get("internal", False))):
                continue
            try:
                shutil.copytree(child, dest,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".trash"))
                seeded.append(child.name)
            except OSError:
                continue
        return seeded
    except OSError as e:
        # 程序放在只读目录（Program Files）时释放失败：不阻塞启动，界面里会显示"没有技能"
        print(f"[LAser] 内置技能释放失败：{e}")
        return []


def tool_module(skill_id: str, module: str):
    """取一个已加载的技能工具模块（技能之间有依赖时用这个，别直接 import 路径）。"""
    return _MODULES.get((skill_id, module))


def _read_manifest(path: Path) -> dict:
    raw = (path / MANIFEST).read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("skill.json 必须是一个对象")
    return data


def _flag(value: Any) -> bool:
    """skill.json 的布尔字段：接受 true/false，也接受 "1"/"true" 这类字符串。"""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _load_subdirs(path: Path) -> list[dict]:
    """扫技能目录下的子目录，认作"子技能"。

    判定很简单：子目录里只要有 `skill.json` 或 `prompt.md`，就算一块可选内容。
    `tools/` 显式排除，`_xxx/` 和 `.xxx/` 也排除（留作草稿区）。

    为什么用目录而不是在父级 skill.json 里列清单：**加一个子技能 = 新建一个文件夹、
    写两段话**，不用回头改父级的 json。比如做"教学"技能，加一门课就是
    `skills/teach/cpp/` 里放个 prompt.md 的事。

    子技能目前只提供**提示词内容**（知识与规则），不单独带工具模块 —— 工具仍由
    父技能的 `tools/` 提供。教学这类"给模型灌知识"的场景不需要工具，够用。
    """
    out: list[dict] = []
    if not path.is_dir():
        return out
    for child in sorted(path.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")) or child.name == TOOLS_DIR:
            continue
        manifest = child / MANIFEST
        prompt_file = child / PROMPT_FILE
        if not manifest.is_file() and not prompt_file.is_file():
            continue
        meta: dict = {}
        if manifest.is_file():
            try:
                meta = _read_manifest(child)
            except Exception:  # noqa: BLE001  子技能的 json 坏了不该拖垮父技能
                meta = {}
        prompt = ""
        if prompt_file.is_file():
            try:
                prompt = prompt_file.read_text(encoding="utf-8-sig").strip()
            except OSError:
                prompt = ""
        sid = str(meta.get("id") or child.name).strip()
        out.append({
            "id": sid,
            "name": str(meta.get("name") or child.name).strip(),
            "summary": str(meta.get("summary") or "").strip(),
            "prompt": prompt,
            "path": child,
            "requires": [str(x) for x in (meta.get("requires") or [])],
            "tools": [str(x) for x in (meta.get("tools") or []) if str(x).strip()],
        })
    return out


def _parse_subskills(raw, modules: list[str]) -> list[dict]:
    """把 skill.json 里的 subskills 声明规范化。没有子目录时的退路。

    两种写法都收：
      "subskills": ["route", "travel"]                    （只给 id，名字同 id）
      "subskills": [{"id": "route", "name": "路线规划", …}]

    一项都没声明就按 `modules` 生成 —— 老技能不改文件也能看到"有哪几块能力"。
    注意传进来的必须是 **skill.json 里写过的** modules，不能用启动时按 tools/ 补齐的那个：
    否则 skills/teach/tools/teach.py 会让"教学"凭空长出一个叫 teach 的子项（踩过）。
    """
    out: list[dict] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            tools: list[str] = []
            if isinstance(item, str):
                sid, name, summary, module, needs = item.strip(), "", "", item.strip(), []
            elif isinstance(item, dict) and str(item.get("id") or "").strip():
                sid = str(item.get("id")).strip()
                name = str(item.get("name") or "").strip()
                summary = str(item.get("summary") or "").strip()
                module = str(item.get("module") or sid).strip()
                needs = [str(x) for x in (item.get("requires") or []) if str(x).strip()]
                # 可选元数据：这块能力正常会注册哪些工具。模块因缺外部程序没加载时，
                # activate() 用它明确告诉模型"不要调 convert_file"。
                tools = [str(x) for x in (item.get("tools") or []) if str(x).strip()]
            else:
                continue
            if not sid or sid in seen:
                continue
            seen.add(sid)
            out.append({"id": sid, "name": name or sid, "summary": summary,
                        "module": module or sid, "prompt": "", "path": None,
                        "requires": needs, "tools": tools})
    if not out:
        out = [{"id": m, "name": m, "summary": "", "module": m, "prompt": "",
                "path": None, "requires": [], "tools": []} for m in modules]
    return out


def _mk_skill(path: Path) -> Skill:
    """读一个技能目录。出错也返回 Skill（available=False），绝不抛异常。"""
    try:
        data = _read_manifest(path)
    except Exception as e:  # noqa: BLE001
        return Skill(id=path.name, name=path.name, path=path, available=False,
                     reason=f"skill.json 读不了：{type(e).__name__}: {e}")

    sid = str(data.get("id") or path.name).strip()
    try:
        order = int(data.get("order") or 100)
    except (TypeError, ValueError):
        order = 100
    skill = Skill(
        id=sid,
        name=str(data.get("name") or sid),
        summary=str(data.get("summary") or ""),
        route_hint=str(data.get("route_hint") or ""),
        triggers=[str(x).strip().lower() for x in (data.get("triggers") or [])
                  if str(x).strip()],
        path=path,
        requires=[str(x) for x in (data.get("requires") or [])],
        module_needs={str(k): str(v) for k, v in (data.get("module_needs") or {}).items()},
        modules=[str(x) for x in (data.get("modules") or [])],
        hint=str(data.get("hint") or ""),
        examples=[str(x) for x in (data.get("examples") or []) if str(x).strip()],
        order=order,
        by_default=_flag(data.get("default", True)),
        hidden=_flag(data.get("hidden", data.get("internal", False))),
        credit=data.get("credit") if isinstance(data.get("credit"), dict) else {},
    )
    if not skill.modules:
        # 老技能不写 modules 时默认用同名模块；但"只有提示词"的技能（比如教学）
        # 连 tools/ 都没有，不该在启动时被当成"模块缺失"。
        if (path / TOOLS_DIR / f"{sid}.py").is_file():
            skill.modules = [sid]
    # 子目录优先：有子文件夹就按子文件夹做子技能，没有再看 json 里声明的子项。
    #
    # **兜底只认 json 里写过的 modules，不认上面刚补齐的那个**。
    # 踩过：教学有 tools/teach.py，于是 modules 被补成 ["teach"]，最后一门课被卸载后
    # 子目录空了，兜底就把"teach"当成一个子项造出来 —— 界面里凭空多出一行删不掉的
    # "teach"，用户以为课还在。模块是"给模型用的工具"，不是"可选的内容块"，
    # 两者别混。
    declared_modules = [str(x) for x in (data.get("modules") or []) if str(x).strip()]
    skill.subskills = _load_subdirs(path) or _parse_subskills(
        data.get("subskills"), declared_modules)
    try:
        prompt_path = path / PROMPT_FILE
        skill.prompt = prompt_path.read_text(encoding="utf-8-sig").strip() if prompt_path.is_file() else ""
    except OSError as e:
        skill.error = f"prompt.md 读不了：{e}"
    skill.need = str(data.get("need") or "")
    return skill


def discover(cfg) -> list[Skill]:
    """扫描技能目录。找不到目录时返回空列表（老版本 exe 旁边没有 skills/ 也能启动）。"""
    root = skills_root(cfg)
    if not root.is_dir():
        return []
    out: list[Skill] = []
    seen: dict[str, Path] = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not (child / MANIFEST).is_file():
            continue
        skill = _mk_skill(child)
        # 两个目录写同一个 id：先出现的保留，后面的标成不可用。
        # 否则注册表/界面/启停列表会出现两条同 id 记录，互相覆盖。
        if skill.id in seen:
            skill.available = False
            skill.reason = f"技能 id「{skill.id}」与 {seen[skill.id].name} 重复"
        else:
            seen[skill.id] = child
        out.append(skill)
    out.sort(key=lambda s: (s.order, s.id))
    return out


def _check_need(skill: Skill, manifest_need: str, cfg) -> tuple[bool, str]:
    if not manifest_need:
        return True, ""
    check = _NEED_CHECKS.get(manifest_need)
    if check is None:
        return True, ""      # 不认识的依赖名不拦，交给工具自己在调用时报错
    return check(cfg)


def parse_specs(items) -> dict[str, set[str] | None]:
    """把 `["teach:cpp+python", "travel"]` 解析成 `{teach: {cpp,python}, travel: None}`。

    None 表示"这个技能的子项全要"。不带冒号的老格式保持兼容（= 全开）。
    写法和 .env 里 SKILLS 的值一致，人读得懂：`teach:cpp` 就是"教学里只要 C++ 那门"。
    """
    out: dict[str, set[str] | None] = {}
    for raw in items or []:
        text = str(raw or "").strip()
        if not text:
            continue
        sid, sep, subs = text.partition(":")
        sid = sid.strip()
        if not sid:
            continue
        if not sep or not subs.strip():
            out[sid] = None
            continue
        picked = {x.strip() for x in subs.replace("+", ",").split(",") if x.strip()}
        if sid in out and out[sid] is None:
            continue                    # 已经全开，再收窄没意义
        out[sid] = (out.get(sid) or set()) | picked
    return out


def format_spec(skill: Skill) -> str:
    """把一个技能的启用状态写回一条 spec。全开就退化成 `travel`（好读，也兼容旧格式）。"""
    ids = [x["id"] for x in (skill.subskills or [])]
    chosen = [i for i in ids if i in (skill.enabled_subs or set())]
    if not ids or len(chosen) == len(ids):
        return skill.id
    if not chosen:
        return ""
    return f"{skill.id}:{'+'.join(chosen)}"


def _pick_subs(skill: Skill, wanted: set[str] | None) -> list[dict]:
    """按用户选的子项挑出实际要用的块，并把子项之间的依赖补齐。

    例：某个子目录的 skill.json 里写 `"requires": ["cpp"]`，用户只勾了它，
    这里会把 cpp 一起带上 —— 否则那段规则引用了不存在的前提，模型会照着瞎编。
    """
    subs = skill.subskills or []
    if not subs:
        return []
    if wanted is None:
        return list(subs)
    ids = {x["id"] for x in subs}
    chosen = {x for x in wanted if x in ids}
    for _ in range(3):                  # 最多展开 3 层，防止互相 require 成环
        extra = {dep for x in subs if x["id"] in chosen
                 for dep in (x.get("requires") or [])
                 if dep in ids and dep not in chosen}
        if not extra:
            break
        chosen |= extra
    return [x for x in subs if x["id"] in chosen]


def resolve_enabled(ids: list[str], skills: list[Skill]) -> tuple[list[str], list[str]]:
    """把"用户勾的"补成"实际能跑的"：依赖自动带上。

    返回 (最终的启用列表, 被自动带上的 id)。顺序按技能定义顺序，方便稳定落盘。
    """
    want = {str(i).strip() for i in ids if str(i).strip()}
    by_id: dict[str, Skill] = {}
    for s in skills:
        by_id.setdefault(s.id, s)
    added: list[str] = []
    # 依赖可能不止一层，最多展开 5 轮，防止 skill.json 里写出环
    for _ in range(5):
        missing: set[str] = set()
        for sid in want:
            for dep in (by_id.get(sid).requires if by_id.get(sid) else []):
                if dep not in want and dep in by_id:
                    missing.add(dep)
        if not missing:
            break
        want |= missing
        added.extend(sorted(missing))
    ordered = [s.id for s in skills if s.id in want]
    return ordered, added


def _import_module(skill_id: str, module: str, path: Path) -> Any:
    """按文件路径加载技能里的工具模块（模块名带技能前缀，避免撞名）。"""
    key = (skill_id, module)
    try:
        st = path.stat()
        stamp = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        stamp = (0, 0)
    with _LOCK:
        if key in _MODULES and _MODULE_STAMP.get(key) == stamp:
            return _MODULES[key]
        name = f"laser_skill_{skill_id}_{module}"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载技能模块：{path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(name, None)
            raise
        _MODULES[key] = mod
        _MODULE_STAMP[key] = stamp
        return mod


def activate(cfg, enabled_specs: list[str] | None = None) -> list[Skill]:
    """发现 → 判断可用性 → 解析依赖 → 加载被启用技能的工具模块。

    `enabled_specs` 为 None 时读配置里的默认值（`SKILLS`）。
    每条 spec 形如 `travel`（全开）或 `teach:cpp+python`（只开其中几块）。

    返回的技能列表已按启用/可用标好，`tools` 里是加载到的工具名，
    `prompt` 里是**父级规则 + 已启用子项的规则**拼好的最终提示词。
    """
    skills = discover(cfg)
    if not skills:
        return []

    if enabled_specs is None:
        stored = set(cfg.skills_enabled)
        if stored == {"_none_"}:
            picked: dict[str, set[str] | None] = {}          # 用户明确全关
        elif stored:
            picked = parse_specs(stored)
        else:
            picked = {s.id: None for s in skills if s.by_default}
    else:
        picked = parse_specs(enabled_specs)

    # 隐藏的核心技能不走 UI 开关：默认配置下强制带上，避免用户保存其它技能时
    # 把 PPT 这类基础能力顺手关掉。显式传入 enabled_specs 的测试/内部调用不强制。
    if enabled_specs is None:
        for s in skills:
            if s.hidden and s.by_default:
                picked.setdefault(s.id, None)

    resolved, _added = resolve_enabled(sorted(picked), skills)
    # 被依赖带上来的技能：调用方没指定子项，按"全开"处理
    picked = {sid: picked.get(sid) for sid in resolved}

    for s in skills:
        s.enabled = s.id in picked
        if not s.enabled:
            continue
        # 重复 id 的第二份在 discover 里已标不可用：绝不能再 import 它的模块，
        # 否则注册表里“第一条技能”实际执行的是第二条目录的代码。
        if not s.available:
            continue
        subs = _pick_subs(s, picked.get(s.id))
        s.enabled_subs = {x["id"] for x in subs}
        ok, why = _check_need(s, s.need, cfg)
        if not ok:
            s.available = False
            s.reason = why
            continue
        # 有子项就按子项对应的模块加载；没有子项（老技能）就走 s.modules
        modules = [x["module"] for x in subs if x.get("module")] or list(s.modules)
        tools_root = ((s.path or Path()) / TOOLS_DIR).resolve()
        clean_modules: list[str] = []
        for mod_name in modules:
            # module 名来自 skill.json，不能带路径分隔符/..：否则可以加载
            # 技能目录外的 Python 文件。
            if not re.fullmatch(r"[a-z0-9_-]+", str(mod_name or "")):
                s.available, s.reason = False, f"模块名不合法：{mod_name!r}"
                break
            path = tools_root / f"{mod_name}.py"
            try:
                inside = path.resolve().parent == tools_root
            except OSError:
                inside = False
            if not inside or not path.is_file():
                s.available, s.reason = False, f"缺工具模块：{path.name}"
                break
            # 这一块依赖的外部程序/目录不在：跳过模块本身，别把工具名
            # 写进 s.tools —— 否则规划器会看到一个永远调不通的工具。
            needs = s.module_needs.get(mod_name)
            if needs and not _check_need(s, needs, cfg)[0]:
                continue
            try:
                mod = _import_module(s.id, mod_name, path)
            except Exception as e:  # noqa: BLE001
                s.available, s.reason = False, f"模块加载失败：{type(e).__name__}: {e}"
                break
            clean_modules.append(mod_name)
            for tool in getattr(mod, "TOOLS", []):
                if tool.name not in s.tools:
                    s.tools.append(tool.name)
        s.active_modules = clean_modules
        # 纯提示词技能（没有任何工具，只给模型灌知识）是合法的 —— 教学类就是这样。
        # 只有"声明了模块却一个工具都没导出来"才算坏。
        if s.available and not s.tools and modules and not s.prompt:
            s.available, s.reason = False, "没有导出任何工具（检查 TOOLS 列表）"
        if s.available and not s.tools and not s.prompt:
            s.available, s.reason = False, "既没有工具也没有 prompt.md，这个技能是空的"

        # 子项被勾选 ≠ 子项可用：模块可能因为缺外部程序（飞鼠/路线）没加载。
        # 这些子项的 prompt 绝不能进规划器，否则模型会照着规则调用没注册的工具。
        loaded_subs: list[dict] = []
        sub_reasons: dict[str, str] = {}
        for x in subs:
            mod = str(x.get("module") or "")
            if mod and mod not in clean_modules:
                needs = s.module_needs.get(mod)
                reason = _check_need(s, needs, cfg)[1] if needs else "工具模块没有加载"
                sub_reasons[x["id"]] = reason
                s.unavailable_subs.add(x["id"])
                continue
            if not mod and s.modules and not clean_modules:
                # 子目录子项没有自己的 module，工具由父技能提供；父模块全没加载时，
                # 它同样不能进提示词。
                sub_reasons[x["id"]] = "父技能的工具模块没有加载"
                s.unavailable_subs.add(x["id"])
                continue
            loaded_subs.append(x)

        # 父级规则 + **实际可用**子项的规则，拼成规划器真正看到的那段
        parts = [s.prompt] if s.prompt else []
        for x in loaded_subs:
            if x.get("prompt"):
                parts.append(f"### {x['name']}\n\n{x['prompt']}")
        if len(parts) > 1:
            s.prompt = "\n\n".join(parts)
        # 子项被裁掉（未勾选或模块不可用）时补一句边界：prompt.md 通常是按
        # "整个技能"写的，比如转换技能的规则里还写着 convert_file，而飞鼠没装时
        # 那个工具根本没注册 —— 不点明的话模型会照着规则去调不存在的工具。
        if subs and len(loaded_subs) < len(s.subskills):
            names = "、".join(x["name"] for x in loaded_subs) or "（无）"
            note = (s.prompt.rstrip()
                    + f"\n\n## 本轮只启用了这些能力\n{names}。同类里的其它能力这次没启用："
                    + "不要调用工具清单以外的工具，也不要用未启用那部分的规则回答。")
            if s.unavailable_subs:
                missing: list[str] = []
                for x in s.subskills:
                    if x["id"] not in s.unavailable_subs:
                        continue
                    reason = sub_reasons.get(x["id"], "")
                    tools = [str(t) for t in (x.get("tools") or []) if str(t).strip()]
                    line = f"- {x['name']}"
                    if reason:
                        line += f"（{reason}）"
                    if tools:
                        line += "：不要调用 " + "、".join(f"`{t}`" for t in tools)
                    else:
                        line += "：它宣传的工具这次没有注册，不要调用"
                    missing.append(line)
                note += "\n\n### 本轮不可用的子项\n" + "\n".join(missing)
            s.prompt = note
    return skills


def normalize(cfg, specs: list[str]) -> tuple[list[str], list[str]]:
    """校验 spec 并补齐依赖，**不落盘**。返回 (最终 spec 列表, 被自动带上的技能 id)。"""
    skills = discover(cfg)
    by_id: dict[str, Skill] = {}
    for s in skills:
        by_id.setdefault(s.id, s)
    picked = parse_specs(specs)
    # 界面看不到隐藏技能，保存时也不会带上它；这里补回去，保证它始终启用。
    for s in by_id.values():
        if s.hidden and s.by_default:
            picked.setdefault(s.id, None)
    unknown = [k for k in picked if k not in by_id]
    if unknown:
        raise SkillError(f"没有这些技能：{', '.join(unknown)}")
    # 子项 id 也校验：写错一个字母会静默不生效，比直接报错更难查
    for sid, subs in picked.items():
        if subs is None:
            continue
        valid = {x["id"] for x in by_id[sid].subskills}
        bad = sorted(x for x in subs if x not in valid)
        if bad:
            raise SkillError(f"「{by_id[sid].name}」下没有这些子项：{', '.join(bad)}")

    req = [sid if subs is None else f"{sid}:{'+'.join(sorted(subs))}"
           for sid, subs in picked.items()]
    activated = activate(cfg, req)
    final = [x for x in (format_spec(s) for s in activated if s.enabled) if x]
    added = [s.id for s in activated if s.enabled and s.id not in picked]
    return final, added


def build_registry(cfg, enabled_ids: list[str] | None = None):
    """基础工具 + 已启用技能的工具，一起装进注册表。

    注册表上也挂一份技能列表：规划器要靠它拼提示词，界面要靠它显示清单。
    """
    from .tools import build_registry as base_registry

    reg = base_registry()
    skills = activate(cfg, enabled_ids)
    for s in skills:
        if not (s.enabled and s.available):
            continue
        for mod_name in (s.active_modules or s.modules):
            needs = s.module_needs.get(mod_name)
            if needs and not _check_need(s, needs, cfg)[0]:
                continue        # 这一块依赖的外部程序不在：跳过它，别拖累同技能的其它模块
            mod = tool_module(s.id, mod_name)
            if mod is None:
                continue
            for tool in getattr(mod, "TOOLS", []):
                reg.register(tool)
    reg.skills = skills

    # 插件贡献的工具接在后面。**先技能后插件**：技能是"给模型的常用能力"，
    # 插件是"程序侧的扩展"，同名的概率很低，但真撞了要让技能优先 ——
    # 技能是本项目自带、有文档的，插件是后装的，出问题更容易定位。
    # （插件装载时已经拒过一次重名，这里再兜一层：register 会覆盖同名的，
    #   所以先查一遍，别让插件悄悄顶掉技能的工具。）
    try:
        from .plugins import HOST as _PLUGINS

        _PLUGINS.load(cfg)          # 幂等：load 过一次就不再扫盘
        for tool in _PLUGINS.tools():
            if tool.name not in reg.names():
                reg.register(tool)
    except Exception as e:  # noqa: BLE001 —— 插件层坏了不能拖垮技能层
        print(f"[插件] 合并工具失败（不影响技能）：{type(e).__name__}: {e}")
    return reg


def skill_list(cfg) -> list[dict]:
    """给界面用的清单：可见技能（含停用与不可用）；隐藏的核心技能不返回。"""
    return [s.public() for s in activate(cfg) if not s.hidden]


# ─────────────────────────────────────────────────────────────
# 卸载 / 回收站
#
# 卸载 = **把目录移进 skills/.trash/，不是 rm -rf**。两个理由：
#   1. 教学技能里的课是 AI 现写的、用户可能已经学了一半，误点一下全没了不可接受；
#   2. 技能目录是外置的，用户也可能手滑删错、或者想换回来对比。
# 回收站本身以 `.` 开头，`discover()` 会跳过它，所以放在 skills/ 里也不会被当成技能。
# ─────────────────────────────────────────────────────────────

TRASH_DIR = ".trash"


def _trash_root(cfg) -> Path:
    return skills_root(cfg) / TRASH_DIR


def _stamp() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _enabled_specs(cfg) -> list[str]:
    """把"当前开着哪些"整理成 spec 列表 —— 卸载后要按它重写 .env。"""
    return [sp for sp in (format_spec(s) for s in activate(cfg)) if sp]


def trash_items(cfg) -> list[dict]:
    """回收站里有什么。按卸载时间倒序（最近删的在最前面，用户多半是想找它）。"""
    root = _trash_root(cfg)
    out: list[dict] = []
    if not root.is_dir():
        return out
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        meta: dict = {}
        try:
            mf = Path(str(child) + ".json")
            if mf.is_file():
                meta = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  meta 坏了不影响还原，靠目录名也能猜
            meta = {}
        out.append({
            "name": child.name,
            "id": str(meta.get("id") or ""),
            "sub": str(meta.get("sub") or ""),
            "title": str(meta.get("title") or meta.get("sub") or meta.get("id") or child.name),
            "removed_at": str(meta.get("removed_at") or ""),
            "bytes": _dir_size(child),
        })
    out.sort(key=lambda x: x["removed_at"], reverse=True)
    return out


def _dir_size(path: Path, cap: int = 4000) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
        cap -= 1
        if cap <= 0:
            break
    return total


def _safe_inside(base: Path, target: Path) -> bool:
    """确认 target 在 base 里面 —— 卸载是删除类操作，路径必须先验一遍。

    技能 id 来自请求体，不能直接拼进文件系统：`../..` 这种会指到程序外面去。
    """
    try:
        base_r = base.resolve()
        target_r = target.resolve()
    except OSError:
        return False
    return target_r != base_r and base_r in target_r.parents


def remove_skill(cfg, sid: str, sub: str = "") -> dict:
    """卸载一个技能（或它下面的某门课/某个子项）。

    - `sub` 为空：整个技能目录移进回收站；
    - `sub` 非空：只移走那一个子目录（比如教学里的一门课）。子项如果是
      `skill.json` 里声明的"工具模块"（没有独立目录），则拒绝 —— 那种东西
      只能靠取消勾选来停用，删不掉。

    返回 {removed, specs, trash}；调用方负责把 specs 写回 .env。
    """
    root = skills_root(cfg)
    skills = {s.id: s for s in discover(cfg)}
    skill = skills.get(str(sid or "").strip())
    if skill is None or skill.path is None:
        raise SkillError(f"没有这个技能：{sid}")
    if skill.hidden and skill.by_default:
        raise SkillError(f"「{skill.name}」是内置核心技能，不能卸载")

    sub = str(sub or "").strip()
    if sub:
        item = next((x for x in (skill.subskills or []) if x["id"] == sub), None)
        if item is None:
            raise SkillError(f"「{skill.name}」下没有这个子项：{sub}")
        target = item.get("path")
        if not target:
            raise SkillError(
                f"「{item['name']}」是 skill.json 里声明的工具模块，没有独立目录，"
                f"不能单独卸载 —— 取消勾选就能停用它"
            )
        target = Path(target)
        title = f"{skill.name} · {item['name']}"
    else:
        target = Path(skill.path)
        title = skill.name

    if not _safe_inside(root, target):
        raise SkillError("拒绝卸载：目标不在技能目录里")
    if not target.is_dir():
        raise SkillError(f"目录不存在：{target}")

    # 先算好卸载后的启用状态，再动文件 —— 反过来会读到"已经不存在的技能"
    keep: list[str] = []
    all_subs = [x["id"] for x in (skill.subskills or [])]
    for sp in _enabled_specs(cfg):
        sk_id, _, subs = sp.partition(":")
        if sk_id != skill.id:
            keep.append(sp)
            continue
        if not sub:
            continue                                  # 整个技能都没了
        # 没有冒号 = 这个技能的子项全开，得按"实际有哪些"一个个算掉
        picked = list(all_subs) if not subs else [x for x in subs.split("+") if x]
        left = [x for x in picked if x != sub]
        if not left:
            continue                                  # 最后一门课没了，技能一起停用
        # 剩下的和原来一样多就不用改写法（保持 `teach` 这种简写）
        keep.append(sp if len(left) == len(picked) else f"{skill.id}:{'+'.join(left)}")

    # 名字冲突就加序号：同一门课反复"卸载→还原→卸载"很常见，
    # 用时间戳兜底再加一层 --2 --3，不会互相覆盖。
    # skill.id 来自 skill.json，可能带 `..\`：回收站目录名必须 slug 化，
    # 否则“卸载”会变成把目录移到 skills 根甚至程序目录之外。
    safe_id = re.sub(r"[^0-9a-zA-Z_-]+", "_", str(skill.id)).strip("_") or "skill"
    safe_sub = re.sub(r"[^0-9a-zA-Z_-]+", "_", str(sub or "")).strip("_")
    stem = f"{safe_id}" + (f"__{safe_sub}" if safe_sub else "") + f"-{_stamp()}"
    _trash_root(cfg).mkdir(parents=True, exist_ok=True)
    dest = _trash_root(cfg) / stem
    if not _safe_inside(_trash_root(cfg), dest):
        raise SkillError(f"回收站路径不合法：{dest}")
    n = 1
    while dest.exists() or Path(str(dest) + ".json").exists():
        n += 1
        dest = _trash_root(cfg) / f"{stem}-{n}"
    try:
        import shutil
        shutil.move(str(target), str(dest))
    except OSError as e:
        raise SkillError(f"移不进回收站（{dest}）：{e}") from e

    # meta 存成**同级 .json**，不放进被移动的目录里 ——
    # 放进去的话，还原后会多出一个 skills/teach/cpp/meta.json 的垃圾文件。
    try:
        Path(str(dest) + ".json").write_text(json.dumps({
            "id": skill.id, "sub": sub, "title": title,
            "removed_at": _stamp(), "from": str(target),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass        # 写不进 meta 也能靠目录名还原

    return {"title": title, "id": skill.id, "sub": sub,
            "from": str(target), "trash": dest.name, "specs": keep}


def restore_skill(cfg, name: str) -> dict:
    """从回收站移回去。目标已存在就拒绝 —— 不覆盖现在正用着的那份。"""
    name = str(name or "").strip()
    if not name or "/" in name or "\\" in name or name.startswith(".") or ".." in name:
        raise SkillError("回收站条目名不合法")
    root = _trash_root(cfg)
    src = root / name
    if not src.is_dir() or not _safe_inside(root, src):
        raise SkillError("回收站里没有这一项（可能已经还原或彻底删除了）")

    meta: dict = {}
    try:
        mf = Path(str(src) + ".json")
        if mf.is_file():
            meta = json.loads(mf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        meta = {}

    base = skills_root(cfg)
    sk_id = str(meta.get("id") or "")
    sub = str(meta.get("sub") or "")
    if sk_id and sub:
        dest = base / sk_id / sub
    elif sk_id:
        dest = base / sk_id
    else:
        # meta 丢了：从条目名反推（`teach__cpp-20261029-194500`）
        import re as _re
        stem = _re.sub(r"-\d{8}-\d{6}(-\d+)?$", "", name)
        sk_id, _, sub = stem.partition("__")
        dest = (base / sk_id / sub) if sub else (base / sk_id)
    if dest.exists():
        raise SkillError(f"「{dest.name}」已经在技能目录里了，回收站这份先留着")
    if not _safe_inside(base, dest):
        raise SkillError("拒绝还原：目标不在技能目录里")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.move(str(src), str(dest))
    except OSError as e:
        raise SkillError(f"还原失败：{e}") from e
    # 移回来之后 meta 就没用了，留着只会在回收站里堆一排孤儿 json
    try:
        Path(str(src) + ".json").unlink(missing_ok=True)
    except OSError:
        pass
    # 还原回来的课默认不开 —— 用户是"找回来看看"，不是让它立刻生效
    return {"id": sk_id, "sub": sub, "path": str(dest),
            "title": str(meta.get("title") or sub or sk_id)}


def purge_trash(cfg, name: str = "") -> int:
    """彻底删除。传空 = 清空整个回收站。

    这一步是**真删**，所以接口层要求带 `confirm=true`；自测里直接调这个函数。
    """
    import shutil
    root = _trash_root(cfg)
    if not root.is_dir():
        return 0
    if not name:
        n = len([p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")])
        shutil.rmtree(root, ignore_errors=True)
        return n
    name = str(name).strip()
    if "/" in name or "\\" in name or name.startswith(".") or ".." in name:
        raise SkillError("回收站条目名不合法")
    target = root / name
    if not target.is_dir() or not _safe_inside(root, target):
        raise SkillError("回收站里没有这一项")
    shutil.rmtree(target, ignore_errors=True)
    try:
        Path(str(target) + ".json").unlink(missing_ok=True)
    except OSError:
        pass
    return 1
