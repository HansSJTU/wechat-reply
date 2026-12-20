"""Weibo (微博) shared posts (博文), reposts, long posts, articles (头条文章), images, and short videos.

Works anonymously out of the box via Weibo's guest visitor cookie (`passport.weibo.com/visitor/genvisitor2`
-> `SUB` / `SUBP`, cached in memory and refreshed once on visitor redirect), or an optional logged-in
session (`weibo_cookie` in `secrets/keys.toml`, obtained via the native macOS WKWebView login window in `/agent`).
  - Posts (`weibo.com/{uid}/{bid}`, `m.weibo.cn/status|detail/{mid}`, `share.api.weibo.cn/share/...`):
    fetched via `weibo.com/ajax/statuses/show` (+ `ajax/statuses/longtext` when `isLongText`, plus
    `retweeted_status` and embedded article cards).
  - Articles (`weibo.com/ttarticle/p/show?id=...`, `card.weibo.com/article/m/show/...`,
    `media.weibo.cn/article?id=...`): fetched via `card.weibo.com/article/m/aj/detail` (with HTML fallback).
  - Posts with images: download up to `[links.weibo] max_images` images (SSRF-checked) and summarize them with the
    post text through the vision LLM (`[links.weibo] image_text_threshold` > 0 limits that to short posts, excluding
    #topics#, @mentions, boilerplate).
  - Short video posts (`0 < duration <= [video] max_duration_seconds`): download compact MP4 into
    `data/media/` (SSRF-checked) and summarize with the [video] model.
"""
import email.utils
import html as htmlmod
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from ai import keys

from ..core import schema
from ..core.log import log
from ..infra import markup, net, runtime, textutil, weblogin
from ..infra.net import UA_DESKTOP, UA_IOS, https
from ..infra.textutil import BEIJING
from ..media import images, videos
from . import sites, web

WEIBO_COOKIE_HOSTS = ("weibo.com", "weibo.cn")
WEIBO_SHORT_HOSTS = ("t.cn",)  # Sina's general shortener: resolved to where it leads, not owned by 微博
WEIBO_HOSTS = (*WEIBO_COOKIE_HOSTS, *WEIBO_SHORT_HOSTS)
_SESSION_COOKIES = ("SUB", "SUBP", "ALF")
_SIGNIN_URL = "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F"
_CONFIG_RE = re.compile(r"window\.\$CONFIG\s*=\s*")

_RESERVED_SEGMENTS = {
    "ttarticle", "tv", "u", "n", "p", "ajax", "newlogin", "login", "signup",
    "a", "hot", "mygroups", "at", "fav", "like", "comment", "detail", "status", "statuses",
}
_SHARE_API_RE = re.compile(r"/share/\d+,([0-9A-Za-z]+)\.html")
_ARTICLE_PATH_RE = re.compile(r"/article/m/show/id/(?:1022:)?([0-9A-Za-z]+)")
_TV_SHOW_RE = re.compile(r"^/tv/show/(\d+:\d+)")
_VIDEO_SHOW_RE = re.compile(r"^/(?:tv/)?show/(\d+:\d+)")
_VIDEO_OID_RE = re.compile(r"\d+:\d+")
_TOPIC_RE = re.compile(r"#[^#\n]+#")
_AT_RE = re.compile(r"@[^\s:：,，。!！?？/]+")
_URL_RE = re.compile(r"https?://\S+")
_BOILERPLATE = {"转发微博", "分享图片", "分享视频", "Repost", "微博视频"}
SHORT_CAPTION = 15

IMAGE_SUMMARY_PROMPT = sites.image_summary_prompt("这条微博图文", "正文", "这条微博", "微博")

_visitor_lock = threading.Lock()
_visitor_cache: tuple[float, str] = (0.0, "")
_VISITOR_TTL = 6 * 3600


def _strip_oid_prefix(oid: str) -> str:
    oid = (oid or "").strip()
    return oid.split(":", 1)[1] if oid.startswith("1022:") else oid


