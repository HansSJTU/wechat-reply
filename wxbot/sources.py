"""System plugins: the content sources shared links and videos are read from (公众号, 小红书, 抖音, 哔哩哔哩, 微博,
知乎, 豆瓣, 今日头条, 腾讯新闻, 视频号), and what they share: 视频理解 (the video model every summary goes through) and 网页链接
(how any page is read). Unlike the per-chat proactive plugins in `wxbot/plugins/`, these serve every chat; the
/agent panel shows them under 系统设定 → 系统插件. A plugin's settings in its config section are its `keys`, or the
keys starting with its `prefix`, or (neither) the keys no other plugin there claims; `switch` turns it on and off.
Login sessions live in `secrets/keys.toml`, which the bot re-reads when it changes.
"""
import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ai import keys

from . import bili, douban, douyin, sites, tencent_news, toutiao, weibo, xhs, zhihu
from .log import log

HEALTH_KEY = "source_health:"   # + id in bot.db watcher_state: {ok_at, error_at, error, url} of the latest reads
CHECK_KEY = "source_check:"     # + id: the last login check from the panel {ok, detail, at}


@dataclass
class Source:
    id: str
    name: str
    description: str
    hosts: tuple = ()
    reader: sites.Reader | None = None           # site reader descriptor; fills `hosts` when set
    section: str = "links"
    prefix: str = ""
    keys: tuple = ()                             # its settings, when not all of them start with `prefix`
    switch: str = ""                             # default `<prefix>enabled`
    default_on: bool = True                      # the switch when the config leaves it out (the maps: off)
    labels: dict = field(default_factory=dict)   # setting -> {label, help} for the panel
    auth_keys: tuple[str, ...] = ()              # keys in secrets/keys.toml for this site's login session
    auth_help: str = ""                          # panel help text on the 账号登录 card
    auth_paste: dict | None = None               # manual-paste credential: {key, help} (Zhihu's fallback, 高德's key)
    auth_kind: str = ""                          # "key": an API key rather than a login (the panel words it so)
    clean_paste: Callable[[str], str] | None = None  # normalizer for pasted auth_paste values
    keyed: bool = False                          # its errors can be a model API key (系统设定 → 模型) to fix
    check_login: Callable[[], dict] | None = None
    qr_start: Callable[[], dict] | None = None   # -> {token, url} or {token, mode: "window", ...}
    qr_poll: Callable[[str], dict] | None = None # (token) -> {state, detail}, saves session on 'ok'
    qr_cancel: Callable[[str], None] | None = None  # optional: close/cancel active login session (e.g. native window)
    qr_mode: str = ""                            # "" (inline QR image) or "window" (local native login window)
    on_login: Callable[[object], None] | None = None
    on_logout: Callable[[object], None] | None = None
    relogin_needed: Callable[[object], str] | None = None  # (store) -> why its saved login must be redone, or ''

    def __post_init__(self):
        self.switch = self.switch or self.prefix + "enabled"
        if self.reader:
            self.hosts = self.reader.hosts

    def enabled(self, cfg) -> bool:
        return bool(((cfg or {}).get(self.section) or {}).get(self.switch, self.default_on))

    @property
    def has_qr(self) -> bool:
        return self.qr_start is not None and self.qr_poll is not None


_VIDEO_HELP = "下载后交给「视频理解」总结"
ZERO_OFF = "0 = 不限"


# How the /agent panel shows a setting: label, help, unit, advanced (folded under 高级设置), scale (stored value =
# shown value × scale: bytes shown as MB), when (shown only while {"<section>.<key>": value} holds, as in
# panel/ui/schema.js). 小红书, 微博 and 知乎 summarize posts with images the same way.
def _image_labels(p: str, what: str) -> dict:
    on = {"when": {f"links.{p}images": True}}
    return {f"{p}images": {"label": "图片识别", "help": f"{what}连图片一起总结"},
            f"{p}image_text_threshold": {"label": "识图字数阈值", "unit": "字", "advanced": True, "help": "0 = 有图就看", **on},
            f"{p}max_images": {"label": "识图数量上限", "unit": "张", "advanced": True, **on},
            f"{p}image_max_bytes": {"label": "单张图片大小上限", "unit": "MB", "scale": 1_000_000, "advanced": True, **on},
            f"{p}max_summary_chars": {"label": "识图摘要长度上限", "unit": "字", "advanced": True, "help": ZERO_OFF, **on}}


