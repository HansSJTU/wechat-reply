"""Douyin (抖音) shared links: short-link resolution, WebKit detail fallback, image vision summary, and video summary.

Shared `v.douyin.com/xxxx` links resolve via HTTP 302 (`net.resolve_url`) to `iesdouyin.com/share/video|note|slides/<id>`
or `www.douyin.com/video|note/<id>`.
  1. Fast path: fetch `https://www.iesdouyin.com/share/<kind>/<id>/` with an iOS Safari UA and parse
     `window._ROUTER_DATA` (or `<script id="RENDER_DATA">`) when Douyin includes `videoInfoRes` / `noteInfoRes`.
  2. WebKit fallback: when Douyin's Argus pre-handler strips `videoInfoRes` from the anonymous share page,
     load `https://www.douyin.com/video/<id>` in the ephemeral offscreen macOS WKWebView helper (`webfetch`)
     and capture `/aweme/v1/web/aweme/detail/` signed by Douyin's own frontend scripts.
  3. Media summaries:
     - 图文作品 (`note`): summarize caption + up to `[links.douyin] max_images` images with the vision LLM.
     - 视频作品 (`video`, `0 < duration <= [video] max_duration_seconds`): download the compact H.264 MP4 into
       `data/media/` (SSRF-checked) and summarize it with the `[video]` model via `sites.summarize_video()`.
"""
import re
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from ai import keys

from ..core import schema
from ..core.log import log
from ..infra import markup, net, runtime, textutil, webfetch, weblogin
from ..infra.markup import meta
from ..infra.net import UA_DESKTOP, UA_IOS, https
from ..media import images, videos
from . import sites

DOUYIN_COOKIE_HOSTS = ("douyin.com",)
DOUYIN_HOSTS = (*DOUYIN_COOKIE_HOSTS, "iesdouyin.com")
DOUYIN_SHORT_HOSTS = ("v.douyin.com",)
_SESSION_COOKIES = (
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard",
    "uid_tt", "uid_tt_ss", "odin_tt", "ttwid", "passport_csrf_token",
)
_SIGNIN_URL = "https://www.douyin.com/"
_DETAIL_API_MATCH = "/aweme/v1/web/aweme/detail/"
_VIDEO_RE = re.compile(r"^/(?:share/)?video/(\d+)")
_NOTE_RE = re.compile(r"^/(?:share/)?(?:note|slides)/(\d+)")
_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*")
_HASHTAG_RE = re.compile(r"#[^\s#]+")
_GENERIC_TITLE_RE = re.compile(r"在?抖音[\s\-–—，,|]*记录美好生活.*|抖音短视频|抖音")
MAX_VIDEO_URLS = 4  # a post lists ~20 (every bit rate on 3 hosts); each one tried may take a whole download timeout
SHORT_CAPTION = 20  # body_length() below this (e.g. only #tags): the caption says nothing, the media is the post

IMAGE_SUMMARY_PROMPT = sites.image_summary_prompt(
    "这条抖音图文作品", "标题、配文", "这条作品", "抖音", key="关键信息或步骤", extra=""
)


def is_short_host(host: str | None) -> bool:
    return net.host_in(host, DOUYIN_SHORT_HOSTS)