def _is_post_id(bid: str) -> bool:
    """A post's 15-20 digit mid, or its base62 mblogid (9 chars, e.g. Rt1jx9RAq). A word in lower case
    letters only (follow, profile, following) is a page of the user's, not a post."""
    if re.fullmatch(r"\d{15,20}", bid):
        return True
    return bool(re.fullmatch(r"[0-9A-Za-z]{8,10}", bid)) and not (bid.isalpha() and bid.islower())


def parse_url(url: str) -> dict | None:
    """Identify a Weibo URL: `article` (`oid`) or `status` (`id`, optional `uid`)."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if not net.host_in(host, WEIBO_COOKIE_HOSTS):
        return None
    path = p.path or ""
    qs = parse_qs(p.query)

    # 1. Weibo articles (头条文章 / 微博文章)
    m_art = _ARTICLE_PATH_RE.search(path)
    if m_art:
        return {"kind": "article", "oid": _strip_oid_prefix(m_art.group(1))}
    if "/ttarticle/" in path or (host in ("card.weibo.com", "media.weibo.cn") and "/article" in path):
        raw_id = (qs.get("id") or qs.get("object_id") or [""])[0].strip()
        if raw_id:
            return {"kind": "article", "oid": _strip_oid_prefix(raw_id)}

    # 2. Video pages: weibo.com/tv/show/1034:{oid}[?mid=...], video.weibo.com/show?fid=1034:{oid},
    #    h5.video.weibo.com/show/1034:{oid}
    m_tv = (
        _TV_SHOW_RE.match(path) if host in ("weibo.com", "www.weibo.com")
        else (_VIDEO_SHOW_RE.match(path) if host in ("video.weibo.com", "h5.video.weibo.com") else None)
    )
    fid = (qs.get("fid") or [""])[0].strip() if host in ("video.weibo.com", "h5.video.weibo.com") else ""
    if m_tv or _VIDEO_OID_RE.fullmatch(fid):
        mid = (qs.get("mid") or [""])[0].strip()
        if mid.isdigit():
            return {"kind": "status", "id": mid}
        return {"kind": "video", "oid": m_tv.group(1) if m_tv else fid}

    # 3. share.api.weibo.cn/share/{a},{mid}.html
    if host == "share.api.weibo.cn":
        m_sh = _SHARE_API_RE.search(path)
        if m_sh:
            return {"kind": "status", "id": m_sh.group(1)}
        for k in ("weibo_id", "mid", "id"):
            if (v := (qs.get(k) or [""])[0].strip()):
                return {"kind": "status", "id": v}

    # 4. /detail/{id}, /status/{id}, /comment/{id}, /statuses/show?id={id}
    parts = [seg for seg in path.split("/") if seg]
    if len(parts) >= 2 and parts[0] in ("detail", "status", "comment"):
        sid = parts[1].split(".")[0]
        if re.fullmatch(r"[0-9A-Za-z]+", sid):
            return {"kind": "status", "id": sid}
    if parts[:2] == ["statuses", "show"] and (v := (qs.get("id") or [""])[0].strip()):
        return {"kind": "status", "id": v}

    # 5. weibo.com/{uid}/{mblogid or mid}: not a profile tab such as /{uid}/follow
    if len(parts) >= 2 and parts[0].isdigit():
        bid = parts[1].split(".")[0]
        if bid.lower() not in _RESERVED_SEGMENTS and _is_post_id(bid):
            return {"kind": "status", "id": bid, "uid": parts[0]}

    return None


def _user_cookie() -> str:
    return (keys.get("weibo_cookie") or "").strip()


def check_login() -> dict:
    """Whether reading works with `weibo_cookie`, or anonymously without one ({ok, detail}), for /agent 系统插件."""
    cookie = _user_cookie()
    if not cookie:
        _visitor_cookie(10, force=True)  # raises when Weibo refuses a guest
        return {"ok": True, "detail": "未登录（用游客身份读取，正常可用）"}
    _, status, _, page = net.request_text(
        "https://weibo.com/", timeout=10, ua=UA_DESKTOP,
        headers={"Referer": "https://weibo.com/"}, max_bytes=200_000,
        cookie_header=cookie, cookie_hosts=WEIBO_COOKIE_HOSTS,
        allow_statuses=(200, 401, 403), clip=True,
    )
    if status == 403:  # anti-crawl block, not proof the session is gone
        return {"ok": False, "detail": "微博拒绝访问（HTTP 403，可能触发了风控），暂时无法确认登录状态，请稍后再检测"}
    cfg = markup.js_object(page, _CONFIG_RE) if status == 200 else None
    user = cfg.get("user") if isinstance(cfg, dict) and isinstance(cfg.get("user"), dict) else {}
    raw_uid = (cfg or {}).get("uid") or user.get("idstr") or user.get("id")
    uid = str(raw_uid).strip() if raw_uid else ""
    if uid and uid != "0":
        who = str(user.get("screen_name") or "").strip() or f"uid {uid}"
        return {"ok": True, "detail": f"已登录：{who}"}
    return {"ok": False, "detail": "登录已失效（微博返回未登录），请重新扫码或退出登录改用游客身份"}


# ---- Native macOS WKWebView login --------------------------------------------

def _clear_visitor_cache() -> None:
    global _visitor_cache
    with _visitor_lock:
        _visitor_cache = (0.0, "")


def save_session(cookie: str) -> None:
    """Persist `weibo_cookie` atomically and drop any cached guest visitor cookie."""
    if not net.parse_cookies(cookie).get("SUB"):
        raise ValueError("微博登录 Cookie 不完整（缺少 SUB）")
    keys.set_values({"weibo_cookie": cookie.strip()})
    _clear_visitor_cache()


_LOGIN = weblogin.WindowLogin(
    name="微博",
    url=_SIGNIN_URL,
    domain="weibo.com",
    cookies=_SESSION_COOKIES,
    # passport's login hop sets SUB + ALF on .weibo.com together; a guest only ever gets SUB/SUBP, and
    # SSOLoginState lands on .weibo.cn only, so it can't be the signal here
    required=("SUB", "ALF"),
    save=save_session,
)
qr_start = _LOGIN.start
qr_poll = _LOGIN.poll
qr_cancel = _LOGIN.cancel
qr_frame = _LOGIN.wait_frame
qr_input = _LOGIN.send_input


def on_logout(store=None) -> None:
    """Close any open Weibo login window and drop cached visitor state on logout."""
    qr_cancel()
    _clear_visitor_cache()


def _visitor_cookie(timeout: float, force: bool = False) -> str:
    """Obtain an anonymous Weibo visitor SUB/SUBP cookie via passport.weibo.com/visitor/genvisitor2."""
    global _visitor_cache
    if uc := _user_cookie():
        return uc
    now = time.time()
    if not force:
        with _visitor_lock:
            if _visitor_cache[1] and now - _visitor_cache[0] < _VISITOR_TTL:
                return _visitor_cache[1]
    _, _, _, body = net.request_text(
        "https://passport.weibo.com/visitor/genvisitor2",
        method="POST",
        timeout=timeout,
        ua=UA_DESKTOP,
        headers={"Referer": "https://s.weibo.com/"},
        data={"cb": "visitor_gray_callback", "tid": "", "from": "weibo"},
    )
    m = re.search(r"(\{.*\})", body, re.S)
    if not m:
        raise RuntimeError("微博访客 Cookie 获取失败")
    j = json.loads(m.group(1))
    d = j.get("data") if isinstance(j.get("data"), dict) else {}
    sub = str(d.get("sub") or "").strip()
    subp = str(d.get("subp") or "").strip()
    if not sub:
        raise RuntimeError("微博访客 Cookie 为空")
    cookie = f"SUB={sub}; SUBP={subp}" if subp else f"SUB={sub}"
    with _visitor_lock:
        _visitor_cache = (time.time(), cookie)
    return cookie


def _weibo_json(url: str, timeout: float, ua: str = UA_DESKTOP, referer: str = "https://weibo.com/") -> dict:
    """GET a Weibo JSON endpoint with visitor cookie (retrying once with a fresh cookie on visitor gate)."""
    for attempt in range(2):
        cookie = _visitor_cookie(timeout, force=(attempt == 1))
        _, status, _, text = net.request_text(
            url,
            timeout=timeout,
            ua=ua,
            headers={"Referer": referer, "Accept": "application/json, text/plain, */*"},
            cookie_header=cookie,
            cookie_hosts=WEIBO_COOKIE_HOSTS,
            allow_statuses=(200, 401, 403),
        )
        stripped = text.lstrip()
        if status == 200 and stripped.startswith("{"):
            return json.loads(stripped)
        is_visitor = ("Sina Visitor System" in text) or status in (401, 403)
        if is_visitor and attempt == 0 and not _user_cookie():
            continue
        raise RuntimeError(f"微博接口不可用 (HTTP {status})")
    raise RuntimeError("微博接口不可用")


def _format_weibo_date(val) -> str:
    if not val:
        return ""
    s = str(val).strip()
    if isinstance(val, (int, float)) or s.isdigit():
        return textutil.format_ts(val)
    try:  # "Tue Nov 25 08:00:00 +0800 2026"
        return email.utils.parsedate_to_datetime(s).astimezone(BEIJING).strftime("%Y-%m-%d %H:%M") + "（北京时间）"
    except (TypeError, ValueError):
        return s


def _clean_status_text(st: dict, long_text: str = "") -> str:
    raw = long_text or st.get("text_raw") or ""
    if not raw and st.get("text"):
        raw = markup.strip_html(str(st["text"]))
    # Remove trailing Weibo truncation markers like "\u200b"
    return markup.squeeze_lines(str(raw).replace("\u200b", "").replace("\r\n", "\n").replace("\r", "\n"))


def _fetch_longtext(sid: str, timeout: float) -> str:
    try:
        j = _weibo_json(f"https://weibo.com/ajax/statuses/longtext?id={sid}", timeout=timeout)
        d = j.get("data") if isinstance(j.get("data"), dict) else {}
        return str(d.get("longTextContent") or "").strip()
    except Exception as e:
        log(f"weibo: longtext for {sid} failed: {type(e).__name__}: {e}")
        return ""


def _extract_images(st: dict) -> list[str]:
    urls = []
    pic_infos = st.get("pic_infos") if isinstance(st.get("pic_infos"), dict) else {}
    pic_ids = st.get("pic_ids") if isinstance(st.get("pic_ids"), list) else list(pic_infos.keys())
    for pid in pic_ids:
        info = pic_infos.get(pid)
        chosen = ""
        if isinstance(info, dict):
            for k in ("large", "largest", "original", "mw2000", "bmiddle"):
                sub = info.get(k)
                if isinstance(sub, dict) and sub.get("url"):
                    chosen = str(sub["url"]).strip()
                    break
        if not chosen and isinstance(pid, str) and re.fullmatch(r"[0-9A-Za-z]+", pid):
            chosen = f"https://wx1.sinaimg.cn/large/{pid}.jpg"
        if chosen:
            u = https(chosen)
            if u.startswith("https://") and u not in urls:
                urls.append(u)
    for pic in st.get("pics") or []:
        if not isinstance(pic, dict):
            continue
        large = pic.get("large") if isinstance(pic.get("large"), dict) else {}
        chosen = str(large.get("url") or pic.get("url") or "").strip()
        if chosen:
            u = https(chosen)
            if u.startswith("https://") and u not in urls:
                urls.append(u)
    return urls


def _extract_video(st: dict) -> tuple[list[str], int]:
    """Return `(candidate_mp4_urls_compact_first, duration_seconds)` for a Weibo video post."""
    pi = st.get("page_info") if isinstance(st.get("page_info"), dict) else {}
    if pi.get("object_type") != "video" and pi.get("type") != "video":
        return [], 0
    mi = pi.get("media_info") if isinstance(pi.get("media_info"), dict) else {}
    if not mi:
        return [], 0
    try:
        dur = max(0, round(float(mi.get("duration") or 0)))
    except (TypeError, ValueError):
        dur = 0

    urls: list[str] = []
    # 1. Prefer compact H.264 streams from playback_list (skip scrubber sprite sheets & HEVC)
    pbl = []
    for item in mi.get("playback_list") or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        play = item.get("play_info") if isinstance(item.get("play_info"), dict) else {}
        label = str(meta.get("label") or "").lower()
        mime = str(play.get("mime") or "").lower()
        u = str(play.get("url") or "").strip()
        if not u or "scrubber" in label or "hevc" in label or "265" in label:
            continue
        if mime and "mp4" not in mime:
            continue
        sz = int(play.get("size") or 0) or 10**12
        bitrate = int(play.get("bitrate") or 0) or 10**12
        pbl.append((sz, bitrate, u))
    for _, _, raw_u in sorted(pbl):
        u = https(raw_u)
        if u.startswith("https://") and u not in urls:
            urls.append(u)

    # 2. Direct fields (SD before 720p/HD so download stays compact)
    for k in ("mp4_sd_url", "stream_url", "mp4_720p_mp4", "mp4_hd_url", "stream_url_hd"):
        raw_u = str(mi.get(k) or "").strip()
        if raw_u:
            u = https(raw_u)
            if u.startswith("https://") and u not in urls:
                urls.append(u)
    return urls, dur


def _fetch_article(oid: str, url: str, s: dict) -> dict:

    timeout = float(s["timeout_seconds"])
    oid = _strip_oid_prefix(oid)
    try:
        j = _weibo_json(
            f"https://card.weibo.com/article/m/aj/detail?id={oid}",
            timeout=timeout,
            ua=UA_IOS,
            referer=f"https://card.weibo.com/article/m/show/id/{oid}",
        )
    except Exception as e:  # the card API unreachable or gated: the ttarticle page may still be
        log(f"weibo: card article aj/detail for {oid} failed: {type(e).__name__}: {e}")
        j = {}
    if str(j.get("code")) == "100000" and isinstance(j.get("data"), dict):
        d = j["data"]
        title = str(d.get("title") or "").strip()
        uinfo = d.get("userinfo") if isinstance(d.get("userinfo"), dict) else {}
        author = str(uinfo.get("screen_name") or d.get("writer") or "").strip()
        source = f"微博文章：{author}" if author else "微博文章"
        date = _format_weibo_date(d.get("create_at_unix") or d.get("complete_create_at") or d.get("create_at"))
        desc = str(d.get("introduction") or d.get("summary") or "").strip()
        text = markup.strip_html(str(d.get("content") or ""))
        res = {
            "url": f"https://weibo.com/ttarticle/p/show?id={oid}",
            "title": title,
            "source": source,
            "date": date,
            "description": desc or " ".join(text.split())[:160],
            "text": text,
            "weibo": {"kind": "article", "oid": oid, "author": author, "image_urls": [], "video_urls": [], "video_duration": 0},
        }
        if d.get("is_pay") and not d.get("is_article_free") and len(text) < 200:
            res["partial"] = "这是一篇微博付费文章，只读到了试读部分"
        return res

    # Fallback: ttarticle HTML
    cookie = _visitor_cookie(timeout)
    final, _, _, page = net.request_text(
        f"https://weibo.com/ttarticle/p/show?id={oid}",
        max_bytes=int(s["max_bytes"]),
        timeout=timeout,
        ua=UA_DESKTOP,
        headers={"Referer": "https://weibo.com/"},
        cookie_header=cookie,
        cookie_hosts=WEIBO_COOKIE_HOSTS,
        clip=True,
    )
    if "Sina Visitor System" in page:
        raise RuntimeError("微博文章暂时无法打开")
    title = ""
    if (m := re.search(r"(?is)<title[^>]*>(.*?)</title>", page)):
        title = htmlmod.unescape(m.group(1)).strip()
    body = web.article_text(page)
    if not body:
        raise RuntimeError("未能解析微博文章正文")
    return {
        "url": final,
        "title": title,
        "source": "微博文章",
        "date": "",
        "description": " ".join(body.split())[:160],
        "text": body,
        "weibo": {"kind": "article", "oid": oid, "author": "", "image_urls": [], "video_urls": [], "video_duration": 0},
    }


def _fetch_status(sid: str, url: str, s: dict) -> dict:
    timeout = float(s["timeout_seconds"])
    st = None
    try:
        j = _weibo_json(f"https://weibo.com/ajax/statuses/show?id={sid}", timeout=timeout)
        if j.get("ok") == 1 or j.get("idstr") or j.get("text_raw") or j.get("text"):
            st = j
    except Exception as e:
        log(f"weibo: ajax/statuses/show?id={sid} failed: {type(e).__name__}: {e}")

    if st is None and sid.isdigit():
        jm = _weibo_json(
            f"https://m.weibo.cn/statuses/show?id={sid}",
            timeout=timeout,
            ua=UA_IOS,
            referer="https://m.weibo.cn/",
        )
        if jm.get("ok") == 1 and isinstance(jm.get("data"), dict):
            st = jm["data"]

    if not isinstance(st, dict) or not (st.get("text_raw") or st.get("text") or st.get("idstr") or st.get("id")):
        raise RuntimeError("微博不存在、已删除或暂时无法查看")

    mblogid = str(st.get("mblogid") or st.get("bid") or sid).strip()
    idstr = str(st.get("idstr") or st.get("id") or sid).strip()
    user = st.get("user") if isinstance(st.get("user"), dict) else {}
    author = str(user.get("screen_name") or "").strip()
    uid = str(user.get("idstr") or user.get("id") or "").strip()
    source = f"微博：{author}" if author else "微博"
    date = _format_weibo_date(st.get("created_at"))

    long_text = ""
    if st.get("isLongText"):
        lt_obj = st.get("longText") if isinstance(st.get("longText"), dict) else {}
        long_text = str(lt_obj.get("longTextContent") or "").strip()
        if not long_text:
            long_text = _fetch_longtext(mblogid or idstr, timeout)
    text = _clean_status_text(st, long_text)

    # Embedded Weibo article card (e.g. a post sharing a 头条文章)
    article_title = ""
    pi = st.get("page_info") if isinstance(st.get("page_info"), dict) else {}
    if pi.get("object_type") == "article":
        oid = _strip_oid_prefix(str(pi.get("object_id") or ""))
        if not oid and (pu := str(pi.get("page_url") or "")):
            m_q = re.search(r"id=(?:1022:)?(\d+)", pu)
            oid = m_q.group(1) if m_q else ""
        if oid:
            try:
                art = _fetch_article(oid, url, s)
                article_title = art.get("title") or ""
                if art.get("text"):
                    head = f"【附文章：{article_title}】" if article_title else "【附文章】"
                    text = f"{text}\n\n{head}\n{art['text']}".strip()
            except Exception as e:
                log(f"weibo: embedded article {oid} skipped: {type(e).__name__}: {e}")

    # Reposted status (转发)
    rt = st.get("retweeted_status") if isinstance(st.get("retweeted_status"), dict) else None
    if rt and (rt.get("text_raw") or rt.get("text")):
        rt_user = rt.get("user") if isinstance(rt.get("user"), dict) else {}
        rt_author = str(rt_user.get("screen_name") or "").strip()
        rt_long = ""
        if rt.get("isLongText"):
            rt_lt = rt.get("longText") if isinstance(rt.get("longText"), dict) else {}
            rt_long = str(rt_lt.get("longTextContent") or "").strip()
            if not rt_long:
                rt_sid = str(rt.get("mblogid") or rt.get("idstr") or rt.get("id") or "").strip()
                if rt_sid:
                    rt_long = _fetch_longtext(rt_sid, timeout)
        rt_text = _clean_status_text(rt, rt_long)
        if rt_text:
            label = f"转发 @{rt_author}：" if rt_author else "转发原博："
            text = f"{text}\n\n{label}\n{rt_text}".strip()

    image_urls = _extract_images(st)
    if not image_urls and rt:
        image_urls = _extract_images(rt)
    video_urls, video_duration = _extract_video(st)
    if not video_urls and rt:
        video_urls, video_duration = _extract_video(rt)

    # Pick a clean title
    title = article_title
    if not title and (m_br := re.search(r"【([^】]{2,60})】", text)):
        title = m_br.group(1).strip()
    if not title:
        first_line = " ".join(text.split())[:42]
        title = first_line or (f"{author}的微博" if author else "微博")

    canonical = f"https://weibo.com/{uid}/{mblogid}" if (uid and mblogid) else url
    return {
        "url": canonical,
        "title": title,
        "source": source,
        "date": date,
        "description": " ".join(text.split())[:160],
        "text": text,
        "weibo": {
            "kind": "status",
            "post_id": idstr or mblogid,
            "mblogid": mblogid,
            "author": author,
            "image_urls": image_urls,
            "video_urls": video_urls,
            "video_duration": video_duration,
        },
    }


def _video_mid(oid: str, timeout: float) -> str:
    """The post (mid) behind a 微博 video page `1034:{id}`, from weibo.com/tv/api/component."""
    for attempt in range(2):
        cookie = _visitor_cookie(timeout, force=(attempt == 1))
        _, status, _, text = net.request_text(
            "https://weibo.com/tv/api/component?page=%2Ftv%2Fshow%2F" + oid.replace(":", "%3A"),
            method="POST",
            timeout=timeout,
            ua=UA_DESKTOP,
            headers={"Referer": f"https://weibo.com/tv/show/{oid}", "Accept": "application/json, text/plain, */*"},
            cookie_header=cookie,
            cookie_hosts=WEIBO_COOKIE_HOSTS,
            data={"data": json.dumps({"Component_Play_Playinfo": {"oid": oid}})},
            allow_statuses=(200, 401, 403),
        )
        stripped = text.lstrip()
        if status == 200 and stripped.startswith("{"):
            info = ((json.loads(stripped).get("data") or {}).get("Component_Play_Playinfo") or {})
            mid = str(info.get("mid") or "").strip()
            if mid.isdigit():
                return mid
            break
        if attempt == 0 and not _user_cookie() and ("Sina Visitor System" in text or status in (401, 403)):
            continue
        break
    raise RuntimeError("微博视频页暂时读不到")


def fetch(url: str, cfg=None) -> dict:
    """Fetch a Weibo post, article, or video page (via the post behind it)."""
    s = sites.settings(cfg)
    info = parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该微博链接类型")
    if info["kind"] == "article":
        return _fetch_article(info["oid"], url, s)
    if info["kind"] == "video":
        return _fetch_status(_video_mid(info["oid"], float(s["timeout_seconds"])), url, s)
    return _fetch_status(info["id"], url, s)


def body_length(text: str) -> int:
    """Meaningful text length of a Weibo post excluding #topics#, @mentions, URLs, and boilerplate."""
    cleaned = _AT_RE.sub("", _TOPIC_RE.sub("", _URL_RE.sub("", text or "")))
    for b in _BOILERPLATE:
        cleaned = cleaned.replace(b, "")
    return textutil.text_length(cleaned)