_MAP_LABELS = {"max_results": {"label": "结果条数", "unit": "条", "help": "每次搜索交给模型的地点数量（1～20）"},
               "radius_meters": {"label": "周边搜索半径", "unit": "米", "help": "找某个地点附近的东西时搜多远（最大 50000）"},
               "timeout_seconds": {"label": "请求超时", "unit": "秒", "advanced": True}}


SOURCES: dict[str, Source] = {s.id: s for s in (
    Source("web", "链接解析", "聊天里分享的所有链接都经过这里；关掉就一个都不读", keys=(
               "enabled", "summary", "prefetch", "max_chars", "max_per_message", "timeout_seconds", "max_bytes", "cache_minutes"),
           labels={"summary": {"label": "生成摘要", "help": "每个链接写一段 50–100 字的摘要，回复和记忆都能用（多一次模型调用）"},
                   "prefetch": {"label": "预读取", "help": "链接一发来就读取，回复时不用再等"},
                   "max_chars": {"label": "正文长度上限", "unit": "字", "advanced": True},
                   "max_per_message": {"label": "单条消息链接上限", "unit": "个", "advanced": True},
                   "timeout_seconds": {"label": "请求超时", "unit": "秒", "advanced": True},
                   "max_bytes": {"label": "网页大小上限", "unit": "MB", "scale": 1_000_000, "advanced": True},
                   "cache_minutes": {"label": "缓存时长", "unit": "分钟", "advanced": True}}),
    Source("files", "文件", "读取聊天里收到的 PDF、Word、PPT、Excel 和纯文本文件，写简介并支持按需查正文",
           section="files",
           labels={"summary": {"label": "生成摘要", "help": "收到文件后自动写一段 80–160 字的简介，回复和记忆都能用（多一次模型调用）"},
                   "kinds": {"label": "支持的文件类型", "kind": "strlist", "placeholder": "如 pdf、docx…",
                             "help": "只读取列出的后缀（支持 pdf / docx / pptx / xlsx / doc / rtf / txt / md / csv）"},
                   "max_bytes": {"label": "文件大小上限", "unit": "MB", "scale": 1_000_000, "help": "更大的文件直接跳过；" + ZERO_OFF},
                   "max_chars": {"label": "正文长度上限", "unit": "字", "advanced": True,
                                 "help": "read_file 工具交给回复模型的最大字数"},
                   "wait_seconds": {"label": "下载等待时间", "unit": "秒", "advanced": True,
                                    "help": "刚收到文件时，最多等微信下载这么久"},
                   "reply_wait_seconds": {"label": "摘要等待时间", "unit": "秒", "advanced": True,
                                          "help": "消息里有文件时，回复前最多等后台读取和简介这么久"},
                   "textutil_timeout_seconds": {"label": "旧版文档转换超时", "unit": "秒", "advanced": True,
                                                "help": "macOS textutil 转换 .doc / .rtf 的超时时间"},
                   "cache_minutes": {"label": "缓存时长", "unit": "分钟", "advanced": True,
                                     "help": "仅缓存在内存中，不额外写盘"},
                   "max_summary_chars": {"label": "摘要长度上限", "unit": "字", "advanced": True,
                                         "help": ZERO_OFF, "when": {"files.summary": True}}}),
    Source("amap", "高德地图", "回复时查国内的地点、周边和路线（开车、公交地铁、步行）；只覆盖中国。",
           section="amap", check_login=lambda: _map_check("amap"), auth_keys=("amap_key",), auth_kind="key",
           default_on=False,
           auth_help="高德开放平台（lbs.amap.com）→ 应用管理 → 添加 Key，服务平台选「Web服务」；个人认证开发者有免费额度",
           auth_paste={"key": "amap_key", "help": "粘贴高德「Web服务」类型的 Key"}, labels=_MAP_LABELS),
    Source("google_maps", "Google 地图", "回复时查国外的地点、周边和路线（开车、公共交通、步行）；国内数据差。"
           "国内网络连不上 Google，机器人这台电脑要开代理。",
           section="google_maps", check_login=lambda: _map_check("google_maps"), auth_keys=("google_maps_key",),
           auth_kind="key", default_on=False,
           auth_help="Google Cloud 控制台 → 新建项目并绑结算账号（要信用卡）→ 启用 Places API (New) 和 Routes API → "
                     "凭据 → 创建 API 密钥，API 限制只勾这两项。每项每月有免费额度，超出会扣费：可在「配额」里设每日上限",
           auth_paste={"key": "google_maps_key", "help": "粘贴 Google Maps Platform 的 API 密钥（AIza 开头）"},
           labels={**_MAP_LABELS,
                   "language": {"label": "结果语言", "enum": {"zh-CN": "中文", "en": "English"},
                                "help": "地名和地址用什么语言；没有中文名的地方照样是当地写法"},
                   "details": {"label": "评分、电话和营业时间", "advanced": True,
                               "help": "搜索结果多带这几项；Google 按更贵的档计费：每月免费 1000 次，不开是 5000 次"}}),
    Source("mp", "公众号", "读文章正文", hosts=("mp.weixin.qq.com",), prefix="mp_"),
    Source("xhs", "小红书", "读笔记正文；图文笔记连图一起看，视频笔记下载后总结", reader=xhs.READER, prefix="xhs_",
           labels={"xhs_video": {"label": "视频笔记摘要", "help": _VIDEO_HELP}, **_image_labels("xhs_", "图文笔记")}),
    Source("douyin", "抖音", "读抖音作品的标题和文案；抖音的反爬常让分享页读不到内容，视频不下载",
           reader=douyin.READER, prefix="douyin_"),
    Source("bili", "哔哩哔哩", "读视频信息和字幕；没有字幕的短视频下载后总结，长视频从不下载",
           reader=bili.READER, prefix="bili_", check_login=bili.check_login,
           qr_start=bili.qr_start, qr_poll=bili.qr_poll,
           on_login=bili.on_login, on_logout=bili.on_logout, relogin_needed=bili.relogin_needed,
           auth_keys=("bilibili_cookie", "bilibili_refresh_token"),
           auth_help="用来读需要登录的 AI 字幕；扫码后机器人维护独立会话并自动续期",
           labels={"bili_short_video": {"label": "无字幕短视频摘要", "help": _VIDEO_HELP},
                   "bili_short_video_max_seconds": {"label": "短视频时长上限", "unit": "秒", "advanced": True, "help": "更长的视频只读字幕",
                                                    "when": {"links.bili_short_video": True}},
                   "bili_subtitle_max_chars": {"label": "字幕长度上限", "unit": "字", "advanced": True}}),
    Source("weibo", "微博", "读微博正文、文章和视频；带图的微博连图一起看", reader=weibo.READER, prefix="weibo_",
           check_login=weibo.check_login, qr_start=weibo.qr_start, qr_poll=weibo.qr_poll, qr_cancel=weibo.qr_cancel,
           qr_mode="window", on_logout=weibo.on_logout,
           auth_keys=("weibo_cookie",),
           auth_help="不登录默认用游客身份读取，一般够用；点击「扫码登录」弹出微博官方登录窗口扫码，登录后可读需要登录的内容",
           labels={"weibo_video": {"label": "视频摘要", "help": _VIDEO_HELP}, **_image_labels("weibo_", "带图的微博")}),
    Source("zhihu", "知乎", "读回答、文章、问题和想法；带图的连图一起看，视频只读标题和简介",
           reader=zhihu.READER, prefix="zhihu_", check_login=zhihu.check_login,
           qr_start=zhihu.qr_start, qr_poll=zhihu.qr_poll, qr_cancel=zhihu.qr_cancel,
           qr_mode="window", on_logout=zhihu.on_logout,
           auth_keys=("zhihu_cookie",),
           auth_help="未登录时知乎基本都会拦；推荐点击「扫码登录」弹出知乎官方登录窗口扫码，也可在下方手动粘贴 z_c0 作为备用",
           auth_paste={
               "key": "zhihu_cookie",
               "help": "正常请使用上方「扫码登录」；仅在无法弹窗时作为备用：在浏览器登录 zhihu.com，复制 Cookie 里的 z_c0（只填值也行）",
           },
           clean_paste=zhihu.clean_pasted_cookie,
           labels={"zhihu_question_answers": {"label": "问题回答数量", "unit": "个", "help": "1～20，按知乎默认排序"},
                   **_image_labels("zhihu_", "带图的回答")}),
    Source("douban", "豆瓣", "读电影、读书、音乐条目，以及影评、书评、日记和小组帖子",
           reader=douban.READER, prefix="douban_",
           labels={"douban_topic_replies": {"label": "小组帖子回复数", "unit": "条", "help": "0～20，优先取热门回复"}}),
    Source("toutiao", "今日头条", "读头条文章、微头条和视频标题；以图为主的帖子连图一起看，视频不下载",
           reader=toutiao.READER, prefix="toutiao_",
           labels=_image_labels("toutiao_", "以图为主的帖子")),
    Source("tencent", "腾讯新闻", "读腾讯新闻文章、热点专题和视频标题；纯图文章连图一起看，视频不下载",
           reader=tencent_news.READER, prefix="tencent_",
           labels=_image_labels("tencent_", "纯图文章")),
    Source("finder", "视频号", "聊天里分享的视频号视频：下载后交给「视频理解」总结",
           section="channels", keys=("finder_enabled",), switch="finder_enabled"),
    # shared by the sources above
    Source("video", "视频理解", "所有视频总结都在这里：视频号、聊天视频、小红书 / 微博 / B站视频；关掉就都不总结。"
           "用哪个模型在「模型与密钥」里选",
           section="channels", keyed=True,
           labels={"chat_videos": {"label": "聊天视频摘要", "help": "直接发到聊天里的视频（不是分享链接）也下载后总结"},
                   "max_duration_seconds": {"label": "视频时长上限", "unit": "秒", "help": "更长的视频不总结；" + ZERO_OFF},
                   "max_bytes": {"label": "视频大小上限", "unit": "MB", "scale": 1_000_000},
                   "wait_seconds": {"label": "摘要等待时间", "unit": "秒", "help": "消息里有视频时，回复前最多等它的摘要这么久"},
                   "summary_prompt": {"label": "摘要提示词", "kind": "longstr", "advanced": True},
                   "max_summary_chars": {"label": "摘要长度上限", "unit": "字", "advanced": True, "help": ZERO_OFF},
                   "fps": {"label": "抽帧频率", "unit": "帧", "step": 0.1, "advanced": True, "help": "帧数超过上限时自动降低"},
                   "max_frames": {"label": "最大帧数", "unit": "帧", "advanced": True},
                   "compress_above_mb": {"label": "压缩阈值", "unit": "MB", "step": 0.1, "advanced": True, "help": "0 = 不压缩"},
                   "compress_max_side": {"label": "压缩分辨率", "unit": "像素", "advanced": True},
                   "compress_fps": {"label": "压缩帧率", "unit": "帧/秒", "advanced": True},
                   "compress_crf": {"label": "压缩质量（CRF）", "advanced": True, "help": "越大文件越小、画质越差（18～40）"},
                   "inline_max_mb": {"label": "内联上传上限", "unit": "MB", "advanced": True,
                                     "help": "压缩后的大小；火山方舟更大的走文件上传，其他接口更大的不处理"},
                   "timeout_seconds": {"label": "请求超时", "unit": "秒", "advanced": True},
                   "url_timeout_seconds": {"label": "远程拉取超时", "unit": "秒", "advanced": True,
                                           "help": "火山方舟自己拉小红书 / 微博视频链接，超时就改传本地文件"},
                   "download_timeout_seconds": {"label": "下载超时", "unit": "秒", "advanced": True},
                   "cache_minutes": {"label": "缓存时长", "unit": "分钟", "advanced": True}}),
)}


