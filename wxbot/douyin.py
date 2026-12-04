"""Douyin (抖音) shared links: short-link resolution and mobile share-page text parsing.

Shared `v.douyin.com/xxxx` links resolve via HTTP 302 (`links.resolve_url`) to `iesdouyin.com/share/video|note/<id>`
or `www.douyin.com/video|note/<id>`. Fetching `https://www.iesdouyin.com/share/<kind>/<id>/` with an iOS Safari UA
parses `window._ROUTER_DATA` (or `<script id="RENDER_DATA">`) for title, author, date, caption text and engagement
stats when Douyin serves them; videos are not downloaded and images are not summarized.

In practice, Douyin's Argus pre-handler usually strips `videoInfoRes` from anonymous share pages (requiring client JS
signing / cookies); when that happens, `extract()` reports the block honestly so the reply model can fall back to
searching by title instead of guessing.
"""
import json
import re
from urllib.parse import parse_qs, unquote, urlsplit

from . import sites
from .sites import UA_IOS, meta

DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")
DOUYIN_SHORT_HOSTS = ("v.douyin.com",)
_VIDEO_RE = re.compile(r"^/(?:share/)?video/(\d+)")
_NOTE_RE = re.compile(r"^/(?:share/)?(?:note|slides)/(\d+)")
_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*")
_RENDER_DATA_RE = re.compile(r'<script[^>]+id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>', re.I | re.S)
_HASHTAG_RE = re.compile(r"#[^\s#]+")
_GENERIC_TITLES = ("在抖音记录美好生活", "抖音-记录美好生活", "抖音短视频", "抖音")


def is_short_host(host: str | None) -> bool:
    return sites.host_in(host, DOUYIN_SHORT_HOSTS)