def needs_image_summary(res: dict, cfg=None, asked: bool = False) -> bool:
    """True for Weibo posts with images (only short ones when [links.weibo] image_text_threshold > 0)."""
    return sites.needs_image_summary(res, "weibo", sites.settings(cfg), "weibo", body_length,
                                     skip=lambda d: bool(d.get("video_urls")), asked=asked)


def _ident(res: dict) -> str:
    wb = res["weibo"]
    return str(wb.get("post_id") or wb.get("mblogid") or "").strip() or textutil.short_hash(res.get("url"))


def media_keys(res: dict) -> dict[str, str]:
    """MEDIA cache keys of a post's video / image 简介 (read_link looks them up)."""
    return {f"wb_vid:{_ident(res)}": "video", f"wb_img:{_ident(res)}": "image"}


def summarize_images(llm_cfg: dict, res: dict, cfg=None, question: str = "") -> str:
    """Download up to `[links.weibo] max_images` images and summarize text + images with the vision LLM."""
    urls = list(res["weibo"].get("image_urls") or [])
    head = [f"{k}：{res[k]}" for k in ("source", "date") if res.get(k)]
    if res.get("text"):
        head.append(f"正文：{res['text']}")
    return images.summarize_images(llm_cfg, sites.settings(cfg), site="weibo", key=f"wb_img:{_ident(res)}", urls=urls, head=head,
                                   post="原博", prompt=IMAGE_SUMMARY_PROMPT, question=question, ua=UA_DESKTOP,
                                   headers={"Referer": "https://weibo.com/"})