def _map_check(provider: str) -> dict:
    """The panel's 检测 for a map provider (wxbot/maps): one cheap call with the stored key."""
    from .maps import PROVIDERS  # the providers record their reads here
    return PROVIDERS[provider].check()


READERS: tuple[sites.Reader, ...] = tuple(s.reader for s in SOURCES.values() if s.reader)
# a source without keys / prefix takes the rest of its section (setting_keys): one per section, or they recurse
assert all(sum(1 for o in SOURCES.values() if o.section == sec and not (o.keys or o.prefix)) <= 1
           for sec in {o.section for o in SOURCES.values()})


def setting_keys(src: Source, cfg) -> list[str]:
    """The keys of `src`'s config section it shows, its switch first."""
    sec = list((cfg or {}).get(src.section) or {})
    if src.keys:
        own = [k for k in src.keys if k in sec]
    elif src.prefix:
        own = [k for k in sec if k.startswith(src.prefix)]
    else:  # the rest of the section
        claimed = {k for o in SOURCES.values() if o is not src and o.section == src.section
                   for k in setting_keys(o, cfg)}
        own = [k for k in sec if k not in claimed]
    return [src.switch, *(k for k in own if k != src.switch)]


def get(sid) -> Source | None:
    return SOURCES.get(sid)


def reader_for_host(host: str | None) -> sites.Reader | None:
    """The site reader whose `hosts` or `short_hosts` contain `host`, else None."""
    return next((r for r in READERS if r.matches_host(host)), None)


