"""路径沙箱：读区只读、写区可写的两级策略，两个区都可以是**多个目录**。

    「读区」 用户的数据（可多个目录）      读 ✔  写 ✘
    「写区」 agent 的产出（可多个目录）    读 ✔  写 ✔
    runs/   运行记录（固定在工作区）       读 ✘  写 ✘

为什么两半都要能指到别处、还要能指好几个：真实使用时数据几乎不在程序目录下 ——
一份在 `D:\\数据`、一份在 OneDrive、还有一份在共享盘。让用户挨个选目录，
比要求他"把文件都复制进 workspace/data"现实得多。但「写只能落在写区」这条不跟着放宽，
用户的原数据才不会被模型改坏。

对模型保持**虚拟路径**，第一个读区是 `data/`，往后是 `data2/`、`data3/`……
写区同理（`output/`、`output2/`）。真实目录叫什么、在哪个盘，提示词里一个字都不出现，
换机器、换盘符不用改提示词。

命名为什么用序号而不是目录名：目录名可能重名、可能是中文长名、可能带空格，
模型一旦拼错就整步失败；序号短、可枚举、不会撞。
"""
from __future__ import annotations

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

READ = "read"
WRITE = "write"

READ_MOUNT = "data"      # 第一个读区的虚拟名
WRITE_MOUNT = "output"   # 第一个写区
RUNS_MOUNT = "runs"      # 系统记录，对助手不可见


class SandboxError(Exception):
    """带错误码的沙箱异常。

    区分「越界」「没权限」「不存在」很重要：越界是模型乱来，
    没权限是策略限制，不存在可能只是路径写错了 —— 三者重规划时该给的建议不同。
    """

    def __init__(self, message: str, code: str = "SANDBOX_VIOLATION"):
        super().__init__(message)
        self.code = code


def _inside(child: Path, parent: Path) -> bool:
    """child 是否在 parent 内（含相等）。

    不能用字符串前缀：`D:\\` 拼上分隔符会变成 `D:\\\\`，盘符根下的任何
    文件都判不进去；`D:\\data` 也会误判 `D:\\data2`。统一 realpath +
    commonpath，跨盘符/坏路径失败关闭。
    """
    def _real(raw) -> str:
        """realpath 失败（并发新建目录/文件时 Windows 偶发）就退回 abspath。

        不能直接 return False：那样会把“路径正在被另一个线程创建”误判成
        越界/只读，表现为并行画 6 张图偶发 2~3 张写不进去。abspath 仍然
        不会跟随 `..` 走出根目录，安全边界由后面的 commonpath 兜住。
        """
        try:
            return os.path.realpath(os.fspath(raw))
        except OSError:
            return os.path.abspath(os.fspath(raw))

    try:
        c = os.path.normcase(_real(child))
        p = os.path.normcase(_real(parent))
        return os.path.commonpath([c, p]) == p
    except (OSError, ValueError, TypeError):
        return False


def _resolve_no_reparse_loop(raw: str) -> Path:
    """resolve() 会跟随 junction/符号链接；循环或损坏的联接要按沙箱错误拒绝。

    直接抛 OSError 会变成 500，模型/远程接口还能从错误文本里看到真实路径；
    这里统一失败关闭。
    """
    try:
        return Path(raw).resolve()
    except (OSError, RuntimeError) as e:
        raise SandboxError(f"路径无法解析（可能是损坏的符号链接/目录联接）：{raw}",
                           code="SANDBOX_VIOLATION") from e


def _as_paths(value) -> list[Path]:
    """允许传单个 Path、字符串，或它们的序列 —— 老代码只传一个目录时不至于崩。"""
    if value is None:
        return []
    if isinstance(value, (str, os.PathLike)):
        value = [value]
    out: list[Path] = []
    for raw in value:
        p = Path(raw).expanduser()
        try:
            p = p.resolve()
        except OSError:
            pass
        if p not in out:
            out.append(p)
    return out


def mount_names(base: str, count: int) -> list[str]:
    """挂载名：第一个用 base，之后 base2、base3……"""
    return [base if i == 0 else f"{base}{i + 1}" for i in range(count)]


