"""Xiaohongshu (小红书 / RedNote) shared notes: SSR parsing, multi-image vision summary, and video summary.

Shared WeChat cards (app_type 4 for video notes, 5 for image/text notes) and pasted xhslink.com URLs
carry an `xsec_token`. Fetching them with a plain iOS Safari User-Agent (without `MicroMessenger`,
which triggers a broken WeChat OAuth redirect, and without a desktop UA, which hits a login wall)
returns SSR HTML containing `window.__INITIAL_STATE__`:
  - Image/text notes: the full caption goes to `read_link`; the 简介 comes from the caption plus up to
    `[links.xhs] max_images` note images (SSRF-checked) through the vision LLM (`[links.xhs] image_text_threshold` > 0
    limits that to short captions, excluding #hashtags; the rest get the standard text 简介).
  - Video notes: downloads the compact H.264 MP4 (SSRF-checked) into `data/media/` and summarizes
    it with the [video] model via `videos.summarize_video()`.
"""
import re
from urllib.parse import urlsplit

from ..core import schema
from ..infra import markup, net, runtime, textutil
from ..infra.markup import meta
from ..infra.net import UA_IOS, https
from ..media import images, videos
from . import sites

XHS_HOSTS = ("xiaohongshu.com", "rednote.com", "xhslink.com")
_NOTE_ID_RE = re.compile(r"/(?:discovery/item|explore)/([0-9a-zA-Z]+)")
_TOPIC_TAG_RE = re.compile(r"\[话题\]#")
_HASHTAG_RE = re.compile(r"#[^\s#]+#?")
_GENERIC_DESC = "来小红书，和全世界最有趣的人做朋友"
SHORT_CAPTION = 20  # body_length() below this (e.g. only #tags): the caption says nothing, the media is the note

IMAGE_SUMMARY_PROMPT = sites.image_summary_prompt("这条小红书图文笔记", "标题、配文", "这条笔记", "笔记", key="关键步骤或条目", extra="")


def _find_note_dict(state: dict) -> dict | None:
    """Locate the note detail dict in either mobile H5 (`noteData`) or desktop (`note.noteDetailMap`) SSR."""
    nd = ((state.get("noteData") or {}).get("data") or {}).get("noteData")
    if isinstance(nd, dict) and any(nd.get(k) for k in ("noteId", "title", "desc", "imageList", "video")):
        return nd
    for v in ((state.get("note") or {}).get("noteDetailMap") or {}).values():
        nd = v.get("note") if isinstance(v, dict) else None
        if isinstance(nd, dict) and any(nd.get(k) for k in ("noteId", "id", "title", "desc", "imageList", "video")):
            return nd
    return None


def _clean_desc(desc: str) -> str:
    return markup.squeeze_lines(_TOPIC_TAG_RE.sub("", desc or "").replace("\r\n", "\n").replace("\r", "\n"))


def _extract_images(nd: dict) -> list[str]:
    urls = []
    for item in nd.get("imageList") or []:
        u = (item.get("urlDefault") or item.get("url") or "").strip()
        if not u:
            infos = [x for x in item.get("infoList") or [] if x.get("url")]
            picked = next((x for x in infos if x.get("imageScene") == "WB_DFT"), infos[0] if infos else None)
            u = picked["url"].strip() if picked else ""
        if u and (u := https(u)) not in urls:
            urls.append(u)
    return urls


def _extract_video(nd: dict, og_video: str = "") -> tuple[list[str], int, int]:
    """Return (candidate_urls_compact_h264_first, duration_seconds, size of the first one in bytes or 0)."""
    vid = nd.get("video") or {}
    stream = (vid.get("media") or {}).get("stream") or {}
    urls = []
    duration = size = 0
    for codec in ("h264", "h265", "av1"):
        items = sorted(stream.get(codec) or [], key=lambda x: (
            int(x.get("size") or 0) or 10**12,
            (int(x.get("width") or 0) * int(x.get("height") or 0)) or 10**12,
        ))
        for item in items:
            had = bool(urls)
            if not duration and float(item.get("duration") or 0) > 0:  # stream durations are in milliseconds
                duration = max(1, round(float(item["duration"]) / 1000.0))
            for raw_u in [item.get("masterUrl"), *(item.get("backupUrls") or [])]:
                u = https(str(raw_u or ""))
                if u.startswith("https://") and u not in urls:
                    urls.append(u)
            if urls and not had:  # the size of the stream the first URL comes from
                size = int(item.get("size") or 0)
        if urls:
            break
    if not duration and float((vid.get("capa") or {}).get("duration") or 0) > 0:
        duration = max(1, round(float(vid["capa"]["duration"])))  # capa.duration is in seconds
    if og_video and (u := https(og_video)).startswith("https://") and u not in urls:
        urls.append(u)
    return urls, duration, size


