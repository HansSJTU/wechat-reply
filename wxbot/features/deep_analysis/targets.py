"""Resolve which link, file, video, or topic a deep-analysis request refers to in chat history."""
from __future__ import annotations

import dataclasses
import datetime
import html
import os
import re
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from ...core.config import is_group_chat
from ...infra import net
from ...readers import sites, youtube
from .. import links
from .common import _GENERIC_VIDEO_TITLES, AnalysisRequest, _short_title, enabled

# pages named by a query parameter, not by the path: without it an address names no video or article (a 公众号's
# `__biz` is the account)
_PAGE_PARAM = {("youtube.com", "/watch"): "v", ("mp.weixin.qq.com", "/s"): "mid"}

DIRECT_QUOTE_SECONDS = 60     # a quote by the requester this recently is part of this request (can anchor `topic`)
QUOTE_LOOKBACK_SECONDS = 300  # a quote by anyone else this recently still fills a bare "深度分析一下" / "最近"
JUST_SHARED_SECONDS = 60      # nothing quoted or named: what was shared this shortly before the request is meant
FALLBACK_SECONDS = 600        # ... else the only thing shared this recently; several, or older ones, are asked about
COMMENT_SECONDS = 300         # a quoted remark may be about what the same person shared this close to it
_THIS_ONE = ("", "最近", "最新", "latest", "这个", "这条", "那个", "那条", "引用的", "被引用的")
QUOTE_NOTE = "\n（引用 "      # how understand.quote_note ends a message that replies to another


def _url_parts(url: str) -> tuple[str, str, dict[str, str]]:
    """(host, path, query) to compare two spellings of one address; every YouTube form of a video is the same."""
    u = html.unescape((url or "").strip())
    if yt := youtube.parse_url(u):
        return "youtube.com", "/watch", {"v": yt["video_id"]}
    try:
        p = urlsplit(u)
    except ValueError:
        return "", "", {}
    host = re.sub(r"^(?:www|m)\.", "", (p.hostname or "").lower())
    return host, p.path.rstrip("/"), dict(parse_qsl(p.query, keep_blank_values=True))


def _names_page(url: str) -> bool:
    host, path, query = _url_parts(url)
    return bool(host) and ((need := _PAGE_PARAM.get((host, path))) is None or bool(query.get(need)))


def _same_url(a: str, b: str) -> bool:
    """One address, up to query parameters only one of them has; a parameter both have must agree, and the one that
    names the page must be in both."""
    (ha, pa, qa), (hb, pb, qb) = _url_parts(a), _url_parts(b)
    if (ha, pa) != (hb, pb) or not (_names_page(a) and _names_page(b)):
        return False
    small, big = sorted((qa, qb), key=len)
    return all(k in big and big[k] == v for k, v in small.items())


def _pick_url(raw: str, urls: list[str]) -> str | None:
    """The chat's URL the model means: as written, else the one it spells differently or cut short. None when it
    could be more than one, so the model picks again from the list."""
    url = (raw or "").strip()
    if not url:
        return None
    if url in urls:
        return url
    if not _names_page(url):
        return None
    hits = [u for u in urls if _same_url(u, url)] or [u for u in urls if len(url) >= 12 and u.startswith(url)]
    if not hits or not all(_same_url(hits[-1], u) for u in hits):
        return None
    return hits[-1]


def _media_of(row: dict) -> dict:
    """The deep-analysis `media` of a history row holding a 视频号 or chat video."""
    h = dict(row.get("media") or {})
    kind, path = h.pop("kind", "video"), h.pop("video_path", "")
    text = row.get("text") or ""
    head, _, summary = text.partition("\n简介：")
    head = head.splitlines()[0] if head else ""  # not a line of what the video message itself quotes
    title = h.get("desc") or (head.split("] ", 1)[1] if "] " in head else "") or ("视频号" if kind == "finder" else "聊天视频")
    return {"kind": kind, "handle": h, "video_path": path, "title": " ".join(str(title).split())[:80],
            "summary": summary.strip(), "duration": int(h.get("duration") or 0)}


