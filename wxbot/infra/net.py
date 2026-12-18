"""L1: the web as the bot reaches it: requests that only go to public addresses (every redirect checked),
with size caps and site cookies kept to their own hosts; User-Agents; cookie and host helpers."""
import email.utils
import importlib.util
import ipaddress
import json
import socket
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit

import httpx

from . import runtime

UA_DESKTOP = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_IOS = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")


# ---- hosts and small parsers -------------------------------------------------
def host_in(host: str | None, domains) -> bool:
    """`host` is one of `domains` or a subdomain of one."""
    h = (host or "").strip().lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def url_in(url: str | None, domains) -> bool:
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return False
    return p.scheme in ("http", "https") and host_in(p.hostname, domains)


def clean_cookie_value(val) -> str:
    """Trimmed cookie value, or '' when empty, quoted-empty, 'deleted', or containing CR/LF."""
    if val is None:
        return ""
    s = str(val).strip()
    unq = s.strip("\"'")
    return s if unq and unq.lower() != "deleted" and "\r" not in s and "\n" not in s else ""


def _cookie_deleted(attrs: list[str]) -> bool:
    """A Set-Cookie line's attributes delete it: Max-Age <= 0, or an Expires in the past."""
    for a in attrs:
        k, _, v = a.partition("=")
        k, v = k.strip().lower(), v.strip()
        if k == "max-age" and (v == "0" or v.startswith("-")):
            return True
        if k == "expires":
            try:
                if email.utils.parsedate_to_datetime(v).timestamp() <= time.time():
                    return True
            except (TypeError, ValueError, IndexError, OverflowError):
                pass
    return False


def cookies_from_set_cookie(headers) -> dict[str, str]:
    """`{name: value}` from HTTP `Set-Cookie` lines. A line that deletes a cookie (empty or "deleted" value,
    Max-Age <= 0, a past Expires) is skipped, and never clears a value an earlier line set: Bilibili's login
    answer sets SESSDATA and also expires a stale copy (another Domain or Path, which a flat dict can't tell
    apart), and dropping the new one would fail the login."""
    out: dict[str, str] = {}
    for line in headers or ():
        parts = [p.strip() for p in str(line).split(";")]
        if _cookie_deleted(parts[1:]):
            continue
        k, sep, v = parts[0].partition("=")
        k, v = k.strip(), clean_cookie_value(v)
        if sep and k and v and "\r" not in k and "\n" not in k:
            out[k] = v
    return out


def parse_cookies(raw: str) -> dict[str, str]:
    """Parse `k=v; ...` pairs from a Cookie string, dropping empty, deleted, or header-breaking values."""
    out: dict[str, str] = {}
    for part in (raw or "").split(";"):
        k, sep, v = part.strip().partition("=")
        k, v = k.strip(), clean_cookie_value(v)
        if sep and k and v and "\r" not in k and "\n" not in k:
            out[k] = v
    return out


def format_cookies(cookies: dict[str, str], names) -> str:
    """Assemble a canonical `k=v; ...` Cookie string for allowlisted `names` in order."""
    return "; ".join(f"{k}={cookies[k]}" for k in names if cookies.get(k))


def https(url: str) -> str:
    """Protocol-relative and http:// media URLs as https://."""
    u = (url or "").strip()
    if u.startswith("//"):
        return "https:" + u
    return "https://" + u[7:] if u.startswith("http://") else u


_WECHAT_PLACEHOLDERS = {"support.weixin.qq.com", "weixin110.qq.com"}