def for_url(url: str) -> Source | None:
    """The source a link belongs to (a general shortener like t.cn is not in any source's `hosts`;
    links.fetch checks again where it leads)."""
    host = urlsplit(url).hostname
    return next((s for s in SOURCES.values() if s.hosts and sites.host_in(host, s.hosts)), None)


class Off(Exception):
    """A link whose source is switched off in 系统插件."""


def blocked(url: str, cfg) -> str:
    """The error for a link whose source is switched off, else ""."""
    s = for_url(url)
    return f"「{s.name}」链接读取已在「媒体与内容」里关闭" if s and not s.enabled(cfg) else ""


def check_enabled(url: str, cfg) -> None:
    if off := blocked(url, cfg):
        raise Off(off)


# ---- the latest reads (written by the bot) and login checks (run from the panel), shown in the panel ----

_store = None


def set_store(store) -> None:
    global _store
    _store = store


def record(src: Source, error: str = "", url: str = "") -> None:
    """Remember the latest success / failure of a source's reads, so the panel shows a cookie that stopped working.
    A failing store is logged, never raised: bookkeeping must not break a read."""
    if _store is None:  # the panel and tests read without the bot's store
        return
    try:
        with _store.transaction():  # two reads finishing at once must not drop each other's word
            cur = _store.get_state(HEALTH_KEY + src.id) or {}
            cur.update({"error_at": time.time(), "error": error[:300], "url": url[:200]} if error else {"ok_at": time.time()})
            _store.set_state(HEALTH_KEY + src.id, cur)
    except Exception as e:
        log(f"sources: record failed: {type(e).__name__}: {e}")