def _pick_media(raw: str, rows: list[dict], quoted: dict | None, shares: _Shares) -> dict | None:
    """The history row of the video the model named, by words of its title, its author or its 简介. "最近" and the
    like mean the quoted one, else the newest; a name that matches none is None, so the model can pick again."""
    q = (raw or "").strip().lower()
    if listed := shares.listed(raw, rows):
        return listed
    if q not in _THIS_ONE:
        # the model names a video its own way ("作者｜标题｜246秒｜日期 发送人"): the one most of its words point to,
        # among title / author / 简介; the quoted one on a tie
        words = [w for w in re.split(r"[\s,，。、;；|｜/·：:！!？?《》「」“”\"()（）\[\]【】#]+", q) if len(w) >= 2]
        best, best_score, tied = None, 0, False
        for row in rows:
            m = _media_of(row)
            h = m["handle"]
            title = "" if m["title"] in _GENERIC_VIDEO_TITLES else m["title"]
            hay = " ".join(str(x) for x in (title, h.get("biz_nickname"), h.get("nickname"), m["summary"])
                           if x).lower()
            score = sum(1 for w in words if w in hay) + (2 if len(title) >= 4 and title.lower() in q else 0)
            if score > best_score or (score == best_score and score and row is quoted):
                best, best_score, tied = row, score, False
            elif score == best_score and score and best is not quoted:
                tied = tied or shares.key(row) != shares.key(best)
                best = row  # the newer share of the same video
        return None if tied else best  # two different videos fit equally ("星河厨房" posted both): not for us to guess
    if quoted is not None and isinstance(quoted.get("media"), dict):
        return quoted
    return rows[-1] if rows else None


def _media_label(m: dict) -> str:
    """How a video is listed to the model: title · author, or for an untitled chat video the start of its 简介."""
    who = m["handle"].get("biz_nickname") or m["handle"].get("nickname") or ""
    if not who and m["title"] in _GENERIC_VIDEO_TITLES and m["summary"]:
        return f"{m['title']} · {m['summary'][:24]}"
    return " · ".join(x for x in (m["title"], who) if x)


def _row_sender(row: dict) -> str:
    """The speaker prefix of a group history row ('甲：…' -> '甲'), else ''."""
    head, sep, _ = (row.get("text") or "").partition("：")
    return head.strip() if sep and "\n" not in head else ""


def _own_text(row: dict) -> str:
    """What a history row says itself, without the line of what it quotes."""
    return (row.get("text") or "").partition(QUOTE_NOTE)[0]


def _readable_urls(text: str) -> list[str]:
    return [u for u in links.find_urls(text or "") if net.readable(u)]


def _target_of(row: dict) -> tuple[str, dict | None, dict | None]:
    """(url, file, media) a history row offers for analysis, the video first. A link it merely quotes is not its own."""
    if isinstance(row.get("media"), dict):
        return "", None, _media_of(row)
    if isinstance(row.get("file"), dict) and (row["file"].get("name") or "").strip():
        return "", row["file"], None
    urls = _readable_urls(_own_text(row))
    return (urls[-1] if urls else ""), None, None


def _said(row: dict, group: bool) -> str:
    """The words of a quoted message, as something to research; '' for a picture, a sticker and the like."""
    text = _own_text(row).strip()
    if group and row.get("role") != "assistant" and _row_sender(row):
        text = text.partition("：")[2].strip()
    if text.startswith("[表情"):
        return ""
    return re.sub(r"^\[[^\]\n]{1,12}\]\s*", "", text).strip()


@dataclasses.dataclass
class _Request:
    """Who asks for the analysis, in which messages, and when."""
    group: bool
    ids: set
    senders: set[str]
    time: float

    def by_requester(self, row: dict) -> bool:
        if row.get("role") != "user" or row.get("quoted_old"):
            return False
        return row.get("id") in self.ids or not self.group or not self.senders or _row_sender(row) in self.senders