def _strip_site_suffix(title: str) -> str:
    return re.sub(r"\s*[-–—]\s*(?:小红书|rednote).*$", "", title or "", flags=re.I).strip()


def extract(url: str, page: str) -> dict:
    """Parse a fetched Xiaohongshu / RedNote HTML page into a `links.extract`-compatible dict."""
    path = (urlsplit(url).path or "").lower()
    if path.startswith(("/login", "/website-login")):
        raise RuntimeError("小红书要求登录，暂时读不到这条笔记")

    og_title = _strip_site_suffix(meta(page, "og:title"))
    og_desc = meta(page, "og:description")
    og_video = meta(page, "og:video")
    og_type = meta(page, "og:type").lower()
    m_id = _NOTE_ID_RE.search(url)

    state = markup.initial_state(page)
    nd = _find_note_dict(state) if state else None

    if nd is None:
        if og_title.startswith("登录") or og_desc == _GENERIC_DESC:
            raise RuntimeError("小红书要求登录，暂时读不到这条笔记")
        if state and isinstance(state.get("noteData"), dict) and state["noteData"].get("hasError"):
            raise RuntimeError("小红书笔记不存在或无法访问")
        # Graceful meta-tag fallback if Xiaohongshu changes SSR state shape
        if not (og_title or og_desc or og_video):
            raise RuntimeError("未能解析小红书笔记内容（可能需要登录或页面结构已变化）")
        # only meta tags: like other script-rendered pages, the description is not article text (fetch()
        # then marks it `partial`), so a captcha / interstitial page's slogan is never summarized as the note
        vurls = [https(og_video)] if og_video else []
        # og:image is not used: without the note data it is usually just the site logo, and a vision
        # 简介 of the logo would end up in bot.db and memory
        return {
            "url": url, "title": og_title, "source": "小红书", "date": "",
            "description": " ".join(_clean_desc(og_desc).split())[:160], "text": "",
            "xhs": {"note_id": m_id.group(1) if m_id else "",
                    "note_type": "video" if (og_type == "video" or vurls) else "normal",
                    "author": "", "image_urls": [], "video_urls": vurls, "video_duration": 0},
        }

    note_id = str(nd.get("noteId") or nd.get("id") or (m_id.group(1) if m_id else "")).strip()
    user = nd.get("user") or {}
    author = (user.get("nickName") or user.get("nickname") or "").strip()
    text = _clean_desc(nd.get("desc") or "")
    video_urls, video_duration, video_size = _extract_video(nd, og_video=og_video)
    fallback_desc = "" if og_desc == _GENERIC_DESC else _clean_desc(og_desc)[:160]
    return {
        "url": url,
        "title": (nd.get("title") or "").strip() or og_title,
        "source": f"小红书：{author}" if author else "小红书",
        "date": textutil.format_ts(nd.get("time") or nd.get("lastUpdateTime")),
        "description": " ".join(text.split())[:160] or fallback_desc,
        "text": text,
        "xhs": {
            "note_id": note_id,
            "note_type": "video" if (str(nd.get("type") or "").lower() == "video" or video_urls) else "normal",
            "author": author,
            "image_urls": _extract_images(nd),
            "video_urls": video_urls,
            "video_duration": video_duration,
            "video_size": video_size,
        },
    }


def body_length(text: str) -> int:
    """Character count of a note's caption excluding #hashtags and whitespace."""
    return len(re.sub(r"\s+", "", _HASHTAG_RE.sub("", text or "")))