def claim_path(folder: Path, name: str, limit: int = 200) -> Path:
    """在 `folder` 里占一个**没被占用**的文件名，并把空文件建出来。

    为什么需要：同一轮里两个步骤可能都用默认文件名（`数据表.xlsx`、`report.html`），
    而 `write_text` / `to_excel` / `doc.save` 都是直接覆盖 —— 前一步的产物会无声消失，
    两步还都返回 `ok=True`（2026-11-23 实测：并行 8 张图只落盘 3 张）。
    占名用 `open(..., "x")`（O_CREAT|O_EXCL），并发下也不会两个线程抢到同一个名字。

    重名规则：`名字.xlsx` → `名字_2.xlsx` → `名字_3.xlsx`……（不改扩展名）。
    返回的 Path 是**已建好的空文件**，调用方直接往里写即可（会覆盖这个空壳）。
    """
    folder = Path(folder)
    safe = Path(str(name or "artifact")).name or "artifact"
    target = folder / safe
    stem, dot, suffix = safe.rpartition(".")
    if not dot:                     # 没有扩展名：直接补 _2，不要凭空造一个点
        stem, suffix = safe, ""

    def _make(p: Path) -> bool:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "x", encoding="utf-8"):
                pass
            return True
        except FileExistsError:
            return False
        except PermissionError:
            # Windows 对“同名目录”返回 PermissionError 而不是 FileExistsError；
            # 目录也算被占用，继续试 _2。真正没权限时（路径不存在）仍要报错。
            if os.path.lexists(str(p)):
                return False
            raise

    if _make(target):
        return target
    for i in range(2, limit + 1):
        cand = folder / (f"{stem}_{i}.{suffix}" if suffix else f"{stem}_{i}")
        if _make(cand):
            return cand
    raise SandboxError(f"{safe} 重名太多次（已试 {limit} 个），换个文件名", code="BAD_ARGS")