class tracking(contextlib.ContextDecorator):
    """`with tracking("finder"): ...` or `@tracking("video")`: record a source's work (a 视频号 download, an Ark
    summary) as a success or failure; a video skipped on purpose (over a cap) is neither."""

    def __init__(self, sid: str):
        self.src = SOURCES[sid]

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if kind is None:
            record(self.src)
        elif issubclass(kind, Exception) and not issubclass(kind, sites.Skipped):
            record(self.src, f"{kind.__name__}: {e}")
        return False


def check(src: Source, store) -> dict:
    """Run the source's login check and keep the result for the panel."""
    try:
        res = src.check_login()
    except Exception as e:  # network errors are the answer here, not a failure of the panel
        res = {"ok": False, "detail": f"检测失败：{type(e).__name__}: {e}"[:300]}
    res["at"] = time.time()
    store.set_state(CHECK_KEY + src.id, res)
    return res


def is_auth_key(name: str) -> bool:
    """True when `name` is a content-source login key in `Source.auth_keys`."""
    return any(name in src.auth_keys for src in SOURCES.values())


def _mask(value: str) -> str:
    """What the panel may show of an API key or plugin secret: its length only, never any value."""
    return f"{len(value)} 字符"


def secret_status(defn: dict) -> dict:
    """A credential as the panel shows it: set or not, from the environment, and a masked length (never the value)."""
    v = keys.get(defn["key"])
    return {**defn, "set": bool(v), "env": keys.in_env(defn["key"]), "summary": _mask(v) if v else ""}


