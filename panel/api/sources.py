"""The 系统插件 as the /agent panel shows them: every Configurable the modules declared (wxbot/core/schema.py) —
the content sources shared links and videos are read from (公众号, 小红书, 抖音, 哔哩哔哩, 微博, 知乎, 豆瓣, 今日头条,
腾讯新闻, 视频号), what they share (视频理解, 链接解析), files and the map providers — in the panel's order, with
their health, login checks and credentials. Each module declares its own: this one only lists them. Which
source a link belongs to and whether it is switched on is the bot's business (wxbot/readers/sites.py).
"""
import re
import time

from ai import keys
from wxbot.core import schema
from wxbot.core.schema import Configurable
from wxbot.infra import runtime, weblogin

CHECK_KEY = "source_check:"     # + id: the last login check from the panel {ok, detail, at}
# the panel's order; one not listed comes after these
ORDER = ("web", "files", "amap", "google_maps", "svg", "deep_analysis", "fortune", "turtle_soup", "mp", "xhs",
         "douyin", "bili", "youtube", "weibo", "zhihu", "douban", "toutiao", "tencent", "finder", "video")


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
    if last_check and not last_check.get("unsure"):  # no answer either way
        (good if last_check["ok"] else bad).append(last_check["at"])
    if (src.auth.keys or src.keyed) and _AUTH_ERROR_RE.search(health.get("error", "")):
        bad.append(health.get("error_at", 0))
    return bool(bad) and max(bad) > max(good)


def descriptor(src: Configurable, cfg, store) -> dict:
    health = store.get_state(runtime.HEALTH_KEY + src.id) or {}
    last_check = store.get_state(CHECK_KEY + src.id)
    auth = src.auth
    relogin = auth.relogin_needed(store) if auth.relogin_needed else ""
    qr_login = auth.has_qr
    qr_mode = auth.qr_mode if auth.has_qr else ""
    if auth.has_qr and auth.qr_mode == "window":
        resolved = weblogin.mode_for_platform(src.id)
        if resolved:
            qr_mode = resolved
        else:
            qr_login = False
            qr_mode = ""
    out = {
        "id": src.id, "name": src.name, "description": src.description, "section": src.section,
        "switch": src.switch, "settings": setting_keys(src, cfg), "enabled": src.enabled(cfg),
        "can_check": auth.check is not None, "qr_login": qr_login,
        "param_meta": {src.switch: {"label": f"启用「{src.name}」"}, **src.labels},
        "health": health, "last_check": last_check,
        "attention": src.enabled(cfg) and _attention(src, health, last_check, relogin=relogin),
    }
    if qr_login and qr_mode:
        out["qr_mode"] = qr_mode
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