def readable(url) -> bool:
    """Worth opening: http(s) with a host that is not one of WeChat's placeholder pages."""
    try:
        p = urlsplit(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not host or host in _WECHAT_PLACEHOLDERS:
        return False
    return not (host == "mp.weixin.qq.com" and (p.path or "").startswith("/mp/waerrpage"))


def card_url(ev: dict) -> str:
    """Canonical http(s) URL of a link share card (app_type 4/5 or resolved Mini Program 33/36), else ''."""
    if ev.get("type") != "app" or ev.get("quote") or ev.get("finder"):
        return ""
    url = (ev.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    at = ev.get("app_type")
    if at in (4, 5) or (at in (33, 36) and readable(url)):  # a Mini Program may point at a placeholder page
        return url
    return ""


def download_mp4(urls, max_bytes: int, timeout: float, ua: str, headers: dict | None = None) -> tuple[bytes, str]:
    """(MP4 bytes, the URL that worked) from the first candidate that gives a valid MP4 (SSRF-checked).
    The candidates are mirrors or compact-first, so one over `max_bytes` ends the search (TooBig)."""
    err = None
    for u in urls:
        try:
            raw, _ = get_bytes(u, max_bytes=max_bytes, timeout=timeout, ua=ua, headers=headers)
            if not runtime.is_mp4(raw):
                raise RuntimeError(f"not a valid MP4 (head={raw[:12].hex()})")
            return raw, u
        except runtime.TooBig:
            raise
        except Exception as e:
            err = e
    raise RuntimeError(f"video download failed: {err}")


UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
      "Mobile/15E148 MicroMessenger/8.0.50(0x18003237) NetType/WIFI Language/zh_CN")


# WeChat's own placeholders (转账, "版本不支持" for 视频号 / new card types): nothing to read there
# Clash / Surge "fake-ip" DNS answers: a proxy carries those, they are not local services
FAKE_IP = ipaddress.ip_network("198.18.0.0/15")
MAX_REDIRECTS = 5


def _public(host) -> bool:
    """Every address `host` resolves to is public (or a proxy's fake IP)."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip in FAKE_IP:
            continue
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


_ua_lookup: Callable[[str | None], str | None] | None = None  # set once by wxbot.app.bootstrap.load_all()


def set_ua_lookup(lookup: Callable[[str | None], str | None]) -> None:
    """The site readers' User-Agent for a host (None: not one of theirs); installed by bootstrap."""
    global _ua_lookup
    _ua_lookup = lookup


def _ua_for_host(host: str | None) -> str:
    """User-Agent for `host`: plain browser UAs for platforms that reject or OAuth-redirect MicroMessenger,
    WeChat's own for everything else. The readers' table must be loaded: a request made before
    bootstrap.load_all() would quietly go out with the wrong UA."""
    if _ua_lookup is None:
        raise RuntimeError("registries not loaded: call wxbot.app.bootstrap.load_all()")
    return _ua_lookup(host) or UA


class Challenged(RuntimeError):
    """The site's bot wall (Cloudflare's `cf-mitigated: challenge`) wants a browser to run its check first:
    no User-Agent or retry gets past it, so it is said as such rather than as a bare HTTP status."""

    def __init__(self):
        super().__init__("网站要先过人机验证（Cloudflare），机器打不开")


def public_host(url: str) -> str:
    """The host of one request on the way: an http(s) URL whose host resolves only to public addresses."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"not an http(s) URL: {url[:80]}")
    if not _public(p.hostname):
        raise PermissionError(f"{p.hostname} is not a public address")
    return p.hostname


def _set_cookies(headers) -> list[str]:
    """All `Set-Cookie` header lines from an httpx Headers (or dict mock)."""
    if hasattr(headers, "get_list"):
        return list(headers.get_list("set-cookie"))
    raw = next((v for k, v in headers.items() if k.lower() == "set-cookie"), None)
    if raw is None:
        return []
    return list(raw) if isinstance(raw, (list, tuple)) else [str(raw)]


def _request(url: str, *, method: str = "GET", max_bytes: int = 8_000_000, timeout: float = 15.0,
             ua: str | None = UA, headers: dict | None = None, cookie_header: str = "", cookie_hosts=(),
             data: dict | None = None, allow_statuses=(200,), http2: bool = False, clip: bool = False,
             text_only: bool = False, out_cookies: list[str] | None = None) -> tuple[str, int, str, bytes, str]:
    """(final url, status, content type, body, encoding). Redirects are followed by hand so every hop's host is
    checked with `_public`; `cookie_header` goes only to hosts in `cookie_hosts`, so a cross-domain redirect
    never carries it (and `out_cookies`, when given, only records `Set-Cookie` from hosts in `cookie_hosts` if
    specified). ua None: the site's own UA per hop (_ua_for_host). A body past `max_bytes` is cut (`clip`) or
    an error; text_only refuses non-page content types."""
    base = {"Accept-Language": "zh-CN,zh;q=0.9", **{k: v for k, v in (headers or {}).items() if k.lower() != "cookie"}}
    with httpx.Client(timeout=float(timeout), follow_redirects=False, trust_env=True,
                      http2=http2 and importlib.util.find_spec("h2") is not None) as c:
        for _ in range(MAX_REDIRECTS + 1):
            host = public_host(url)
            hop = {"User-Agent": ua or _ua_for_host(host), **base}
            if cookie_header and host_in(host, cookie_hosts):
                hop["Cookie"] = cookie_header
            with c.stream(method, url, headers=hop, data=data) as r:
                if out_cookies is not None and (not cookie_hosts or host_in(host, cookie_hosts)):
                    out_cookies.extend(_set_cookies(r.headers))
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    if method == "POST" and r.status_code in (301, 302, 303):
                        method, data = "GET", None
                    continue
                if r.status_code not in allow_statuses:
                    if (r.headers.get("cf-mitigated") or "").lower() == "challenge":
                        raise Challenged()
                    raise RuntimeError(f"HTTP {r.status_code}")
                ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if text_only and ctype and not (ctype.startswith("text/") or ctype == "application/xhtml+xml"):
                    raise RuntimeError(f"not a web page ({ctype})")
                if not clip:  # known up front: nothing downloaded for nothing
                    runtime.check_length_header(r.headers, max_bytes)
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        if clip:
                            break
                        raise runtime.TooBig(0, max_bytes)
                return str(r.url), r.status_code, ctype, bytes(buf[:max_bytes]), r.encoding or "utf-8"
        raise RuntimeError("too many redirects")


def request_text(url: str, **kw) -> tuple[str, int, str, str]:
    """(final url, status, content type, text); keywords as `_request`."""
    final, status, ctype, raw, enc = _request(url, **kw)
    return final, status, ctype, raw.decode(enc, errors="replace")


def request_json(url: str, *, max_bytes: int = 4_000_000, **kw) -> tuple[str, dict]:
    final, _, _, text = request_text(url, max_bytes=max_bytes, **kw)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("expected JSON object")
    return final, parsed


def request_json_cookies(url: str, *, max_bytes: int = 4_000_000, **kw) -> tuple[str, dict, list[str]]:
    """Like `request_json`, also returning the response's `Set-Cookie` header lines."""
    cookies: list[str] = []
    final, parsed = request_json(url, max_bytes=max_bytes, out_cookies=cookies, **kw)
    return final, parsed, cookies


def resolve_url(url: str, *, timeout: float = 15.0, ua: str | None = None) -> str:
    """Where a short link leads: redirects followed (each hop checked), the final page not read."""
    with httpx.Client(timeout=float(timeout), follow_redirects=False, trust_env=True) as c:
        for _ in range(MAX_REDIRECTS + 1):
            headers = {"User-Agent": ua or _ua_for_host(public_host(url)), "Accept-Language": "zh-CN,zh;q=0.9"}
            with c.stream("GET", url, headers=headers) as r:
                if not (r.is_redirect and r.headers.get("location")):
                    return str(r.url)
                url = urljoin(url, r.headers["location"])
        raise RuntimeError("too many redirects")


def get_bytes(url: str, max_bytes: int, timeout: float, ua: str = UA, headers: dict | None = None) -> tuple[bytes, str]:
    """(body, content type) of a media download, at most `max_bytes` (else an error)."""
    _, _, ctype, raw, _ = _request(url, max_bytes=max_bytes, timeout=timeout, ua=ua, headers=headers)
    return raw, ctype
