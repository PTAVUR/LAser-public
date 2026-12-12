"""打一个"发给人就能用"的发布包。

    python scripts/make_release.py              # 带路线程序（默认）
    python scripts/make_release.py --no-route   # 不带（体积小一半，路线技能会显示不可用）
    python scripts/make_release.py --no-scripts # 不复制 skills/（靠 exe 首启自释放）

产出：

    release/LAser-win64/
        LAser.exe
        skills/            技能目录（可改、可加、可卸载）
        ext/route/         路线程序（可选；缺了路线技能显示"不可用"）
        .env.example       配置模板，给人看有哪些开关
        使用说明.txt       写给"没用过这个程序的人"看的一页纸
    release/LAser-win64.zip

三条硬规则：
1. **绝不打包 `.env`** —— 里面是发送者自己的 Key。别人用别人的 Key。
2. **绝不打包 workspace/、laser.log、.venv** —— 那是发送者的数据和环境。
3. 打完之后逐项自检（大小、必需文件、有没有混进敏感文件），不通过就报错退出。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _release_key as rk  # noqa: E402  两个打包脚本共用"备用 Key"的写法

EXE = ROOT / "LAser.exe"
OUT = ROOT / "release"
DIST = OUT / "LAser-win64"

# 没有内置 Key 时不能继承打包者自己的接口地址/模型（可能是校园网关或私有模型）。
# 这两个中性默认值必须与 .env.example / app.config 保持一致。
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DOCS = ("ORCHESTRATOR.md", "REMOTE.md", "TAILSCALE.md")
# 路线程序只随包带代码/说明：NOTICE.md 明确写了 cache/web/station_name.js 等
# 抓取数据不得再分发。首次查询时 planner 会按需联网获取。
ROUTE_FILES = ("planner.py", "app.py", "scrape.py", "README.md", "NOTICE.md")
SENSITIVE_SUFFIXES = (".env", ".key", ".pem", ".p12", ".pfx")
# 文档写明"开箱可用"的工具箱子项；其它 skills/tools/<名字> 都是用户/测试生成的，
# 只留在发送者本机，不随发布包发出去。laser.spec 里保持同一份名单。
BUNDLED_TOOL_SKILLS = (
    "merge_tables", "split_table", "files_by_date",
    "docx_tables_to_xlsx", "xlsx_sheets_to_csv",
)

ENV_TEMPLATE = """\
# 这份配置只是默认值：**首次打开请在「设置 → 接入 API」填自己的 Key**。
# 打包者若内置了备用 Key（下面 FALLBACK_API_KEY 非空），不填也能先跑。
# 想换成自己的额度（推荐）：点右上角状态胶囊 → 设置 → 接入 API 填 Key → 保存，
# 会自动写回本文件的 OPENAI_API_KEY，并优先于下面那把备用 Key。
OPENAI_API_KEY=
# 备用 Key：你自己那把没填时用它。额度由打包者承担，介意就换成自己的。
FALLBACK_API_KEY=@@FALLBACK_KEY@@
OPENAI_BASE_URL=@@BASE_URL@@
MODEL=@@MODEL@@
MOCK_LLM=0
TEMPERATURE=0.2
NET_CONSENT=ask
NET_ALLOW_LOCAL=0
SEARCH_PROVIDER=
SEARCH_API_KEY=
PLAN_MAX_TOKENS=16000
LLM_TIMEOUT=900
# 规划最多等多久（秒），0 = 不限时（由 PLAN_CHECK_S 看门狗接手）
PLAN_TIMEOUT=0
# 规划久了先给一句提示（秒），0=关
PLAN_HINT_S=60
# 计划缓存（同任务同数据第二次直接复用，省 12~35 秒）
PLAN_CACHE=1
# 收尾：model 叫模型写总结；brief 直接给最后一步结论（省 6~17 秒）
SUMMARY_MODE=model
# 跑完响一声（0=只闪任务栏，不出声）
NOTIFY_SOUND=1
# 外部程序（技能用）。留空就按默认位置找，找不到时该技能显示"不可用"，其余功能不受影响。
# FLYINGMOUSE_EXE=   格式转换程序（非商用许可）
# MPV_EXE=           音视频必需（GPL-2.0-or-later）
# FOOBAR2000_EXE=    音视频试听（可选，闭源免费）
MEDIA_TIMEOUT=1200
# 插件（plugins/ 目录里给**程序**加行为的东西，和技能不同）。
# 不填 = 按各插件自己的 default；写 none = 全关；写 id,id = 只开这几个。
# PLUGINS=none
MAX_STEPS=12
MAX_REPLANS=2
WAIT_HINT_S=6

