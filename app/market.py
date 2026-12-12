"""dsh 插件市场：从网上把别人写好的 dsh 插件装进本程序。

## 数据从哪来

DeepSeek Harness 的社区插件索引是公开的：`awesome-dsh-plugin.com/plugins.json`
（八千多条，每天有新收录）。本程序不自己维护一份索引 —— 自建索引一定会腐烂，
而"插件市场说这个插件不存在"这种错误，用户没法判断是网络问题还是真没有。

这个地址可以用 `PLUGINS_MARKET_URL` 换成镜像。字段按官方目录的格式读：
`name / owner / url / npm / version / install / capabilities`。

## 三种包来源

目录里的 `install` 字段就是 dsh 自己的安装命令，形如：

```
dsh plugin --profile web add @anonyjcy/dsh-j-space          → npm 包
dsh plugin --profile web add github:Asiu-x/dsh-harness2     → GitHub 仓库
dsh plugin --profile web add "https://…/x.tgz"              → 直链
```

三种都能装。剩下那些"克隆仓库跑 install.sh"的条目不是一键的，**明确标成不可装**，
而不是让用户点了才发现装不了。

## 为什么只装本体、不装依赖

dsh 插件的 `peerDependencies` 普遍写着 `@deepseek-ai/dsh`（整个 dsh 本体）。
`npm install` 会把它拉下来 —— 几百 MB，而且要连 dsh 的运行时才有意义。
所以这里**只解包插件自己的文件**，再给它生成一层 `node_modules/@deepseek-ai/*` 的桩模块：
`import` 得到的是"调用返回桩、访问属性还是桩"的对象，不会一 `import` 就报模块找不到。

桩让插件**能加载**，不等于**能干活** —— 用到桩的时候会记一笔，界面上显示
"这个插件依赖 dsh 的 N 项能力（本程序里没有）"。诚实地标出来，比装完一片安静好。

## 装进来的是别人的代码

和本地插件同一条规矩：**装 = 信任**。它跑在本程序的 Node 宿主里，有本机权限。
解包这一层做了该做的（路径穿越、软链接、体积上限），但这挡的是"打包时的恶意路径"，
挡不住"作者本来就写了坏代码"。界面上要把这句话说给用户。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

CATALOG_URL = "https://awesome-dsh-plugin.com/plugins.json"
UA = "LAser/1.0 (+https://github.com/) plugin-market"

# 一个插件包能有多大：正常 dsh 插件 100 KB～5 MB，80 MB 已经是很离谱的仓库了。
MAX_PACKAGE_BYTES = 80 * 1024 * 1024
# 解包后的上限。压缩比很夸张的包（比如塞了模型权重）在这里就该被挡住。
MAX_EXTRACT_BYTES = 400 * 1024 * 1024
MAX_MEMBERS = 20000
# 解包时跳过的目录。GitHub 仓库常把 .git（几十兆）和 node_modules 一起打进来，
# 这些对"跑插件"没有用；npm 包本来就靠 files 字段把它们排除在外了。
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv"}
# 目录条目只用来搜索，10 MB 是现在的大小；给一倍余量。
MAX_CATALOG_BYTES = 32 * 1024 * 1024

# 目录内存缓存多久。磁盘缓存不设过期 —— 启动时先读它，保证离线也能看到上次的列表，
# 界面上会标明"这是几号的目录"，用户知道自己在看什么。
CATALOG_TTL = 600.0


class MarketError(RuntimeError):
    """市场操作失败。message 直接给用户看，所以要说人话。"""


@dataclass
class Source:
    """一个可下载的包来源。"""

    kind: str                 # npm / github / tgz
    ref: str                  # 包名 / owner/repo[#sub] / URL
    version: str = ""
    subdir: str = ""


# ── 目录 ────────────────────────────────────────────────────────
_catalog_cache: dict = {}
_catalog_at: float = 0.0
# 拉目录的锁：这个接口是同步的，FastAPI 会把它丢进线程池并发执行。
# 两个窗口同时点"搜索"就会各自下载一遍十兆 —— 加锁之后第二个直接复用结果。
_catalog_lock = threading.Lock()


def _cache_file(cfg) -> Path:
    return Path(getattr(cfg, "workspace", Path("workspace"))) / "cache" / "dsh_catalog.json"


def catalog_url(cfg) -> str:
    return str(getattr(cfg, "plugins_market_url", "") or CATALOG_URL).strip() or CATALOG_URL


def catalog(cfg, force: bool = False) -> dict:
    """拿插件目录。先内存、再磁盘、最后网络。

    顺序是有讲究的：内存最快；磁盘让"断网也能看见上次的列表"；网络才是真相。
    每次联网都会重新校验更新时间，所以不会出现"看到一个星期前的目录还以为是现在的"。
    """
    # 只读这两个全局量（真正赋值在 _catalog_locked 里），不需要 global
    if _catalog_cache and not force and (time.monotonic() - _catalog_at) < CATALOG_TTL:
        return _catalog_cache

    with _catalog_lock:
        # 拿到锁再判一次：等锁的那段时间里，可能已经有别的线程把目录拉回来了
        if _catalog_cache and not force and (time.monotonic() - _catalog_at) < CATALOG_TTL:
            return _catalog_cache
        return _catalog_locked(cfg, force)


def _catalog_locked(cfg, force: bool) -> dict:
    global _catalog_cache, _catalog_at

    cached = _read_cached_catalog(cfg)
    if cached and not force:
        _catalog_cache = cached
        _catalog_at = time.monotonic()
        return cached

    try:
        raw = _http_bytes(catalog_url(cfg), timeout=60, max_bytes=MAX_CATALOG_BYTES)
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
            raise MarketError("插件目录的格式不认识（不是 plugins 数组），可能镜像地址填错了")
        _write_cached_catalog(cfg, data)
        _catalog_cache = data
        _catalog_at = time.monotonic()
        return data
    except MarketError:
        raise
    except Exception as e:  # noqa: BLE001 —— 断网/超时/证书，统一变成人话
        if cached:
            # 有旧目录就先用着：搜到的东西至少是"曾经存在"的，比空白页强。
            # 但要把失败原因带出去，界面才能标"离线，显示的是缓存"。
            _catalog_cache = cached
            _catalog_at = time.monotonic()
            cached = dict(cached)
            cached["_stale_error"] = _human_net_error(e)
            return cached
        raise MarketError(_human_net_error(e)) from e


def _read_cached_catalog(cfg) -> dict | None:
    path = _cache_file(cfg)
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) and isinstance(data.get("plugins"), list) else None
    except (OSError, ValueError):
        return None


def _write_cached_catalog(cfg, data: dict) -> None:
    path = _cache_file(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        from .atomic import atomic_write_json
        atomic_write_json(path, data, indent=0)          # 原子替换：写一半断电不会留下半个 JSON
    except OSError:
        pass                        # 缓存写不了不影响这次使用


# ── 搜索 ────────────────────────────────────────────────────────
def _entry_spec(entry: dict) -> str:
    """从目录条目里抠出可下载的 spec。抠不出来就是"这个条目不能一键装"。"""
    npm = str(entry.get("npm") or "").strip()
    if npm:
        ver = str(entry.get("version") or "").strip()
        return f"{npm}@{ver}" if ver else npm

    cmd = str(entry.get("install") or "")
    spec = _parse_install_cmd(cmd)
    if spec:
        return spec
    tarball = str(entry.get("tarball") or "").strip()
    return tarball


def _parse_install_cmd(cmd: str) -> str:
    """`dsh plugin --profile web add <spec>` → `<spec>`。

    只认这一种形状。别的形状（比如 `git clone && bash install.sh`）说明这个插件
    不是"装一个包"，硬猜会装出个半成品 —— 那种就明确告诉用户去按作者说明装。
    """
    text = str(cmd or "").strip()
    if not text:
        return ""
    m = re.search(r"\badd\s+(.+)$", text)
    if not m:
        return ""
    token = m.group(1).strip().strip('"').strip("'")
    if not token or token.startswith("-"):
        return ""
    return token


def _installable(spec: str) -> bool:
    if not spec:
        return False
    return bool(spec.startswith(("github:", "http://", "https://"))) or bool(
        re.match(r"^(?:@[\w.-]+/)?[\w.-]+(?:@[\w.^~<>=-]+)?$", spec))


def check_updates(cfg, plugins, refresh: bool = False) -> dict:
    """Compare installed dsh plugins against the cached market catalog.

    This is detection only. Auto-update stays opt-in: replacing a running
    plugin directory without a user-visible confirmation is too risky.
    """
    data = catalog(cfg, force=bool(refresh))
    entries = data.get("plugins") or []
    by_npm = {str(e.get("npm") or "").strip(): e for e in entries
              if str(e.get("npm") or "").strip()}
    by_name = {str(e.get("name") or "").strip(): e for e in entries
               if str(e.get("name") or "").strip()}
    out = []
    for p in plugins:
        if getattr(p, "kind", "") != "dsh" or not getattr(p, "version", ""):
            continue
        src = getattr(p, "source", {}) or {}
        ref = str(src.get("ref") or "").strip()
        entry = by_npm.get(ref) or by_name.get(ref) or by_name.get(p.name)
        if not entry:
            continue
        latest = str(entry.get("version") or "").strip()
        if latest and latest != str(p.version).strip():
            out.append({
                "id": p.id,
                "name": p.name,
                "installed": p.version,
                "latest": latest,
                "npm": str(entry.get("npm") or ""),
                "url": str(entry.get("url") or ""),
                "deprecated": bool(entry.get("deprecated")),
            })
    return {
        "items": out,
        "checked": sum(1 for p in plugins if getattr(p, "kind", "") == "dsh"),
        "catalog_updated": str(data.get("updated") or ""),
        "cached": bool(data.get("_stale_error")),
        "error": str(data.get("_stale_error") or ""),
    }


def search(cfg, query: str = "", limit: int = 30, category: str = "",
           refresh: bool = False) -> dict:
    """在本地过滤目录。

    为什么不在服务端搜：目录就是个静态 JSON，拉下来之后过滤一次是微秒级；
    而"每敲一个字就请求一次网络"既慢又容易被限流。
    """
    data = catalog(cfg, force=refresh)
    plugins = [p for p in data.get("plugins") or [] if isinstance(p, dict)]

    q = str(query or "").strip().lower()
    cat = str(category or "").strip().lower()
    if cat:
        plugins = [p for p in plugins if cat in _categories(p)]

    if q:
        terms = [t for t in re.split(r"\s+", q) if t]

        def hit(p: dict) -> bool:
            desc = p.get("description") if isinstance(p.get("description"), dict) else {}
            blob = " ".join([
                str(p.get("name") or ""), str(p.get("owner") or ""),
                str(p.get("npm") or ""), " ".join(_categories(p)),
                str(desc.get("zh") or ""), str(desc.get("en") or ""),
            ]).lower()
            return all(t in blob for t in terms)

        plugins = [p for p in plugins if hit(p)]

    # 装得上、用的人多的排前面。"星多但装不了"的条目放在后面看，不占第一屏。
    plugins.sort(key=lambda p: (
        0 if _installable(_entry_spec(p)) else 1,
        -(int(p.get("downloads") or 0)),
        -(int(p.get("stars") or 0)),
        str(p.get("name") or ""),
    ))

    limit = max(1, min(int(limit or 30), 100))
    items = [_public_entry(p) for p in plugins[:limit]]
    return {
        "updated": str(data.get("updated") or ""),
        "total": len(data.get("plugins") or []),
        "matched": len(plugins),
        "items": items,
        "cached": bool(data.get("_stale_error")),
        "error": str(data.get("_stale_error") or ""),
        "source": catalog_url(cfg),
    }


def _categories(entry: dict) -> list[str]:
    raw = entry.get("category")
    values = raw if isinstance(raw, list) else [raw]
    return [str(v) for v in values if isinstance(v, str) and v]


def _public_entry(entry: dict) -> dict:
    desc = entry.get("description") if isinstance(entry.get("description"), dict) else {}
    spec = _entry_spec(entry)
    return {
        "name": str(entry.get("name") or ""),
        "owner": str(entry.get("owner") or ""),
        "url": str(entry.get("url") or ""),
        "page": str(entry.get("page") or entry.get("url") or ""),
        "desc_zh": str(desc.get("zh") or ""),
        "desc_en": str(desc.get("en") or ""),
        "npm": str(entry.get("npm") or ""),
        "version": str(entry.get("version") or ""),
        "stars": int(entry.get("stars") or 0),
        "downloads": int(entry.get("downloads") or 0),
        "category": _categories(entry),
        # 能力披露是目录侧静态扫描的结果，说"会碰哪些东西"（shell / network / fs-write…）。
        # 它是**告知**不是判决 —— 原样转给用户，别自己加褒贬。
        "capabilities": [str(c) for c in (entry.get("capabilities") or []) if isinstance(c, str)],
        "red_lines": [str(c) for c in (entry.get("capabilityRedLines") or []) if isinstance(c, str)],
        "deprecated": bool(entry.get("deprecated")),
        "spec": spec,
        "installable": _installable(spec),
    }


# ── 安装 ────────────────────────────────────────────────────────
def install(cfg, *, spec: str = "", name: str = "", version: str = "") -> dict:
    """下载一个插件并装进 plugins/。返回装完的状态（给界面直接显示）。

    `name` 传目录里的条目名时，会去目录里查它的 npm 包 / 仓库地址 ——
    这样前端只需要传"用户点了哪个"，不用自己拼 spec。
    """
    entry: dict = {}
    if name:
        entry = _find_entry(cfg, name)
        if entry is None:
            raise MarketError(f"目录里没有叫 {name} 的插件（可能是目录更新了，刷新一下）")
        spec = spec or _entry_spec(entry)
        version = version or str(entry.get("version") or "")

    if not spec:
        raise MarketError("没给要装的东西（包名 / github:owner/repo / tgz 链接）")

    source = parse_source(spec, version or "")
    root = _plugins_root(cfg)
    root.mkdir(parents=True, exist_ok=True)

    tmp = root / ".tmp" / f"dl-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    # 装到一半失败时会留下一个没有 plugin.json 的半成品目录：
    # 扫描器看不见它（插件必须有清单），但**id 被占住了** —— 下次装同一个插件
    # 会变成 `xxx-2`，用户看着列表里两个"同名"插件，不知道哪个是活的。
    # 所以失败时把自己刚挪出去的那份清掉。
    dest: Path | None = None
    done = False
    try:
        archive = _download(source, tmp, cfg)
        unpacked = tmp / "x"
        unpacked.mkdir()
        _safe_extract(archive, unpacked)
        pkg_dir = _find_package_root(unpacked, source)
        pkg = _read_package_json(pkg_dir)
        entry_file = _ensure_looks_like_plugin(pkg, pkg_dir)

        pid = _unique_id(root, _plugin_id(pkg, source, pkg_dir))
        dest = root / pid
        shutil.move(str(pkg_dir), str(dest))

        # 先真装第三方依赖，再写 @deepseek-ai 桩。
        # **顺序不能反**：`npm install` 会清掉 node_modules 里"不在依赖树里"的包，
        # 桩要是先写，就会被它删掉（然后插件报 Cannot find package '@deepseek-ai/…'）。
        deps = install_deps(dest, cfg, pkg)
        stubs = _write_stubs(dest)
        manifest = _manifest(pid, pkg, dest, entry_file, source, entry)
        (dest / "plugin.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        result = {
            "ok": True,
            "id": pid,
            "path": str(dest),
            "manifest": manifest,
            "stubs": stubs,
            "deps": deps,
            "source": {"kind": source.kind, "ref": source.ref, "version": source.version},
        }
        result.update(_reload(cfg, pid))
        done = True
        return result
    except MarketError:
        raise
    except Exception as e:  # noqa: BLE001 —— 安装链路上任何一步崩了都要给出可读原因
        raise MarketError(f"安装失败：{type(e).__name__}: {e}") from e
    finally:
        if not done and dest is not None:
            shutil.rmtree(dest, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


def parse_source(spec: str, version: str = "") -> Source:
    """把各种写法的 spec 归一成"从哪下"。

    支持：`pkg`、`@scope/pkg`、`pkg@1.2.3`、`github:owner/repo#sub`、`https://…tgz`。
    """
    text = str(spec or "").strip().strip('"').strip("'")
    if not text:
        raise MarketError("空的包名")

    if text.startswith(("http://", "https://")):
        if not text.lower().startswith("https://"):
            # 明文 HTTP 的包来源拒绝：下载完会被当代码执行，中间人改一个字节就够了。
            raise MarketError("只接受 https 的下载地址（http 会被中间人替换成任意代码）")
        return Source(kind="tgz", ref=text, version=version)

    if text.startswith("github:"):
        ref = text[len("github:"):].strip()
        if not ref:
            raise MarketError("github: 后面没写仓库")
        repo, _, sub = ref.partition("#")
        sub = sub.strip()
        if sub:
            p = Path(sub)
            if (p.is_absolute() or sub.startswith(("/", "\\"))
                    or ".." in p.parts or re.match(r"^[A-Za-z]:", sub)):
                raise MarketError("子目录必须是仓库内的相对路径（不能是绝对路径、盘符或包含 ..）")
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise MarketError(f"GitHub 仓库写法不对：{repo}（要 owner/repo）")
        return Source(kind="github", ref=repo, subdir=sub, version=version)

    # npm 包（可能带 @version）。注意 scope 包前面的 @ 不是版本分隔符：
    # `@scope/pkg@1.2.3` 要从第二个 @ 处切。
    pkg, ver = _split_npm_spec(text)
    return Source(kind="npm", ref=pkg, version=version or ver)


def _split_npm_spec(text: str) -> tuple[str, str]:
    if text.startswith("@"):
        at = text.find("@", 1)
        if at > 0:
            return text[:at], text[at + 1:]
        return text, ""
    if "@" in text:
        pkg, ver = text.rsplit("@", 1)
        return pkg, ver
    return text, ""


def _find_entry(cfg, name: str) -> dict | None:
    data = catalog(cfg)
    target = str(name).strip().lower()
    for p in data.get("plugins") or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("name") or "").lower() == target:
            return p
    # 名字对不上就退回 npm 包名匹配（用户可能贴的是包名）
    for p in data.get("plugins") or []:
        if isinstance(p, dict) and str(p.get("npm") or "").lower() == target:
            return p
    return None


def _download(source: Source, tmp: Path, cfg) -> Path:
    timeout = float(getattr(cfg, "plugin_install_timeout", 180.0) or 180.0)
    dest = tmp / "pkg.tar.gz"

    if source.kind == "npm":
        # 只取**单个版本**的清单，不取整包元数据：
        # `/pkg` 返回的是所有版本（billion-context 有两百多个版本，十几兆），
        # 而 `/pkg/latest` 只有几 KB。这一步踩过 —— 拉全量会在 4 MB 处被截断，
        # 报出来是"下载内容超过 4 MB"，看着像包太大，其实是清单太大。
        version = source.version or "latest"
        meta_url = (f"https://registry.npmjs.org/{urllib.parse.quote(source.ref, safe='@')}"
                    f"/{urllib.parse.quote(version, safe='')}")
        meta = json.loads(_http_bytes(meta_url, timeout=min(timeout, 60),
                                      max_bytes=8 * 1024 * 1024).decode("utf-8"))
        tarball = str(((meta or {}).get("dist") or {}).get("tarball") or "")
        resolved = str((meta or {}).get("version") or "")
        if not tarball.startswith("https://"):
            raise MarketError(f"{source.ref}@{version} 没有可用的下载地址")
        source.version = resolved or version
        _http_to_file(tarball, dest, timeout=timeout)
        return dest

    if source.kind == "github":
        # codeload 直接吃 HEAD，不用先问 GitHub API（那是 60 次/小时的限额）。
        url = f"https://codeload.github.com/{source.ref}/tar.gz/HEAD"
        _http_to_file(url, dest, timeout=timeout)
        return dest

    _http_to_file(source.ref, dest, timeout=timeout)
    return dest


def _check_download_url(url: str) -> None:
    """插件下载只允许 https + 全部解析到公网地址，防止 SSRF 到回环/内网。"""
    import ipaddress
    import socket

    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme != "https" or not parsed.hostname:
        raise MarketError("插件下载地址必须是 https:// 公网地址")
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as e:
        raise MarketError(f"插件下载地址解析失败：{parsed.hostname}") from e
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if not ip.is_global:
            raise MarketError(f"插件下载地址解析到内网/保留地址 {ip}，已拒绝")


def _open_download(req: urllib.request.Request, timeout: float):
    class _Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _check_download_url(newurl)      # 每一跳都重新校验
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    _check_download_url(req.full_url)
    return urllib.request.build_opener(_Redirect).open(req, timeout=timeout)


def _http_bytes(url: str, timeout: float = 30.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with _open_download(req, timeout) as r:
            data = r.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        raise MarketError(_http_reason(e, url)) from e
    except MarketError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MarketError(_human_net_error(e)) from e
    if len(data) > max_bytes:
        raise MarketError(f"下载内容超过 {max_bytes // 1024 // 1024} MB，已中止")
    return data


def _http_to_file(url: str, dest: Path, timeout: float = 180.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    written = 0
    try:
        with _open_download(req, timeout) as r, dest.open("wb") as f:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_PACKAGE_BYTES:
                    raise MarketError(
                        f"包超过 {MAX_PACKAGE_BYTES // 1024 // 1024} MB，不像是插件，已中止")
                f.write(chunk)
    except MarketError:
        raise
    except urllib.error.HTTPError as e:
        raise MarketError(_http_reason(e, url)) from e
    except Exception as e:  # noqa: BLE001
        raise MarketError(_human_net_error(e)) from e
    if written == 0:
        raise MarketError("下载下来是空文件")


def _http_reason(err: urllib.error.HTTPError, url: str) -> str:
    host = urllib.parse.urlparse(url).netloc or url
    if err.code == 404:
        return f"{host} 上没有这个包（404）—— 可能已被作者删除或改名"
    if err.code in (401, 403):
        return f"{host} 拒绝了请求（{err.code}），可能需要登录或该地区不可用"
    return f"{host} 返回 HTTP {err.code}"


def _human_net_error(err: Exception) -> str:
    text = str(getattr(err, "reason", err))
    low = text.lower()
    if "timed out" in low or "timeout" in low:
        return "连接超时（网络不通，或插件市场被拦截）"
    if "getaddrinfo" in low or "name or service not known" in low:
        return "域名解析失败（检查 DNS 或代理）"
    if "certificate" in low or "ssl" in low:
        return "证书校验失败（可能有代理在中间解密）"
    return f"网络不可达：{text}"


def _safe_extract(archive: Path, dest: Path) -> None:
    """解 tar.gz，并挡住"解到目录外面"和"软链接指到别处"。

    这两类是压缩包最常见的攻击面：一个 `../../.ssh/authorized_keys` 的成员名
    就能把文件写到插件目录外面去；一个指向 C:\\Windows 的软链接能让后续写入落到系统目录。
    Python 3.12+ 的 `filter="data"` 已经处理这些，这里再自己校验一遍 ——
    因为本程序要能在老版本 Python 上跑，而且"两层检查"在安全上不算冗余。
    """
    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            members = tar.getmembers()
            if len(members) > MAX_MEMBERS:
                raise MarketError(f"包里有 {len(members)} 个文件，超过上限（{MAX_MEMBERS}）")
            total = 0
            keep: list[tarfile.TarInfo] = []
            for m in members:
                name = m.name.replace("\\", "/")
                if (name.startswith("/") or ".." in Path(name).parts
                        or re.match(r"^[a-zA-Z]:", name)):
                    raise MarketError(f"包里有可疑路径：{m.name}")
                if m.issym() or m.islnk():
                    raise MarketError(f"包里有软链接：{m.name}（不允许，跳过这个包）")
                if not (m.isfile() or m.isdir()):
                    continue
                if any(part in SKIP_DIRS for part in Path(name).parts):
                    continue
                total += max(0, m.size)
                if total > MAX_EXTRACT_BYTES:
                    raise MarketError(
                        f"解包后超过 {MAX_EXTRACT_BYTES // 1024 // 1024} MB，已中止")
                keep.append(m)
            # 逐个成员解，不 extractall：跳过 .git/node_modules 这类目录得在**写入前**决定，
            # 先解开再删既慢又会短暂占满磁盘。
            for m in keep:
                try:
                    tar.extract(m, dest, filter="data")
                except TypeError:      # Python < 3.12 没有 filter 参数
                    tar.extract(m, dest)
    except tarfile.TarError as e:
        raise MarketError(f"下载到的不是 tar.gz 包：{e}") from e


def _find_package_root(unpacked: Path, source: Source) -> Path:
    """找到真正含 package.json 的那一层。

    npm 包解开是 `package/`；GitHub 仓库是 `<repo>-<sha>/`；monorepo 还要再下一层。
    找错这一层，装进去的就是一个没有 package.json 的目录 —— 加载时才报错，很难查。
    """
    top = [p for p in unpacked.iterdir() if p.is_dir()]
    base = top[0] if len(top) == 1 else unpacked

    if source.subdir:
        candidate = (base / source.subdir).resolve()
        try:
            candidate.relative_to(unpacked.resolve())
        except ValueError:
            raise MarketError("仓库子目录越界") from None
        if candidate.is_dir():
            base = candidate
        else:
            raise MarketError(f"仓库里没有 {source.subdir} 这个子目录")

    if (base / "package.json").is_file():
        return base

    # monorepo：在两层以内找唯一的 package.json
    hits = [p.parent for p in base.glob("*/package.json")]
    hits += [p.parent for p in base.glob("*/*/package.json")]
    hits = [h for h in hits if h.is_dir()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        names = "、".join(sorted(h.name for h in hits[:5]))
        raise MarketError(f"这个仓库里有多个包（{names}…），得指定子目录")
    raise MarketError("包里没有 package.json，不像是插件")


def _read_package_json(pkg_dir: Path) -> dict:
    try:
        data = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise MarketError(f"package.json 读不了：{e}") from e
    if not isinstance(data, dict):
        raise MarketError("package.json 不是对象")
    return data


def _entry_file(pkg: dict, pkg_dir: Path) -> str:
    """推导入口文件（相对路径）。

    顺序和 Node 自己一致：`exports["."]` → `main` → `index.js`。
    少走一步就会出现"Node 能 import、我们的宿主找不到文件"这种事。
    """
    ex = pkg.get("exports")
    cand = ""
    if isinstance(ex, str):
        cand = ex
    elif isinstance(ex, dict):
        dot = ex.get(".")
        if isinstance(dot, str):
            cand = dot
        elif isinstance(dot, dict):
            cand = str(dot.get("import") or dot.get("default") or dot.get("require") or "")
    if not cand:
        cand = str(pkg.get("main") or "")
    for name in (cand, "index.js", "index.mjs", "index.cjs"):
        rel = str(name or "").strip()
        rel = rel[2:] if rel.startswith("./") else rel.lstrip("/")
        if not rel:
            continue
        # 入口必须是包内文件：`../`、盘符、UNC 都不能逃出 pkg_dir。
        # 这里不是“防自己”，而是防恶意 package.json 把入口指到包外。
        if ".." in Path(rel).parts:
            continue
        try:
            resolved = (pkg_dir / rel).resolve()
            resolved.relative_to(pkg_dir.resolve())
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            return rel
    raise MarketError("找不到入口文件（package.json 的 main/exports 都指向不存在的文件）")


def _ensure_looks_like_plugin(pkg: dict, pkg_dir: Path) -> str:
    """这包到底是不是"能 apply 的插件"。是就返回入口文件（相对路径）。

    为什么校验：市场目录里混着 preset、CLI、主题包。装一个 preset 进来，
    它没有 apply，只会让插件列表多一条"加载失败" —— 那是噪音，不是功能。
    """
    entry = _entry_file(pkg, pkg_dir)
    try:
        text = (pkg_dir / entry).read_text(encoding="utf-8", errors="replace")[:200_000]
    except OSError as e:
        raise MarketError(f"入口文件读不了：{e}") from e
    if "apply" not in text and "ctx." not in text:
        raise MarketError(
            f"{entry} 里没有 apply/ctx 的痕迹，这个包不是 cordis 插件（可能是 preset 或工具库）")
    return entry


def _plugin_id(pkg: dict, source: Source, pkg_dir: Path) -> str:
    raw = str(pkg.get("name") or "").strip()
    if not raw:
        raw = source.ref if source.kind != "tgz" else pkg_dir.name
    # `@scope/pkg` → `scope-pkg`：目录名不能带 /，而 @ 在命令行里要转义
    text = raw.replace("@", "").replace("/", "-").replace("\\", "-")
    text = re.sub(r"[^0-9a-zA-Z._-]+", "-", text).strip("-._").lower()
    return (text or "dsh-plugin")[:64]


def _unique_id(root: Path, pid: str) -> str:
    if not (root / pid).exists():
        return pid
    # 同名但内容不同（比如换了来源）→ 加序号，不覆盖用户已经装的那份。
    for n in range(2, 100):
        cand = f"{pid}-{n}"
        if not (root / cand).exists():
            return cand
    raise MarketError(f"目录里 {pid} 及它的序号版本都占满了，先清一下")


def _manifest(pid: str, pkg: dict, pkg_dir: Path, entry_file: str,
              source: Source, entry: dict) -> dict:
    """把 npm 的 package.json 翻译成我们的 plugin.json。

    为什么要翻译而不是让加载器直接读 package.json：两边的"入口"含义不同 ——
    dsh 靠它自己的 bundle 加载器（按**包名**解析，要装进 profile 的 node_modules），
    我们是按**文件路径**加载。直接读 package.json 的话，本程序的插件扫描逻辑就得
    为 dsh 插件开一个特例，加载失败时也分不清是"没入口"还是"入口在这但解析不了"。
    """
    contributes: dict = {"events": []}
    try:
        text = (pkg_dir / entry_file).read_text(encoding="utf-8", errors="replace")[:200_000]
    except OSError:
        text = ""
    if "registerTool" in text:
        contributes["tools"] = True
    for name in ("run_started", "plan", "step_start", "step_end", "run_finished", "notice_err"):
        if f'"{name}"' in text or f"'{name}'" in text:
            contributes["events"].append(name)

    desc = entry.get("description") if isinstance(entry.get("description"), dict) else {}
    return {
        "id": pid,
        "name": str(entry.get("name") or pkg.get("name") or pid),
        "version": str(pkg.get("version") or source.version or ""),
        "kind": "dsh",
        "entry": entry_file,
        "default": True,
        "description": str(desc.get("zh") or desc.get("en") or pkg.get("description") or ""),
        "source": {"kind": source.kind, "ref": source.ref,
                   "subdir": source.subdir,
                   "version": source.version, "url": str(entry.get("url") or "")},
        "credit": {
            "name": str(pkg.get("name") or ""),
            "author": str(entry.get("owner") or pkg.get("author") or ""),
            "license": str(pkg.get("license") or ""),
            "repo": str(entry.get("url") or ""),
            "note": "来自 dsh 插件市场；装它等于信任作者的代码",
        },
        "contributes": contributes,
    }


# ── 依赖桩 ──────────────────────────────────────────────────────
# 打包器输出的代码里 `from` 和引号之间**往往没有空格**：
#   `import i from"@deepseek-ai/schemastery";`
# 所以这里必须是 `\s*` 而不是 `\s+`。早先写成 `\s+` 的后果很隐蔽 ——
# 带花括号的 `import{a,b}from"x"` 由 _NAMED_RE 兜住还能扫到，
# 而**默认导入**（`import i from"x"`）整条被漏掉，于是那个包没有桩，
# 插件报 `Cannot find package '@deepseek-ai/schemastery'`
# —— 而源码里明明写着它（2026-11-01 实测 dsh-context）。
_FROM_RE = re.compile(r"""(?:import|export)[^'"`;]*?from\s*["']([^"']+)["']""")
# 副作用导入：`import "x"`（没有 from）
_SIDE_RE = re.compile(r"""(?:^|[;\s])import\s*["']([^"']+)["']""", re.MULTILINE)
_NAMED_RE = re.compile(r"""(?:import|export)\s*\{([^}]*)\}\s*from\s*["']([^"']+)["']""")
_DYN_RE = re.compile(r"""import\s*\(\s*["']([^"']+)["']\s*\)""")

_SCAN_SUFFIX = (".js", ".mjs", ".cjs")


def _scan_sources(pkg_dir: Path, limit_files: int = 400) -> dict[str, set[str]]:
    """扫一遍源码，拿到"用了哪些外部包、各取了哪些名字"。

    用正则而不是 AST：这些文件是别人的产物（可能压缩过），AST 解析器会被语法版本
    卡住，而正则对"import 了什么"这件事已经够用 —— 它只在漏检时保守失败（少一个桩），
    不会误伤。
    """
    named: dict[str, set[str]] = {}
    files = 0
    for path in pkg_dir.rglob("*"):
        if files >= limit_files:
            break
        if not path.is_file() or path.suffix.lower() not in _SCAN_SUFFIX:
            continue
        if "node_modules" in path.parts:
            continue
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files += 1

        for m in _NAMED_RE.finditer(text):
            spec = m.group(2)
            if not _is_dsh_pkg(spec):
                continue
            bucket = named.setdefault(spec, set())
            for part in m.group(1).split(","):
                part = part.strip()
                if not part:
                    continue
                # 取 `as` **前面**那个名字 —— 那才是模块要导出的名字。
                # 写成 `[-1]` 取到的是调用方的本地别名：压缩后的代码是
                # `import{deriveEventMessage as n}`，取回来的是 `n`，
                # 于是桩导出了 `n`，而插件要的是 `deriveEventMessage`，
                # 报 `does not provide an export named 'deriveEventMessage'`（实测踩到）。
                name = part.split(" as ")[0].strip() if " as " in part else part
                if name == "default" or not re.match(r"^[A-Za-z_$][\w$]*$", name):
                    continue          # `default as X` 走桩的默认导出，不用单独建
                bucket.add(name)
        for regex in (_FROM_RE, _SIDE_RE, _DYN_RE):
            for m in regex.finditer(text):
                spec = m.group(1)
                if _is_dsh_pkg(spec):
                    named.setdefault(spec, set())
    return named


def _is_dsh_pkg(spec: str) -> bool:
    return spec.startswith("@deepseek-ai/") or spec in ("@deepseek-ai", "@deepseek-ai/cordis")


_STUB_TEMPLATE = """// 由 LAser 自动生成 —— 请勿手改，重装插件会覆盖。
//
// `{spec}` 是 DeepSeek Harness 的内部包。本程序没有它，但插件在 import 阶段就会
// 取它的导出；不给一个能取到东西的模块，插件会直接 ERR_MODULE_NOT_FOUND，
// 用户看到的是"装了但打不开"，而不是"这个插件需要 dsh 的某个能力"。
//
// 所以这里给的是**桩**：常量、函数、类都能拿，调用/构造/取属性返回的还是桩，
// 只有真正把它当服务用时才会通过 __laserLimit 记一笔，界面上标出来。
const report = (what) => {{
  // `@deepseek-ai/schemastery` 是**纯 schema 构造库**：`Schema.boolean()` 返回一个假
  // schema 对象，插件拿它去定义配置项，不影响加载、不影响命令和工具。
  // 把它记进 limits，界面就会写"依赖 dsh 的 3 个服务（用不了）"——
  // 一个明明能用的插件被说成废的（2026-11-01 用户看到 dsh-market 就是这么报的）。
  if (/^@deepseek-ai\\/schemastery(?:\\.|$)/.test(String(what))) return;
  try {{
    if (typeof globalThis.__laserLimit === "function") globalThis.__laserLimit("dsh", what);
  }} catch {{
    // 宿主没装回调就算了，桩本身不能因为上报失败而抛错
  }}
}};

function make(path) {{
  const target = function () {{
    report(path);
    return make(path + "()");
  }};
  return new Proxy(target, {{
    get(_t, prop) {{
      if (prop === "then") return undefined;          // 别让 await 把桩当 thenable
      if (prop === "toString") return () => "[dsh stub " + path + "]";
      if (prop === "valueOf") return () => 0;
      if (prop === Symbol.toPrimitive) return () => "";
      if (prop === "__esModule") return true;
      if (typeof prop === "symbol") return undefined;
      return make(path + "." + String(prop));
    }},
    apply() {{
      report(path);
      return make(path + "()");
    }},
    construct() {{
      report(path);
      return make(path + "#instance");
    }},
    has() {{ return true; }},
  }});
}}

{named_exports}
export default make({default_path});
"""


def _npm_env() -> dict[str, str]:
    """给 npm 子进程用的环境：最小系统环境，不带任何 API Key/token。

    npm 包的 postinstall 已经用 `--ignore-scripts` 禁掉；这里再保证即使包
    自己去读环境变量，也看不到 `.env` 里的凭据。
    """
    from .childenv import clean_env
    return clean_env()


def install_deps(pkg_dir: Path, cfg, pkg: dict | None = None) -> dict:
    """把插件自己的 `dependencies` 真装上（跑 npm）。

    **为什么必须装**：dsh 插件除了 `@deepseek-ai/*` 还会用普通 npm 包。
    我们只给前者造桩，后者不装的话 import 直接抛
    `Cannot find package 'js-yaml'` —— 插件显示「不可用」，
    而报错是英文的、还指着一个用户从没听说过的包名，
    很难联想到"缺依赖"（2026-11-01 实测：dshmarket 就卡在这儿）。

    **为什么用 npm 而不是自己下 tarball**：依赖有传递依赖，手写解析等于半个包管理器。

    `--ignore-scripts` 是硬要求：npm 的 postinstall 能执行任意代码。
    插件的运行时代码本来就要在本机跑（那是用户自己选的），但**安装时**不该
    再额外开一条"装的时候就执行"的口子 —— 这一步发生在用户点"安装"的瞬间，
    而他还没机会看一眼这插件要干什么。

    返回 `{ok, count, error}`，**失败不抛**：装不上依赖的插件仍然值得装进来
    （它可能只是某个功能用不了），至少界面能列出它、能卸载。
    """
    deps = (pkg or {}).get("dependencies")
    if not isinstance(deps, dict) or not deps:
        return {"ok": True, "count": 0}

    # 只挑形如 `name@^1.2.3` 的普通依赖。`file:` / `git+…` / `http…` 这些
    # 指向包外资源的写法直接跳过：安装器没有能力安全地跟着它走。
    specs: list[str] = []
    for name, ver in deps.items():
        name = str(name or "").strip()
        ver = str(ver or "").strip()
        # 包名要排除 `..`：`[\w.-]` 本身允许点，`../evil` 能绕过正则匹配上，
        # 而这个名字会被拼进 npm 的 argv —— 等于给了个路径参数。
        if (not re.fullmatch(r"@?[\w.-]+(?:/[\w.-]+)?", name)
                or name.startswith(".") or ".." in name):
            continue
        if not ver or ver.lower().startswith(("file:", "git", "http", "link:", "portal:")):
            continue
        specs.append(f"{name}@{ver}")
    if not specs:
        return {"ok": True, "count": 0, "skipped": "依赖都是本地/仓库地址，没法自动装"}

    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        return {"ok": False, "count": len(specs),
                "error": "找不到 npm（装了 Node 一般就自带），依赖没装"}

    timeout = float(getattr(cfg, "plugin_install_timeout", 180.0) or 180.0)
    # **不拿插件的 package.json 当依赖树的根**。
    # 它的 devDependencies 里常有 `canvas`（原生模块）、`vitest` 这类重货，
    # npm 建理想树时会去解析它们，然后在 arborist 里崩：
    # `Cannot read properties of null (reading 'edgesOut')`（实测，npm 10.9.7）。
    # 我们根本不需要 devDependencies —— 换一个空旷的临时目录当根，
    # 把 dependencies 显式列成安装参数，装完只把 node_modules 搬回来。
    work = pkg_dir / ".laser-deps"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    (work / "package.json").write_text(
        json.dumps({"name": "laser-plugin-deps", "version": "1.0.0", "private": True}),
        encoding="utf-8")

    argv = [npm, "install", *specs, "--omit=dev", "--ignore-scripts",
            "--no-audit", "--no-fund", "--no-package-lock", "--loglevel=error"]
    try:
        proc = subprocess.run(                       # noqa: S603 —— 固定 argv，无 shell
            argv, cwd=str(work), capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace", env=_npm_env(),
        )
        if proc.returncode != 0:
            tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-3:])
            return {"ok": False, "count": len(specs),
                    "error": f"npm install 失败：{tail[:300]}"}
        # 搬回来：`dirs_exist_ok=True` 是合并而不是覆盖 —— 插件目录里可能
        # 已经有别的包（我们自己写的 @deepseek-ai 桩就在那儿）。
        src = work / "node_modules"
        if src.is_dir():
            shutil.copytree(src, pkg_dir / "node_modules", dirs_exist_ok=True)
        return {"ok": True, "count": len(specs)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "count": len(specs),
                "error": f"装依赖超时（{timeout:.0f} 秒还没装完）"}
    except OSError as e:
        return {"ok": False, "count": len(specs), "error": f"npm 起不来：{e}"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _pkg_name_of(spec: str) -> str:
    """把 import 路径归一成**包名**：`@a/b/c/d` → `@a/b`；`x/y` → `x`。"""
    text = str(spec or "")
    parts = [p for p in text.split("/") if p]
    if not parts:
        return ""
    if text.startswith("@"):
        return "/".join(parts[:2]) if len(parts) >= 2 else ""
    return parts[0]


def _write_stubs(pkg_dir: Path) -> list[str]:
    """给插件目录生成 `node_modules/@deepseek-ai/*` 桩，返回生成了哪些包。

    为什么不改宿主的模块解析（loader hook）：那是实验性 API，版本一变就失效，
    而且排障时"为什么 import 到了奇怪的东西"会变成一个更难的问题。
    往 node_modules 里写文件是 Node 原生的解析路径 —— 看得见、删得掉、能打包。
    """
    named = _scan_sources(pkg_dir)
    if not named:
        return []

    # 按**包名**合并。同一个包常被以不同子路径 import
    # （`@deepseek-ai/x`、`@deepseek-ai/x/lib/y`），早年这里要求"正好两段"，
    # 带子路径的整条被跳过 —— 实测 dsh-context 就因此报
    # `Cannot find package '@deepseek-ai/schemastery'`，而它明明就 import 了。
    merged: dict[str, set[str]] = {}
    for spec, names in named.items():
        pkg = _pkg_name_of(spec)
        if not pkg or not re.fullmatch(r"@?[\w.-]+(?:/[\w.-]+)?", pkg):
            continue
        merged.setdefault(pkg, set()).update(names)

    written: list[str] = []
    for pkg, names in sorted(merged.items()):
        base = pkg_dir / "node_modules"
        for part in pkg.split("/"):
            base = base / part
        base.mkdir(parents=True, exist_ok=True)
        pkg_json = {
            "name": pkg,
            "version": "0.0.0-laser-stub",
            "private": True,
            "type": "module",
            "main": "index.js",
            # `"./*"` 让**子路径** import 也能解析（都指到同一个桩模块）。
            # 不写它的话，`import '@deepseek-ai/x/lib/y'` 会被 Node 判为
            # "Package subpath is not defined by exports"，等于白给了桩。
            "exports": {".": "./index.js", "./*": "./index.js"},
        }
        (base / "package.json").write_text(
            json.dumps(pkg_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        exports = "\n".join(
            f"export const {name} = make({json.dumps(pkg + '.' + name)});"
            for name in sorted(names))
        (base / "index.js").write_text(
            _STUB_TEMPLATE.format(spec=pkg, named_exports=exports or "",
                                  default_path=json.dumps(pkg)),
            encoding="utf-8")
        written.append(pkg)
    return written


# ── 卸载 / 重载 ─────────────────────────────────────────────────
def uninstall(cfg, plugin_id: str) -> dict:
    """把插件目录挪到 plugins/.trash/，不是真删。

    和技能卸载同一个理由：用户点错一次的成本，不能是"那个插件没了"。
    """
    root = _plugins_root(cfg)
    pid = str(plugin_id or "").strip()
    if not pid or "/" in pid or "\\" in pid or ".." in pid:
        raise MarketError("插件 id 不合法")
    target = root / pid
    if not target.is_dir():
        raise MarketError(f"没有装过 {pid}")
    if not (target / "plugin.json").is_file():
        raise MarketError(f"{pid} 不是插件目录（没有 plugin.json），不敢动它")

    trash = root / ".trash"
    trash.mkdir(parents=True, exist_ok=True)
    dest = trash / f"{pid}-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.move(str(target), str(dest))
    out = {"ok": True, "id": pid, "moved_to": str(dest)}
    out.update(_reload(cfg, ""))
    return out


def update(cfg, plugin, *, version: str = "", before_replace=None) -> dict:
    """Update an installed plugin in place, with a backup and rollback.

    `before_replace` is called after the new package has been downloaded and
    validated, immediately before the old directory is moved aside. It should
    stop the old plugin process (Windows locks files otherwise).
    """
    if plugin is None or getattr(plugin, "kind", "") != "dsh" or not plugin.path:
        raise MarketError("只能更新已安装的 dsh 插件")
    target = Path(plugin.path)
    if not (target / "plugin.json").is_file():
        raise MarketError(f"{target} 不是插件目录（没有 plugin.json）")
    src = getattr(plugin, "source", {}) or {}
    spec = str(src.get("ref") or "").strip()
    entry = {}
    if not spec:
        entry = _find_entry(cfg, plugin.name) or {}
        spec = _entry_spec(entry)
    if not spec:
        raise MarketError("不知道这个插件的下载来源，无法自动更新；请从插件市场重新安装")
    # 保存的 source 是 {kind, ref} 两段；只拿 ref 去 parse 会把
    # github:owner/repo 当成 npm 包名，更新时走错源（GitHub 插件变成 npm 404）。
    kind = str(src.get("kind") or "").strip().lower()
    if kind == "github" and spec and not spec.startswith(("github:", "http://", "https://")):
        spec = f"github:{spec}"
        subdir = str(src.get("subdir") or "").strip()
        if subdir and "#" not in spec:
            spec = f"{spec}#{subdir}"
    source = parse_source(spec, version or str(src.get("version") or ""))
    root = _plugins_root(cfg)
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / ".tmp" / f"upd-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    backup = root / ".backup" / f"{plugin.id}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    moved_old = False
    try:
        archive = _download(source, tmp, cfg)
        unpacked = tmp / "x"
        unpacked.mkdir()
        _safe_extract(archive, unpacked)
        pkg_dir = _find_package_root(unpacked, source)
        pkg = _read_package_json(pkg_dir)
        entry_file = _ensure_looks_like_plugin(pkg, pkg_dir)
        manifest = _manifest(plugin.id, pkg, pkg_dir, entry_file, source, entry)
        if before_replace is not None:
            before_replace()
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(target), str(backup))
        moved_old = True
        shutil.move(str(pkg_dir), str(target))
        # 更新和首次安装走同一套后处理：装普通 npm 依赖、补 @deepseek-ai 桩。
        # 只换文件不做这两步，插件更新后会突然缺依赖，表现成“上个版本还能用”。
        deps = install_deps(target, cfg, pkg)
        stubs = _write_stubs(target)
        (target / "plugin.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        # 新包没装成：把旧目录放回原位，不能让用户失去一个原本可用的插件。
        if moved_old and backup.is_dir():
            try:
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                shutil.move(str(backup), str(target))
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out = {
        "ok": True,
        "id": plugin.id,
        "from": plugin.version,
        "to": manifest.get("version") or version,
        "backup": str(backup),
        "deps": deps,
        "stubs": stubs,
    }
    out.update(_reload(cfg, plugin.id))
    return out


def _reload(cfg, installed_id: str) -> dict:
    """装完立刻重载，让用户马上看到结果。"""
    from .plugins import HOST

    try:
        HOST.load(cfg, force=True)
    except Exception as e:  # noqa: BLE001
        return {"reload_error": f"{type(e).__name__}: {e}"}
    info = None
    if installed_id:
        for p in HOST.plugins:
            if p.id == installed_id:
                info = p.public()
                break
    return {"plugin": info, "count": len(HOST.plugins)}


def _plugins_root(cfg) -> Path:
    raw = str(getattr(cfg, "plugins_root", "") or "").strip()
    return Path(raw) if raw else Path("plugins")