def parse_url(url: str) -> dict | None:
    """Identify a Douyin video or 图文 note URL (`kind`: 'video' | 'note', `id`)."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if not net.host_in(host, DOUYIN_HOSTS) or is_short_host(host):
        return None
    path = p.path or ""
    if (m := _VIDEO_RE.match(path)):
        return {"kind": "video", "id": m.group(1)}
    if (m := _NOTE_RE.match(path)):
        return {"kind": "note", "id": m.group(1)}
    qs = parse_qs(p.query)
    if (mid := (qs.get("modal_id") or [""])[0].strip()) and mid.isdigit():
        return {"kind": "video", "id": mid}
    return None


def _user_cookie() -> str:
    return (keys.get("douyin_cookie") or "").strip()


def check_login() -> dict:
    """Whether `douyin_cookie` is logged in (or anonymous guest mode when unset), for `/agent` 系统插件."""
    cookie = _user_cookie()
    if not cookie:
        return {"ok": True, "detail": "未登录（默认用游客身份读取，一般够用）"}
    # only a browser gets past the page's JS check, and the passport API refuses logged-in and guest alike
    out = webfetch.fetch_render_data(
        "https://www.douyin.com/user/self", allow_hosts=DOUYIN_HOSTS, timeout=20,
        cookie_header=cookie, cookie_domain="douyin.com",
    )
    app = (_render_json(out.get("render_data")) or {}).get("app")
    user = app.get("user") if isinstance(app, dict) and isinstance(app.get("user"), dict) else {}
    if user.get("isLogin") is True:
        info = user.get("info") if isinstance(user.get("info"), dict) else {}
        who = str(info.get("nickname") or "").strip()
        return {"ok": True, "detail": f"已登录：{who}" if who else "已登录"}
    if user.get("isLogin") is False:
        return {"ok": False, "detail": "登录已失效（抖音返回未登录），请重新扫码或退出登录改用游客身份"}
    return {"ok": False, "unsure": True, "detail": "抖音页面没有打开，暂时无法确认登录状态，请稍后再检测"}


def save_session(cookie: str) -> None:
    """Persist `douyin_cookie` atomically (requires `sessionid`)."""
    if not net.parse_cookies(cookie).get("sessionid"):
        raise ValueError("抖音登录 Cookie 不完整（缺少 sessionid）")
    keys.set_values({"douyin_cookie": cookie.strip()})


_LOGIN = weblogin.WindowLogin(
    name="抖音",
    url=_SIGNIN_URL,
    domain="douyin.com",
    cookies=_SESSION_COOKIES,
    required=("sessionid",),
    save=save_session,
)
qr_start = _LOGIN.start
qr_poll = _LOGIN.poll
qr_cancel = _LOGIN.cancel
qr_frame = _LOGIN.wait_frame
qr_input = _LOGIN.send_input


def on_logout(store=None) -> None:
    """Close any open Douyin login window on logout."""
    qr_cancel()


def _router_data(page: str) -> dict | None:
    """Decode `window._ROUTER_DATA = {...}` (or fallback URL-encoded `<script id="RENDER_DATA">`)."""
    return markup.js_object(page, _ROUTER_RE) or markup.render_data(page)


def _render_json(raw) -> dict | None:
    """The JSON of a RENDER_DATA script's text (URL-encoded or not)."""
    raw = str(raw or "").strip()
    return markup.json_object(unquote(raw)) or markup.json_object(raw)


def _filter_text(flt: dict) -> str:
    """Douyin's own words on why a post is not shown ('' when it only gives a code like "core_dep")."""
    return str(flt.get("detail_msg") or flt.get("notice") or "").strip()


def _find_item(router: dict) -> tuple[dict | None, str, bool]:
    """Return `(item_dict, filter_reason, has_page_shell)` from `_ROUTER_DATA` or `RENDER_DATA`."""
    ld = router.get("loaderData") if isinstance(router.get("loaderData"), dict) else {}
    has_shell = False
    for k, v in ld.items():
        if not isinstance(v, dict):
            continue
        if k.startswith(("video_", "note_", "slides_")) or "itemId" in v:
            has_shell = True
        vir = v.get("videoInfoRes") or v.get("noteInfoRes") or v.get("slidesInfoRes")
        if isinstance(vir, dict):
            items = vir.get("item_list") or vir.get("aweme_details") or []
            if items and isinstance(items[0], dict):
                return items[0], "", True
            flt = vir.get("filter_list") or []
            if flt and isinstance(flt[0], dict):
                return None, _filter_text(flt[0]) or "作品不可访问", True
    # RENDER_DATA fallback: aweme.detail or videoDetail
    for v in router.values():
        if not isinstance(v, dict):
            continue
        if isinstance((aw := v.get("aweme")), dict) and isinstance((detail := aw.get("detail")), dict) and detail.get("awemeId"):
            return detail, "", True
        if isinstance((vd := v.get("videoDetail")), dict) and (vd.get("awemeId") or vd.get("aweme_id")):
            return vd, "", True
    return None, "", has_shell


def _extract_stats(item: dict) -> dict:
    st = item.get("statistics") if isinstance(item.get("statistics"), dict) else (
        item.get("stats") if isinstance(item.get("stats"), dict) else {}
    )
    mapping = (
        ("digg_count", ("digg_count", "diggCount")),
        ("comment_count", ("comment_count", "commentCount")),
        ("collect_count", ("collect_count", "collectCount")),
        ("share_count", ("share_count", "shareCount")),
    )
    out = {}
    for out_k, keys_in in mapping:
        n = 0
        for k in keys_in:
            if st.get(k):
                try:
                    n = int(st[k])
                    break
                except (TypeError, ValueError):
                    n = 0
        if n > 0:
            out[out_k] = n
    return out


