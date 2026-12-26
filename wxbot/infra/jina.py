"""L1: Jina Reader (r.jina.ai), a service that opens a public page and hands back its HTML, for pages that turn our own
requests away. It is told the address and nothing else, and only an address that may be told: shareable()."""
import html
import re
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from ai import keys

from . import net

ENDPOINT = "https://r.jina.ai/"
KEY = "jina_api_key"  # optional: without one it is free at 20 pages a minute; with one each page counts against its tokens
MAX_HTML = 8_000_000

# What an address may carry about whoever shared it. A parameter's name is taken word by word (access_token and
# accessToken are access + token), so that keyword, author, design, sort_order and city_code are nothing special.
_PERSONAL_WORDS = frozenset(
    "token key sig sign signature auth authorization session sid uid uin user username openid unionid account ticket secret "
    "password passwd passcode pwd otp jwt credential credentials email mail phone mobile tel invite share card idcard".split())
_PERSONAL_NAMES = frozenset(  # only as the whole name
    "code name realname fullname orderid orderno ordernum ordernumber ordersn trackingno trackingnum trackingnumber tracknum trknbr".split())
_PERSONAL_ENDS = ("token", "secret", "password", "apikey", "appkey", "authkey", "userid", "sessionid", "signature", "ticket")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# a piece nobody would type: a UUID, 20 letters and digits in a row, or as long an id with - and _ in it (base64url)
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
_RANDOM = re.compile(r"(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{20,}")
_EMAIL = re.compile(r"[^/@\s]@[^/@\s]+\.")  # /@somebody is a public account's page
_LONG_ID = re.compile(r"[A-Za-z0-9_-]{20,}")
_MIXED = re.compile(r"(?<=[a-z])[A-Z]|(?<=[A-Z])\d|(?<=\d)[A-Z]")


# what a refusal by Akamai says; after a redirect it is the only place that names the page itself
_DENIED = re.compile(r"""don't have permission to access "(https?://[^"\s]+)\"""")


def _personal_name(name: str) -> bool:
    words = [w.lower() for w in _WORD.findall(name)]
    whole = "".join(words)
    return bool(_PERSONAL_WORDS.intersection(words)) or whole in _PERSONAL_NAMES or whole.endswith(_PERSONAL_ENDS)


def _random_piece(s: str) -> bool:
    return bool(_UUID.search(s) or _RANDOM.search(s) or any(_jumbled(x) for x in _LONG_ID.findall(s)))


def _jumbled(s: str) -> bool:
    """Capitals, small letters and digits by turns, and no CamelCase: its words are longer than two or three letters."""
    words = _WORD.findall(s)
    return len(_MIXED.findall(s)) >= 4 and sum(map(len, words)) < 4 * len(words)


def _personal_query(query: str) -> bool:
    """Also in an address inside it (next=/account?token=...)."""
    return any(_personal_name(k) or _random_piece(v) or "@" in v or ("=" in v and _personal_query(v.partition("?")[2] or v))
               for k, v in parse_qsl(query, keep_blank_values=True))


def shareable(url: str) -> bool:
    """Whether a third party may be given `url`: public, with no login in it and nothing that looks personal."""
    try:
        p = urlsplit(url)
        net.public_host(url)
    except (ValueError, OSError):  # PermissionError (a LAN address) is an OSError
        return False
    path = unquote(p.path)
    if p.username or p.password or _random_piece(path) or _EMAIL.search(path):
        return False
    return not _personal_query(p.query)


def _led_to(url: str, page: str) -> str:
    """The page on the same site that a refused short address leads to: asked for by its own address it may open."""
    m = _DENIED.search(html.unescape(page))
    target = net.https(m[1]) if m else ""
    a, b = urlsplit(url), urlsplit(target)
    return target if target and a.hostname == b.hostname and a.path.rstrip("/") != b.path.rstrip("/") else ""


def fetch_html(url: str, timeout: float = 45.0) -> str:
    """The page's HTML as Jina's browser sees it now. Raises when the page, or Jina, refuses, and for an address that
    may not be told (`shareable`)."""
    headers = {"Accept": "application/json", "X-Return-Format": "html", "X-No-Cache": "true"}
    if key := keys.get(KEY):
        headers["Authorization"] = f"Bearer {key}"
    for again in (True, False):
        if not shareable(url):
            raise PermissionError("这个网址不能发给 Jina")
        r = httpx.post(ENDPOINT, json={"url": url.split("#", 1)[0]}, headers=headers, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"Jina 暂时读不了（{r.status_code}）")
        data = r.json().get("data") or {}
        page, status = data.get("html") or "", data.get("httpStatus") or 200
        if status < 400:
            break
        if not (again and (url := _led_to(url, page))):  # its answer is 200 all the same, with the error page
            raise RuntimeError(f"HTTP {status}")
    return page[:MAX_HTML]
