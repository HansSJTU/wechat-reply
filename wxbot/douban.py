"""Douban (豆瓣) subjects (电影/剧集/图书/音乐), reviews (影评/书评/乐评), notes (日记), and group topics (小组帖子).

Desktop pages (`movie.douban.com`, `www.douban.com/note|group/topic`) frequently redirect bare clients to
`sec.douban.com` or return HTTP 403, whereas Douban's mobile JSON API (`m.douban.com/rexxar/api/v2/...` with
iOS UA + `Referer: https://m.douban.com/...`) serves all four content types anonymously without cookies.
`fetch()` reads through Rexxar first and falls back to server-rendered desktop HTML (`UA_DESKTOP` + `Referer`),
and `extract()` parses server-rendered HTML directly while reporting Douban's detection / login walls clearly.
"""
import html as htmlmod
import json
import re
from urllib.parse import parse_qs, unquote, urlsplit

from . import sites
from .log import log
from .sites import UA_DESKTOP, UA_IOS, meta

DOUBAN_HOSTS = ("douban.com",)

_SUBJECT_RE = re.compile(r"^/subject/(\d+)(?:/|$)")
_M_SUBJECT_RE = re.compile(r"^/(movie|tv|book|music)/subject/(\d+)(?:/|$)")
_REVIEW_RE = re.compile(r"^/review/(\d+)(?:/|$)")
_M_REVIEW_RE = re.compile(r"^/(movie|tv|book|music)/review/(\d+)(?:/|$)")
_NOTE_RE = re.compile(r"^/note/(\d+)(?:/|$)")
_TOPIC_RE = re.compile(r"^/group/topic/(\d+)(?:/|$)")
_DISPATCH_RE = re.compile(r"^/doubanapp/dispatch/(movie|tv|book|music|review|note)/(\d+)(?:/|$)")
_DISPATCH_URI_RE = re.compile(r"^/?(group/topic|movie|tv|book|music|review|note)/(\d+)")

_SUBTYPE_LABELS = {"movie": "豆瓣电影", "tv": "豆瓣剧集", "book": "豆瓣读书", "music": "豆瓣音乐"}
_REVIEW_LABELS = {"movie": "豆瓣影评", "tv": "豆瓣剧评", "book": "豆瓣书评", "music": "豆瓣乐评"}


def _parse_subpath(host: str, path: str) -> dict | None:
    if host in ("movie.douban.com", "book.douban.com", "music.douban.com"):
        sub = host.split(".", 1)[0]
        if (m := _SUBJECT_RE.match(path)):
            sid = m.group(1)
            return {"kind": "subject", "subtype": sub, "id": sid, "web_url": f"https://{sub}.douban.com/subject/{sid}/"}
        if (m := _REVIEW_RE.match(path)):
            rid = m.group(1)
            return {"kind": "review", "subtype": sub, "id": rid, "web_url": f"https://{sub}.douban.com/review/{rid}/"}
    if host == "m.douban.com":
        if (m := _M_SUBJECT_RE.match(path)):
            sub, sid = m.group(1), m.group(2)
            web_host = "movie" if sub == "tv" else sub
            return {"kind": "subject", "subtype": sub, "id": sid, "web_url": f"https://{web_host}.douban.com/subject/{sid}/"}
        if (m := _M_REVIEW_RE.match(path)):
            sub, rid = m.group(1), m.group(2)
            web_host = "movie" if sub == "tv" else sub
            return {"kind": "review", "subtype": sub, "id": rid, "web_url": f"https://{web_host}.douban.com/review/{rid}/"}
    if host in ("www.douban.com", "douban.com", "m.douban.com"):
        if (m := _REVIEW_RE.match(path)):
            rid = m.group(1)
            return {"kind": "review", "subtype": "", "id": rid, "web_url": f"https://www.douban.com/review/{rid}/"}
        if (m := _NOTE_RE.match(path)):
            nid = m.group(1)
            return {"kind": "note", "id": nid, "web_url": f"https://www.douban.com/note/{nid}/"}
        if (m := _TOPIC_RE.match(path)):
            tid = m.group(1)
            return {"kind": "topic", "id": tid, "web_url": f"https://www.douban.com/group/topic/{tid}/"}
    return None