def format_stats(stats: dict) -> str:
    """Concise Chinese engagement summary for `read_link`, e.g. '点赞 1.3万 / 评论 342 / 收藏 4100'."""
    labels = (("digg_count", "点赞"), ("comment_count", "评论"), ("collect_count", "收藏"), ("share_count", "转发"))
    parts = []
    for k, label in labels:
        if (n := int((stats or {}).get(k) or 0)) > 0:
            val = f"{n / 10000:.1f}万" if n >= 10000 else str(n)
            parts.append(f"{label} {val}")
    return " / ".join(parts)


def _clean_desc(desc: str) -> str:
    return markup.squeeze_lines((desc or "").replace("\r\n", "\n").replace("\r", "\n"))


def _is_generic_title(title: str) -> bool:
    t = (title or "").strip()
    return not t or _GENERIC_TITLE_RE.fullmatch(t) is not None


def _pick_title(item: dict, desc: str, author: str) -> str:
    raw_desc = str(item.get("desc") or "").strip()
    for k in ("item_title", "itemTitle", "preview_title", "title"):
        t = str(item.get(k) or "").strip()
        if t and t != raw_desc and t != desc:
            clean_t = " ".join(_HASHTAG_RE.sub(" ", t).split()).strip()
            return (clean_t or " ".join(t.split()))[:80]
    clean = " ".join(_HASHTAG_RE.sub(" ", desc).split()).strip()
    if clean:
        return clean[:48]
    if desc:
        return " ".join(desc.split())[:48]
    return f"{author}的抖音作品" if author else "抖音作品"


def _extract_images(item: dict) -> list[str]:
    """Extract clean HTTPS image URLs for a Douyin 图文/slides post (preferring JPEG/PNG over WebP per slide)."""
    urls: list[str] = []
    for img in (item.get("images") or item.get("image_infos") or []):
        if not isinstance(img, dict):
            continue
        raw_list = img.get("url_list") or img.get("urlList") or img.get("download_url_list") or []
        cands = [u for raw in raw_list if (u := https(str(raw or ""))).startswith("https://")]
        if not cands:
            continue
        picked = next(
            (u for u in cands if re.search(r"\.(?:jpe?g|png)(?:$|\?)", u, re.I)),
            cands[0],
        )
        if picked not in urls:
            urls.append(picked)
    return urls


def _clean_play_url(raw_u) -> list[str]:
    u = https(str(raw_u or ""))
    if not u.startswith("https://"):
        return []
    if "/playwm/" in u:
        clean = u.replace("/playwm/", "/play/")
        return [clean, u] if clean != u else [u]
    return [u]


def _play_addr_urls(pa) -> list[str]:
    out: list[str] = []
    if isinstance(pa, dict):
        for raw_u in (pa.get("url_list") or pa.get("urlList") or []):
            for u in _clean_play_url(raw_u):
                if u not in out:
                    out.append(u)
    elif isinstance(pa, list):
        for entry in pa:
            raw_u = entry.get("src") if isinstance(entry, dict) else entry
            for u in _clean_play_url(raw_u):
                if u not in out:
                    out.append(u)
    return out


def _play_addr_size(pa, extra: dict | None = None) -> int:
    if isinstance(pa, dict):
        for k in ("data_size", "dataSize", "size"):
            try:
                if (n := int(pa.get(k) or 0)) > 0:
                    return n
            except (TypeError, ValueError):
                pass
    if isinstance(extra, dict):
        for k in ("data_size", "dataSize", "playAddrSize"):
            try:
                if (n := int(extra.get(k) or 0)) > 0:
                    return n
            except (TypeError, ValueError):
                pass
    return 0