def _request_of(chat: str, hist: list[dict], live_batch=None) -> _Request:
    group = is_group_chat(chat)
    users = [h for h in hist if h.get("role") == "user" and not h.get("quoted_old")]
    ids: set = set()
    senders: set[str] = set()
    if live_batch:
        addressed = [e for e in live_batch if e.get("mentions_me") or e.get("quotes_me")]
        trig_ev = addressed or [e for e in live_batch if not e.get("is_self")]
        ids = {e.get("_row_id") for e in trig_ev if e.get("_row_id") is not None}
        senders = {who for e in trig_ev if (who := (e.get("sender_name") or e.get("sender") or "").strip())}
    elif users and users[-1].get("id") is not None:
        ids = {users[-1]["id"]}
    asking = [h for h in users if h.get("id") in ids] or users[-1:]
    senders |= {who for h in asking if (who := _row_sender(h))}
    return _Request(group, ids, senders if group else set(), max((h.get("time", 0) for h in asking), default=0.0))


@dataclasses.dataclass
class _Pinned:
    """The message the request itself quotes: that one is to be analysed, whatever else the model names."""
    row: dict | None  # None: WeChat no longer says which one, or it is not in the history
    note: str         # the line the request shows of it


def _pinned_quote(hist: list[dict], rq: _Request) -> _Pinned | None:
    """What the requesting message quotes; None when it quotes nothing, or the requester shared something after it
    in the same breath (quoting A, then sending link B)."""
    at = next((i for i in range(len(hist) - 1, -1, -1)
               if hist[i].get("id") in rq.ids and not hist[i].get("quoted_old")
               and (hist[i].get("quote_ref") or QUOTE_NOTE in (hist[i].get("text") or ""))), None)
    if at is None or any(any(_target_of(h)) and rq.by_requester(h) for h in hist[at + 1:]):
        return None
    ref = hist[at].get("quote_ref")
    row = next((h for h in hist if h.get("server_id") == ref), None) if ref else None
    return _Pinned(row, (hist[at].get("text") or "").partition(QUOTE_NOTE)[2])


def _quoted_targets(hist: list[dict], rq: _Request) -> tuple[dict | None, dict | None]:
    """`(direct_quoted, ambient_quoted)` for a request that quotes nothing itself.

    - `direct_quoted`: quoted by the requester in an earlier message (within `DIRECT_QUOTE_SECONDS`, since the bot
      last spoke, with no newer link/file/video shared after it).
      Strong enough to anchor the source even if the model put follow-up/research asks in `topic` or misnamed `video`.
    - `ambient_quoted`: newest quote by anyone in the chat within `QUOTE_LOOKBACK_SECONDS` since the bot last spoke
      (cleared by newer content). Used only when the model gave no explicit `topic` (bare request / "最近"), so
      someone else's casual quote in a group never hijacks an unrelated open-topic research request.
    """
    last_bot = max((i for i, h in enumerate(hist) if h.get("role") == "assistant" and not h.get("quoted_old")),
                   default=-1)
    mine = [h for h in hist[last_bot + 1:] if h.get("role") == "user" and not h.get("quoted_old")]

    def newest(within: float, ok) -> dict | None:
        at = next((i for i in range(len(mine) - 1, -1, -1)
                   if mine[i].get("quote_ref") and mine[i].get("time", 0) >= rq.time - within and ok(mine[i])), None)
        if at is None or any(any(_target_of(h)) for h in mine[at + 1:]):
            return None
        return next((h for h in hist if h.get("server_id") == mine[at]["quote_ref"]), None)

    return newest(DIRECT_QUOTE_SECONDS, rq.by_requester), newest(QUOTE_LOOKBACK_SECONDS, lambda h: True)


def _shared_before(hist: list[dict], rq: _Request, shares: _Shares) -> list[dict]:
    """The rows with a link, file or video that a request naming nothing may mean, oldest first: shared by people
    (not cited by the bot), and not by somebody else after the request. The same thing shared twice counts once."""
    asked_at = max((i for i, h in enumerate(hist) if h.get("id") in rq.ids and not h.get("quoted_old")),
                   default=len(hist))
    return shares.distinct(h for i, h in enumerate(hist) if h.get("role") == "user" and not h.get("quoted_old")
                           and (i <= asked_at or rq.by_requester(h)))


