"""网易云音乐：搜索、推荐、取播放地址、代理音频流。

为什么要有这一层，而不是让 `<audio>` 直接指向网易的 mp3：

1. **播放地址是短时的**（约 20 分钟过期，且带一串 token），必须每次现取；
2. **地址有时是 http://**，页面将来若走 https 会被当混合内容拦掉；
3. **要透传 Range**，否则进度条拖不动、只能从头播；
4. **要能说清楚为什么放不了** —— VIP、下架、站点异常在 `<audio>` 里都表现成
   一句 "无法播放"，用户不知道该换歌还是等一会儿。

接口都是免登录的网页版公开接口，只读，不涉及账号：

| 用途 | 接口 |
|---|---|
| 搜索 | `POST /api/search/get/web`（表单 `s=`），失败退回 `cloudsearch/pc` |
| 推荐 | `api/personalized/newsong`，失败退回热歌榜歌单 `3778678` |
| 详情 | `api/song/detail?ids=[id]` |
| 播放地址 | `api/song/enhance/player/url?ids=[id]&br=` |

播放地址的返回里 `data[0].code` 才是关键：`200` 有地址，`-110` 需要 VIP，
`404` 无版权/已下架。这三种要分开报，否则用户只会看到"播放失败"。

## 外部来源与许可

- **无第三方代码**：请求、签名参数拼接、Range 透传、错误分类全是本文件自写，
  只用标准库（urllib / json / threading）。
- **接口来源**：上表那几个端点并非网易云公开文档里的 API，而是社区长期讨论、
  被多个开源项目（如 NeteaseCloudMusicApi 一类）整理过的**网页版内部接口**。
  这里只沿用了「路径 + 参数名 + 返回码语义」这些事实性约定，没有拷贝任何实现代码，
  也没有引入对应项目的依赖。
- **合规**：接口免登录、只读，不触碰账号与版权内容；音频流只做代理转发给本机
  `<audio>` 播放，不落盘、不二次分发。曲目版权归网易云音乐及权利人，
  仅供本机个人试听。接口随时可能变更或收紧，失效时表现为 `SITE_ERROR`。
- 界面上的入口图标是官方商标描摹，见 `web/index.html` 顶部注释第 3 条。
"""

from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# Referer 与 Cookie 都是必需的：少了 os=pc，播放地址接口会直接回 -110
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://music.163.com/",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cookie": "os=pc; appver=8.9.70; osver=Microsoft-Windows-10; deviceId=laser",
}

TIMEOUT = 12.0
# 播放地址缓存：同一首歌反复拖进度条时不必每次都去网易问一遍
_URL_TTL = 600.0
_url_cache: dict[int, tuple[float, str]] = {}
_cache_lock = threading.Lock()

# ── 推荐池 ──────────────────────────────────────────────────────
# 为什么要缓存一个"池子"而不是每次直接调推荐接口：
# 网易云的 `personalized/newsong` 一天只换几批，放 12 首就是固定那 12 首 ——
# 用户按"刷新"看到一模一样的东西，会以为按钮坏了。
# 现在一次拉两个源（推荐 50 + 热歌榜 100）攒成一个池子，每次从里面随机抽，
# 并且排掉刚给过的 —— 连点五次能看到五批不同的歌。
_POOL_TTL = 300.0
_pool: list[dict] = []
_pool_at: float = 0.0
_pool_lock = threading.Lock()
# 最近发出去过的歌：避免"刷一下又刷回来同一首"
_recent: list[int] = []
_RECENT_MAX = 40