# a read error that the user can fix in the panel: a login / cookie / key problem, an account out of credit
# (OpenRouter HTTP 402), or a request the API rejects (a setting it does not take). A deleted post, a timeout or a site hiccup is not one.
_AUTH_ERROR_RE = re.compile(r"(?i)HTTP 40[123]\b|登录|访问限制|已失效|unauthori[sz]ed|authentication|api[_ ]?key"
                            r"|InvalidParameter|(?<!访客 )cookie")


def _attention(src: Source, health: dict, last_check: dict | None, *, relogin: str = "") -> bool:
    """Whether the panel should ask for the user: a broken refresh session, or the newest word on the source is
    a failed login check, or a read that failed for a reason they can fix (a login or key). A later successful
    read or check clears read/check errors; `relogin` stays until a fresh login replaces the broken token."""
    if relogin:
        return True
    bad, good = [], [health.get("ok_at", 0)]
    if last_check:
        (good if last_check["ok"] else bad).append(last_check["at"])
    if (src.auth_keys or src.keyed) and _AUTH_ERROR_RE.search(health.get("error", "")):
        bad.append(health.get("error_at", 0))
    return bool(bad) and max(bad) > max(good)


def forget_error(src: Source, store) -> None:
    """Login or key changed: the last read error was about the old one."""
    with store.transaction():
        health = store.get_state(HEALTH_KEY + src.id) or {}
        if health.pop("error_at", None) is not None:
            health.pop("error", None)
            health.pop("url", None)
            store.set_state(HEALTH_KEY + src.id, health)


def descriptor(src: Source, cfg, store) -> dict:
    health = store.get_state(HEALTH_KEY + src.id) or {}
    last_check = store.get_state(CHECK_KEY + src.id)
    relogin = src.relogin_needed(store) if src.relogin_needed else ""
    out = {
        "id": src.id, "name": src.name, "description": src.description, "section": src.section,
        "switch": src.switch, "settings": setting_keys(src, cfg), "enabled": src.enabled(cfg),
        "can_check": src.check_login is not None, "qr_login": src.has_qr,
        "param_meta": {src.switch: {"label": f"启用「{src.name}」"}, **src.labels},
        "health": health, "last_check": last_check,
        "attention": src.enabled(cfg) and _attention(src, health, last_check, relogin=relogin),
    }
    if src.has_qr and src.qr_mode:
        out["qr_mode"] = src.qr_mode
    if src.auth_keys:
        auth = {
            "set": any(keys.get(k) for k in src.auth_keys),
            "env": any(keys.in_env(k) for k in src.auth_keys),
            "help": src.auth_help,
        }
        if src.auth_paste:
            auth["paste"] = dict(src.auth_paste)
        if src.auth_kind:
            auth["kind"] = src.auth_kind
        out["auth"] = auth
    if relogin:
        out["relogin"] = relogin
    return out