# 多智能体：互不依赖的步骤交给几个从 AI 同时做
# 默认 0 = 关：工具段并发达 -22% 墙钟，但只占整任务的 0.5%，详见 README「实测：能快多少」
PARALLEL=0
PARALLEL_MAX=3
# 联网步骤也并行（默认 0；12306 有风控，实测总耗时反而变长）
PARALLEL_NET=0
# 子智能体（整件事交给子 AI 做）：机制可用的，但推理模型延迟不稳定，默认关
PARALLEL_DELEGATE=0
# 从 AI 的凭据留空 = 逐项继承主 AI（同一把 Key）。想分摊额度只填 SUB_API_KEY
SUB_API_KEY=
SUB_BASE_URL=
SUB_MODEL=
SUB_RETRIES=1
SUB_TIMEOUT=75

# 修错助手：程序报错时用另一条通道读错误、给方案
# free = 免费的智谱 GLM-4.7-Flash（填一把免费 Key 到 FIX_API_KEY 即启用；免费档限 1 并发）
#       没填 Key 时自动暂用主对话；main = 跟随主对话；custom = 自己填地址与模型
FIX_MODE=free
FIX_API_KEY=
FIX_BASE_URL=
FIX_MODEL=

# 远程访问：默认关闭；开启后重启生效。
REMOTE_ACCESS=0
REMOTE_TOKEN=
REMOTE_HTTPS_ONLY=1
REMOTE_TLS_AUTO=1
REMOTE_LAN_PORT=8443
REMOTE_MODE=auto
REMOTE_TAILSCALE_PORT=0
REMOTE_TAILSCALE_INTERNAL_PORT=0
"""

README = """\
LAser —— 桌面版 AI 助手（绿色免安装）
======================================================================

【怎么开始】
1. 把压缩包解压到**任何你有写权限的地方**（例如 D:\\LAser 或桌面）。
   不要放在 C:\\Program Files 下面 —— 那里不能写文件，配置和数据会存不下来。
2. 双击 LAser.exe。第一次启动会慢一点（十几秒），期间有启动画面。
3. **第一次打开先填 Key** —— 包里没有内置 Key，在「设置 → 接入 API」填自己的即可。

【关于 Key】
· 包里**不内置任何 Key**；第一次打开在「设置 → 接入 API」填自己的 Key，
  或改 .env 的 OPENAI_API_KEY=；
· 这样别人拿到包也不会消耗打包者的额度，包本身可以安全转发；
· Key 只写在本机的 .env 文件里，不会上传，日志里也不记录。

   支持任何 OpenAI 兼容接口：DeepSeek、Kimi、通义、智谱、本地 vLLM / Ollama 等。
   Key 只写在本机的 .env 文件里，不会上传，日志里也不记录。

【能干什么】
· 读你放在 workspace\\data 里的表格，算出结论、出 Excel / Word / PDF / HTML 报告
· 联网查资料（默认每次询问是否允许联网）
· 路线规划 / 旅行计划（依赖 ext\\route，见下）
· 教学：说"我想学 XXX"，它会先问你想要计划式还是交互式，然后写一门课进去
· 互不依赖的步骤会**同时执行**（多智能体并行）。要不要开、同时几个、想不想给从 AI
  单配一把 Key，都在「设置 → 多智能体」里；那里还有个"检测接口是否支持并发"的按钮
