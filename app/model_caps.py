"""检测当前模型能不能直接"听"音频、"看"图片。

## 为什么需要这一步

音视频处理要先分清两件事，混在一起用户就会拿到错误的期待：

| 用户想干的 | 靠谁 | 与模型有关吗 |
|---|---|---|
| 裁一段、提取音轨、抓一张画面 | **工具**在干活（mpv） | 无关，任何模型都能指挥 |
| "这段录音说了什么"、"这个视频讲什么" | **模型**要真的收到音频/画面 | 有关，取决于模型收不收 |

不先分清，用户问"这视频讲什么"时，模型只能硬着头皮编 —— 它根本没收到过画面。

## 为什么每个模型只测一次

检测要发两次**真实**请求（一个 0.1 秒静音音频、一个 1×1 像素图片），
既花钱又花时间（推理模型一次能想十几秒）。而"某个模型收不收音频"是个稳定事实，
不会隔一分钟变一次。所以结果按 `模型@接口地址` 落盘，命中就不再测。

接口地址也进键：同一个模型名，走官方网关和走第三方中转，能力可能不一样。

## 三态，不是两态

检测本身可能失败（网络断了、网关 500、超时）。那种情况**不能**记成"不支持"——
下次还得再试。所以返回值是 `True` / `False` / `None`（未知，不缓存）。
"""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import wave
from pathlib import Path

CACHE_NAME = "model_caps.json"
# 媒体工具会并发探测不同模型，读-改-写必须串起来
_CACHE_LOCK = threading.Lock()