def _link_title(text: str, url: str) -> str:
    """A link card's title from its history line ("[链接] 标题 — 摘要（来源） URL"); '' for a bare URL."""
    for line in (text or "").splitlines():
        if url in line and (m := re.search(r"\[链接\]\s*(.+)", line.partition(url)[0])):
            return re.split(r"\s+—\s+", m.group(1), maxsplit=1)[0].strip()
    return ""


class _Shares:
    """The links, files and videos in the history: which rows share the same one, and a name for each that the model
    can copy back. Two things that would be listed alike (untitled videos, two files of one name) get who sent them
    and when, as the model reads the time in the history (`tz`: the chat's timezone)."""

    def __init__(self, hist: list[dict], group: bool, tz=None):
        self.group, self.tz = group, tz
        self.rows = [h for h in hist if any(_target_of(h))]
        self.urls = [u for h in self.rows if (u := _target_of(h)[0])]
        newest = {self.key(h): h for h in self.rows}
        alike: dict[str, list] = {}
        for key, h in newest.items():
            alike.setdefault(self._base(h), []).append(key)
        self.labels: dict[tuple, str] = {}
        for base, same in alike.items():
            used: dict[str, int] = {}
            for key in same:
                label = base if len(same) == 1 else f"{base}（{self._when(newest[key])}）"
                used[label] = n = used.get(label, 0) + 1
                self.labels[key] = label if n == 1 else f"{label}第{n}个"

    def key(self, row: dict) -> tuple:
        url, file, media = _target_of(row)
        own_id = row.get("server_id") or f"row{row.get('id')}"  # older rows kept no id of the media itself
        if media:
            h = media["handle"]
            if media["title"] in _GENERIC_VIDEO_TITLES:
                return "video", str(h.get("object_id") or h.get("message_id") or own_id)
            return "video", _media_label(media), media["duration"]
        if file:
            name = str(file.get("name") or "").strip().lower()
            return ("file", name, str(file.get("md5") or file.get("size") or file.get("message_id") or own_id))
        return "url", next((u for u in self.urls if _same_url(u, url)), url)

    @staticmethod
    def _base(row: dict) -> str:
        url, file, media = _target_of(row)
        if media:
            return _media_label(media)
        if file:
            return str(file.get("name") or "").strip()
        title = _link_title(row.get("text") or "", url)
        return f"{title} {url}" if title else url

    def _when(self, row: dict) -> str:
        at = datetime.datetime.fromtimestamp(row.get("time") or 0, self.tz or ZoneInfo("Asia/Shanghai"))
        media = _target_of(row)[2]
        return "，".join(x for x in (_row_sender(row) if self.group else "", f"{at:%m-%d %H:%M}",
                                    f"{media['duration']}秒" if media and media["duration"] else "") if x)

    def label(self, row: dict) -> str:
        return self.labels[self.key(row)]

    def distinct(self, rows) -> list[dict]:
        """The rows that share something, each thing once (its newest row), oldest first."""
        out: dict[tuple, dict] = {}
        for h in rows:
            if any(_target_of(h)):
                key = self.key(h)
                out.pop(key, None)
                out[key] = h
        return list(out.values())

    def listed(self, raw: str, rows: list[dict]) -> dict | None:
        """The (newest) row the model names by copying its label."""
        q = " ".join((raw or "").split()).lower()
        return next((h for h in reversed(rows) if q and " ".join(self.label(h).split()).lower() == q), None)


def _media_problem(cfg: dict, media: dict, download) -> str:
    """Why a video can't be analysed at all, said before anything is promised; '' when it can."""
    if media["kind"] == "finder" and not sites.settings(cfg)["finder"]["enabled"]:
        return "系统设定里关闭了「视频号」，不读视频号"
    on_disk = bool(media.get("video_path")) and os.path.isfile(media["video_path"])
    if not (on_disk or download is not None or media.get("summary")):
        return "这条视频没存在本机，当前通道也没法重新下载，也没有简介可用"
    return ""


