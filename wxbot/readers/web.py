"""L3: ordinary web pages and 公众号 articles: fetching a page with the site's User-Agent, and its
title, source, date and article text (a CMS's embedded payload, trafilatura, or the 公众号
#js_content). The site readers fall back on article_text() for pages they cannot parse."""
import datetime
import html as htmlmod
import re
from urllib.parse import urlsplit

from ..core import schema
from ..infra import markup, net, textutil

# (host, path_re, new_host): share URLs whose sibling host serves clean server-rendered HTML
_HOST_REWRITES = (
    ("m.10jqka.com.cn", re.compile(r"^/\d{8}/c\d+.*\.shtml$"), "news.10jqka.com.cn"),
    ("www.guancha.cn", re.compile(r"^/[^/]+/\d{4}_\d{2}_\d{2}_\d+\.shtml$"), "m.guancha.cn"),
)


def _rewrite_url(url: str) -> str:
    """Rewrite a URL matching `_HOST_REWRITES` to its server-rendered sibling host."""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    for src, path_re, dst in _HOST_REWRITES:
        if host == src and path_re.match(p.path or ""):
            return p._replace(netloc=dst).geturl()
    return url


def get_page(url, s) -> tuple[str, str, str]:
    """(final url, content type, page text) of a shared link, with each site's own User-Agent."""
    final, _, ctype, raw, enc = net._request(_rewrite_url(url), max_bytes=int(s["max_bytes"]),
                                             timeout=float(s["timeout_seconds"]), ua=None, clip=True, text_only=True)
    return final, ctype, raw.decode(enc, errors="replace")


def _js_var(page, name):
    """A `var name = "…"` / `htmlDecode("…")` / `'…'` value of a 公众号 page."""
    m = re.search(r"var\s+" + name + r"""\s*=\s*(?:htmlDecode\()?\s*(["'])(.*?)\1""", page)
    return htmlmod.unescape(m.group(2)).strip() if m else ""


_JS_PLACEHOLDER_RE = re.compile(
    r"(?:不支持\s*javascript|启用\s*javascript|开启\s*javascript|enable\s+javascript|javascript\s+is\s+(?:disabled|required))",
    re.I,
)


# CMS pages that store their article HTML outside normal DOM (hidden <textarea> or JS string)
_EMBEDDED_BODY_RES = (
    re.compile(r"""<textarea\b[^>]*\bclass=["'][^"']*\barticle-content\b[^"']*["'][^>]*>(.*?)</textarea>""", re.I | re.S),
    re.compile(r"""\bvar\s+contentdate\s*=\s*(["'])((?:\\.|(?!\1).)*?)\1""", re.S),
)
_CMS_PLACEHOLDER_RE = re.compile(r"\[!--begin:[^\]]*--\].*?\[!--end:[^\]]*--\]", re.S)


def _embedded_body(page: str) -> str:
    """Article text when a CMS hides HTML inside a <textarea> or JS string instead of the DOM."""
    for pat in _EMBEDDED_BODY_RES:
        if m := pat.search(page):
            frag = re.sub(r'\\(["\'/])', r"\1", m.group(m.lastindex))
            if text := markup.strip_html(_CMS_PLACEHOLDER_RE.sub("", frag)):
                return text
    return ""


def article_text(page):
    """The article text: a CMS's embedded payload, else trafilatura when installed, else the 公众号 #js_content
    div or the whole page."""
    if text := _embedded_body(page):
        return text
    try:
        import trafilatura
        text = trafilatura.extract(page, include_comments=False, include_tables=True)
        if text and len(text) > 80:
            return text
    except ImportError:
        pass
    m = re.search(r'(?is)<div[^>]+id="js_content"[^>]*>(.*?)<script', page)
    return markup.strip_html(m.group(1) if m else re.sub(r"(?is)<head.*?</head>", "", page))


def _page_meta(url, page) -> tuple[str, str]:
    """(publish date "YYYY-MM-DD", site name) a page states, from trafilatura's metadata; a site name that is
    just the host is dropped. max_date is today in Beijing, so a morning article here is not "in the future"."""
    try:
        import trafilatura
    except ImportError:
        return "", markup.meta(page, "og:site_name")
    doc = trafilatura.extract_metadata(page, default_url=url, date_config={
        "extensive_search": False, "original_date": True,
        "max_date": datetime.datetime.now(textutil.BEIJING).strftime("%Y-%m-%d")})
    site = doc.sitename or ""
    return doc.date or "", "" if net.host_in(urlsplit(url).hostname, (site.lower(),)) else site


class NoArticle(RuntimeError):
    """A 公众号 page without its article: now and then WeChat sends one for a good link."""


def extract(url, page) -> dict:
    """Title, source, date and text of a fetched page (a site reader with its own `parser` is asked first,
    by wxbot/features/links.py)."""
    host = (urlsplit(url).hostname or "").lower()
    res = {"url": url, "title": markup.meta(page, "og:title") or _js_var(page, "msg_title"), "source": "", "date": "",
           "description": markup.meta(page, "og:description") or markup.meta(page, "description")}
    if not res["title"]:
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
        res["title"] = htmlmod.unescape(m.group(1)).strip() if m else ""
    if host == "mp.weixin.qq.com":
        if "js_content" not in page and ("环境异常" in page or "完成验证" in page):
            raise RuntimeError("微信要求验证，读不到这篇文章")
        if "该内容已被发布者删除" in page or "此内容因违规无法查看" in page:
            raise RuntimeError("文章已被删除或无法查看")
        if 'id="js_content"' not in page:
            raise NoArticle("页面里没有文章正文（链接不完整，或微信要求验证）")
        res.update(source="公众号：" + _js_var(page, "nickname") if _js_var(page, "nickname") else "",
                   date=_js_var(page, "createTime"),
                   description=_js_var(page, "msg_desc") or res["description"])
    else:
        res["date"], res["source"] = _page_meta(url, page)
    res["text"] = article_text(page)
    if len(res["text"]) < 200 and _JS_PLACEHOLDER_RE.search(res["text"]):
        res["text"] = ""
    return res


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
WEB_CONFIG = schema.register_configurable(schema.Configurable(
    "web", "链接解析", "聊天里分享的所有链接都经过这里；关掉就一个都不读",
    section="links",
    keys=("enabled", "summary", "prefetch", "max_chars", "max_per_message", "timeout_seconds", "max_bytes",
          "cache_minutes"),
    labels={"summary": {"label": "生成摘要", "help": "每个链接写一段 50–100 字的摘要，回复和记忆都能用（多一次模型调用）"},
            "prefetch": {"label": "预读取", "help": "链接一发来就读取，回复时不用再等"},
            "max_chars": {"label": "正文长度上限", "unit": "字", "advanced": True},
            "max_per_message": {"label": "单条消息链接上限", "unit": "个", "advanced": True},
            "timeout_seconds": {"label": "请求超时", "unit": "秒", "advanced": True},
            "max_bytes": {"label": "网页大小上限", "unit": "MB", "scale": 1_000_000, "advanced": True},
            "cache_minutes": {"label": "缓存时长", "unit": "分钟", "advanced": True}}))
MP_CONFIG = schema.register_configurable(schema.Configurable(
    "mp", "公众号", "读文章正文",
    hosts=("mp.weixin.qq.com",)))