def parse_url(url: str) -> dict | None:
    """Identify a Douban subject, review, note, or group topic URL (desktop, `m.douban.com`, or app dispatch)."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if not sites.host_in(host, DOUBAN_HOSTS):
        return None
    path = p.path or ""
    if hit := _parse_subpath(host, path):
        return hit
    # App share dispatch URLs: /doubanapp/dispatch/review/123 or /doubanapp/dispatch?uri=/group/topic/123
    if (m := _DISPATCH_RE.match(path)):
        kind_s, oid = m.group(1), m.group(2)
        if kind_s in ("movie", "tv", "book", "music"):
            web_host = "movie" if kind_s == "tv" else kind_s
            return {"kind": "subject", "subtype": kind_s, "id": oid, "web_url": f"https://{web_host}.douban.com/subject/{oid}/"}
        if kind_s == "review":
            return {"kind": "review", "subtype": "", "id": oid, "web_url": f"https://www.douban.com/review/{oid}/"}
        if kind_s == "note":
            return {"kind": "note", "id": oid, "web_url": f"https://www.douban.com/note/{oid}/"}
    if path.startswith("/doubanapp/dispatch"):
        uri = unquote((parse_qs(p.query).get("uri") or [""])[0]).split("?", 1)[0]
        if (m := _DISPATCH_URI_RE.match(uri)):
            seg, oid = m.group(1), m.group(2)
            if seg == "group/topic":
                return {"kind": "topic", "id": oid, "web_url": f"https://www.douban.com/group/topic/{oid}/"}
            if seg in ("movie", "tv", "book", "music"):
                web_host = "movie" if seg == "tv" else seg
                return {"kind": "subject", "subtype": seg, "id": oid, "web_url": f"https://{web_host}.douban.com/subject/{oid}/"}
            if seg == "review":
                return {"kind": "review", "subtype": "", "id": oid, "web_url": f"https://www.douban.com/review/{oid}/"}
            if seg == "note":
                return {"kind": "note", "id": oid, "web_url": f"https://www.douban.com/note/{oid}/"}
    return None


def reply_count(cfg=None) -> int:
    """How many top replies a 豆瓣小组帖子 reads: [links] douban_topic_replies, 0-20."""
    from . import links
    return max(0, min(20, int(links.settings(cfg or {})["douban_topic_replies"])))


def read_label(res: dict) -> str:
    """The read step's chip for a 豆瓣小组帖子: '读取链接 · 5/48 条回复'; '' for other Douban links."""
    db = res.get("douban") or {}
    if db.get("kind") != "topic" or not db.get("replies"):
        return ""
    n, total = db["replies"], db.get("total_replies") or 0
    return f"读取链接 · {n}/{total} 条回复" if total > n else f"读取链接 · {n} 条回复"


def _names(items, limit: int = 5) -> str:
    out = []
    for x in items or []:
        name = str(x.get("name") if isinstance(x, dict) else x or "").strip()
        if name and name not in out:
            out.append(name)
        if len(out) >= limit:
            break
    return " / ".join(out)