def _pick_file(raw: str, rows: list[dict], shares: _Shares) -> dict | None:
    """The history row of the file the model names, in full or in part; None when several different files fit."""
    q = (raw or "").strip().lower()
    if not q or (row := shares.listed(raw, rows)):
        return row if q else None
    named = [(str(h["file"].get("name") or "").strip().lower(), h) for h in rows]
    hits = [h for name, h in named if name == q] or [h for name, h in named if q in name or name in q]
    return hits[-1] if hits and len({shares.key(h) for h in hits}) == 1 else None


def _recent_excerpt(history: list[dict] | None, limit: int = 8) -> str:
    if not history:
        return ""
    lines = []
    for h in history[-limit:]:
        role = "助手" if h.get("role") == "assistant" else "用户"
        txt = " ".join(str(h.get("text") or "").split())
        if not txt:
            continue
        if h.get("role") == "assistant" and (
            "【深度分析】" in txt
            or txt.startswith("[深度分析长图]")
            or "深度分析已" in txt
            or "分析已经启动" in txt
        ):
            continue
        lines.append(f"{role}：{txt[:260]}")
    return "\n".join(lines)


class TargetPicker:
    """Per-turn target resolver for `deep_analyze`: validates and pins the target from chat history."""

    def __init__(
        self,
        cfg: dict,
        chat: str,
        settings: dict,
        history: list[dict] | None,
        *,
        media_downloader=None,
        live_batch: list[dict] | None = None,
        tz=None,
    ):
        self.cfg = cfg
        self.chat = chat
        self.settings = settings
        self.history = history
        self.hist = list(history or ())
        self.chat_urls = [u for h in self.hist for u in _readable_urls(h.get("text") or "")]
        self.chat_files = [h for h in self.hist if _target_of(h)[1]]
        self.chat_media = [h for h in self.hist if _target_of(h)[2]]
        self.rq = _request_of(chat, self.hist, live_batch)
        self.shares = _Shares(self.hist, self.rq.group, tz)
        self.pinned = _pinned_quote(self.hist, self.rq)
        self.direct_quoted, self.ambient_quoted = _quoted_targets(self.hist, self.rq)
        self.quoted = (self.pinned.row if self.pinned else None) or self.direct_quoted or self.ambient_quoted
        self.own_words = "\n".join(_own_text(h) for h in self.hist if h.get("id") in self.rq.ids)
        self.media_downloader = media_downloader

    def _names(self, rows: list[dict]) -> list[str]:
        return [self.shares.label(h) for h in self.shares.distinct(rows)[-5:]]

    def _named_by_requester(self, url: str, file: dict | None) -> bool:
        """The request itself spells out this link or file, next to whatever it quotes."""
        return bool((url and any(_same_url(url, u) for u in _readable_urls(self.own_words)))
                    or (file and str(file.get("name") or "").strip().lower() in self.own_words.lower()))

    def _beside_quote(self, url: str, file: dict | None, media: dict | None) -> bool:
        """A quoted remark without a link of its own may be about one: what its speaker shared around then, or
        whatever the bot itself was talking about."""
        said = self.pinned.row
        if said.get("role") == "assistant":
            return True
        for h in self.hist:
            if abs(h.get("time", 0) - said.get("time", 0)) > COMMENT_SECONDS or h.get("role") != "user":
                continue
            if self.rq.group and _row_sender(h) != _row_sender(said):
                continue
            u, f, m = _target_of(h)
            if (url and u and _same_url(url, u)) or (file and f is file) or (media and m == media):
                return True
        return False

    def resolve(
        self,
        *,
        url: str | None = None,
        file_name: str | None = None,
        video: str | None = None,
        topic: str | None = None,
        focus: str | None = None,
    ) -> tuple[dict | None, AnalysisRequest | None]:
        picked_url = ""
        picked_file = None
        picked_media = None
        clean_topic = (topic or "").strip()
        clean_focus = (focus or "").strip()
        quoted_words = ""
        wrong: dict | None = None  # the name the model gave fits nothing in the chat: it may pick again

        if url and url.strip():
            picked_url = _pick_url(url, self.chat_urls) or ""
            if not picked_url:
                wrong = {"ok": False, "error": "没有唯一对得上的链接；只能深度分析当前聊天记录里出现过的链接，从下面照抄一条再试",
                         "available_links": list(dict.fromkeys(reversed(self.chat_urls)))[:5][::-1]}
        elif file_name and file_name.strip():
            if row := _pick_file(file_name, self.chat_files, self.shares):
                picked_file = row["file"]
            else:
                wrong = {"ok": False, "error": "没有唯一对得上的文件；只能深度分析当前聊天记录里出现过的文件，从下面照抄一个再试",
                         "available_files": self._names(self.chat_files)}
        elif video and video.strip():
            row = _pick_media(video, self.chat_media, self.quoted, self.shares)
            if row is None and self.direct_quoted is not None and isinstance(self.direct_quoted.get("media"), dict):
                row = self.direct_quoted  # the requester quoted it: that is the one, however the model put its name
            if row is not None:
                picked_media = _media_of(row)
            elif not self.chat_media:
                wrong = {"ok": False, "error": "当前聊天记录里没有能深度分析的视频号或视频"}
            else:
                wrong = {"ok": False, "error": "没有唯一对得上的视频，从下面挑一条，整行照抄再试；看不出对方指哪条就问",
                         "available_videos": self._names(self.chat_media)}
        named = bool(picked_url or picked_file or picked_media)

        if self.pinned:
            # The request quotes a message: that is what it is about. The model neither swaps it for another one nor
            # lets the newest link stand in for a quote that has nothing to read.
            at_url, at_file, at_media = _target_of(self.pinned.row) if self.pinned.row else ("", None, None)
            note_urls = _readable_urls(self.pinned.note)
            if self.pinned.row is None and note_urls:
                at_url = _pick_url(note_urls[-1], self.chat_urls) or note_urls[-1]
            in_quote = _readable_urls(_own_text(self.pinned.row)) if self.pinned.row and at_url else []
            if named and (self._named_by_requester(picked_url, picked_file) or picked_url in in_quote):
                pass
            elif at_url or at_file or at_media:
                picked_url, picked_file, picked_media = at_url, at_file, at_media
            else:
                words = _said(self.pinned.row, self.rq.group) if self.pinned.row else ""
                if named and not (words and self._beside_quote(picked_url, picked_file, picked_media)):
                    picked_url, picked_file, picked_media = "", None, None
                if not (picked_url or picked_file or picked_media):
                    if self.pinned.row is None:
                        why = "对方引用的那条消息已经找不到了"
                    elif not words:
                        why = "对方引用的是图片或表情，深度分析读不了"
                    elif self.pinned.row.get("role") == "assistant":
                        why = "对方引用的是你自己说的话"
                    else:
                        why = ""
                    if why and not clean_topic:
                        return {"ok": False, "error": why + "。上下文能看出它具体在说什么，就把那件事写成 topic 再调用；"
                                "看不出就直接问对方想分析什么。不要改成分析别的链接、文件或视频。"}, None
                    quoted_words = words or self.pinned.note.rstrip("）")
                    clean_topic = clean_topic or " ".join(words.split())[:200]
        elif wrong:
            return wrong, None
        elif not named and (not clean_topic or (self.direct_quoted is not None and any(_target_of(self.direct_quoted)))):
            # "帮我深度分析一下" without naming it: what was quoted a moment ago, else what was just shared.
            # When the requester directly quoted a source and the model put their follow-up/research ask into `topic`
            # ("按某某分享的视频逐条查证" or "结合视频A深入调研固态电池路线"), read the quoted source AND fold
            # `topic` into `focus`. Someone else's ambient quote never hijacks an explicit open-topic request.
            row = self.direct_quoted if clean_topic else self.quoted
            if row is None or not any(_target_of(row)):
                shared = _shared_before(self.hist, self.rq, self.shares)
                recent = [h for h in shared if h.get("time", 0) >= self.rq.time - FALLBACK_SECONDS]
                just = [h for h in recent if h.get("time", 0) >= self.rq.time - JUST_SHARED_SECONDS]
                if len(just) == 1 or len(recent) == 1:
                    row = (just if len(just) == 1 else recent)[0]
                elif shared:
                    return {"ok": False, "error": (
                        "最近分享的不止一条，" if recent else "最近几分钟没人分享链接、文件或视频，下面是更早的，")
                        + "对方没说要分析哪一条。上下文能确定就整行照抄那一条（链接只填网址，或把讨论的事写成 topic）再调用；确定不了就问对方，别猜。",
                        "available": self._names(recent or shared)}, None
                else:
                    return {"ok": False, "error": "请指定聊天中的链接、文件名、视频，或填写要深度调研的主题（topic）。"}, None
            picked_url, picked_file, picked_media = _target_of(row)

        if picked_url and (off := sites.blocked(picked_url, self.cfg)):
            return {"ok": False, "error": off}, None
        if (picked_url or picked_file or picked_media) and clean_topic:
            if clean_topic not in clean_focus:
                clean_focus = f"{clean_focus}；{clean_topic}" if clean_focus else clean_topic
            clean_topic = ""

        download = (self.media_downloader(picked_media["kind"], picked_media["handle"])
                    if picked_media and self.media_downloader else None)
        if picked_media and (problem := _media_problem(self.cfg, picked_media, download)):
            return {"ok": False, "error": problem}, None

        req = AnalysisRequest(
            chat=self.chat,
            url=picked_url,
            file_info=picked_file,
            topic=clean_topic if not (picked_url or picked_file or picked_media) else "",
            focus=clean_focus,
            context_excerpt="\n".join(x for x in (
                f"对方引用的消息：{' '.join(quoted_words.split())[:1500]}" if quoted_words else "",
                _recent_excerpt(self.history)) if x),
            settings=dict(self.settings),
            media=picked_media,
            label=_short_title(
                ("" if picked_media["title"] in _GENERIC_VIDEO_TITLES else picked_media["title"]) if picked_media
                else picked_file["name"] if picked_file
                else next((t for h in reversed(self.hist) if picked_url in (h.get("text") or "")
                           and (t := _link_title(h["text"], picked_url))), "") if picked_url
                else clean_topic),
            download=download,
        )
        return None, req