· 多机器人（Orchestrator）可分别选规划/执行模型；选型、同模型并发限制和错误码
  见包里的 docs\\ORCHESTRATOR.md

【东西都存在哪】
  和你看到的界面在同一个文件夹里：
    .env            你的配置（含 Key，别发别人）
    workspace\\      读区 data\\ 、写区 output\\ 、每次运行的记录 runs\\
    skills\\         技能（可以自己改、自己加、也可以卸载）
    laser.log       运行日志，出问题时看这个
  想备份就整个文件夹拷走；想卸载，直接删掉文件夹即可，没有注册表残留。

【常见问题】
· 双击没反应 / 一闪就没了
    看 laser.log 最后几行。常见原因：放在了没有写权限的目录，
    或安全软件拦了这个未签名的 exe（加到信任区后再试）。

· 窗口白屏 / 提示"缺少 WebView2"
    系统缺少 Edge WebView2 运行时（Win10 早期版本可能没有）。
    装一下就好：https://developer.microsoft.com/microsoft-edge/webview2/

· 填了 Key 还说"连不上模型服务"
    多半是网络 / 代理问题：程序直连你填的接口地址，需要能访问到它。
    公司或校园网环境里，确认代理是否允许；也可以换成公网可用的接口。

· 路线功能是灰的（显示"不可用"）
    说明包里没带 ext\\route，或者目录被移动了。这个功能依赖那个子程序，
    不需要的话可以不管，其它功能照常。

· 第一次打开没看到数据 / 很正常
    工作区是空的。往 workspace\\data 里放个 csv/xlsx，然后说"分析一下这个表"。