def _extract_video(item: dict, *, is_note: bool = False) -> tuple[list[str], int, int]:
    """Return `(candidate_mp4_urls_compact_h264_first, duration_seconds, first_stream_bytes)`, at most
    MAX_VIDEO_URLS candidates."""
    if is_note:
        return [], 0, 0
    vid = item.get("video") if isinstance(item.get("video"), dict) else {}
    if not vid:
        return [], 0, 0

    duration = 0
    for raw_d in (vid.get("duration"), item.get("duration")):
        try:
            d = float(raw_d or 0)
        except (TypeError, ValueError):
            d = 0.0
        if d > 0:
            duration = max(1, round(d / 1000.0))  # Douyin AwemeStruct durations are in milliseconds
            break

    urls: list[str] = []
    first_size = 0

    def add_addr(pa, extra: dict | None = None) -> None:
        nonlocal first_size
        had = bool(urls)
        for u in _play_addr_urls(pa):
            if u not in urls:
                urls.append(u)
        if urls and not had:
            first_size = _play_addr_size(pa, extra)

    bit_rates = [b for b in (vid.get("bit_rate") or vid.get("bitRateList") or []) if isinstance(b, dict)]
    h264_rates, hevc_rates = [], []
    for b in bit_rates:
        if str(b.get("format") or "").lower() == "dash":  # picture and sound in separate files: would be silent
            continue
        is_hevc = bool(int(b.get("is_h265") or b.get("isH265") or b.get("is_bytevc1") or b.get("isBytevc1") or 0))
        (hevc_rates if is_hevc else h264_rates).append(b)

    def rate_key(b: dict) -> tuple[int, int]:
        pa = b.get("play_addr") if isinstance(b.get("play_addr"), dict) else (
            b.get("playAddr") if isinstance(b.get("playAddr"), dict) else {}
        )
        sz = _play_addr_size(pa, b) or 10**12
        area = (int(pa.get("width") or 0) * int(pa.get("height") or 0)) or 10**12
        return sz, area

    for b in sorted(h264_rates, key=rate_key):
        add_addr(b.get("play_addr") or b.get("playAddr"), b)

    if vid.get("play_addr_h264"):
        add_addr(vid["play_addr_h264"], vid)

    if not int(vid.get("is_h265") or vid.get("isH265") or 0) or not urls:
        add_addr(vid.get("play_addr") or vid.get("playAddr"), vid)

    if not urls:
        for b in sorted(hevc_rates, key=rate_key):
            add_addr(b.get("play_addr") or b.get("playAddr"), b)
        if vid.get("play_addr_265"):
            add_addr(vid["play_addr_265"], vid)

    return urls[:MAX_VIDEO_URLS], duration, first_size


def _build_item_result(item: dict, info: dict, url: str) -> dict:
    aweme_id = str(item.get("aweme_id") or item.get("awemeId") or info.get("id") or "").strip()
    if info.get("id") and aweme_id != info["id"]:  # a recommendation, or where a redirect led: not what was shared
        raise RuntimeError(f"抖音返回了另一条作品（{aweme_id}），不是分享的这条")
    author_obj = item.get("author") if isinstance(item.get("author"), dict) else (
        item.get("authorInfo") if isinstance(item.get("authorInfo"), dict) else {}
    )
    author = str(author_obj.get("nickname") or "").strip()
    desc = _clean_desc(str(item.get("desc") or ""))
    title = _pick_title(item, desc, author)
    date = textutil.format_ts(item.get("create_time") or item.get("createTime"))
    image_urls = _extract_images(item)
    aweme_type = str(item.get("aweme_type") if item.get("aweme_type") is not None else (item.get("awemeType") or ""))
    is_note = bool(image_urls) or aweme_type in ("2", "68") or (
        info.get("kind") == "note" and not isinstance(item.get("video"), dict)
    )
    video_urls, video_duration, video_size = _extract_video(item, is_note=is_note)
    note_type = "note" if is_note else "video"
    canonical = f"https://www.douyin.com/{note_type}/{aweme_id}" if aweme_id else url
    res = {
        "url": canonical,
        "title": title,
        "source": f"抖音：{author}" if author else "抖音",
        "date": date,
        "description": " ".join(desc.split())[:160],
        "text": desc,
        "douyin": {
            "aweme_id": aweme_id,
            "note_type": note_type,
            "author": author,
            "stats": _extract_stats(item),
            "image_urls": image_urls,
            "video_urls": video_urls,
            "video_duration": video_duration,
            "video_size": video_size,
        },
    }
    if not desc and not image_urls and not video_urls:
        res["partial"] = "这条抖音作品没有配文，也没拿到媒体地址，只读到了标题；别凭标题猜内容"
    return res


