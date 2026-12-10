"""L1: reading pages: <meta> tags, text out of HTML, nested <div>s, JS objects and JSON-LD embedded in a page."""
import html as htmlmod
import json
import re
from urllib.parse import unquote


_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_JS_UNDEF_RE = re.compile(r'"(?:\\.|[^"\\])*"|\bundefined\b')
_LD_JSON_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
_META_TAG_RE = re.compile(r"""<meta\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.I)  # a quoted ">" stays inside
_META_ATTR_RE = re.compile(r"""(?<![\w-])(property|name|content)\s*=\s*(?:(["'])(.*?)\2|([^\s"'=<>`]+))""", re.I | re.S)


def meta(page: str, prop: str) -> str:
    """content of <meta property|name=prop> (attributes in either order)."""
    want = prop.lower()
    for tag in _META_TAG_RE.findall(page or ""):
        key = val = ""
        for k, _, qv, uv in _META_ATTR_RE.findall(tag):
            if k.lower() == "content":
                val = uv if uv else qv
            else:
                key = (uv if uv else qv).lower()
        if key == want and (out := htmlmod.unescape(val).strip()):
            return out
    return ""


def strip_html(fragment: str) -> str:
    """Text of an HTML fragment: block ends as line breaks, empty lines dropped."""
    fragment = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", fragment or "")
    fragment = re.sub(r"(?i)<br\s*/?>|</(p|div|section|h\d|li|blockquote)>", "\n", fragment)
    text = htmlmod.unescape(re.sub(r"<[^>]+>", "", fragment))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def squeeze_lines(text: str) -> str:
    """Strip every line and keep at most one blank line between paragraphs."""
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.strip() for line in text.splitlines())).strip()


def json_object(text: str) -> dict | None:
    """`text` as a JSON object, else None (an HTML error page, a cut body)."""
    if not (text or "").lstrip().startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def div_inner(page: str, *, id: str = "", cls: str = "") -> str:
    """Inner HTML of the first `<div>` with this id or class, nested divs included (a lazy `(.*?)</div>` would
    stop at the first inner one); '' when there is none."""
    attr = (r'id=["\']' + re.escape(id) + r'["\']' if id else
            r'class=(["\'])(?:(?!\1).)*?(?<![\w-])' + re.escape(cls) + r'(?![\w-])(?:(?!\1).)*\1')
    m = re.search(r'(?is)<div\b[^>]*?\s' + attr + r'[^>]*>', page or "")
    if not m:
        return ""
    pos, depth = m.end(), 1
    for tag in re.finditer(r"(?is)<(/?)div\b[^>]*>", page[pos:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return page[pos:pos + tag.start()]
    return page[pos:pos + 20000]  # never closed (a page cut at max_bytes): what follows, bounded


def js_object(page: str, pattern) -> dict | None:
    """First JS object literal after `pattern` inside `<script>…</script>` (JS `undefined` read as null)."""
    text = page or ""
    m = pattern.search(text)
    end = text.find("</script>", m.end()) if m else -1
    if end == -1:
        return None
    raw = _JS_UNDEF_RE.sub(lambda x: x.group(0) if x.group(0).startswith('"') else "null", text[m.end():end])
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw.lstrip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


_RENDER_DATA_RE = re.compile(r'<script[^>]+id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>', re.I | re.S)


def render_data(page: str) -> dict | None:
    """The JSON object of a `<script id="RENDER_DATA">` (URL-encoded or not: ByteDance's SSR pages)."""
    if not (m := _RENDER_DATA_RE.search(page or "")):
        return None
    raw = m.group(1).strip()
    for cand in (unquote(raw), raw):
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def initial_state(page: str) -> dict | None:
    """`window.__INITIAL_STATE__ = {...}` of a server-rendered page (JS `undefined` read as null; whatever
    script follows the object is ignored)."""
    return js_object(page, _STATE_RE)


def ld_json(page: str) -> dict:
    """First JSON-LD object (`<script type="application/ld+json">`) in `page`, or {}."""
    for raw in _LD_JSON_RE.findall(page or ""):
        try:
            obj = json.loads(raw.strip())
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    return {}