def needs_image_summary(res: dict, cfg=None, asked: bool = False) -> bool:
    """True for image/text Xiaohongshu notes (all of them at [links.xhs] image_text_threshold = 0, the default)."""
    return sites.needs_image_summary(res, "xhs", sites.settings(cfg), "xhs", body_length,
                                     skip=lambda d: d.get("note_type") == "video", asked=asked)


def _ident(res: dict) -> str:
    return (res["xhs"].get("note_id") or "").strip() or textutil.short_hash(res.get("url"))


def media_keys(res: dict) -> dict[str, str]:
    """MEDIA cache keys of a note's video / image 简介 (read_link looks them up)."""
    return {f"xhs_vid:{_ident(res)}": "video", f"xhs_img:{_ident(res)}": "image"}


def summarize_images(llm_cfg: dict, res: dict, cfg=None, question: str = "") -> str:
    """Download up to `[links.xhs] max_images` images from a Xiaohongshu image note and summarize
    caption + images together with the vision LLM."""
    urls = list(res["xhs"].get("image_urls") or [])
    head = [f"{k}：{res[k]}" for k in ("title", "source", "date") if res.get(k)]
    if res.get("text"):
        head.append(f"配文：{res['text']}")
    return images.summarize_images(llm_cfg, sites.settings(cfg), site="xhs", key=f"xhs_img:{_ident(res)}", urls=urls, head=head,
                                   post="原笔记", prompt=IMAGE_SUMMARY_PROMPT, question=question, ua=UA_IOS)


def download_video(xhs: dict, out_path: str, cfg=None) -> dict:
    """Download the compact H.264 MP4 of a Xiaohongshu video note (SSRF-checked) and save atomically."""
    ch = videos.settings(cfg)
    max_dur = int(ch["max_duration_seconds"])
    dur = int(xhs.get("video_duration") or 0)
    if max_dur > 0 and dur > max_dur:
        raise runtime.TooLong(dur, max_dur)
    if not xhs.get("video_urls"):
        raise RuntimeError("no Xiaohongshu video URL")
    runtime.check_size(int(xhs.get("video_size") or 0), int(ch["max_bytes"]))  # known from the note: no wasted download
    mp4, url = net.download_mp4(xhs["video_urls"], int(ch["max_bytes"]), float(ch["download_timeout_seconds"]),
                                UA_IOS)
    runtime.atomic_write(out_path, mp4)
    return {"path": out_path, "size": len(mp4), "duration": dur, "url": url}


def summarize_video_note(chat: str, local_id, res: dict, cfg=None, steps=runtime.NO_STEPS) -> tuple[str, str | None]:
    """Download a Xiaohongshu video note's MP4 and summarize it with the [video] model.
    Returns (summary, mp4_path) or ('', None) if disabled / unavailable."""
    x = res["xhs"]
    if x.get("note_type") != "video" or not x.get("video_urls"):
        return "", None
    if not (sites.settings(cfg)["xhs"]["video"] and videos.settings(cfg)["enabled"]):
        return "", None
    desc = " ".join((res.get("text") or "").split())
    return sites.summarize_video(
        cfg, steps=steps, site="xhs", key=f"xhs_vid:{_ident(res)}",
        path=runtime.media_path(chat, local_id, "xhs", _ident(res)),
        download=lambda out: download_video(x, out, cfg),
        context=(f"小红书作者：{x['author']}" if x.get("author") else "",
                 f"标题：{res['title'].strip()}" if (res.get("title") or "").strip() else "",
                 f"原配文：{desc}" if desc else ""))


READER = sites.Reader(
    "xhs", __name__, XHS_HOSTS, UA_IOS, parser="extract",
    tool_fields=lambda d: {"note_type": d.get("note_type") or "normal"},
    post=sites.Post("这条小红书笔记", has_video=lambda d: d.get("note_type") == "video" and bool(d.get("video_urls")),
                    summarize_video=summarize_video_note),
)


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "xhs", "小红书", "读笔记正文；图文笔记连图一起看，视频笔记下载后总结",
    reader=READER,
    labels={"video": {"label": "视频笔记摘要", "help": sites.VIDEO_HELP}, **sites.image_labels("xhs", "图文笔记")}))