def _trim_dt(val: str) -> str:
    s = str(val or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", s)
    return m.group(1) if m else s


def _clean_rich_html(fragment: str) -> str:
    """Clean Douban review / note / topic HTML into readable plain text."""
    if not fragment:
        return ""
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", fragment)
    s = re.sub(r"(?is)<figcaption[^>]*>(.*?)</figcaption>",
               lambda m: f"\n（图注：{re.sub(r'<[^>]+>', '', m.group(1)).strip()}）\n", s)
    return sites.squeeze_lines(sites.strip_html(s))


def _format_topic_replies(comments_data: dict | None, n_replies: int) -> list[str]:
    """Top replies of a Douban group topic: popular_comments first, then chronological comments, deduped."""
    if n_replies <= 0 or not isinstance(comments_data, dict):
        return []
    seen = set()
    lines = []
    for bucket in (comments_data.get("popular_comments") or [], comments_data.get("comments") or []):
        for c in bucket:
            if len(lines) >= n_replies:
                return lines
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            if cid and cid in seen:
                continue
            text = sites.squeeze_lines(str(c.get("text") or ""))
            if not text:
                continue
            if cid:
                seen.add(cid)
            author = str((c.get("author") or {}).get("name") or "豆友").strip()
            votes = int(c.get("vote_count") or 0)
            tag = f"{author}（{votes}赞）" if votes > 0 else author
            lines.append(f"【{tag}】{text}")
    return lines


def extract_api_json(url: str, data: dict, info: dict, *, comments: dict | None = None, n_replies: int = 5) -> dict:
    """Turn a `m.douban.com/rexxar/api/v2` JSON response into a `links.extract`-compatible dict."""
    if not isinstance(data, dict) or data.get("code") in (404, 1004, 1005) or data.get("msg") == "traversal_error":
        raise RuntimeError("豆瓣内容不存在或已被删除")

    kind = info["kind"]
    oid = str(data.get("id") or info.get("id") or "")

    if kind == "subject":
        sub = str(data.get("type") or info.get("subtype") or "movie").lower()
        if sub not in _SUBTYPE_LABELS:
            sub = info.get("subtype") or "movie"
        title = str(data.get("title") or "").strip()
        orig = str(data.get("original_title") or "").strip()
        rating_obj = data.get("rating") if isinstance(data.get("rating"), dict) else {}
        rating_val = float(rating_obj.get("value") or 0)
        rating_cnt = int(rating_obj.get("count") or 0)
        pub = data.get("pubdate")
        pub_str = " / ".join(str(x) for x in pub if x) if isinstance(pub, list) else str(pub or "").strip()
        year = str(data.get("year") or "").strip() or (m.group(0) if (m := re.search(r"\d{4}", pub_str)) else "")

        lines = []
        if orig and orig != title:
            lines.append(f"原名：{orig}")
        if rating_val > 0:
            cnt_note = f"（{rating_cnt}人评价）" if rating_cnt > 0 else ""
            lines.append(f"评分：{rating_val:.1f} / 10{cnt_note}")
        elif reason := str(data.get("null_rating_reason") or "").strip():
            lines.append(f"评分：{reason}")
        if year:
            lines.append(f"年份：{year}")
        if sub in ("movie", "tv"):
            if d := _names(data.get("directors"), 4):
                lines.append(f"导演：{d}")
            if a := _names(data.get("actors"), 6):
                lines.append(f"主演：{a}")
            if g := _names(data.get("genres"), 6):
                lines.append(f"类型：{g}")
            if c := _names(data.get("countries"), 4):
                lines.append(f"国家/地区：{c}")
            if ep := int(data.get("episodes_count") or 0):
                lines.append(f"集数：{ep}集")
            if dur := _names(data.get("durations"), 2):
                lines.append(f"片长：{dur}")
        elif sub == "book":
            if a := _names(data.get("author"), 5):
                lines.append(f"作者：{a}")
            if tr := _names(data.get("translator"), 4):
                lines.append(f"译者：{tr}")
            if pr := _names(data.get("press"), 3):
                lines.append(f"出版社：{pr}")
            if pub_str:
                lines.append(f"出版时间：{pub_str}")
            if pg := _names(data.get("pages"), 2):
                lines.append(f"页数：{pg}")
        elif sub == "music":
            if sg := _names(data.get("singer"), 5):
                lines.append(f"表演者：{sg}")
            if pub_str:
                lines.append(f"发行时间：{pub_str}")

        intro = sites.squeeze_lines(str(data.get("intro") or ""))
        if intro:
            lines.append("")
            lines.append(f"简介：\n{intro}")
        text = "\n".join(lines).strip()
        return {
            "url": str(data.get("url") or info.get("web_url") or url),
            "title": title,
            "source": _SUBTYPE_LABELS.get(sub, "豆瓣"),
            "date": year or pub_str,
            "description": " ".join((intro or str(data.get("card_subtitle") or "")).split())[:160],
            "text": text,
            "douban": {
                "kind": "subject", "subtype": sub, "id": oid,
                "rating": rating_val, "rating_count": rating_cnt, "year": year,
            },
        }

    if kind == "review":
        title = str(data.get("title") or "").strip()
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        author = str(user.get("name") or "").strip()
        subj = data.get("subject") if isinstance(data.get("subject"), dict) else {}
        subj_title = str(subj.get("title") or "").strip()
        subj_type = str(subj.get("type") or info.get("subtype") or "").lower()
        tname = str(data.get("type_name") or "").strip()
        prefix = f"豆瓣{tname}" if tname else _REVIEW_LABELS.get(subj_type, "豆瓣评论")
        rating_obj = data.get("rating") if isinstance(data.get("rating"), dict) else {}
        stars = int(rating_obj.get("value") or rating_obj.get("star_count") or 0)
        body = _clean_rich_html(str(data.get("content") or "")) or sites.squeeze_lines(str(data.get("abstract") or ""))
        head = []
        if subj_title:
            star_str = f"（打分 {stars}/5）" if stars > 0 else ""
            head.append(f"评《{subj_title}》{star_str}")
        text = "\n\n".join([*head, body]).strip() if body else "\n".join(head)
        return {
            "url": str(data.get("url") or info.get("web_url") or url),
            "title": title or (f"《{subj_title}》评论" if subj_title else "豆瓣评论"),
            "source": f"{prefix}：{author}" if author else prefix,
            "date": _trim_dt(data.get("create_time") or ""),
            "description": " ".join((str(data.get("abstract") or body)).split())[:160],
            "text": text,
            "douban": {"kind": "review", "id": oid, "author": author, "subject": subj_title, "rating": stars},
        }

    if kind == "note":
        title = str(data.get("title") or "").strip()
        author = str((data.get("author") or {}).get("name") or "").strip()
        body = _clean_rich_html(str(data.get("content") or "")) or sites.squeeze_lines(str(data.get("abstract") or ""))
        return {
            "url": str(data.get("url") or info.get("web_url") or url),
            "title": title or "豆瓣日记",
            "source": f"豆瓣日记：{author}" if author else "豆瓣日记",
            "date": _trim_dt(data.get("create_time") or data.get("update_time") or ""),
            "description": " ".join((str(data.get("abstract") or body)).split())[:160],
            "text": body,
            "douban": {"kind": "note", "id": oid, "author": author},
        }

    if kind == "topic":
        title = str(data.get("title") or "").strip()
        author = str((data.get("author") or {}).get("name") or "").strip()
        group_name = str((data.get("group") or {}).get("name") or "").strip()
        body = _clean_rich_html(str(data.get("content") or "")) or sites.squeeze_lines(str(data.get("abstract") or ""))
        replies = _format_topic_replies(comments, n_replies)
        parts = [body] if body else []
        if replies:
            parts.append("【热门/前排回复】\n" + "\n".join(replies))
        text = "\n\n".join(parts).strip()
        grp_label = f"豆瓣小组「{group_name}」" if group_name else "豆瓣小组"
        return {
            "url": str(info.get("web_url") or data.get("url") or url),
            "title": title or "豆瓣小组帖子",
            "source": f"{grp_label}：{author}" if author else grp_label,
            "date": _trim_dt(data.get("create_time") or ""),
            "description": " ".join((str(data.get("abstract") or body)).split())[:160],
            "text": text,
            "douban": {
                "kind": "topic", "id": oid, "author": author, "group": group_name,
                "replies": len(replies),
                "total_replies": int((comments or {}).get("total") or data.get("comments_count") or 0),
            },
        }
    raise RuntimeError("暂不支持该豆瓣链接类型")


def _strip_site_suffix(title: str) -> str:
    return re.sub(r"\s*(?:\(豆瓣\)|（豆瓣）|[-–—]\s*豆瓣)\s*$", "", title or "").strip()


def _check_wall(url: str, page: str) -> None:
    """Raise a clear error when Douban redirects to its security check / login wall or 404 page."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "sec.douban.com" or "/misc/sorry" in (urlsplit(url).path or "").lower():
        raise RuntimeError("豆瓣触发安全检测，暂时读不到这个页面；可按标题上网搜索")
    if host == "accounts.douban.com" or "/accounts/login" in (urlsplit(url).path or "").lower():
        raise RuntimeError("豆瓣要求登录，暂时读不到这个页面；可按标题上网搜索")
    m_t = re.search(r"(?is)<title[^>]*>(.*?)</title>", page or "")
    ptitle = htmlmod.unescape(m_t.group(1)).strip() if m_t else ""
    if ptitle == "豆瓣" and "载入中" in page and len(page) < 12000:
        raise RuntimeError("豆瓣触发安全检测，暂时读不到这个页面；可按标题上网搜索")
    if ptitle in ("没有访问权限", "登录豆瓣") or "检测到有异常请求" in page or "有异常请求从你的 IP 发出" in page:
        raise RuntimeError("豆瓣触发访问限制或要求登录，暂时读不到这个页面；可按标题上网搜索")
    if "页面不存在" in ptitle or "你想访问的页面不存在" in page:
        raise RuntimeError("豆瓣内容不存在或已被删除")


def _extract_div_by_id(page: str, elem_id: str) -> str:
    """Extract inner HTML of `<div id=elem_id>` (handles nested divs cleanly)."""
    m = re.search(r'(?is)<div[^>]+id=["\']' + re.escape(elem_id) + r'["\'][^>]*>', page or "")
    if not m:
        return ""
    pos, depth = m.end(), 1
    for tag in re.finditer(r"(?is)<(/?)div\b[^>]*>", page[pos:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return page[pos:pos + tag.start()]
    return page[pos:pos + 20000]


def _extract_html_subject(url: str, page: str, info: dict) -> dict:
    ld = sites.ld_json(page)
    sub = info.get("subtype") or "movie"
    title = str(ld.get("name") or "").strip() or _strip_site_suffix(meta(page, "og:title"))
    if not title and (m := re.search(r"(?is)<h1[^>]*>(.*?)</h1>", page)):
        title = sites.strip_html(m.group(1)).strip()
    if not title and (m := re.search(r"(?is)<title[^>]*>(.*?)</title>", page)):
        title = _strip_site_suffix(htmlmod.unescape(m.group(1)).strip())

    rating_val = 0.0
    if (m := re.search(r'(?is)class="[^"]*\brating_num\b[^"]*"[^>]*>\s*([0-9.]+)', page)):
        try:
            rating_val = float(m.group(1))
        except ValueError:
            pass
    rating_cnt = 0
    if (m := re.search(r'(?is)property=["\']v:votes["\'][^>]*>\s*(\d+)', page)):
        rating_cnt = int(m.group(1))
    year = ""
    if (m := re.search(r'(?is)class="year"[^>]*>\((\d{4})\)', page)):
        year = m.group(1)

    info_html = _extract_div_by_id(page, "info")
    info_lines = []
    for raw_seg in re.split(r"(?i)<br\s*/?>", re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", info_html)):
        clean = " ".join(htmlmod.unescape(re.sub(r"<[^>]+>", " ", raw_seg)).replace("\xa0", " ").split())
        clean = re.sub(r"\s*[:：]\s*", "：", clean, count=1)
        if clean and not clean.endswith("："):
            info_lines.append(clean)
            if not year and any(clean.startswith(k) for k in ("出版年：", "出版时间：", "发行时间：", "上映日期：")):
                if ym := re.search(r"\d{4}", clean):
                    year = ym.group(0)

    report = _extract_div_by_id(page, "link-report") or _extract_div_by_id(page, "link-report-intra")
    if (m_all := re.search(r'(?is)<span[^>]+class="[^"]*\ball\b[^"]*\bhidden\b[^"]*"[^>]*>(.*?)</span>', report)):
        summary = _clean_rich_html(m_all.group(1))
    else:
        summary = _clean_rich_html(report)

    lines = []
    if rating_val > 0:
        cnt_note = f"（{rating_cnt}人评价）" if rating_cnt > 0 else ""
        lines.append(f"评分：{rating_val:.1f} / 10{cnt_note}")
    if year and not any(x.startswith("年份：") for x in info_lines):
        lines.append(f"年份：{year}")
    lines.extend(info_lines[:10])
    if summary:
        lines.append("")
        lines.append(f"简介：\n{summary}")
    text = "\n".join(lines).strip()
    return {
        "url": info.get("web_url") or url,
        "title": title,
        "source": _SUBTYPE_LABELS.get(sub, "豆瓣"),
        "date": year,
        "description": " ".join((summary or text).split())[:160],
        "text": text,
        "douban": {
            "kind": "subject", "subtype": sub, "id": info.get("id") or "",
            "rating": rating_val, "rating_count": rating_cnt, "year": year,
        },
    }


def extract(url: str, page: str, *, info: dict | None = None, n_replies: int = 5) -> dict:
    """Parse a server-rendered Douban HTML page into a `links.extract`-compatible dict."""
    _check_wall(url, page)
    info = info or parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该豆瓣链接类型")
    kind = info["kind"]
    if kind == "subject":
        return _extract_html_subject(url, page, info)

    title = ""
    if (m := re.search(r"(?is)<h1[^>]*>(.*?)</h1>", page)):
        title = sites.strip_html(m.group(1)).strip()
    if not title:
        title = _strip_site_suffix(meta(page, "og:title"))
    if not title and (m := re.search(r"(?is)<title[^>]*>(.*?)</title>", page)):
        title = _strip_site_suffix(htmlmod.unescape(m.group(1)).strip())

    author = ""
    if (m := re.search(r'(?is)class="[^"]*\b(?:note-author|from)\b[^"]*"[^>]*>(?:.*?<a[^>]*>)?([^<]+)', page)):
        author = htmlmod.unescape(m.group(1)).strip()
    date = ""
    if (m := re.search(r'(?is)class="[^"]*\b(?:main-meta|pub-date|create-time)\b[^"]*"[^>]*>([^<]+)', page)):
        date = _trim_dt(htmlmod.unescape(m.group(1)).strip())

    body = ""
    if kind == "review":
        if (m := re.search(r'(?is)<div[^>]+class="[^"]*\breview-content\b[^"]*"[^>]*>(.*?)</div>', page)):
            body = _clean_rich_html(m.group(1))
        src = _REVIEW_LABELS.get(info.get("subtype") or "", "豆瓣评论")
        source = f"{src}：{author}" if author else src
    elif kind == "note":
        frag = _extract_div_by_id(page, "link-report")
        if not frag and (m := re.search(r'(?is)<div[^>]+class="[^"]*\bnote\b[^"]*"[^>]*>(.*?)</div>', page)):
            frag = m.group(1)
        body = _clean_rich_html(frag)
        source = f"豆瓣日记：{author}" if author else "豆瓣日记"
    else:  # topic
        frag = _extract_div_by_id(page, "link-report")
        if not frag and (m := re.search(r'(?is)<div[^>]+class="[^"]*\btopic-content\b[^"]*"[^>]*>(.*?)</div>', page)):
            frag = m.group(1)
        body = _clean_rich_html(frag)
        replies = []
        if n_replies > 0:
            for rm in re.finditer(r'(?is)<div[^>]+class="[^"]*\breply-doc\b[^"]*"[^>]*>(.*?)</li>', page):
                if len(replies) >= n_replies:
                    break
                block = rm.group(1)
                ra = re.search(r'(?is)<h4[^>]*>.*?<a[^>]*>(.*?)</a>', block)
                rp = re.search(r'(?is)<p[^>]+class="[^"]*\breply-content\b[^"]*"[^>]*>(.*?)</p>', block)
                rtxt = _clean_rich_html(rp.group(1)) if rp else ""
                if rtxt:
                    who = htmlmod.unescape(ra.group(1)).strip() if ra else "豆友"
                    replies.append(f"【{who}】{rtxt}")
        if replies:
            body = f"{body}\n\n【热门/前排回复】\n" + "\n".join(replies) if body else "\n".join(replies)
        source = f"豆瓣小组：{author}" if author else "豆瓣小组"

    if not body:
        from . import links
        body = links._body(page)
    if not body:
        raise RuntimeError("未能解析豆瓣页面正文（可能需要登录或页面结构已变化）；可按标题上网搜索")
    return {
        "url": info.get("web_url") or url,
        "title": title,
        "source": source,
        "date": date,
        "description": " ".join(body.split())[:160],
        "text": body,
        "douban": {"kind": kind, "id": info.get("id") or "", "author": author},
    }


def _rexxar_urls(info: dict, n_replies: int) -> tuple[str, str, str]:
    """Return `(api_url, referer, comments_url_or_empty)` for Douban's mobile JSON API."""
    kind, oid = info["kind"], info["id"]
    if kind == "subject":
        sub = info.get("subtype") or "movie"
        return (f"https://m.douban.com/rexxar/api/v2/{sub}/{oid}",
                f"https://m.douban.com/{sub}/subject/{oid}/", "")
    if kind == "review":
        sub = info.get("subtype") or "movie"
        return (f"https://m.douban.com/rexxar/api/v2/review/{oid}",
                f"https://m.douban.com/{sub}/review/{oid}/", "")
    if kind == "note":
        return (f"https://m.douban.com/rexxar/api/v2/note/{oid}",
                f"https://m.douban.com/note/{oid}/", "")
    if kind == "topic":
        cnt = max(10, n_replies)
        return (f"https://m.douban.com/rexxar/api/v2/group/topic/{oid}",
                f"https://m.douban.com/group/topic/{oid}/",
                f"https://m.douban.com/rexxar/api/v2/group/topic/{oid}/comments?count={cnt}" if n_replies > 0 else "")
    return "", "", ""


def _rexxar_json(api_url: str, ref: str, *, max_bytes: int, timeout: float) -> tuple[int, dict | None]:
    """(HTTP status, the JSON object or None) of one m.douban.com Rexxar API call (anonymous, iOS UA)."""
    from . import links

    _, status, _, body = links.request_text(
        api_url, max_bytes=max_bytes, timeout=timeout, ua=UA_IOS,
        headers={"Referer": ref, "Accept": "application/json, text/plain, */*"},
        allow_statuses=(200, 403, 404, 410), clip=True,
    )
    data = json.loads(body) if status == 200 and body.lstrip().startswith("{") else None
    return status, data if isinstance(data, dict) else None


def fetch(url: str, cfg=None) -> dict:
    """Fetch a Douban subject, review, note, or group topic (Rexxar JSON API first, desktop HTML fallback)."""
    from . import links

    s = links.settings(cfg or {})
    info = parse_url(url)
    if info is None:
        raise RuntimeError("暂不支持该豆瓣链接类型")
    timeout = float(s["timeout_seconds"])
    n_replies = reply_count(cfg)

    api_url, ref, cmt_url = _rexxar_urls(info, n_replies)
    if api_url:
        try:
            status, data = _rexxar_json(api_url, ref, max_bytes=int(s["max_bytes"]), timeout=timeout)
        except Exception as e:  # the desktop page below is the fallback
            log(f"douban: rexxar fetch failed ({info['kind']}/{info['id']}): {type(e).__name__}: {e}")
            status, data = 0, None
        if status in (404, 410):
            raise RuntimeError("豆瓣内容不存在或已被删除")
        if data is not None:
            comments = None
            if cmt_url:
                try:
                    _, comments = _rexxar_json(cmt_url, ref, max_bytes=2_000_000, timeout=timeout)
                except Exception as e:
                    log(f"douban: topic comments {info['id']} skipped: {type(e).__name__}: {e}")
            return extract_api_json(url, data, info, comments=comments, n_replies=n_replies)

    # Fallback: server-rendered desktop HTML with desktop UA + Referer
    final, status, _, page = links.request_text(
        info["web_url"],
        max_bytes=int(s["max_bytes"]),
        timeout=timeout,
        ua=UA_DESKTOP,
        headers={
            "Referer": "https://www.douban.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        allow_statuses=(200, 403, 404, 410),
        clip=True,
    )
    if status in (404, 410):
        raise RuntimeError("豆瓣内容不存在或已被删除")
    if status == 403:
        _check_wall(final, page)
        raise RuntimeError("豆瓣拒绝访问（HTTP 403），暂时读不到这个页面；可按标题上网搜索")
    return extract(final, page, info=info, n_replies=n_replies)


READER = sites.Reader(
    "douban", __name__, DOUBAN_HOSTS, UA_DESKTOP, requests=3, read_label=read_label,
    tool_fields=lambda d: {"rating": d["rating"]} if d.get("rating") else {},
)