【隐私】
· 只有你和你的模型服务商之间传输内容；程序不向任何第三方上报。
· 联网搜索走的是 Bing（免 Key）或你自己填的搜索 API，按设置里的联网策略执行。
· 写区之外的文件，程序只读不写；读区之外的文件它读不到。
"""


def _sensitive_file(name: str) -> bool:
    low = name.lower()
    return low.startswith(".") or low.endswith(SENSITIVE_SUFFIXES)


def _copy_tree(src: Path, dst: Path, skip: tuple[str, ...] = (),
               skip_top: tuple[str, ...] = ()) -> int:
    """整树复制，跳过 __pycache__/.pyc、隐藏/密钥文件和指定目录。返回文件数。"""
    n = 0
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src).as_posix()
        dirs[:] = [d for d in dirs
                   if d not in ("__pycache__", ".trash")
                   and not d.startswith(".")
                   and not (rel_root == "." and d in skip_top)
                   # ext/route/cache/web/station_name.js 是抓取数据（许可不允许
                   # 再分发），只有 cache/api 是可再生的响应缓存。
                   and not (rel_root == "cache" and d == "api")
                   and not (rel_root == "cache" and d == "web")]
        for f in files:
            if (f.endswith((".pyc", ".log")) or f in skip
                    or _sensitive_file(f)):
                continue
            s = Path(root) / f
            rel = s.relative_to(src)
            t = dst / rel
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, t)
            n += 1
    return n


def _copy_skill_base(name: str, bundled: tuple[str, ...] = ()) -> int:
    """只复制技能本体，不复制 teach/ 下的课程、tools/ 下用户造的工具。

    这些子目录是使用过程中生成的，属于发送者的数据；跟着发布包出去既占体积，
    也可能把用户让助手写过的脚本/资料一起发给别人。技能本体（prompt.md/
    skill.json 与 tools/*.py）仍然保留，收包人第一次用时功能是可用的。
    `bundled` 里的预置工具箱子项是例外：文档承诺开箱可用，必须随包。
    """
    src = ROOT / "skills" / name
    dst = DIST / "skills" / name
    if not src.is_dir():
        return 0
    n = 0
    for fname in ("skill.json", "prompt.md"):
        s = src / fname
        if s.is_file() and not _sensitive_file(fname):
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, dst / fname)
            n += 1
    tools = src / "tools"
    if tools.is_dir():
        for s in tools.iterdir():
            if not s.is_file() or s.suffix == ".pyc" or _sensitive_file(s.name):
                continue
            (dst / "tools").mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, dst / "tools" / s.name)
            n += 1
    for sub in bundled:
        sub_src = src / sub
        if not sub_src.is_dir():
            continue
        for f in sub_src.iterdir():
            if (not f.is_file() or f.suffix == ".pyc"
                    or f.name == "__pycache__" or _sensitive_file(f.name)):
                continue
            sub_dst = dst / sub
            sub_dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, sub_dst / f.name)
            n += 1
    return n


def _copy_route(dst: Path) -> int:
    """路线程序只带代码和说明；数据/缓存按 NOTICE.md 不随包分发。"""
    src = ROOT / "ext" / "route"
    n = 0
    for name in ROUTE_FILES:
        s = src / name
        if not s.is_file() or _sensitive_file(name):
            continue
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, dst / name)
        n += 1
    return n


def build(with_route: bool, with_scripts: bool, with_key: bool = False) -> int:
    if not EXE.is_file():
        print(f"没找到 {EXE}，先跑一次打包：python -m PyInstaller laser.spec --noconfirm")
        return 1

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)
    shutil.copy2(EXE, DIST / "LAser.exe")
    print(f"  复制 LAser.exe（{EXE.stat().st_size / 1048576:.1f} MB）")

    if with_scripts and (ROOT / "skills").is_dir():
        n = _copy_tree(ROOT / "skills", DIST / "skills",
                       skip_top=("teach", "tools"))
        n += _copy_skill_base("teach")
        n += _copy_skill_base("tools", bundled=BUNDLED_TOOL_SKILLS)
        print(f"  复制 skills/（{n} 个文件；不含 teach/ 课程与 tools/ 下用户生成工具）")

    if with_route and (ROOT / "ext" / "route").is_dir():
        n = _copy_route(DIST / "ext" / "route")
        print(f"  复制 ext/route/ 代码（{n} 个文件；数据/缓存不随包分发）")

    # 文档预览/PDF 转换的内核：DeepSeek libreoffice-kit（约 182 MB）。
    # 它是发布包的一部分，不依赖用户另装 LibreOffice。
    kit = ROOT / "ext" / "libreoffice-kit"
    if kit.is_dir():
        n = _copy_tree(kit, DIST / "ext" / "libreoffice-kit")
        print(f"  复制 ext/libreoffice-kit/（{n} 个文件，"
              f"{(sum(p.stat().st_size for p in (DIST / 'ext' / 'libreoffice-kit').rglob('*') if p.is_file()) / 1048576):.1f} MB）")
    else:
        print("  ! 没找到 ext/libreoffice-kit，发布包将回退系统 LibreOffice")

    if (ROOT / "LICENSE").is_file():
        shutil.copy2(ROOT / "LICENSE", DIST / "LICENSE")
    if (ROOT / "THIRD_PARTY_NOTICES.md").is_file():
        shutil.copy2(ROOT / "THIRD_PARTY_NOTICES.md",
                     DIST / "THIRD_PARTY_NOTICES.md")
    # 多机器人/远程访问/尾随网络的完整说明不在界面里堆，随包各带一份。
    docs_dir = ROOT / "docs"
    for doc in DOCS:
        src = docs_dir / doc
        if src.is_file():
            (DIST / "docs").mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, DIST / "docs" / doc)

    shutil.copy2(ROOT / ".env.example", DIST / ".env.example")
    # 预生成 .env：对方解压就能跑，不用先填 Key。
    # 没有内置 Key 时**不能**继承打包者的接口地址/模型（可能是校园网关/私有模型），
    # 否则对方填了自己的 Key 也会打到错误的服务上。只有确实带 Key 时才三样一起带。
    prof = rk.read_own_profile(ROOT)
    key = prof["key"] if with_key else ""
    base_url = (prof["base_url"] if key else "") or DEFAULT_BASE_URL
    model = (prof["model"] if key else "") or DEFAULT_MODEL
    (DIST / ".env").write_text(
        rk.fill(ENV_TEMPLATE, key, base_url, model), encoding="utf-8")
    (DIST / "使用说明.txt").write_text(README, encoding="utf-8-sig")   # 带 BOM：记事本不乱码
    tip = f"（备用 Key 已内置：…{key[-4:]} @ {base_url}）" if key \
        else f"（未内置 Key：对方要自己填；默认地址 {base_url} / {model}）"
    print(f"  写入 .env {tip} / .env.example / 使用说明.txt")

    zip_path = OUT / "LAser-win64.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(DIST.rglob("*")):
            if p.is_file():
                z.write(p, Path("LAser-win64") / p.relative_to(DIST))
    print(f"  压缩 → {zip_path}（{zip_path.stat().st_size / 1048576:.1f} MB）")
    # 哈希文件必须跟着 zip 一起更新：以前只写 zip，旧 .sha256 让用户校验失败。
    import hashlib

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest().upper()
    (OUT / "LAser-win64.zip.sha256").write_text(
        f"{digest}  LAser-win64.zip\n", encoding="utf-8")
    print(f"  SHA256 {digest}")
    return 0


def verify(with_route: bool) -> list[str]:
    """打完自检：必需文件在不在、有没有把发送者的私货带进去。"""
    bad: list[str] = []

    need = ["LAser.exe", "使用说明.txt", ".env.example", ".env",
            "LICENSE", "THIRD_PARTY_NOTICES.md",
            *[f"docs/{doc}" for doc in DOCS]]
    for name in need:
        if not (DIST / name).is_file():
            bad.append(f"缺少必需文件：{name}")

    # 绝对不能出现的：发送者的数据与环境
    # （`.env` 是**要**带的，但里面的槽位必须是对的 —— 见下面的 env_problems）
    for forbidden in ("laser.log", "workspace", ".venv", "laser-setup.log"):
        if (DIST / forbidden).exists():
            bad.append(f"把不该发的东西打进去了：{forbidden}")

    bad.extend(rk.env_problems(DIST / ".env"))

    # 技能目录里不能有回收站
    if (DIST / "skills" / ".trash").exists():
        bad.append("skills/.trash 被打进去了（那是发送者卸载过的东西）")

    # teach/ 下的课程、tools/ 下用户造的工具：只允许技能本体和 tools/*.py，
    # 不能再把用户生成的数据随包发出去。预置工具箱子项按名单放行。
    for name in ("teach", "tools"):
        base = DIST / "skills" / name
        if not base.is_dir():
            continue
        for child in base.iterdir():
            if not child.is_dir() or child.name in ("tools", "__pycache__"):
                continue
            if name == "tools" and child.name in BUNDLED_TOOL_SKILLS:
                continue
            bad.append(f"skills/{name}/{child.name} 是用户生成内容，不能打进发布包")

    # 预置工具箱子项是文档承诺的开箱能力：缺了 skill.json/prompt.md/tool.py
    # 说明发布包不完整（例如只复制了父技能、漏了子目录）。
    if (DIST / "skills").is_dir():
        for sub in BUNDLED_TOOL_SKILLS:
            base = DIST / "skills" / "tools" / sub
            for fname in ("skill.json", "prompt.md", "tool.py"):
                if not (base / fname).is_file():
                    bad.append(f"预置工具箱子项不完整：skills/tools/{sub}/{fname}")

    # 隐藏文件与私钥/环境配置：根目录的 .env/.env.example 是模板，允许；
    # 其它位置出现 .env/.key/.pem/.p12/.pfx 一律视为夹带。
    allowed_env = {".env", ".env.example"}
    for p in DIST.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(DIST).as_posix()
        if rel in allowed_env:
            continue
        if _sensitive_file(p.name):
            bad.append(f"可能夹带密钥/隐藏文件：{rel}")

    exe_mb = (DIST / "LAser.exe").stat().st_size / 1048576 if (DIST / "LAser.exe").is_file() else 0
    if exe_mb < 20:
        bad.append(f"LAser.exe 只有 {exe_mb:.1f} MB，看着不像打好包的文件")

    # 权利不清晰的 splash 音频不能进发布包：zip 和 exe 两处都查。
    # （发布源目录 DIST 本来就不复制 web/，以前那一条检查永远不成立。）
    zip_path = OUT / "LAser-win64.zip"
    if zip_path.is_file():
        try:
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
            leaked = [n for n in names
                      if n.lower().replace("\\", "/").startswith("laser-win64/web/splash/audio/")]
            if leaked:
                bad.append(f"zip 里仍含 splash 音频：{leaked[:3]}")
        except (OSError, zipfile.BadZipFile) as e:
            bad.append(f"zip 自检失败：{e}")
    if (DIST / "LAser.exe").is_file():
        # zip 里的 exe 必须就是刚打的这份：否则“发布了但用户下到旧 exe”。
        try:
            import hashlib

            dist_hash = hashlib.sha256((DIST / "LAser.exe").read_bytes()).hexdigest()
            if zip_path.is_file():
                with zipfile.ZipFile(zip_path) as z:
                    inside = z.read("LAser-win64/LAser.exe")
                if hashlib.sha256(inside).hexdigest() != dist_hash:
                    bad.append("zip 里的 LAser.exe 与 dist 里的不一致（打包后又换过 exe？）")
        except (OSError, KeyError, zipfile.BadZipFile) as e:
            bad.append(f"zip 内 exe 校验失败：{e}")
        try:
            from PyInstaller.archive.readers import CArchiveReader

            arc = CArchiveReader(str(DIST / "LAser.exe"))
            leaked = [n for n in arc.toc
                      if str(n).lower().replace("\\", "/").startswith(
                          "web/splash/audio/")]
            if leaked:
                bad.append(f"exe 里仍含 splash 音频：{leaked[:3]}")
        except Exception:  # noqa: BLE001 —— 非 PyInstaller 包/版本差异不阻断
            pass

    if with_route and not (DIST / "ext" / "route" / "planner.py").is_file():
        bad.append("要带路线程序，但 ext/route/planner.py 不在包里")

    if (ROOT / "ext" / "libreoffice-kit").is_dir():
        helper = DIST / "ext" / "libreoffice-kit" / "bin" / "libreoffice-kit.exe"
        if not helper.is_file():
            bad.append("带了 ext/libreoffice-kit，但发布包里缺少 bin/libreoffice-kit.exe")
        elif not (DIST / "ext" / "libreoffice-kit" / "program" / "program").is_dir():
            bad.append("带了 ext/libreoffice-kit，但发布包里缺少 program/program")

    total = sum(p.stat().st_size for p in DIST.rglob("*") if p.is_file()) / 1048576
    print(f"\n包内合计 {total:.1f} MB")
    for p in sorted(DIST.iterdir()):
        kind = "目录" if p.is_dir() else "文件"
        print(f"  {kind}  {p.name}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="生成可分发的发布包")
    ap.add_argument("--no-route", action="store_true", help="不带 ext/route（体积更小）")
    ap.add_argument("--no-scripts", action="store_true", help="不复制 skills/（靠 exe 首启自释放）")
    args = ap.parse_args()

    code = build(with_route=not args.no_route, with_scripts=not args.no_scripts)
    if code:
        return code

    bad = verify(with_route=not args.no_route)
    if bad:
        print("\n自检没通过：")
        for b in bad:
            print(f"  × {b}")
        return 1
    print("\n自检通过。把这个 zip 发出去即可；对方解压后双击 LAser.exe。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