def _video_max_seconds(cfg=None) -> int:
    """Duration cap for downloading a 微博 video: [video] max_duration_seconds, 300 s when that is 0."""
    return int(videos.settings(cfg)["max_duration_seconds"]) or 300


def download_video(wb: dict, out_path: str, cfg=None) -> dict:
    """Download the compact MP4 of a short Weibo video post (SSRF-checked)."""
    ch = videos.settings(cfg)
    max_dur = _video_max_seconds(cfg)
    dur = int(wb.get("video_duration") or 0)
    if dur <= 0:  # unknown length may be long: never downloaded
        raise RuntimeError("Weibo video of unknown length is never downloaded")
    if dur > max_dur:
        raise runtime.TooLong(dur, max_dur)
    if not wb.get("video_urls"):
        raise RuntimeError("no Weibo video URL")
    mp4, url = net.download_mp4(wb["video_urls"], int(ch["max_bytes"]), float(ch["download_timeout_seconds"]),
                                UA_DESKTOP, headers={"Referer": "https://weibo.com/"})
    runtime.atomic_write(out_path, mp4)
    return {"path": out_path, "size": len(mp4), "duration": dur, "url": url}


def summarize_video_post(chat: str, local_id, res: dict, cfg=None, steps=runtime.NO_STEPS) -> tuple[str, str | None]:
    """Download a short Weibo video post's MP4 and summarize with the [video] model."""
    wb = res["weibo"]
    if not wb.get("video_urls"):
        return "", None
    if not (sites.settings(cfg)["weibo"]["video"] and videos.settings(cfg)["enabled"]):
        return "", None
    if int(wb.get("video_duration") or 0) <= 0:  # unknown length may be long: never downloaded
        return "", None
    text = " ".join((res.get("text") or "").split())[:300]
    return sites.summarize_video(
        cfg, steps=steps, site="weibo", key=f"wb_vid:{_ident(res)}",
        path=runtime.media_path(chat, local_id, "wb", _ident(res)),
        download=lambda out: download_video(wb, out, cfg),
        context=(f"微博作者：{wb['author']}" if wb.get("author") else "", f"原配文：{text}" if text else ""))