class MusicError(Exception):
    """带错误码的音乐错误。码要能区分"换一首"和"等一会儿"。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------- HTTP

def _open(url: str, data: bytes | None = None, extra: dict | None = None,
          timeout: float = TIMEOUT):
    headers = dict(HEADERS)
    if extra:
        headers.update({k: v for k, v in extra.items() if v})
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        # 带上接口名：403 时能分辨是搜索被限流还是播放地址接口变了
        where = _short_url(url)
        raise MusicError("SITE_ERROR", f"网易云返回 {e.code}（{where}），站点可能临时异常", 502) from e
    except urllib.error.URLError as e:
        raise MusicError("NET_ERROR", f"连不上网易云：{e.reason}", 502) from e
    except TimeoutError as e:
        raise MusicError("NET_ERROR", "连网易云超时了，稍后再试", 504) from e


def _short_url(url: str) -> str:
    """`https://music.163.com/api/song/enhance/player/url?...` → `song/enhance/player/url`"""
    try:
        path = "/" + urllib.parse.urlsplit(url).path.strip("/")
        if "/api/" in path:                      # 网易的 API 都在 /api/ 下，取后半段更短也更好认
            path = path.split("/api/", 1)[1]
        return path.strip("/")[:40] or urllib.parse.urlsplit(url).netloc
    except (ValueError, IndexError):
        return "未知接口"


def _json(url: str, data: bytes | None = None) -> dict:
    with _open(url, data=data) as r:
        raw = r.read()
    try:
        out = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as e:
        raise MusicError("SITE_ERROR", "网易云返回的不是 JSON，接口可能改版了", 502) from e
    if not isinstance(out, dict):
        raise MusicError("SITE_ERROR", "网易云返回格式不认识", 502)
    return out


# ---------------------------------------------------------------- 解析（纯函数，便于自测）

def _artists(song: dict) -> str:
    names = []
    for a in song.get("artists") or song.get("ar") or []:
        if isinstance(a, dict) and a.get("name"):
            names.append(str(a["name"]))
    if not names:
        for a in song.get("artist", []) if isinstance(song.get("artist"), list) else []:
            if isinstance(a, dict) and a.get("name"):
                names.append(str(a["name"]))
    return ", ".join(names) or "未知歌手"


def to_item(song: dict) -> dict:
    """把网易的 song 结构压成界面要的形状。

    搜索、推荐、详情三个接口的字段名不完全一样（`artists` vs `ar`、
    `album` vs `al`、`duration` vs `dt`），在这里统一掉，
    前端就不用为每个来源写一套兼容。
    """
    album = song.get("album") or song.get("al") or {}
    dur = song.get("duration") or song.get("dt") or 0
    fee = song.get("fee")
    try:
        fee = int(fee) if fee is not None else -1
    except (TypeError, ValueError):
        fee = -1
    return {
        "id": int(song.get("id") or 0),
        "name": str(song.get("name") or "").strip() or "(无标题)",
        "artists": _artists(song),
        "album": str((album or {}).get("name") or ""),
        "duration_ms": int(dur or 0),
        "duration": _mmss(int(dur or 0)),
        "vip": fee == 1,          # 列表上标个小 VIP，点了也允许试
    }


def _mmss(ms: int) -> str:
    if ms <= 0:
        return ""
    sec = ms // 1000
    return f"{sec // 60}:{sec % 60:02d}"


def parse_search(data: dict) -> list[dict]:
    """搜索结果 → item 列表。三种嵌套（result.songs / result.song / songs）都认。"""
    result = data.get("result") if isinstance(data.get("result"), dict) else {}
    songs = (
        (result or {}).get("songs")
        or (result or {}).get("song")
        or data.get("songs")
        or []
    )
    return [to_item(s) for s in songs if isinstance(s, dict) and s.get("id")]


def parse_recommend(data: dict) -> list[dict]:
    """推荐新歌 → item 列表。`personalized/newsong` 外面多包了一层 song。"""
    out = []
    for row in data.get("result") or []:
        if not isinstance(row, dict):
            continue
        song = row.get("song") if isinstance(row.get("song"), dict) else row
        if song.get("id"):
            out.append(to_item(song))
    return out


def classify_play(data: dict) -> tuple[str, str | None]:
    """播放地址接口的返回 → (状态, 地址)。

    状态：`ok` / `vip` / `gone` / `denied`。
    这里不能只看 `data[0].url` 是否为空 —— 空的原因有三种，报错要说清楚。
    """
    rows = data.get("data") or []
    row = rows[0] if rows and isinstance(rows[0], dict) else {}
    url = row.get("url")
    try:
        code = int(row.get("code")) if row.get("code") is not None else 0
    except (TypeError, ValueError):
        code = 0
    try:
        fee = int(row.get("fee")) if row.get("fee") is not None else -1
    except (TypeError, ValueError):
        fee = -1

    if url and code in (0, 200):
        return "ok", str(url)
    if code == -110 or (fee == 1 and not url):
        return "vip", None
    if code == 404:
        return "gone", None
    if not rows:
        return "denied", None
    return "denied", None


# ---------------------------------------------------------------- 业务

def search(keyword: str, limit: int = 12) -> list[dict]:
    kw = (keyword or "").strip()
    if not kw:
        raise MusicError("BAD_ARGS", "要搜点什么？歌名、歌手或歌曲 id 都行")
    limit = max(1, min(int(limit), 30))
    body = urllib.parse.urlencode(
        {"s": kw, "type": 1, "limit": limit, "offset": 0, "total": "true", "csrf_token": ""}
    ).encode()

    items: list[dict] = []
    try:
        items = parse_search(_json("https://music.163.com/api/search/get/web", data=body))
    except MusicError:
        items = []
    if not items:
        # 老接口偶尔空返回，换 cloudsearch 再试一次（两套接口的关键词匹配略有差异）
        qs = urllib.parse.urlencode(
            {"s": kw, "type": 1, "limit": limit, "offset": 0, "csrf_token": ""}
        )
        try:
            items = parse_search(_json(f"https://music.163.com/api/cloudsearch/pc?{qs}"))
        except MusicError:
            items = []
    return items


def _fetch_pool() -> list[dict]:
    """真去网上拉一遍候选池（推荐 50 + 热歌榜 100，按 id 去重）。"""
    pool: list[dict] = []
    seen: set[int] = set()

    def take(items: list[dict]) -> None:
        for it in items:
            sid = it.get("id")
            if isinstance(sid, int) and sid not in seen:
                seen.add(sid)
                pool.append(it)

    try:
        take(parse_recommend(
            _json("https://music.163.com/api/personalized/newsong?"
                  "limit=50&type=recommend")
        ))
    except MusicError:
        pass

    try:
        data = _json("https://music.163.com/api/playlist/detail?id=3778678&n=100")
        tracks = ((data.get("result") or {}).get("tracks")) or []
        take([to_item(t) for t in tracks if isinstance(t, dict) and t.get("id")])
    except MusicError:
        pass
    return pool


def _candidate_pool() -> list[dict]:
    """攒候选池：个性化推荐 + 热歌榜，按 id 去重。

    两个源的意义不同 —— 推荐给"可能没听过"的，热歌榜兜住"接口抽风时也有歌"。
    池子只拉一次，之后五分钟内都是本地随机，所以连点"刷新"是瞬间出结果。
    """
    global _pool, _pool_at

    with _pool_lock:
        if _pool and (time.monotonic() - _pool_at) < _POOL_TTL:
            return _pool

    # **拉取在锁外**：这一步是网络（正常几百毫秒，网差时能到十几秒）。
    # 持锁去拉的话，第二个人点"换一批"就得一直等到第一个拉完，界面像卡死。
    # 宁可两边各拉一次（内容一样、谁后到谁覆盖），也别让人等。
    pool = _fetch_pool()
    with _pool_lock:
        if pool:
            _pool = pool
            _pool_at = time.monotonic()
        # 拉失败但手上还有过期的旧池子，就先用着 —— 总比空列表强
        return _pool


def recommend(limit: int = 12, fresh: bool = True) -> list[dict]:
    """推荐一批歌。`fresh=True` 时保证和刚给过的那批不重样。

    "不重样"的实现是排除最近发过的 id，但**不排到池子见底**：
    如果排完剩下的不够 limit，就还用整个池子 —— 否则刷到第五次时，
    用户会看到比第一次更少的歌（那种"越刷越少"比"重复"更让人困惑）。
    """
    # 这里只读 _recent，写入在下面调用的辅助函数里，不需要 global
    limit = max(1, min(int(limit), 30))
    pool = _candidate_pool()
    if not pool:
        # 池子空 = 两个源都挂了。这时候抛出去，让界面说"取推荐失败"，
        # 而不是回一个空列表让用户以为"今天没有歌"。
        raise MusicError("NET_ERROR",
                         "取不到推荐（网易云的推荐和热歌榜都没响应），稍后再试", 502)

    candidates = pool
    if fresh:
        with _pool_lock:
            recent = set(_recent)
        fresh_items = [x for x in pool if x.get("id") not in recent]
        if len(fresh_items) >= limit:
            candidates = fresh_items

    pick = random.sample(candidates, min(limit, len(candidates)))

    with _pool_lock:
        _recent.extend(x["id"] for x in pick if isinstance(x.get("id"), int))
        if len(_recent) > _RECENT_MAX:
            del _recent[:-_RECENT_MAX]
    return pick


def detail(song_id: int) -> dict:
    sid = _check_id(song_id)
    data = _json(f"https://music.163.com/api/song/detail?ids=[{sid}]")
    songs = data.get("songs") or []
    if not songs:
        raise MusicError("NOT_FOUND", f"找不到 id={sid} 这首歌，确认一下编号", 404)
    return to_item(songs[0])


def _check_id(song_id) -> int:
    try:
        sid = int(str(song_id).strip())
    except (TypeError, ValueError):
        raise MusicError("BAD_ARGS",
                         "歌曲 id 必须是数字（网易云歌曲页地址里的那段）") from None
    if sid <= 0:
        raise MusicError("BAD_ARGS", "歌曲 id 不对")
    return sid


def playable_url(song_id: int, br: int = 128000) -> str:
    """取一个能直接播的地址；放不了就抛 MusicError（带码）。"""
    sid = _check_id(song_id)
    now = time.time()
    with _cache_lock:
        hit = _url_cache.get(sid)
    if hit and now - hit[0] < _URL_TTL:
        return hit[1]

    data = _json(f"https://music.163.com/api/song/enhance/player/url?ids=[{sid}]&br={br}")
    state, url = classify_play(data)
    if state == "ok" and url:
        with _cache_lock:
            _url_cache[sid] = (time.time(), url)
            if len(_url_cache) > 64:
                for k in sorted(_url_cache, key=lambda k: _url_cache[k][0])[:32]:
                    _url_cache.pop(k, None)
        return url
    if state == "vip":
        raise MusicError("VIP", "这首歌需要网易云 VIP 才能播，换一首免费的吧", 403)
    if state == "gone":
        raise MusicError("GONE", "这首歌在网易云已下架或没有版权", 404)
    raise MusicError("UNAVAILABLE", "这首歌暂时拿不到播放地址（可能限地区），换一首试试", 409)


def open_stream(song_id, range_header: str | None = None):
    """打开音频流。返回 (response, content_type)。

    Range 原样透传：不传的话浏览器拿不到 206，进度条就拖不动。

    这里有一层重试，原因是实测出来的：播放地址带签名，而网易有时会回一个
    **已经快过期**的地址（同一首歌第二次请求拿到的路径时间戳可能是几十秒前的）。
    这时 CDN 直接 403，看起来像"这首歌放不了"，其实重取一次地址就好。
    所以 403/401 一律清掉缓存、重新取地址再试一次；还不行才报错。
    """
    extra = {"Range": range_header} if range_header else None
    url = playable_url(song_id)
    try:
        resp = _open(url, extra=extra, timeout=20)
    except MusicError as e:
        if "403" not in e.message and "401" not in e.message:
            raise
        sid = _check_id(song_id)
        with _cache_lock:
            _url_cache.pop(sid, None)
        fresh = playable_url(sid)
        if fresh == url:
            raise _denied(sid, e) from e
        try:
            resp = _open(fresh, extra=extra, timeout=20)
        except MusicError as e2:
            raise _denied(sid, e2) from e2
    ctype = resp.headers.get("Content-Type") or "audio/mpeg"
    return resp, ctype


def _denied(sid: int, _cause: Exception) -> MusicError:
    # 原始异常只用于"确实出事了"这个判断，用户文案不带技术细节 —— 故参数名加下划线
    """CDN 直接 403 时的收尾判断。

    VIP 歌曲网易也会给一个"看起来正常"的地址，但真去拉就被拒 —— 这时
    去问一次详情里的 fee，能把它翻译成"需要 VIP"，而不是含糊的"被拒绝"。
    查不到详情就按普通失败报，不额外制造一次可能失败的请求。
    """
    try:
        item = detail(sid)
    except MusicError:
        item = {}
    if item.get("vip"):
        return MusicError("VIP", "这首歌需要网易云 VIP 才能播，换一首免费的吧", 403)
    return MusicError("DENIED", "网易云拒绝了播放请求（链接可能已失效），换一首或稍后再试", 403)


def chunk(resp, size: int = 65536):
    """把 urllib 的响应切成块，交给 StreamingResponse。

    客户端断开时这里会抛异常，`finally` 里必须关掉上游 —— 否则
    用户每拖一次进度条就漏一个连接。
    """
    try:
        while True:
            buf = resp.read(size)
            if not buf:
                break
            yield buf
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