def extract_detail_json(url: str, data: dict, info: dict | None = None) -> dict:
    """Parse Douyin's `/aweme/v1/web/aweme/detail/` JSON response into a `links.extract`-compatible dict."""
    info = info or parse_url(url) or {"kind": "video", "id": ""}
    if not isinstance(data, dict):
        raise RuntimeError("抖音接口返回格式异常")
    detail = data.get("aweme_detail")
    if isinstance(detail, dict) and (detail.get("aweme_id") or detail.get("desc") or detail.get("video") or detail.get("images")):
        return _build_item_result(detail, info, url)
    flt = data.get("filter_detail") if isinstance(data.get("filter_detail"), dict) else {}
    if (reason := _filter_text(flt)) or flt.get("filter_reason"):
        raise runtime.Gone("抖音作品不存在或无法查看" + (f"（{reason}）" if reason else ""))
    if data.get("status_code") in (2053, 2154):
        raise runtime.Gone("抖音作品不存在或已被删除")
    raise RuntimeError("抖音接口未返回作品数据")


def extract(url: str, page: str, info: dict | None = None) -> dict:
    """Parse a fetched Douyin mobile share or desktop SSR HTML page into a `links.extract`-compatible dict.
    info: the post asked for (parse_url), when `url` is where its page redirected to."""
    path = (urlsplit(url).path or "").lower()
    if path.startswith(("/login", "/passport")):
        raise RuntimeError("抖音要求登录，暂时读不到这条内容；可按标题上网搜索")

    info = info or parse_url(url) or {"kind": "video", "id": ""}
    router = _router_data(page)
    item, filter_reason, has_shell = _find_item(router) if router else (None, "", False)

    if item is not None:
        return _build_item_result(item, info, url)

    if filter_reason:
        raise runtime.Gone(f"抖音作品不存在或无法查看（{filter_reason}）")

    # Meta fallback only if Douyin included a real non-generic title / description
    og_title = re.sub(r"\s*[-–—]\s*抖音.*$", "", meta(page, "og:title")).strip()
    og_desc = meta(page, "og:description") or meta(page, "description")
    if not _is_generic_title(og_title) and og_desc:
        return {
            "url": url,
            "title": og_title,
            "source": "抖音",
            "date": "",
            "description": " ".join(_clean_desc(og_desc).split())[:160],
            "text": "",
            "partial": "抖音未返回正文数据（触发风控或需要浏览器签名校验），只读到了标题和摘要；要细节可按标题上网搜索",
            "douyin": {
                "aweme_id": info.get("id") or "",
                "note_type": info.get("kind") or "video",
                "author": "",
                "stats": {},
                "image_urls": [],
                "video_urls": [],
                "video_duration": 0,
                "video_size": 0,
            },
        }

    if has_shell or 'nonce="argus-' in (page or "") or "var glb;" in (page or ""):
        raise RuntimeError("抖音分享页未返回作品数据（触发风控或需要浏览器签名校验），暂时读不到这条内容；可按标题上网搜索")
    raise RuntimeError("未能解析抖音页面内容（可能需要登录或页面结构已变化）；可按标题上网搜索")


def _webkit_fetch(info: dict, url: str, timeout: float, cookie: str = "") -> dict | None:
    """Load `www.douyin.com/video/<id>` in the headless macOS WKWebView helper to capture `aweme/detail`
    (as a guest, or logged in with `cookie`)."""
    target = f"https://www.douyin.com/video/{info['id']}"
    try:
        out = webfetch.fetch_api_json(
            target, api_match=_DETAIL_API_MATCH, body_match=info["id"], allow_hosts=DOUYIN_HOSTS, timeout=timeout,
            cookie_header=cookie, cookie_domain="douyin.com" if cookie else "",
        )
    except Exception as e:  # helper unavailable / DNS / subprocess boundary only; local parsing stays outside
        log(f"douyin: webkit fallback for {info['id']} unavailable: {type(e).__name__}: {e}")
        return None
    status = out.get("status")
    if status == "ok" and (data := markup.json_object(out.get("body") or "")) is not None:
        try:
            return extract_detail_json(url, data, info=info)
        except runtime.Gone:
            raise
        except RuntimeError as e:
            log(f"douyin: webkit detail for {info['id']} rejected: {e}")
            return None
    if status == "timeout" and (rd := _render_json(out.get("render_data"))) is not None:
        item, filter_reason, _ = _find_item(rd)
        if item is not None:
            try:
                return _build_item_result(item, info, url)
            except RuntimeError as e:
                log(f"douyin: webkit page of {info['id']} rejected: {e}")
                return None
        if filter_reason:
            raise runtime.Gone(f"抖音作品不存在或无法查看（{filter_reason}）")
    said = f"HTTP {out.get('http_status')}" if status == "ok" else out.get("detail") or ""  # e.g. 403: refused
    log(f"douyin: webkit {'login' if cookie else 'guest'} read of {info['id']} returned {status}: {said}")
    return None