# 1×1 透明 PNG。手写死在这里而不是让技能去生成：检测是主程序的事，
# 不该因为"技能没装 pillow"就测不了。
_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _silent_wav(seconds: float = 0.1, rate: int = 8000) -> bytes:
    """一小段静音 WAV。用静音是因为我们只测"收不收"，不测"听不听得懂"。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


def cache_path(cfg) -> Path:
    return Path(getattr(cfg, "workspace", Path("."))) / "cache" / CACHE_NAME


def cache_key(cfg) -> str:
    """模型 + 接口地址。同一个模型名走不同网关，能力可能不同。"""
    model = str(getattr(cfg, "model", "") or "").strip()
    base = str(getattr(cfg, "base_url", "") or "").strip().rstrip("/")
    return f"{model}@{base}"


def load(cfg) -> dict | None:
    """读缓存。没有/坏了都返回 None（缓存坏了绝不能挡住功能）。"""
    try:
        data = json.loads(cache_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    item = (data or {}).get(cache_key(cfg))
    return item if isinstance(item, dict) else None


def save(cfg, item: dict) -> None:
    """读-改-写整段加锁 + 临时文件原子替换。

    媒体工具会并发探测：不加锁的话，两个模型的结果各自读到旧文件、各自写回，
    后写的那条把前一条抹掉。直接 write_text 又是"先截断再写"，
    写到一半崩掉整个缓存就成半截 JSON —— 下次全量重测，每个模型多烧三次请求。
    """
    path = cache_path(cfg)
    with _CACHE_LOCK:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(current, dict):
                current = {}
        except (OSError, ValueError):
            current = {}
        current[cache_key(cfg)] = item
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass          # 写不进去不影响这次运行，只是下次还得再测


def _probe(client, model: str, content, timeout: float = 60.0) -> tuple[bool | None, str]:
    """发一次极小请求。返回（True=收 / False=不收 / None=说不准，错误摘要）。

    **不能只看状态码**。实测这个网关对"不认识的内容类型"回的是
    `500 upstream - Internal Server Error`，而不是规范要求的 400 ——
    和"网关真的挂了"长得一模一样。所以真正判定要靠调用方做对照：
    纯文本能通、带媒体不通，才说明是媒体本身不被接受。
    """
    try:
        client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": content}],
            max_tokens=8,
            timeout=timeout,
        )
        return True, ""
    except Exception as e:  # noqa: BLE001 —— 这里就是要"什么错都别炸"
        # 走 llm 里那份解析：不同 SDK 版本状态码挂的字段不一样（status_code /
        # response.status_code），这里只试一个字段的话，所有探测都会变成"说不准"，
        # 于是永远落不了盘、每次调用都重测。
        from .llm import _http_status

        status = _http_status(e)
        brief = f"{type(e).__name__}({status}): {str(e)[:120]}".replace("\n", " ")
        # 鉴权/限流：跟内容无关，这次测不出来
        if status in (401, 403, 429):
            return None, brief
        if isinstance(status, int) and 400 <= status < 500:
            return False, brief          # 规范实现：明确拒绝
        return None, brief               # 5xx / 超时 / 连接错误：先当"说不准"


def _judge(media: tuple[bool | None, str], text_ok: bool) -> tuple[bool | None, str]:
    """把"媒体请求的结果"和"文本请求的结果"合起来下结论。

    文本通、媒体不通 → 媒体不支持（这正是不支持时的典型表现）；
    文本也不通 → 网关本身有问题，什么都别判断。
    """
    ok, brief = media
    if ok is True:
        return True, ""
    if ok is False:
        return False, brief
    if text_ok:
        # 文本能过说明网关活得好好的，那这次失败就是媒体内容引起的
        return False, brief
    return None, brief


def detect(cfg, force: bool = False) -> dict:
    """检测并缓存。返回 `{audio, vision, at, model, note}`。

    `audio` / `vision` 取 `True` / `False` / `None`（未知）。
    两个都未知时**不写缓存**（下次再试）；至少一个已知才落盘。

    顺序是：先花一次最便宜的纯文本请求确认"网关是通的"，再把两个媒体探测
    **并发**发出去。串行要三十多秒，并发十几秒 —— 首次使用只吃一次这个成本。
    """
    item = None if force else load(cfg)
    if item is not None:
        return item

    result: dict = {"model": str(getattr(cfg, "model", "") or ""),
                    "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if getattr(cfg, "mock", False):
        result.update({"audio": None, "vision": None, "note": "离线模式，不检测"})
        return result

    # 复用主程序已经建好的客户端（按 key+base_url 缓存），别为一次检测再开一个连接池
    from .llm import LLM

    client = LLM(cfg)._client_or_raise()

    text_ok, text_err = _probe(client, cfg.model, "只回复 ok")
    if text_ok is not True:
        result.update({"audio": None, "vision": None,
                       "note": f"网关没通，无法判断：{text_err}"})
        return result

    audio_b64 = base64.b64encode(_silent_wav()).decode("ascii")
    image_uri = "data:image/png;base64," + base64.b64encode(_PIXEL_PNG).decode()

    def ask_audio():
        return _probe(client, cfg.model, [
            {"type": "text", "text": "只回复 ok"},
            {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}},
        ])

    def ask_image():
        return _probe(client, cfg.model, [
            {"type": "text", "text": "只回复 ok"},
            {"type": "image_url", "image_url": {"url": image_uri}},
        ])

    # 两个媒体探测并发：串行要三十多秒，用户会以为卡死了
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa, fv = pool.submit(ask_audio), pool.submit(ask_image)
        audio_raw, vision_raw = fa.result(), fv.result()

    audio, audio_brief = _judge(audio_raw, True)
    vision, vision_brief = _judge(vision_raw, True)
    result["audio"], result["vision"] = audio, vision
    if audio is None and vision is None:
        result["note"] = "两个探测都没结论，下次再试"
        return result
    if audio_brief or vision_brief:
        result["note"] = (audio_brief or vision_brief)[:200]
    save(cfg, result)
    return result


def brief(caps: dict | None) -> str:
    """一句短的，能拼在工具 summary 后面的。

    为什么不直接用 `describe()`：那段是给 notes / 详细说明看的，几十个字。
    拼进 summary 会把"发生了什么"淹掉 —— summary 只有一行的地方。
    """
    if not caps:
        return ""
    audio, vision = caps.get("audio"), caps.get("vision")
    if audio is True:
        return ""
    if audio is None and vision is None:
        return ""
    if vision is True:
        return "当前模型听不了音频，只能做机械处理"
    return "当前模型不能直接听/看音视频，只能做机械处理"


def describe(caps: dict | None) -> str:
    """把检测结果翻成一句人话。能处理就返回空串（不打扰用户）。"""
    if not caps:
        return ""
    audio, vision = caps.get("audio"), caps.get("vision")
    if audio is None and vision is None:
        return ""
    if audio is True:
        return ""                  # 能直接听，没什么要提醒的
    if vision is True:
        return ("当前模型听不了音频（能看图片）：录音我只能做机械处理——裁剪、提取音轨、"
                "看波形时长；要它「听内容」，得先转成文字，或换一个支持音频输入的模型。")
    if audio is False and vision is False:
        return ("当前模型既不能听音频也不能看图片：音视频我只能做机械处理"
                "（裁剪、提取音轨、抓帧），没法判断里面是什么内容。"
                "想让它理解画面或声音，需要换一个支持音频/图片输入的模型。")
    return ""
