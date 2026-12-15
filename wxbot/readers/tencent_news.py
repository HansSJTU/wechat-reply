"""Tencent News (腾讯新闻) shared articles, hot-event topics (`UTR...`), and videos.

Mobile share URLs (`view.inews.qq.com/a|k/<id>`) render a heavy Next.js shell with UI chrome (`听全文`, `生成AI播客`,
`问AI`), whereas desktop `news.qq.com/rain/a/<id>` returns SSR HTML embedding `window.DATA` (articles and videos)
and `application/ld+json` (`CollectionPage` with related reports for `UTR...` hot-event topics) without cookies.

Videos report title + description only (never downloaded). Body images are ignored unless the article is
image-only (`body_length(text)` < [links.tencent] image_text_threshold, default 50 chars), in which case `images.summarize_images`
summarizes them.
"""
import re
from urllib.parse import urlsplit

from ..core import schema
from ..infra import markup, net, runtime, textutil
from ..infra.net import UA_DESKTOP, https
from ..media import images
from . import sites

TENCENT_HOSTS = ("inews.qq.com", "news.qq.com", "new.qq.com", "xw.qq.com")
_PATH_ID_RE = re.compile(r"^/(?:rain/a|a|k|w|wxn|hotevent|cmsid)/([0-9A-Za-z]{8,32})(?:\.html)?(?:/|$)", re.I)
_OMN_ID_RE = re.compile(r"^/omn/(\d{8}[0-9A-Za-z]{4,16})(?:\.html)?(?:/|$)", re.I)
_VIDEO_ID_RE = re.compile(r"^\d{8}V[0-9A-Za-z]+$")
_DATA_RE = re.compile(r"window\.DATA\s*=\s*")
_IMG_KEY_RE = re.compile(r"^IMG_(\d+)$")
_VIDEO_ATYPES = frozenset({"4", "56", "101", "102"})
_TOPIC_MAX_ITEMS = 12
SHORT_CAPTION = 15

IMAGE_SUMMARY_PROMPT = sites.image_summary_prompt("这条腾讯新闻图文", "标题、配文", "这篇文章", "图文")


def parse_url(url: str) -> dict | None:
    """Identify a Tencent News article / video / hot-event URL (`kind`: 'article' | 'topic', `id`)."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not net.host_in(p.hostname, TENCENT_HOSTS):
        return None
    path = p.path or ""
    m = _PATH_ID_RE.match(path) or _OMN_ID_RE.match(path)
    if not m or not any(c.isdigit() for c in m.group(1)):
        return None
    aid = m.group(1)
    kind = "topic" if path.lower().startswith("/hotevent/") or aid.upper().startswith("UTR") else "article"
    return {"kind": kind, "id": aid}


def _parse_duration(val: str) -> int:
    """Parse 'MM:SS' or 'HH:MM:SS' into seconds, 0 when empty or invalid."""
    parts = val.strip().split(":")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return 0
    return sum(int(p) * 60**i for i, p in enumerate(reversed(parts)))


def _extract_images(attrs: dict) -> list[str]:
    out = []
    for _, v in sorted((int(m.group(1)), v) for k, v in attrs.items() if (m := _IMG_KEY_RE.match(k))):
        if (u := https(v.get("origUrl") or "")).startswith("https://") and u not in out:
            out.append(u)
    return out


def _build_result(canon: str, data: dict, aid: str) -> dict:
    atype = str(data.get("article_type") or data.get("atype") or "").strip()
    title = (data.get("title") or "").strip()
    author = "" if (src := (data.get("source") or "").strip()) == "腾讯新闻" else src
    date = (data.get("pubtime") or "").strip()[:16]

    raw_content = (data.get("originContent") or {}).get("text") or ""
    attrs = data.get("originAttribute") or {}
    has_video = any(k.startswith("VIDEO_") for k in attrs) or bool(data.get("videoArr"))
    text = markup.squeeze_lines(markup.strip_html(raw_content))
    image_urls = _extract_images(attrs)
    desc = next((s for k in ("desc", "abstract") if (s := " ".join((data.get(k) or "").split())) and s != title), "")

    if atype in _VIDEO_ATYPES or (not text and not image_urls and (has_video or _VIDEO_ID_RE.match(aid))):
        # Videos: title + description only, never download or vision-summarize cover image
        dur = _parse_duration((attrs.get("VIDEO_0") or {}).get("duration") or "")
        return {
            "url": canon, "title": title or "腾讯新闻视频",
            "source": f"腾讯新闻视频：{author}" if author else "腾讯新闻视频",
            "date": date, "description": desc[:160], "text": desc,
            "partial": (
                "这是腾讯新闻视频，仅读到了标题和简介，未下载视频；别凭标题猜测视频里的其余细节" if desc else
                "这是腾讯新闻视频，仅读到了标题，未下载视频；别凭标题猜测具体内容"
            ),
            "tencent": {"kind": "video", "id": aid, "author": author, "image_urls": [], "video_duration": dur},
        }

    if not title and not text and not image_urls:
        raise RuntimeError("腾讯新闻内容不存在或暂时无法查看")

    return {
        "url": canon, "title": title or " ".join(text.split())[:42] or "腾讯新闻",
        "source": f"腾讯新闻：{author}" if author else "腾讯新闻",
        "date": date, "description": (desc or " ".join(text.split()))[:160], "text": text,
        "tencent": {"kind": "article", "id": aid, "author": author, "image_urls": image_urls, "video_duration": 0},
    }


def _build_topic_result(canon: str, data: dict, ld: dict, aid: str) -> dict:
    title = (data.get("title") or ld.get("name") or "").strip()
    blocks, first_date, first_desc = [], "", ""
    for entry in ((ld.get("mainEntity") or {}).get("itemListElement") or [])[:_TOPIC_MAX_ITEMS]:
        item = entry.get("item") or entry
        headline = (item.get("name") or entry.get("name") or "").strip()
        if not headline:
            continue
        who = ((item.get("author") or {}).get("name") or "").strip()
        when = (item.get("datePublished") or "").replace("T", " ").strip()[:16]
        first_date = first_date or when
        desc = " ".join((item.get("description") or "").split())
        first_desc = first_desc or desc
        meta_str = " · ".join(p for p in (who, when) if p)
        head = f"【{meta_str}】{headline}" if meta_str else headline
        blocks.append(f"{head}\n{desc}" if desc else head)
    return {
        "url": canon, "title": title or "腾讯新闻专题", "source": "腾讯新闻专题",
        "date": textutil.format_ts(data.get("UpdateTime")) or first_date,
        "description": (first_desc or title)[:160], "text": "\n\n".join(blocks),
        "tencent": {"kind": "topic", "id": aid, "author": "", "image_urls": [], "video_duration": 0},
    }


def extract(url: str, page: str, *, info: dict | None = None) -> dict:
    """Parse a `news.qq.com/rain/a/<id>` SSR HTML page (`window.DATA` + JSON-LD) into a `links.extract` dict.
    Not the reader's `parser`: the mobile share pages are read as ordinary web pages."""
    if "babyhome.htm" in url or "404 您访问的页面找不到了" in page:
        raise runtime.Gone("腾讯新闻内容不存在或已被删除")
    data = markup.js_object(page, _DATA_RE)
    ld = markup.ld_json(page)
    if data and data.get("isDeleted") == 1:
        raise runtime.Gone("腾讯新闻内容不存在或已被删除")
    aid = ((data or {}).get("cms_id") or (info or parse_url(url) or {}).get("id") or "").strip()
    canon = f"https://news.qq.com/rain/a/{aid}" if aid else url
    if ld.get("@type") == "CollectionPage":
        return _build_topic_result(canon, data or {}, ld, aid)
    if data is not None:
        return _build_result(canon, data, aid)
    raise RuntimeError("未能解析腾讯新闻页面内容（可能已删除或页面结构已变化）；可按标题上网搜索")