class Sandbox:
    def __init__(self, read_dirs, write_dirs, runs_dir: Path | None = None,
                 own_roots=None):
        self.read_roots = _as_paths(read_dirs)
        self.write_roots = _as_paths(write_dirs)
        # 程序自己的目录（源码 / 技能 / 插件 / 文档 / workspace）默认只读开放。
        # 它不占用户读区名额，也不参与“读区写区重叠”的原件保护 —— 否则
        # workspace/output 会被 BASE_DIR 包住，正常写产物都会被当成改原件。
        self.own_roots = _as_paths(own_roots)
        if not self.read_roots or not self.write_roots:
            raise SandboxError("读区和写区都至少要有一个目录", code="BAD_ARGS")

        self.runs_root = (
            Path(runs_dir).expanduser().resolve()
            if runs_dir else (self.write_roots[0].parent / RUNS_MOUNT).resolve()
        )

        # 挂载表：虚拟名 → (真实目录, 读写模式)
        self._mounts: list[dict] = []
        # strict=True：两个列表理论上等长（名字就是按目录个数生成的）。
        # 万一哪天不等长，宁可启动就报错，也别默默少挂一个目录 ——
        # 少挂读区只会表现成"文件明明在却读不到"，查起来要命。
        for name, root in zip(mount_names(READ_MOUNT, len(self.read_roots)),
                              self.read_roots, strict=True):
            self._mounts.append({"name": name, "root": root, "mode": "只读"})
        for name, root in zip(mount_names(WRITE_MOUNT, len(self.write_roots)),
                              self.write_roots, strict=True):
            self._mounts.append({"name": name, "root": root, "mode": "可写"})
        self._by_name = {m["name"]: m for m in self._mounts}
        self._by_name[RUNS_MOUNT] = {"name": RUNS_MOUNT, "root": self.runs_root, "mode": "内部"}
        for name, root in zip(mount_names("program", len(self.own_roots)),
                              self.own_roots, strict=True):
            mount = {"name": name, "root": root, "mode": "只读"}
            self._mounts.append(mount)
            self._by_name[name] = mount

        for d in (*self.read_roots, *self.write_roots, self.runs_root):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

        # 读区与写区**重叠**（相同或互相嵌套）时，"写区可写"就等于"读区可写"，
        # 用户的原文件就暴露在模型的写操作之下。这时由 `begin_run` 打开原件保护：
        # 运行前就存在的文件，改写前先备份到 runs/<run_id>/backup/（或直接拒绝）。
        self.overlap = any(_inside(r, w) or _inside(w, r)
                           for r in self.read_roots for w in self.write_roots)
        self._guard: dict | None = None

    # ---------- 兼容老名字（只返回第一个写区） ----------
    @property
    def write_root(self) -> Path:
        return self.write_roots[0]

    # ---------- 列表 ----------
    def mounts(self) -> list[dict]:
        """给界面与工具看的挂载清单（不含 runs）。"""
        return [{"name": m["name"], "path": str(m["root"]), "mode": m["mode"]}
                for m in self._mounts]

    def mount_name(self, root: Path) -> str:
        for m in self._mounts:
            if m["root"] == root:
                return m["name"]
        return ""

    # ---------- 对外 ----------
    @staticmethod
    def _sensitive_reason(candidate: Path) -> str:
        """命中系统/用户敏感文件时返回原因，否则空串。

        读区/写区是用户手填的，可能一不小心把整个程序目录加进来。`.env`
        里有 Key、`models.json` 有各提供商地址和 Key、`laser.log` 有请求
        细节、`workspace/conversations` 和 `fix_history` 是用户隐私。它们
        一律不对模型和远程 `/api/file` 开放，无论落在哪个挂载点。
        """
        try:
            from .config import (BASE_DIR, CONFIG, ENV_PATH, LOG_PATH,
                                 _private_workspace_roots)

            name = Path(candidate).name.lower()
            parts = {p.lower() for p in Path(candidate).parts}
            # 文件名本身就是凭据/配置：读区指到程序目录、用户自己拷一份
            # 到 data/、或换成 `.env.bak` 都不能放行。
            if name in {".env.example", ".env.sample", ".env.template"}:
                pass
            elif (name == ".env" or name.startswith(".env.")
                    or (name.lstrip(".").startswith("models") and ".json" in name)
                    or name == "sealed.py"
                    or name == "laser.log" or name.startswith("laser.log.")):
                # models.json 的备份/隔离/原子写临时兄弟文件同样含明文 Key：
                # models.json.bad-<时间>、.models.json.<pid>.<tid>.tmp、models.json.old。
                return "系统配置/日志文件不对模型或远程文件接口开放。"
            if parts & {"_backup", "release", "dist", "build", ".plugin-data",
                        "node_modules"}:
                return "备份/构建/插件数据目录不对模型或远程文件接口开放。"
            # 代码仓库里可能有历史密钥；SSH/证书目录同理。即使用户把
            # 整个项目目录加进读区，也不让模型/远程接口顺手读走。
            if parts & {".git", ".hg", ".svn", ".ssh"}:
                return "代码仓库/SSH 配置不对模型或远程文件接口开放。"
            if (name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"))
                    or name == "keystore.properties" or "certs" in parts):
                return "证书/密钥文件不对模型或远程文件接口开放。"
            files = {
                Path(ENV_PATH),
                Path(LOG_PATH),
                Path(getattr(CONFIG, "env_path", ENV_PATH)),
            }
            for base in (Path(ENV_PATH).parent,
                         Path(getattr(CONFIG, "env_path", ENV_PATH)).parent,
                         Path(BASE_DIR),
                         Path(CONFIG.workspace)):
                files.add(base / "models.json")
                files.add(base / "laser.log")
            workspace = Path(CONFIG.workspace)
            # workspace 顶层是程序自己的状态文件，不属于用户数据目录。
            files.update(workspace / n for n in (
                "schedules.json", "schedule_runs.jsonl", "custom_prompt.json",
                "remote-audit.jsonl", "usage.jsonl", "metrics.jsonl",
            ))
            if any(_inside(candidate, p) for p in files):
                return "系统配置/日志文件不对模型或远程文件接口开放。"
            if any(_inside(candidate, p) for p in _private_workspace_roots()):
                return "工作区内部记录不对模型或远程文件接口开放。"
        except Exception:  # noqa: BLE001 —— 校验不了就失败关闭，不能放行
            return "系统敏感路径校验失败，拒绝访问。"
        return ""

    def sensitive_reason(self, path: str | Path) -> str:
        """列目录/搜索用：只判断，不抛异常；命中敏感路径时返回原因。"""
        return self._sensitive_reason(Path(path))

    def is_own(self, path: str | Path) -> bool:
        """是否落在程序自身目录（own_roots）里；删除/覆盖要额外谨慎。"""
        return any(_inside(Path(path), r) for r in self.own_roots)

    def resolve(self, path: str, must_exist: bool = False, mode: str = READ) -> Path:
        candidate = self._to_absolute(path, mode)
        denied = self._sensitive_reason(candidate)
        if denied:
            raise SandboxError(
                denied, code="READ_DENIED" if mode == READ else "WRITE_DENIED")
        # 证书私钥在用户应用数据目录；即使用户把该目录加进读区/写区，
        # 模型和远程文件接口也不能碰。
        try:
            from .security.tls import default_home

            if _inside(candidate, default_home()):
                raise SandboxError(
                    "系统证书目录不对模型/远程文件接口开放。",
                    code="READ_DENIED" if mode == READ else "WRITE_DENIED",
                )
        except SandboxError:
            raise
        except Exception:  # noqa: BLE001
            pass
        # 手动证书/私钥可能在用户自定义目录；同样不能经 /api/file 或模型读走。
        try:
            from .config import CONFIG

            for raw in (getattr(CONFIG, "remote_tls_cert", ""),
                        getattr(CONFIG, "remote_tls_key", "")):
                if raw and _inside(candidate, Path(raw)):
                    raise SandboxError(
                        "TLS 证书/私钥不对模型/远程文件接口开放。",
                        code="READ_DENIED" if mode == READ else "WRITE_DENIED",
                    )
        except SandboxError:
            raise
        except Exception:  # noqa: BLE001
            pass

        if not self._allowed(candidate, mode):
            if mode == WRITE and any(_inside(candidate, r) for r in self.read_roots):
                raise SandboxError(
                    f"写入被拒绝：读区是只读的，不能改用户的原数据（{path}）。"
                    f"请写到 {WRITE_MOUNT}/ 下。",
                    code="WRITE_DENIED",
                )
            if mode == WRITE and _inside(candidate, self.runs_root):
                raise SandboxError(
                    f"写入被拒绝：{RUNS_MOUNT}/ 是系统内部记录，助手不能写（{path}）",
                    code="WRITE_DENIED",
                )
            if mode == READ and _inside(candidate, self.runs_root):
                raise SandboxError(
                    f"读取被拒绝：{RUNS_MOUNT}/ 是系统内部记录，不对助手开放（{path}）",
                    code="READ_DENIED",
                )
            reads = "、".join(m["name"] for m in self._mounts if m["mode"] == "只读")
            writes = "、".join(m["name"] for m in self._mounts if m["mode"] == "可写")
            raise SandboxError(
                f"路径越界：只能访问读区（{reads}/）与写区（{writes}/）：{path}",
                code="SANDBOX_VIOLATION",
            )

        if must_exist and not candidate.exists():
            raise SandboxError(f"路径不存在：{path}", code="NOT_FOUND")
        if mode == WRITE:
            self._protect_original(candidate)
        return candidate

    # ---------- 读区/写区重叠时的原件保护（2026-11-23） ----------
    def begin_run(self, backup_dir, started_ns: int, mode: str = "backup") -> None:
        """开一轮的原件保护。mode：`backup`（默认，先备份再放行）/ `deny` / `allow`。

        只在读区与写区重叠时生效。备份放在 `runs/<run_id>/backup/` 下，
        **不写进产物目录**（否则模型会在 list_dir 里看到一个莫名其妙的 `_backup`）。

        **每次运行各用一个 Sandbox 实例**（`api/runs.py::_run_thread` 里新建）：
        保护状态挂在实例上，两个任务并发时不会互相接管。这里的 guard 是
        实例属性，不是全局状态 —— 改这里时别把它挪到模块级。
        """
        if not self.overlap or str(mode or "").lower() == "allow":
            self._guard = None
            return
        self._guard = {
            "dir": Path(backup_dir),
            "started": int(started_ns),
            "mode": "deny" if str(mode or "").lower() == "deny" else "backup",
            "seen": set(),
            "hits": [],
        }

    def end_run(self) -> list[dict]:
        """收尾：返回这一轮改过的原有文件（`{path, backup, bytes}`），并关掉保护。"""
        hits = list((self._guard or {}).get("hits") or [])
        self._guard = None
        return hits

    @contextmanager
    def unguarded(self):
        """临时关掉原件保护。

        只给「还原备份」用：那件事的目的**就是**覆盖原件，再备份一次既多余、
        还会把这次还原记到正在跑的那一轮的 `modified_originals` 里造成误导。
        窗口只有一次还原循环，期间别的线程也在裸写 —— 这是刻意接受的代价。
        """
        saved, self._guard = self._guard, None
        try:
            yield
        finally:
            self._guard = saved

    def _protect_original(self, target: Path) -> None:
        """写之前过一道：目标是不是"运行前就存在的读区文件"。

        判据用 mtime：本轮新建/改过的文件 mtime >= 开跑时间，不算原件。

        刻意**不留容差**：判据宁可严一点 —— 误判成原件只是多备份一份（backup 模式）
        或被拒一次（deny 模式，用户改回 backup 即可）；反过来把"用户刚改过的原件"
        当成自家产物放过去，就等于没有保护。网络盘 / FAT 的 mtime 精度只有秒级时，
        本轮产物可能被误判成原件，这是已知的、可见的代价。
        """
        guard = self._guard
        if guard is None or not target.exists():
            return
        # 只保护**文件**：目录的"写入"是往里建文件，不该被当成"改写原件"，
        # 更不该对目录做 copy2（会直接抛 IsADirectoryError）。
        try:
            if not target.is_file():
                return
        except OSError:
            return
        if not any(_inside(target, r) for r in self.read_roots):
            return
        try:
            st = target.stat()
        except OSError:
            return
        if st.st_mtime_ns >= int(guard["started"]):
            return                    # 本轮内创建/改过的，不算原件
        rel = self.rel(target)
        if rel in guard["seen"]:
            return
        if guard["mode"] == "deny":
            raise SandboxError(
                f"写入被拒绝：{rel} 是读区里的原有文件。读区与写区重叠时默认保护原件 —— "
                f"请写到 output/ 下的新文件名；确实要改原件，把 SOURCE_WRITE 设成 backup。",
                code="WRITE_DENIED",
            )
        backup = Path(guard["dir"]) / rel.replace(":", "").lstrip("/")
        try:
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
        except OSError as e:
            raise SandboxError(
                f"写入被拒绝：{rel} 是读区里的原有文件，备份失败"
                f"（{type(e).__name__}: {e}），为免覆盖原件这次不写。",
                code="WRITE_DENIED",
            ) from e
        guard["seen"].add(rel)
        guard["hits"].append({"path": rel, "backup": self.rel(backup),
                              "bytes": int(st.st_size)})

    def resolve_write(self, path: str) -> Path:
        """写入用的宽松解析：相对路径一律视为第一个写区下，避免模型把文件甩到别处。

        模型经常直接给 "report.html" 而不是 "output/report.html"，
        这里替它补全，而不是直接拒绝 —— 既安全又不折腾。
        """
        raw = str(path or "").strip().replace("\\", "/")
        if raw in (".", "./"):
            raise SandboxError("写入需要具体文件名", code="BAD_ARGS")
        if Path(raw).is_absolute() or (len(raw) > 1 and raw[1] == ":"):
            return self.resolve(raw, mode=WRITE)
        if ".." in Path(raw).parts:
            raise SandboxError(f"路径包含 '..'，拒绝越界访问：{path}")
        raw = raw.lstrip("./") or "artifact"

        # 已经指明挂载点的不要"帮它搬家"：写 data/x.csv 就该被拒绝，
        # 而不是被悄悄改成 output/data/x.csv —— 那样行为不可解释。
        if raw.split("/", 1)[0] in self._by_name:
            return self.resolve(raw, mode=WRITE)
        return self.resolve(f"{WRITE_MOUNT}/{raw}", mode=WRITE)

    def listable_dir(self, path: str) -> Path:
        """列目录专用：允许列各个挂载点，但把内部目录藏起来。"""
        d = self.resolve(path, mode=READ)
        if _inside(d, self.runs_root):
            raise SandboxError("读取被拒绝：runs/ 是系统内部记录", code="READ_DENIED")
        return d

    def rel(self, path: Path | str) -> str:
        """真实路径 → 虚拟路径（data/… / output2/…），给模型和前端看。"""
        p = Path(path)
        try:
            p = p.resolve()
        except OSError:
            return str(path)
        if _inside(p, self.runs_root):
            try:
                part = p.relative_to(self.runs_root).as_posix()
            except ValueError:
                return str(p)
            return RUNS_MOUNT if part in ("", ".") else f"{RUNS_MOUNT}/{part}"

        # 目录可能互相嵌套（D:\数据 与 D:\数据\2024），所以从最深的那层往外找
        for m in sorted(self._mounts, key=lambda x: len(str(x["root"])), reverse=True):
            if _inside(p, m["root"]):
                try:
                    part = p.relative_to(m["root"]).as_posix()
                except ValueError:
                    continue
                return m["name"] if part in ("", ".") else f"{m['name']}/{part}"
        return str(p)

    def real(self, virtual_path: str) -> Path:
        """虚拟路径 → 真实路径，不要求存在（产物可能刚被删）。"""
        return self.resolve(virtual_path, mode=READ)

    def logical_path(self, path: str, mode: str = READ) -> Path:
        """把虚拟路径映射成“解析前”的真实路径：不跟随符号链接/junction。

        删除/安全检查必须在 resolve **之前**看逻辑路径，否则中间目录是
        junction 时，resolve 会把它换成一个普通文件，事后就查不出来了。
        这里只做挂载点映射和 `..`/UNC 拦截，不做存在性/权限校验。
        """
        raw = str(path or "").strip().replace("\\", "/")
        if not raw:
            raise SandboxError("路径为空", code="BAD_ARGS")
        if raw.startswith("//") or raw.startswith("/?/") or raw.startswith("/./"):
            raise SandboxError(f"不接受 UNC/设备路径：{path}", code="SANDBOX_VIOLATION")
        if raw in (".", "./"):
            return self.write_roots[0] if mode == WRITE else self.read_roots[0]
        if Path(raw).is_absolute() or (len(raw) > 1 and raw[1] == ":"):
            return Path(raw)
        if ".." in Path(raw).parts:
            raise SandboxError(f"路径包含 '..'，拒绝越界访问：{path}")
        head, _, rest = raw.partition("/")
        mount = self._by_name.get(head)
        if mount is not None:
            base = Path(mount["root"])
            return base / rest if rest else base
        base = self.write_roots[0] if mode == WRITE else self.read_roots[0]
        return Path(base) / raw

    def safe_name(self, name: str) -> str:
        keep = "-_.() 0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        cleaned = "".join(ch for ch in name if ch in keep or ord(ch) > 127).strip()
        return cleaned or "artifact"

    # ---------- 内部 ----------
    def _own_readable(self, candidate: Path) -> bool:
        """程序目录只开放白名单子目录；`_backup`/`.venv`/构建目录不因 BASE_DIR 被带进去。"""
        try:
            from .config import BASE_DIR, RESOURCE_DIR

            allowed = {"app", "skills", "docs", "web", "ext", "scripts"}
            guarded = {Path(BASE_DIR).resolve(), Path(RESOURCE_DIR).resolve()}
        except Exception:  # noqa: BLE001
            return True
        for root in self.own_roots:
            if not _inside(candidate, root):
                continue
            root = Path(root).resolve()
            if root in guarded:
                try:
                    rel = candidate.resolve().relative_to(root)
                except (OSError, ValueError):
                    continue
                if rel.parts and rel.parts[0].lower() in allowed:
                    return True
                continue
            return True
        return False

    def _allowed(self, candidate: Path, mode: str) -> bool:
        # runs/ 永远不可写：即使写区被设成了 workspace（包含 runs），
        # 也不能让模型伪造/删除运行记录和原件备份。
        if _inside(candidate, self.runs_root):
            return False
        if mode == WRITE:
            return any(_inside(candidate, r) for r in self.write_roots)
        # 读：两个区 + 程序自己的白名单目录都允许（产物要能读回来二次加工，
        # 程序代码/技能/文档也要能被 AI 查到；备份/虚拟环境不开放）。
        return (any(_inside(candidate, r)
                    for r in (*self.read_roots, *self.write_roots))
                or self._own_readable(candidate))

    def _to_absolute(self, path: str, mode: str = READ) -> Path:
        if path is None or str(path).strip() == "":
            raise SandboxError("路径为空", code="BAD_ARGS")
        raw = str(path).strip().replace("\\", "/")
        # UNC / 设备路径在 resolve() 之前就拒绝：Windows 可能先发起 SMB 认证。
        if raw.startswith("//") or raw.startswith("/?/") or raw.startswith("/./"):
            raise SandboxError(f"不接受 UNC/设备路径：{path}", code="SANDBOX_VIOLATION")

        if raw in (".", "./"):
            return self.write_roots[0] if mode == WRITE else self.read_roots[0]
        if Path(raw).is_absolute() or (len(raw) > 1 and raw[1] == ":"):
            return _resolve_no_reparse_loop(raw)
        # 明确拒绝向上穿越，先于 resolve 拦住，避免软链接绕过
        if ".." in Path(raw).parts:
            raise SandboxError(f"路径包含 '..'，拒绝越界访问：{path}")

        head, _, rest = raw.partition("/")
        mount = self._by_name.get(head)
        if mount is not None:
            base = mount["root"]
            return _resolve_no_reparse_loop(str(base / rest)) if rest else base
        # 没写挂载点的裸路径：读按第一个读区、写按第一个写区，比直接拒绝好用得多
        base = self.write_roots[0] if mode == WRITE else self.read_roots[0]
        return _resolve_no_reparse_loop(str(base / raw))
