"""网易云 `.ncm`：把加密容器里的音频解出来（通常是 FLAC 或 MP3）。

## 为什么它不能走 format_learn

`format_learn` 认的是"布局私有"：头怎么排、记录多长、字段什么类型。NCM 是**加密容器** ——
头 `CTENFDAM` 之后是两段 AES-128-ECB（核心密钥、元数据），音频段再套一层 RC4 变体。
靠统计和样本差异推不出密钥，只能按已知格式硬解。这也是"能不能逆向"的分界线：
结构私密靠样本，加密私密得靠程序侧。

## 边界

- 只解**已经落在这台机器上**的文件；不联网、不碰账号、不绕过任何服务端校验。
- 只处理你有权使用的文件（自己买的、自己下的）。这条不是客套：NCM 是版权保护容器，
  解出来自己听是一回事，传播是另一回事。
- 解出来是什么格式就存什么格式：里面本来就是 FLAC 就直接给 FLAC；是 MP3 而用户要 FLAC，
  那是**转码**（有损转无损，音质不会变好），必须显式要求，不偷偷做。

算法来自公开的 ncmdump 实现，两把 AES 密钥是逆向客户端得到的固定值，不是本项目发明。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import uuid
from pathlib import Path

from .childenv import clean_env

MAGIC = b"CTENFDAM"
CORE_KEY = bytes.fromhex("687A4852416D736F356B496E62617857")
META_KEY = bytes.fromhex("2331346C6A6B5F215C5D2630553C2728")
CHUNK = 0x8000

# 音频开头的指纹。顺序有意义：FLAC 要排在 ID3 前面判断（FLAC 也可能带 ID3）。
# 这四个都是 4 字节，认错概率可以忽略 —— 扫描时只信它们。
_SIGS = (
    (b"fLaC", "flac"),
    (b"ID3", "mp3"),
    (b"OggS", "ogg"),
    (b"RIFF", "wav"),
)

# MPEG 帧头校验用的表（只有"裸 MP3"没有 ID3 标签时才需要）。
# 帧头只有 11 bit 同步字，单看一帧的假阳性约 1/2048 —— 在 4KB 范围里逐字节扫，
# 假阳性几乎是必然的（实测概率约 86%），所以必须连着验证第二帧。
_MP3_BITRATE = {
    # (是否 MPEG1, layer) → 14 个码率档（kbps），下标 0 = free、15 = 非法
    (True, 1): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (True, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (True, 3): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (False, 1): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (False, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (False, 3): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_RATE = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


class NcmError(Exception):
    def __init__(self, message: str, hint: str = "", code: str = "NCM"):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


def _unpad(b: bytes) -> bytes:
    if not b:
        return b
    n = b[-1]
    return b[:-n] if 1 <= n <= 16 else b


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    from Crypto.Cipher import AES

    return AES.new(key, AES.MODE_ECB).decrypt(data)


def _key_box(key_data: bytes) -> bytearray:
    """RC4 的 KSA，只换了初态（range(256)）和 key_data 的来源。"""
    box = bytearray(range(256))
    n = len(key_data) or 1
    c = last = off = 0
    for i in range(256):
        swap = box[i]
        c = (swap + last + key_data[off]) & 0xFF
        off = (off + 1) % n
        box[i] = box[c]
        box[c] = swap
        last = c
    return box


def _keystream(box: bytearray) -> bytes:
    """256 字节密钥流。PRGA 的 `j = (i + 1) & 0xFF` 只依赖 i 的低 8 位，
    所以整条流**周期正好是 256** —— 算一次就能反复用。"""
    out = bytearray(256)
    for i in range(256):
        j = (i + 1) & 0xFF
        out[i] = box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF]
    return bytes(out)


def _xor(buf: bytearray, key: bytes, offset: int = 0) -> None:
    """原地 XOR。走大整数按位异或，30MB 音频从"几十秒"降到毫秒级。

    `offset` 是"这段数据的第一个字节对应密钥流的第几格"，只在检测时用到。
    """
    n = len(buf)
    if not n:
        return
    off = offset & 0xFF
    key = key[off:] + key[:off]
    reps = (n + 255) // 256
    stream = (key * reps)[:n]
    buf[:] = (int.from_bytes(buf, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big")


def _decrypt_chunk(buf: bytearray, box: bytearray, offset: int = 0) -> None:
    _xor(buf, _keystream(box), offset)


def _read_u32(f, what: str) -> int:
    """读 4 字节长度字段。截断文件以前抛的是 struct.error（不是 NcmError），
    调用方只 catch NcmError，于是批量解包时一个残文件就让整批失败。"""
    raw = f.read(4)
    if len(raw) < 4:
        raise NcmError(f"文件在{what}之前就结束了（只剩 {len(raw)} 字节）",
                       hint="下载不完整，或者这不是 NCM 文件", code="TRUNCATED")
    return struct.unpack("<I", raw)[0]


def _read_exact(f, n: int, what: str) -> bytes:
    raw = f.read(n)
    if len(raw) != n:
        raise NcmError(f"{what}声明 {n} 字节，实际只有 {len(raw)}",
                       hint="文件被截断了", code="TRUNCATED")
    return raw


def _read_meta(f, want_cover: bool = False,
               facts: dict | None = None) -> tuple[dict, int, bytes, bytearray]:
    """读头、解出 meta，返回 (meta, 音频起始偏移, 封面字节, key_box)。

    顺手把 key_box 一起返回：调用方紧接着就要用它解音频，再读一遍密钥区纯属浪费。
    `want_cover=False` 时封面区只跳过不读 —— 它最大 32MB，而 keep 模式根本用不上；
    但**声明的长度**要写进 `facts["cover_len"]`，否则"这个文件有没有封面"就查不到了。
    """
    head = f.read(8)
    if head != MAGIC:
        raise NcmError(f"不是 NCM 文件：开头是 {head!r}，应为 {MAGIC!r}",
                       hint="确认扩展名没改错；别的软件私有的音频容器不走这里",
                       code="BAD_MAGIC")
    f.seek(2, 1)
    key_len = _read_u32(f, "核心密钥长度")
    if not 0 < key_len <= 1 << 20:
        raise NcmError(f"核心密钥长度异常：{key_len}", code="BAD_KEY")
    key_raw = bytearray(_read_exact(f, key_len, "核心密钥区"))
    for i in range(len(key_raw)):
        key_raw[i] ^= 0x64
    key_data = _unpad(_aes_ecb_decrypt(CORE_KEY, bytes(key_raw)))[17:]
    if not key_data:
        raise NcmError("核心密钥解出来是空的", hint="文件头可能被改过或版本不认", code="BAD_KEY")

    meta_len = _read_u32(f, "元数据长度")
    if meta_len > 1 << 22:
        raise NcmError(f"元数据长度异常：{meta_len}", code="BAD_META")
    meta_raw = bytearray(_read_exact(f, meta_len, "元数据区"))
    for i in range(len(meta_raw)):
        meta_raw[i] ^= 0x63
    meta: dict = {}
    if meta_len:
        try:
            plain = _unpad(_aes_ecb_decrypt(META_KEY, base64.b64decode(bytes(meta_raw)[22:])))
            meta = json.loads(plain.decode("utf-8")[6:])
        except Exception:  # noqa: BLE001 —— meta 坏了不该让音频也解不出来
            meta = {}

    f.seek(4, 1)          # crc32（不校验：它保护的是原文，这里拿不到原文）
    f.seek(5, 1)          # 固定间隔
    img_len = _read_u32(f, "封面长度")
    if facts is not None:
        facts["cover_len"] = img_len
    if img_len and want_cover:
        cover = f.read(min(img_len, 32 << 20))
    else:
        cover = b""
        if img_len:
            f.seek(img_len, 1)
    return meta, f.tell(), cover, _key_box(key_data)


def _mp3_frame_len(h: bytes) -> int:
    """按帧头算出这一帧的字节数。不是合法帧头返回 0。"""
    if len(h) < 4 or h[0] != 0xFF or (h[1] & 0xE0) != 0xE0:
        return 0
    ver = (h[1] >> 3) & 0x03          # 3=MPEG1, 2=MPEG2, 0=MPEG2.5, 1=保留
    layer_bits = (h[1] >> 1) & 0x03   # 3=I, 2=II, 1=III, 0=保留
    if ver == 1 or layer_bits == 0:
        return 0
    layer = 4 - layer_bits
    br_i = (h[2] >> 4) & 0x0F
    sr_i = (h[2] >> 2) & 0x03
    if br_i in (0, 15) or sr_i == 3:
        return 0
    br = _MP3_BITRATE[(ver == 3, layer)][br_i] * 1000
    sr = _MP3_RATE[ver][sr_i]
    pad = (h[2] >> 1) & 0x01
    if layer == 1:
        return (12 * br // sr + pad) * 4
    if layer == 3 and ver != 3:
        return 72 * br // sr + pad
    return 144 * br // sr + pad


def _is_mp3(prefix: bytes) -> bool:
    """裸 MP3：**连着两帧**都合法才算。

    只看一帧的话，同步字只有 11 bit；在 4KB 范围里逐字节试，假阳性概率约 86%，
    一旦误判就会从密文中间开始解，产出一个 0 音质的 mp3 还报成功。
    """
    n = _mp3_frame_len(prefix)
    if not n or n + 4 > len(prefix):
        return False
    return bool(_mp3_frame_len(prefix[n:n + 4]))


def _sniff(prefix: bytes) -> str:
    for sig, fmt in _SIGS:
        if prefix.startswith(sig):
            return fmt
    return "mp3" if _is_mp3(prefix) else ""


def _peek(f, pos: int, box: bytearray, size: int = 4096) -> tuple[str, bytes]:
    f.seek(pos)
    buf = bytearray(f.read(size))
    if not buf:
        return "", b""
    _decrypt_chunk(buf, box)
    return _sniff(bytes(buf)), bytes(buf)


def open_ncm(path: Path) -> dict:
    """只读地看一眼：meta、里面是什么格式、大小。给 probe 用，不写文件。"""
    facts: dict = {}
    with Path(path).open("rb") as f:
        # 不读封面正文，但要拿到它声明的长度（identify 会把这个数字显示出来）
        meta, pos, _cover, box = _read_meta(f, facts=facts)
        fmt, prefix = _peek(f, pos, box)
    return {"meta": meta, "format": fmt, "offset": pos,
            "cover_bytes": int(facts.get("cover_len") or 0),
            "prefix": prefix[:8].hex(" ")}


def decode_to(path: Path, dst: Path, *, progress=None, cancel=None) -> dict:
    """把 NCM 里的音频**原样**解到 dst（不转码），给预览/缓存用。

    和 `unpack` 的区别：不按元数据起名、不碰封面、不转码，只负责解密。
    输出名由调用方给（预览缓存按源文件指纹命名），因此同一个文件重复预览
    不会在缓存目录里堆出 `(1)(2)`。
    """
    path = Path(path)
    dst = Path(dst)
    with path.open("rb") as f:
        meta, pos, _cover, box = _read_meta(f)
        fmt, _prefix = _peek(f, pos, box)
        if not fmt:
            # 同 unpack：个别客户端把封面长度写错，音频起点要就近扫一段。
            for delta in range(-8, 4096):
                cand = pos + delta
                if cand < 0:
                    continue
                got, _ = _peek(f, cand, box)
                if got:
                    pos, fmt = cand, got
                    break
        if not fmt:
            raise NcmError("解出来的数据不像任何已知音频（不是 FLAC/MP3/OGG/WAV）",
                           hint="可能是更新的容器版本，或者文件本身不完整",
                           code="UNKNOWN_AUDIO")
        total = max(1, path.stat().st_size - pos)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_name(dst, "dec")
        written = 0
        try:
            with tmp.open("wb") as w:
                f.seek(pos)
                while True:
                    if cancel is not None and cancel.is_set():
                        raise NcmError("已取消", code="CANCELLED")
                    buf = bytearray(f.read(CHUNK))
                    if not buf:
                        break
                    _decrypt_chunk(buf, box)
                    w.write(buf)
                    written += len(buf)
                    if progress is not None:
                        progress(min(100.0, written / total * 100))
            if cancel is not None and cancel.is_set():
                raise NcmError("已取消", code="CANCELLED")
            tmp.replace(dst)
        except BaseException:
            _unlink_quiet(tmp)
            raise
    return {"out": dst, "format": fmt, "meta": meta, "bytes": written}


def _safe_name(text: str, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(text or "")).strip(" .")
    return name[:120] or fallback


def _tmp_name(target: Path, tag: str) -> Path:
    """同目录唯一临时名：pid + 线程 id + uuid，两个实例/线程同时解同一首歌也不碰。

    保留原扩展名（并放在最后）：ffmpeg 靠后缀判断封面/输出的容器格式。
    """
    return target.with_name(
        f".{target.stem}.{os.getpid()}.{threading.get_ident()}."
        f"{uuid.uuid4().hex[:8]}.{tag}{target.suffix}")


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _claim_target(target: Path) -> Path:
    """原子占一个最终文件名，返回已建好的空占位文件（绝不覆盖已有文件）。"""
    def _make(p: Path) -> bool:
        try:
            with p.open("xb"):
                pass
            return True
        except FileExistsError:
            return False
        except PermissionError:
            if os.path.lexists(str(p)):
                return False
            raise
        except IsADirectoryError:
            return False
        except OSError:
            raise

    if _make(target):
        return target
    for n in range(1, 1000):
        cand = target.with_name(f"{target.stem} ({n}){target.suffix}")
        if _make(cand):
            return cand
    raise NcmError("同名文件太多了，先清理输出目录再解",
                   hint="这里不会覆盖任何已有文件", code="NAME_CONFLICT")


def _ffmpeg_exe() -> str:
    raw = (os.getenv("FFMPEG_EXE") or "").strip()
    if raw and Path(raw).is_file():
        return raw
    return shutil.which("ffmpeg") or ""


def _transcode(src: Path, dst: Path) -> None:
    """把 src 转成 FLAC 到 dst：先写唯一临时文件，成功后再原子替换。"""
    exe = _ffmpeg_exe()
    if not exe:
        raise NcmError("要转成 FLAC 需要 ffmpeg，但没找到它",
                       hint="把 ffmpeg 放 PATH 里，或者 target 选 keep 直接拿原始格式",
                       code="NO_FFMPEG")
    tmp = _tmp_name(dst, "flac")
    try:
        try:
            proc = subprocess.run(
                [exe, "-y", "-loglevel", "error", "-i", str(src),
                 "-c:a", "flac", str(tmp)],
                capture_output=True, timeout=600, env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as e:
            raise NcmError("ffmpeg 转码超时（600 秒），已终止并清理半成品",
                           hint="target 选 keep 可以直接拿里面原有的格式",
                           code="TRANSCODE_TIMEOUT") from e
        except OSError as e:
            raise NcmError(f"ffmpeg 启动失败：{e}",
                           hint="检查 FFMPEG_EXE 或 PATH 里的 ffmpeg 是否可用",
                           code="NO_FFMPEG") from e
        try:
            size = tmp.stat().st_size if tmp.is_file() else 0
        except OSError:
            size = 0
        if proc.returncode != 0 or size <= 0:
            tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            raise NcmError("ffmpeg 转码失败：" + (tail[0] if tail else f"exit {proc.returncode}"),
                           hint="target 选 keep 可以直接拿里面原有的格式",
                           code="TRANSCODE")
        try:
            os.replace(tmp, dst)
        except OSError as e:
            raise NcmError(f"转码结果改名失败：{e}", code="TRANSCODE") from e
    finally:
        # 成功时 tmp 已被 replace 走；失败/超时/被打断时这里清掉半成品。
        _unlink_quiet(tmp)


def _attach_cover(media: Path, cover: bytes) -> str:
    """把封面嵌进转码后的文件（FLAC/MP3 都支持 attached_pic）。

    只对**转码产物**做：`keep` 承诺的是"和里面那份音频逐字节一致"，
    往里塞封面就破坏了这个承诺。失败不算错误 —— 音频是对的，少张图而已。
    """
    exe = _ffmpeg_exe()
    if not exe or not cover or len(cover) < 64:
        return ""
    pic = _tmp_name(media.with_suffix(".jpg"), "cover")
    tmp_out = _tmp_name(media, "coverout")
    try:
        pic.write_bytes(cover)
        try:
            proc = subprocess.run(
                [exe, "-y", "-loglevel", "error", "-i", str(media), "-i", str(pic),
                 "-map", "0:a", "-map", "1", "-c", "copy",
                 "-disposition:v", "attached_pic",
                 "-metadata:s:v", "title=Album cover",
                 "-metadata:s:v", "comment=Cover (front)", str(tmp_out)],
                capture_output=True, timeout=600, env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (subprocess.TimeoutExpired, OSError):
            return ""
        if proc.returncode != 0 or not tmp_out.is_file():
            return ""
        try:
            os.replace(tmp_out, media)
        except OSError:
            return ""
        return f"已把封面（{len(cover) // 1024} KB）嵌进去"
    except OSError:
        return ""
    finally:
        _unlink_quiet(pic)
        _unlink_quiet(tmp_out)


def unpack(path: Path, out_dir: Path, target: str = "keep") -> dict:
    """解一个文件。target: keep（保持原格式）/ flac（要 FLAC，必要时转码）。

    返回 {out, format, meta, cover, transcoded, notes}。
    """
    path = Path(path)
    out_dir = Path(out_dir)
    notes: list[str] = []
    want_raw = str(target or "").strip().lower()
    if want_raw not in ("", "keep", "flac"):
        raise NcmError(f"target 只能是 keep 或 flac，收到 {target!r}",
                       hint="keep = 解出来是什么就给什么；flac = 必要时转码",
                       code="BAD_ARGS")
    with path.open("rb") as f:
        # 只有要转码时才需要封面（转完嵌进去）；keep 模式下读它纯属浪费 32MB
        meta, pos, cover, box = _read_meta(f, want_cover=want_raw == "flac")
        fmt, _prefix = _peek(f, pos, box)
        if not fmt:
            # 封面长度字段有几个版本（个别客户端把图片长度写成 0，但帧长度不为 0）。
            # 与其猜，不如在音频起点附近扫一小段，找第一个"解出来像音频"的位置。
            # 判定必须是强证据（4 字节签名，或连着两帧合法的 MP3）—— 只看同步字
            # 的 11 bit 时，4KB 扫下来假阳性是大概率事件。
            for delta in range(-8, 4096):
                cand = pos + delta
                if cand < 0:
                    continue
                got, _ = _peek(f, cand, box)
                if got:
                    pos, fmt = cand, got
                    notes.append(f"音频起点比标准布局偏移 {delta:+d} 字节（客户端变体）")
                    break
        if not fmt:
            raise NcmError("解出来的数据不像任何已知音频（不是 FLAC/MP3/OGG/WAV）",
                           hint="可能是更新的容器版本，或者文件本身不完整",
                           code="UNKNOWN_AUDIO")

        base = meta.get("musicName") or path.stem
        artist = meta.get("artist") or []
        if isinstance(artist, list) and artist:
            first = artist[0]
            artist_name = first[0] if isinstance(first, (list, tuple)) and first else str(first)
        else:
            artist_name = str(artist or "")
        # 命名跟着网易云自己导出的 .lrc 走：`歌手 - 曲名`，
        # 反过来的话目录里音频和歌词对不上号。
        stem = _safe_name(f"{artist_name} - {base}" if artist_name else base, path.stem)

        want = "flac" if want_raw == "flac" else fmt
        out_dir.mkdir(parents=True, exist_ok=True)
        # **任何模式都先写唯一临时文件**：keep 模式也一样。直接写成品时，
        # 同名并发/中途失败会留下半截音频，或被另一个进程覆盖。
        raw_tmp = _tmp_name(out_dir / f"{stem}.{fmt}", "raw")
        try:
            with raw_tmp.open("wb") as w:
                f.seek(pos)
                while True:
                    buf = bytearray(f.read(CHUNK))
                    if not buf:
                        break
                    _decrypt_chunk(buf, box)
                    w.write(buf)
        except BaseException:
            _unlink_quiet(raw_tmp)
            raise

    transcoded = False
    out = raw_tmp
    try:
        if want != fmt:
            final = _claim_target(out_dir / f"{stem}.{want}")
            try:
                _transcode(raw_tmp, final)
            except NcmError as e:
                # 转码失败时**不能**把已经解好的音频删掉。
                # 删掉空占位和半截 flac，把原始音频原子改名成正式文件留下。
                _unlink_quiet(final)
                try:
                    keep = _claim_target(out_dir / f"{stem}.{fmt}")
                except NcmError:
                    keep = raw_tmp
                    raw_tmp = None
                else:
                    try:
                        os.replace(raw_tmp, keep)
                        raw_tmp = None
                    except OSError:
                        _unlink_quiet(keep)
                        keep = raw_tmp
                        raw_tmp = None
                notes.append(f"要 {want.upper()} 但转码失败（{e.message}）；"
                             f"原始 {fmt.upper()} 已保留：{keep.name}")
                return {"out": keep, "format": fmt, "source_format": fmt, "meta": meta,
                        "cover": cover, "transcoded": False, "degraded": True,
                        "notes": notes}
            _unlink_quiet(raw_tmp)              # 中间那份原始音频不留在成品目录
            raw_tmp = None
            out = final
            transcoded = True
            notes.append(f"里面是 {fmt.upper()}，按要求转成了 {want.upper()}（有损转无损，音质不会变好）")
            if cover:
                note = _attach_cover(final, cover)
                if note:
                    notes.append(note)
        else:
            final = _claim_target(out_dir / f"{stem}.{fmt}")
            try:
                os.replace(raw_tmp, final)
            except OSError:
                _unlink_quiet(final)
                raise
            raw_tmp = None
            out = final
    finally:
        if raw_tmp is not None:
            _unlink_quiet(raw_tmp)

    return {"out": out, "format": fmt if not transcoded else want,
            "source_format": fmt, "meta": meta, "cover": cover,
            "transcoded": transcoded, "degraded": False, "notes": notes}