def fetch(url: str, cfg=None) -> dict:
    """Fetch a Tencent News article, video, or hot-event topic from `news.qq.com/rain/a/<id>`."""
    s = sites.settings(cfg)
    info = parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该腾讯新闻链接类型")
    final, status, _, page = net.request_text(
        f"https://news.qq.com/rain/a/{info['id']}", max_bytes=int(s["max_bytes"]), timeout=float(s["timeout_seconds"]),
        ua=UA_DESKTOP, headers={"Referer": "https://news.qq.com/",
                                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        allow_statuses=(200, 403, 404, 410), clip=True,
    )
    if status in (404, 410):
        raise runtime.Gone("腾讯新闻内容不存在或已被删除")
    if status == 403:
        raise RuntimeError("腾讯新闻触发访问限制，暂时读不到这条内容；可按标题上网搜索")
    return extract(final, page, info=info)


def body_length(text: str) -> int:
    """Meaningful text length of a Tencent News article (excluding whitespace and punctuation)."""
    return textutil.text_length(text)


def needs_image_summary(res: dict, cfg=None, asked: bool = False) -> bool:
    """True only when a Tencent News article is image-only (`body_length` < [links.tencent] image_text_threshold)."""
    return sites.needs_image_summary(res, "tencent", sites.settings(cfg), "tencent", body_length,
                                     skip=lambda d: d.get("kind") == "video", asked=asked)


def _ident(res: dict) -> str:
    return res["tencent"]["id"] or textutil.short_hash(res.get("url"))


def media_keys(res: dict) -> dict[str, str]:
    """MEDIA cache key of an article's image 简介 (`read_link` looks it up)."""
    return {f"tx_img:{_ident(res)}": "image"}


def summarize_images(llm_cfg: dict, res: dict, cfg=None, question: str = "") -> str:
    """Download up to `[links.tencent] max_images` images from an image-only article and summarize with the vision LLM."""
    head = [f"{k}：{res[k]}" for k in ("title", "source", "date") if res.get(k)]
    if res.get("text"):
        head.append(f"正文：{res['text']}")
    return images.summarize_images(
        llm_cfg, sites.settings(cfg), site="tencent", key=f"tx_img:{_ident(res)}", urls=list(res["tencent"]["image_urls"]),
        head=head, post="原文", prompt=IMAGE_SUMMARY_PROMPT, question=question, ua=UA_DESKTOP,
        headers={"Referer": "https://news.qq.com/"},
    )


READER = sites.Reader(
    "tencent", __name__, TENCENT_HOSTS, UA_DESKTOP, fetcher="fetch",
    post=sites.Post("这条腾讯新闻内容", applies=lambda d: d.get("kind") != "video" and bool(d.get("image_urls"))),
)


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "tencent", "腾讯新闻", "读腾讯新闻文章、热点专题和视频标题；纯图文章连图一起看，视频不下载",
    reader=READER,
    labels=sites.image_labels("tencent", "纯图文章")))
