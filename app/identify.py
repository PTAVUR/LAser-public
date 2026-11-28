"""认文件：它自己是什么、里面套着什么、可能是什么通用格式的变体。

和 `app/formats.py` 的分工：
- `formats` 管"已知结构的私有格式"（从样本学 spec、按 spec 编解码）；
- 这里只管**认**——不需要样本、不需要 spec，凭字节本身给结论。

为什么单独有一层：用户给一个 `.dat`，第一件事不是拆字段，是判断它到底是不是
"某个通用格式换了层皮"（zip 壳、ncm 壳、sqlite 壳、csv 加了个头……）。
判错了后面全白做，所以这里只输出**有证据的结论**：字节偏移 + 特征 + 置信度，
认不出来就老实说认不出来。
"""

from __future__ import annotations

import hashlib
import math
import zipfile
from pathlib import Path

MAX_SCAN = 262144          # 只在开头 256KB 里找内嵌特征，够了也不会拖慢大文件


class UnknownFormat(Exception):
    pass


# 开头特征。顺序有意义：更"外层"、更特定的放前面。
_SIGS: list[tuple[str, bytes, str]] = [
    ("ncm", b"CTENFDAM", "网易云音乐 .ncm 加密容器（里面装 FLAC/MP3）"),
    ("pocket_prst", b"Pocket Master", "Sonicake Pocket Master 效果器预设（块/记录结构的二进制）"),
    ("zip", b"PK\x03\x04", "ZIP 容器（xlsx/docx/pptx/apk/jar 都是它的变体）"),
    ("rar", b"Rar!\x1a\x07", "RAR 压缩包"),
    ("7z", b"7z\xbc\xaf\x27\x1c", "7z 压缩包"),
    ("gzip", b"\x1f\x8b\x08", "gzip 压缩流（常见于 .gz / 日志轮转）"),
    ("zlib", b"\x78\x9c", "zlib 压缩流（无明显文件头，通常是某格式的内嵌段）"),
    ("sqlite", b"SQLite format 3\x00", "SQLite 数据库（很多「单文件应用」其实是它）"),
    ("elf", b"\x7fELF", "ELF（Linux 可执行 / 共享库）"),
    ("pe", b"MZ", "PE（Windows 可执行 / DLL，也可能是 DOS 时代遗留头）"),
    ("macho", b"\xcf\xfa\xed\xfe", "Mach-O（macOS 可执行，64 位）"),
    ("macho32", b"\xce\xfa\xed\xfe", "Mach-O（macOS 可执行，32 位）"),
    ("flac", b"fLaC", "FLAC 无损音频"),
    ("id3", b"ID3", "MP3（带 ID3 标签；也见过别的封装套这层）"),
    ("ogg", b"OggS", "Ogg 容器（Vorbis / Opus / FLAC）"),
    ("png", b"\x89PNG\r\n\x1a\n", "PNG 图片"),
    ("jpeg", b"\xff\xd8\xff", "JPEG 图片"),
    ("gif87", b"GIF87a", "GIF 图片"),
    ("gif89", b"GIF89a", "GIF 图片"),
    ("bmp", b"BM", "BMP 位图（注意：也常被别的格式误判）"),
    ("pdf", b"%PDF-", "PDF 文档"),
    ("ole", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE 复合文档（doc/xls/ppt/msg 的壳）"),
    ("mkv", b"\x1aE\xdf\xa3", "Matroska / WebM 容器"),
    ("bplist", b"bplist00", "Apple 二进制 plist"),
    ("wasm", b"\x00asm", "WebAssembly 模块"),
    ("dbf", b"\x03\x00\x00\x00", "dBASE 表（老软件的 .dbf）"),
]

# 本身就是压缩/加密容器的格式：熵接近 8 是正常的，不该再提示"像是加密过"。
# 这份清单给 identify 和 offline 共用 —— 以前两处各写一份，offline 那份漏了
# 音频（flac/id3/ogg/wav），于是 mp3/flac 会被判成"卡住：疑似压缩或加密"。
COMPRESSED_KINDS = (
    "zip", "gzip", "7z", "rar", "jpg", "jpeg", "png", "mp4", "mkv", "ncm",
    "flac", "id3", "ogg", "wav", "webp", "avi", "pdf", "ole", "bmp",
)


def _sniff(head: bytes) -> tuple[str, str]:
    """认开头。先看固定特征，再看需要额外校验的几个。"""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "mp4", "MP4 / MOV 容器（ISO BMFF，m4a/mp4/mov 同族）"
    if len(head) >= 12 and head[:4] == b"RIFF":
        sub = head[8:12]
        if sub == b"WAVE":
            return "wav", "WAV 音频（RIFF 容器）"
        if sub == b"WEBP":
            return "webp", "WebP 图片（RIFF 容器）"
        if sub == b"AVI ":
            return "avi", "AVI 视频（RIFF 容器）"
        return "riff", f"RIFF 容器（子类型 {sub!r}）"
    for kind, sig, label in _SIGS:
        if head.startswith(sig):
            # MZ 太容易撞（普通文本也可能以 MZ 开头）：要求偏移 0x3C 处能读出
            # 一个指向头内的 e_lfanew，才算 PE。
            if kind == "pe":
                if len(head) < 0x40:
                    continue
                lfanew = int.from_bytes(head[0x3C:0x40], "little")
                if not (0x40 <= lfanew < 4096) or head[lfanew:lfanew + 4] != b"PE\x00\x00":
                    continue
            if kind == "bmp" and len(head) > 6:
                # "BM" 只有两字节，误判率极高；要求文件头里声明的大小和 0 字节处吻合
                if int.from_bytes(head[2:6], "little") in (0,):
                    continue
            return kind, label
    return "", ""


def entropy(data: bytes) -> float:
    """香农熵（每字节 0~8）。>7.5 基本就是压缩或加密，别指望直接读出结构。"""
    if not data:
        return 0.0
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    total = len(data)
    out = 0.0
    for c in counts:
        if c:
            p = c / total
            out -= p * math.log2(p)
    return round(out, 3)


def printable_ratio(data: bytes) -> float:
    """这段字节"像不像文本"。

    以前把 `b >= 0x80` 一律算可打印 —— 那等于说"任何高位字节都是文本"，
    一段全 0xFF 的填充会得到 1.0，于是被判成"是文本，直接 read_text 就能看"。
    现在先按 UTF-8 解：解得开才用字符级判断（中文正常算可打印），解不开就只数 ASCII。
    """
    if not data:
        return 0.0
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        ok = sum(1 for b in data if 32 <= b < 127 or b in (9, 10, 13))
        return round(ok / len(data), 3)
    good = sum(1 for ch in text if ch.isprintable() or ch in "\t\r\n")
    return round(good / max(1, len(text)), 3)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip_detail(path: Path) -> dict:
    """ZIP 外壳里面是什么：这一步能把 xlsx/docx/apk/jar 从"zip"叫出真名。"""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except Exception:  # noqa: BLE001
        return {"entries": 0, "names": [], "subtype": "", "note": "ZIP 目录读不出来（可能被截断或有密码）"}

    low = [n.lower() for n in names]
    if any(n.startswith("word/") for n in low):
        sub = "docx（Word 文档）"
    elif any(n.startswith("xl/") for n in low):
        sub = "xlsx（Excel 工作簿）"
    elif any(n.startswith("ppt/") for n in low):
        sub = "pptx（PowerPoint 演示）"
    elif "androidmanifest.xml" in low and "classes.dex" in low:
        sub = "apk（Android 应用）"
    elif any(n.endswith(".class") for n in low):
        sub = "jar（Java 包）"
    elif any(n == "mimetype" for n in low):
        sub = "epub / odf（OpenDocument 家族）"
    else:
        sub = "普通 ZIP"
    return {"entries": len(names), "names": names[:12], "subtype": sub, "note": ""}


def _ncm_detail(path: Path) -> dict:
    """NCM：不解整段音频，只读头把外层解出来 —— 里面是 MP3 还是 FLAC 就是答案。"""
    try:
        from . import ncm
    except Exception as e:  # noqa: BLE001
        return {"inner": "", "note": f"识别到 NCM 但解密模块不可用：{type(e).__name__}"}
    try:
        info = ncm.open_ncm(path)
    except Exception as e:  # noqa: BLE001
        return {"inner": "", "note": f"NCM 头解析失败：{getattr(e, 'message', e)}"}
    meta = info.get("meta") or {}
    return {
        "inner": info.get("format", ""),
        "note": "",
        "meta": {k: meta.get(k) for k in
                 ("musicName", "artist", "album", "bitrate", "duration", "format")
                 if k in meta},
        "audio_offset": info.get("offset"),
        "cover_bytes": info.get("cover_bytes"),
    }


def _embedded(head: bytes, first: int) -> list[dict]:
    """开头这段里，还有没有别的已知特征（跳过 0 处的那个）。"""
    out: list[dict] = []
    for kind, sig, label in _SIGS:
        # 只认 4 字节以上的特征：2 字节的 "MZ"/"BM" 在任意二进制里都会撞上，
        # "内嵌 BMP 位图"这种结论纯属噪声。dbf 的 4 字节全是 0x03 00 00 00，同样太弱。
        if len(sig) < 4 or kind in ("pe", "dbf"):
            continue
        pos = head.find(sig, first)
        if 0 <= pos < MAX_SCAN:
            out.append({"kind": kind, "offset": pos, "label": label})
    out.sort(key=lambda x: x["offset"])
    # 同一个 kind 只留第一个，免得一堆重复
    seen, uniq = set(), []
    for x in out:
        if x["kind"] in seen:
            continue
        seen.add(x["kind"])
        uniq.append(x)
    return uniq[:6]


def identify(path: Path, scan: int = MAX_SCAN) -> dict:
    """认一个文件。返回的字段都能落到证据上（偏移 / 熵 / 条目名）。"""
    p = Path(path)
    if not p.is_file():
        raise UnknownFormat(f"读不到文件：{p}")
    size = p.stat().st_size
    with p.open("rb") as f:
        head = f.read(scan)

    kind, label = _sniff(head)
    info: dict = {
        "path": str(p),
        "name": p.name,
        "ext": p.suffix.lower(),
        "size": size,
        "sha256": _sha256(p),
        # 64 字节而不是 16：档案里登记的魔数可能比 16 长（学出来的 spec 就常常
        # 带着整段文件头），只给 16 字节时那些格式永远匹配不上。
        "magic_hex": head[:64].hex(" "),
        "entropy": entropy(head[:65536]),
        "printable": printable_ratio(head[:4096]),
        "kind": kind,
        "kind_label": label,
        "detail": {},
        "inner": [],
        "notes": [],
    }

    if kind == "zip":
        info["detail"] = _zip_detail(p)
        if info["detail"]["subtype"]:
            kind, label = kind, info["detail"]["subtype"]
            info["kind_label"] = label
    elif kind == "ncm":
        det = _ncm_detail(p)
        info["detail"] = det
        if det.get("inner"):
            info["inner"].append({"kind": det["inner"], "offset": det.get("audio_offset"),
                                  "label": f"解密后的音频（{det['inner'].upper()}）"})
        if det.get("note"):
            info["notes"].append(det["note"])
    elif kind == "pe":
        try:
            import pefile

            pe = pefile.PE(str(p), fast_load=True)
            info["detail"] = {
                "machine": hex(pe.FILE_HEADER.Machine),
                "sections": [s.Name.rstrip(b"\x00").decode("ascii", "replace")
                             for s in pe.sections][:10],
                "is_dll": bool(pe.FILE_HEADER.Characteristics & 0x2000),
            }
        except Exception:  # noqa: BLE001
            info["notes"].append("PE 头能认出来，但 pefile 读不动（可能被加壳或截断）")
    elif kind == "":
        info["notes"].append("开头 16 字节不符合任何已知格式")

    others = _embedded(head, first=1 if kind else 0)
    # NCM / 加密容器里的特征在密文里，扫不到是正常的，别把"没扫到"说成"里面没有"
    info["embedded"] = others

    if info["entropy"] >= 7.6 and kind not in COMPRESSED_KINDS:
        info["notes"].append("整体熵接近 8：像是压缩或加密过，别直接按字段拆")

    # 认不出具体格式时，再看它是不是「块 + 记录」结构 —— 这比"认不出来"有用得多：
    # 至少能告诉用户"它切成 5 个块、13 条记录，可以用 format_tlv 拆"。
    # 上限跟 tlv 自己那个 MAX_BYTES 走：这里写死一个更大的数，只会先白读一遍文件
    # 再被它拒掉（5~8MB 的未知文件曾因此多读一次全量）。
    det = None
    if not kind:
        try:
            from . import tlv as _tlv

            if size <= _tlv.MAX_BYTES:
                det = _tlv.detect(p.read_bytes())
        except Exception:  # noqa: BLE001 —— 探测失败不影响基础识别
            det = None
    if det:
        info["tlv"] = {"blocks": det["stats"]["blocks"],
                       "records": det["stats"]["records"],
                       "start": det["container"]["start"]}
        info["notes"].append(
            f"没有已知魔数，但从偏移 {det['container']['start']} 起能切出 "
            f"{det['stats']['blocks']} 个块 / {det['stats']['records']} 条记录"
            f"（块/记录结构，可用 format_tlv）")


    base = info["inner"][0]["kind"] if info["inner"] else (kind or "")
    info["base"] = base
    if info["inner"]:
        info["conclusion"] = f"{label} → 里面是 {base.upper()}"
    elif kind:
        info["conclusion"] = label
    elif info.get("tlv"):
        t = info["tlv"]
        info["conclusion"] = (f"未知格式，但是块/记录结构"
                              f"（{t['blocks']} 块 / {t['records']} 条记录）")
    else:
        info["conclusion"] = "认不出来（没有已知特征）"
    return info