def _weapp_url(path_low: str, qs: dict) -> str:
    sid = (qs.get("id") or qs.get("mid") or qs.get("mblogid") or [""])[0].strip()
    if "article" in path_low and sid:
        return f"https://card.weibo.com/article/m/show/id/{sid.split(':', 1)[-1]}"
    # profile / topic / search pages also carry an id (a uid, a topic name): not a post
    if any(w in path_low for w in ("profile", "user", "topic", "huati", "search", "super")):
        return ""
    # a post id is a 16-digit mid or a base62 mblogid with letters; a shorter number is a uid
    if sid and re.fullmatch(r"[0-9A-Za-z]+", sid) and not (sid.isdigit() and len(sid) < 14):
        return f"https://m.weibo.cn/detail/{sid}"
    return ""


READER = sites.Reader(
    "weibo", __name__, WEIBO_COOKIE_HOSTS, UA_IOS, fetcher="fetch", short_hosts=WEIBO_SHORT_HOSTS, requests=6,
    post=sites.Post("这条微博", applies=lambda d: d.get("kind") == "status" and bool(d.get("image_urls") or d.get("video_urls")),
                    has_video=lambda d: bool(d.get("video_urls")), summarize_video=summarize_video_post),
    weapp=sites.WeApp(_weapp_url, appids=("wx9074de28009e1111",), names=("微博",)),
)


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "weibo", "微博", "读微博正文、文章和视频；带图的微博连图一起看",
    reader=READER,
    labels={"video": {"label": "视频摘要", "help": sites.VIDEO_HELP}, **sites.image_labels("weibo", "带图的微博")},
    auth=schema.Auth(
        check=check_login,
        qr_start=qr_start,
        qr_poll=qr_poll,
        qr_cancel=qr_cancel,
        qr_frame=qr_frame,
        qr_input=qr_input,
        qr_mode="window",
        on_logout=on_logout,
        keys=("weibo_cookie",),
        help="不登录默认用游客身份读取，一般够用；点击「扫码登录」打开微博官方登录窗口扫码，登录后可读需要登录的内容")))