def parse_url(url: str) -> dict | None:
    """Identify a Douyin video or 图文 note URL (`kind`: 'video' | 'note', `id`)."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if not sites.host_in(host, DOUYIN_HOSTS) or is_short_host(host):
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


def _router_data(page: str) -> dict | None:
    """Decode `window._ROUTER_DATA = {...}` (or fallback URL-encoded `<script id="RENDER_DATA">`)."""
    m = _ROUTER_RE.search(page or "")
    if m:
        end = page.find("</script>", m.end())
        if end != -1:
            raw = sites._JS_UNDEF_RE.sub(lambda x: x.group(0) if x.group(0).startswith('"') else "null", page[m.end():end])
            try:
                obj, _ = json.JSONDecoder().raw_decode(raw.lstrip())
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                pass
    if (rm := _RENDER_DATA_RE.search(page or "")):
        raw = rm.group(1).strip()
        for cand in (unquote(raw), raw):
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def _find_item(router: dict) -> tuple[dict | None, str, bool]:
    """Return `(item_dict, filter_reason, has_page_shell)` from `_ROUTER_DATA`."""
    ld = router.get("loaderData") if isinstance(router.get("loaderData"), dict) else {}
    has_shell = False
    for k, v in ld.items():
        if not isinstance(v, dict):
            continue
        if k.startswith(("video_", "note_")) or "itemId" in v:
            has_shell = True
        vir = v.get("videoInfoRes") or v.get("noteInfoRes")
        if isinstance(vir, dict):
            items = vir.get("item_list") or []
            if items and isinstance(items[0], dict):
                return items[0], "", True
            flt = vir.get("filter_list") or []
            if flt and isinstance(flt[0], dict):
                reason = str(flt[0].get("detail_msg") or flt[0].get("notice") or flt[0].get("filter_reason") or "").strip()
                return None, reason or "作品不可访问", True
    # RENDER_DATA fallback: aweme.detail
    for v in router.values():
        if isinstance(v, dict) and isinstance((aw := v.get("aweme")), dict):
            detail = aw.get("detail")
            if isinstance(detail, dict) and detail.get("awemeId"):
                return detail, "", True
    return None, "", has_shell


def _extract_stats(item: dict) -> dict:
    st = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
    out = {}
    for k in ("digg_count", "comment_count", "collect_count", "share_count"):
        try:
            n = int(st.get(k) or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            out[k] = n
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
    return sites.squeeze_lines((desc or "").replace("\r\n", "\n").replace("\r", "\n"))


def _is_generic_title(title: str) -> bool:
    t = (title or "").strip()
    return not t or any(t.startswith(g) for g in _GENERIC_TITLES)


def _pick_title(item: dict, desc: str, author: str) -> str:
    for k in ("item_title", "preview_title", "title"):
        if (t := str(item.get(k) or "").strip()):
            return t
    clean = " ".join(_HASHTAG_RE.sub("", desc).split()).strip()
    if clean:
        return clean[:48]
    if desc:
        return " ".join(desc.split())[:48]
    return f"{author}的抖音作品" if author else "抖音作品"


def extract(url: str, page: str) -> dict:
    """Parse a fetched Douyin mobile share HTML page into a `links.extract`-compatible dict."""
    path = (urlsplit(url).path or "").lower()
    if path.startswith(("/login", "/passport")):
        raise RuntimeError("抖音要求登录，暂时读不到这条内容；可按标题上网搜索")

    info = parse_url(url) or {"kind": "video", "id": ""}
    router = _router_data(page)
    item, filter_reason, has_shell = _find_item(router) if router else (None, "", False)

    if item is not None:
        aweme_id = str(item.get("aweme_id") or item.get("awemeId") or info.get("id") or "").strip()
        author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
        author = str(author_obj.get("nickname") or "").strip()
        desc = _clean_desc(str(item.get("desc") or ""))
        title = _pick_title(item, desc, author)
        date = sites.format_ts(item.get("create_time") or item.get("createTime"))
        is_note = info.get("kind") == "note" or str(item.get("aweme_type") or item.get("awemeType") or "") in ("2", "68")
        canon_kind = "note" if is_note else "video"
        canonical = f"https://www.douyin.com/{canon_kind}/{aweme_id}" if aweme_id else url
        res = {
            "url": canonical,
            "title": title,
            "source": f"抖音：{author}" if author else "抖音",
            "date": date,
            "description": " ".join(desc.split())[:160],
            "text": desc,
            "douyin": {
                "aweme_id": aweme_id,
                "author": author,
                "stats": _extract_stats(item),
            },
        }
        if not desc:
            res["partial"] = "这条抖音作品没有配文（视频不下载），只读到了标题；别凭标题猜内容"
        return res

    if filter_reason:
        raise RuntimeError(f"抖音作品不存在或无法查看（{filter_reason}）")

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
                "author": "",
                "stats": {},
            },
        }

    if has_shell or 'nonce="argus-' in (page or "") or "var glb;" in (page or ""):
        raise RuntimeError("抖音分享页未返回作品数据（触发风控或需要浏览器签名校验），暂时读不到这条内容；可按标题上网搜索")
    raise RuntimeError("未能解析抖音页面内容（可能需要登录或页面结构已变化）；可按标题上网搜索")


def fetch(url: str, cfg=None) -> dict:
    """Fetch a Douyin post via its mobile share page (`iesdouyin.com/share/...`, iOS UA)."""
    from . import links

    s = links.settings(cfg or {})
    info = parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该抖音链接类型")
    share_url = f"https://www.iesdouyin.com/share/{info['kind']}/{info['id']}/"
    final, status, _, page = links.request_text(
        share_url,
        max_bytes=int(s["max_bytes"]),
        timeout=float(s["timeout_seconds"]),
        ua=UA_IOS,
        headers={
            "Referer": "https://www.iesdouyin.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        allow_statuses=(200, 403, 404, 410),
        clip=True,
    )
    if status in (404, 410):
        raise RuntimeError("抖音作品不存在或已被删除")
    if status == 403:
        raise RuntimeError("抖音触发访问限制，暂时读不到这条内容；可按标题上网搜索")
    return extract(final, page)


READER = sites.Reader(
    "douyin", __name__, DOUYIN_HOSTS, UA_IOS, short_hosts=DOUYIN_SHORT_HOSTS,
    tool_fields=lambda d: {"stats": st} if (st := format_stats(d.get("stats") or {})) else {},
)
