"""System plugins (系统插件) as the /agent panel and link reading see them: every Configurable the modules declared
(core/schema.py) — the content sources shared links and videos are read from (公众号, 小红书, 抖音, 哔哩哔哩, 微博,
知乎, 豆瓣, 今日头条, 腾讯新闻, 视频号), what they share (视频理解, 链接解析), files and the map providers — in the
panel's order, with their health, login checks and credentials. Each module declares its own: this one only
lists them, so it imports none of them (wxbot/bootstrap.py does). Login sessions live in `secrets/keys.toml`,
which the bot re-reads when it changes.
"""
import re
import time
from urllib.parse import urlsplit

from ai import keys

from .core import schema
from .core.schema import Configurable
from .infra import net, runtime
from .readers import sites

CHECK_KEY = "source_check:"     # + id: the last login check from the panel {ok, detail, at}
# the panel's order; one not listed comes after these
ORDER = ("web", "files", "amap", "google_maps", "mp", "xhs", "douyin", "bili", "weibo", "zhihu", "douban", "toutiao",
         "tencent", "finder", "video")


def all_sources() -> dict[str, Configurable]:
    """Every 系统插件 by id, in the panel's order."""
    found = schema.configurables()
    return {**{k: found[k] for k in ORDER if k in found}, **{k: v for k, v in found.items() if k not in ORDER}}


def get(sid) -> Configurable | None:
    return schema.configurable(sid)


def setting_keys(src: Configurable, cfg) -> list[str]:
    """The keys of `src`'s config table it shows, its switch first: its `keys`, or every setting of the table
    (not the tables inside it: [links] holds the sites' own)."""
    tbl = src.table(cfg)
    own = [k for k in src.keys if k in tbl] if src.keys else [k for k, v in tbl.items() if not isinstance(v, dict)]
    return [src.switch, *(k for k in own if k != src.switch)]


def reader_for_host(host: str | None) -> sites.Reader | None:
    """The site reader whose `hosts` or `short_hosts` contain `host`, else None."""
    return next((r for r in sites.readers() if r.matches_host(host)), None)


def for_url(url: str) -> Configurable | None:
    """The source a link belongs to (a general shortener like t.cn is not in any source's `hosts`;
    links.fetch checks again where it leads)."""
    host = urlsplit(url).hostname
    return next((s for s in all_sources().values() if s.hosts and net.host_in(host, s.hosts)), None)


class Off(Exception):
    """A link whose source is switched off in 系统插件."""


def blocked(url: str, cfg) -> str:
    """The error for a link whose source is switched off, else ""."""
    s = for_url(url)
    return f"「{s.name}」链接读取已在「媒体与内容」里关闭" if s and not s.enabled(cfg) else ""


def check_enabled(url: str, cfg) -> None:
    if off := blocked(url, cfg):
        raise Off(off)


def check(src: Configurable, store) -> dict:
    """Run the source's login check and keep the result for the panel."""
    try:
        res = src.auth.check()
    except Exception as e:  # network errors are the answer here, not a failure of the panel
        res = {"ok": False, "detail": f"检测失败：{type(e).__name__}: {e}"[:300]}
    res["at"] = time.time()
    store.set_state(CHECK_KEY + src.id, res)
    return res


def is_auth_key(name: str) -> bool:
    """True when `name` is a content-source login key (a Configurable's `auth.keys`)."""
    return any(name in src.auth.keys for src in all_sources().values())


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


def _attention(src: Configurable, health: dict, last_check: dict | None, *, relogin: str = "") -> bool:
    """Whether the panel should ask for the user: a broken refresh session, or the newest word on the source is
    a failed login check, or a read that failed for a reason they can fix (a login or key). A later successful
    read or check clears read/check errors; `relogin` stays until a fresh login replaces the broken token."""
    if relogin:
        return True
    bad, good = [], [health.get("ok_at", 0)]
    if last_check:
        (good if last_check["ok"] else bad).append(last_check["at"])
    if (src.auth.keys or src.keyed) and _AUTH_ERROR_RE.search(health.get("error", "")):
        bad.append(health.get("error_at", 0))
    return bool(bad) and max(bad) > max(good)


def descriptor(src: Configurable, cfg, store) -> dict:
    health = store.get_state(runtime.HEALTH_KEY + src.id) or {}
    last_check = store.get_state(CHECK_KEY + src.id)
    auth = src.auth
    relogin = auth.relogin_needed(store) if auth.relogin_needed else ""
    out = {
        "id": src.id, "name": src.name, "description": src.description, "section": src.section,
        "switch": src.switch, "settings": setting_keys(src, cfg), "enabled": src.enabled(cfg),
        "can_check": auth.check is not None, "qr_login": auth.has_qr,
        "param_meta": {src.switch: {"label": f"启用「{src.name}」"}, **src.labels},
        "health": health, "last_check": last_check,
        "attention": src.enabled(cfg) and _attention(src, health, last_check, relogin=relogin),
    }
    if auth.has_qr and auth.qr_mode:
        out["qr_mode"] = auth.qr_mode
    if auth.keys:
        view = {
            "set": any(keys.get(k) for k in auth.keys),
            "env": any(keys.in_env(k) for k in auth.keys),
            "help": auth.help,
        }
        if auth.paste:
            view["paste"] = dict(auth.paste)
        if auth.kind:
            view["kind"] = auth.kind
        out["auth"] = view
    if relogin:
        out["relogin"] = relogin
    return out