def fetch(url: str, cfg=None) -> dict:
    """Fetch a Douyin video or 图文 post: try fast `iesdouyin` SSR first, falling back to offscreen WKWebView:
    as a guest, then with the saved login if there is one (its pages load slower and less reliably)."""
    s = sites.settings(cfg)
    info = parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该抖音链接类型")
    timeout = float(s["timeout_seconds"])
    share_url = f"https://www.iesdouyin.com/share/{info['kind']}/{info['id']}/"
    cookie = _user_cookie()
    fallback_res: dict | None = None
    fallback_err: Exception | None = None
    try:
        final, status, _, page = net.request_text(
            share_url,
            max_bytes=int(s["max_bytes"]),
            timeout=min(timeout, 10.0),
            ua=UA_IOS,
            headers={
                "Referer": "https://www.iesdouyin.com/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            allow_statuses=(200, 403, 404, 410),
            clip=True,
        )
    except (httpx.HTTPError, RuntimeError) as e:  # timed out, HTTP 429 / 5xx: the WebKit page may still load
        status, fallback_err = 0, e
    if status in (404, 410):
        raise runtime.Gone("抖音作品不存在或已被删除")
    if status == 403:
        fallback_err = RuntimeError("抖音触发访问限制，暂时读不到这条内容；可按标题上网搜索")
    elif status:
        try:
            res = extract(final, page, info)
            if not res.get("partial"):
                return res
            fallback_res = res
        except runtime.Gone as e:
            if not cookie:
                raise
            fallback_err = e  # the share page is read as a guest: the logged-in session may see the post
        except RuntimeError as e:
            fallback_err = e

    wk_timeout = max(10.0, timeout)
    if not isinstance(fallback_err, runtime.Gone):
        try:
            if (res := _webkit_fetch(info, url, wk_timeout)) is not None:
                return res
        except runtime.Gone as e:
            if not cookie:
                raise
            fallback_err = e
    if cookie and (res := _webkit_fetch(info, url, max(20.0, wk_timeout), cookie)) is not None:
        return res

    if fallback_res is not None:
        return {**fallback_res, "retry": True}  # WebKit timed out or was busy this once: not kept for cache_minutes
    raise fallback_err or RuntimeError("未能解析抖音页面内容；可按标题上网搜索")


def body_length(text: str) -> int:
    """Character count of a Douyin post's caption excluding #hashtags and whitespace."""
    return len(re.sub(r"\s+", "", _HASHTAG_RE.sub("", text or "")))


def needs_image_summary(res: dict, cfg=None, asked: bool = False) -> bool:
    """True for Douyin 图文 notes (all of them at `[links.douyin] image_text_threshold = 0`, the default)."""
    return sites.needs_image_summary(res, "douyin", sites.settings(cfg), "douyin", body_length,
                                     skip=lambda d: d.get("note_type") == "video", asked=asked)


def _ident(res: dict) -> str:
    return (res["douyin"].get("aweme_id") or "").strip() or textutil.short_hash(res.get("url"))


def media_keys(res: dict) -> dict[str, str]:
    """MEDIA cache keys of a Douyin post's video / image 简介 (`read_link` looks them up)."""
    return {f"dy_vid:{_ident(res)}": "video", f"dy_img:{_ident(res)}": "image"}


def summarize_images(llm_cfg: dict, res: dict, cfg=None, question: str = "") -> str:
    """Download up to `[links.douyin] max_images` images from a Douyin 图文 note and summarize
    caption + images together with the vision LLM."""
    urls = list(res["douyin"].get("image_urls") or [])
    head = [f"{k}：{res[k]}" for k in ("title", "source", "date") if res.get(k)]
    if res.get("text"):
        head.append(f"配文：{res['text']}")
    return images.summarize_images(
        llm_cfg, sites.settings(cfg), site="douyin", key=f"dy_img:{_ident(res)}", urls=urls, head=head,
        post="原作品", prompt=IMAGE_SUMMARY_PROMPT, question=question, ua=UA_DESKTOP,
        headers={"Referer": "https://www.douyin.com/"},
    )


def download_video(dy: dict, out_path: str, cfg=None) -> dict:
    """Download the compact H.264 MP4 of a Douyin video (SSRF-checked) and save atomically."""
    ch = videos.settings(cfg)
    max_dur = int(ch["max_duration_seconds"])
    dur = int(dy.get("video_duration") or 0)
    if dur <= 0:
        raise RuntimeError("Douyin video of unknown length is never downloaded")
    if max_dur > 0 and dur > max_dur:
        raise runtime.TooLong(dur, max_dur)
    if not dy.get("video_urls"):
        raise RuntimeError("no Douyin video URL")
    runtime.check_size(int(dy.get("video_size") or 0), int(ch["max_bytes"]))
    mp4, _ = net.download_mp4(
        dy["video_urls"], int(ch["max_bytes"]), float(ch["download_timeout_seconds"]),
        UA_DESKTOP, headers={"Referer": "https://www.douyin.com/"},
    )
    runtime.atomic_write(out_path, mp4)
    return {"path": out_path, "size": len(mp4), "duration": dur}


def summarize_video_post(chat: str, local_id, res: dict, cfg=None, steps=runtime.NO_STEPS) -> tuple[str, str | None]:
    """Download a Douyin video's compact MP4 and summarize it with the `[video]` model.
    Returns `(summary, mp4_path)` or `('', None)` if disabled / unavailable."""
    dy = res["douyin"]
    if dy.get("note_type") != "video" or not dy.get("video_urls"):
        return "", None
    if not (sites.settings(cfg)["douyin"]["video"] and videos.settings(cfg)["enabled"]):
        return "", None
    if int(dy.get("video_duration") or 0) <= 0:
        return "", None
    desc = " ".join((res.get("text") or "").split())[:300]
    return sites.summarize_video(
        cfg, steps=steps, site="douyin", key=f"dy_vid:{_ident(res)}",
        path=runtime.media_path(chat, local_id, "dy", _ident(res)),
        download=lambda out: download_video(dy, out, cfg),
        context=(f"抖音作者：{dy['author']}" if dy.get("author") else "",
                 f"标题：{res['title'].strip()}" if (res.get("title") or "").strip() else "",
                 f"原配文：{desc}" if desc else ""),
    )


def _tool_fields(d: dict) -> dict:
    out = {"note_type": d.get("note_type") or "video"}
    if st := format_stats(d.get("stats") or {}):
        out["stats"] = st
    return out


READER = sites.Reader(
    "douyin", __name__, DOUYIN_HOSTS, UA_IOS, fetcher="fetch", parser="extract",
    short_hosts=DOUYIN_SHORT_HOSTS, requests=5,  # short link, share page, WebKit's queue, its page as a guest and logged in
    tool_fields=_tool_fields,
    post=sites.Post(
        "这条抖音作品",
        applies=lambda d: bool(d.get("image_urls") or d.get("video_urls")),
        has_video=lambda d: d.get("note_type") == "video" and bool(d.get("video_urls")),
        summarize_video=summarize_video_post,
    ),
)


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "douyin", "抖音", "读抖音作品标题和文案；图文作品连图一起看，短视频下载后总结",
    reader=READER,
    labels={"video": {"label": "视频摘要", "help": sites.VIDEO_HELP}, **sites.image_labels("douyin", "图文作品")},
    auth=schema.Auth(
        check=check_login,
        qr_start=qr_start,
        qr_poll=qr_poll,
        qr_cancel=qr_cancel,
        qr_frame=qr_frame,
        qr_input=qr_input,
        qr_mode="window",
        on_logout=on_logout,
        keys=("douyin_cookie",),
        help="不登录默认用游客身份读取，一般够用；点击「扫码登录」打开抖音官方网页窗口扫码，登录后，游客读不到的作品会再用你的账号试一次（若遇滑块验证也可在窗口内直接完成）",
    )))