def summary_targets_content(
    cfg: dict,
    chat: str,
    live: list[dict],
    ev: dict,
    *,
    resolved=None,
    can_send: bool = True,
    store=None,
    summary_since=None,
) -> bool:
    """True when a group '@bot 总结' clearly refers to a shared link / file / video / 视频号 rather than voice chat."""
    if not enabled(cfg, chat, resolved=resolved, can_send=can_send):
        return False
    qtxt = str((ev.get("quote") or {}).get("text") or "")
    if any(k in qtxt for k in ("[链接]", "[文件]", "[视频]", "[视频（", "[视频号", "http://", "https://")):
        return True
    for item in live:
        if item is ev:
            continue
        if (net.card_url(item) or item.get("file") or item.get("finder") or item.get("video")
                or links.find_urls(item.get("_text") or "")):
            return True
    if store is None or summary_since is None:
        return False
    since = summary_since() if callable(summary_since) else summary_since
    if since is None:
        return False
    # No un-summarized voices, and a link, file or video arrived right before this message (within 5 min)
    voices, _ = store.voices(chat, since)
    if voices > 0:
        return False
    recent = store.history(chat, max(ev["time"] - 300, store.history_floor(chat)))
    live_ids = {x.get("_row_id") for x in live if x.get("_row_id") is not None}
    for h in reversed(recent):
        if h.get("id") in live_ids or h.get("role") != "user":
            continue
        if h.get("file") or h.get("media") or links.find_urls(h.get("text") or ""):
            return True
        break
    return False
