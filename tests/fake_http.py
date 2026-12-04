"""Lightweight HTTP test doubles: in-process panel handler calls plus fake httpx responses."""
import io
import json
from types import SimpleNamespace


def request(handler_cls, method: str, path: str, body: bytes = b"", host: str = "127.0.0.1:8766",
            ctype: str = "application/json", headers: dict | None = None) -> tuple[int, bytes, dict]:
    """One request through the local pages' handler (panel/server.py) without a socket."""
    h = object.__new__(handler_cls)
    h.path, h.command = path, method
    h.headers = {"Content-Length": str(len(body)), "Host": host, "Content-Type": ctype, **(headers or {})}
    h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
    sent = {"code": None, "headers": {}}
    h.send_response = lambda c: sent.__setitem__("code", c)
    h.send_header = lambda k, v: sent["headers"].__setitem__(k, v)
    h.end_headers = lambda: None
    getattr(h, f"do_{method}")()
    return sent["code"], h.wfile.getvalue(), sent["headers"]


def json_response(body=None, status: int = 200, text: str | None = None):
    """Minimal fake `httpx.Response` for mocked `httpx.post` / `httpx.get` calls."""
    if text is None:
        text = "" if body is None else json.dumps(body, ensure_ascii=False)
    return SimpleNamespace(status_code=status, json=lambda: body, text=text)


class _Headers(dict):
    def get(self, key: str, default=None):
        return super().get(key.lower(), default)

    def __getitem__(self, key: str):
        return super().__getitem__(key.lower())

    def get_list(self, key: str):
        return list(self._lists.get(key.lower(), ()))


class StreamResponse:
    """Minimal fake `httpx.Client.stream()` response supporting redirects, Set-Cookie lists, and chunked bytes."""

    def __init__(self, body: bytes | str | dict = b"", *, url: str = "", status: int = 200,
                 ctype: str | None = None, location: str = "", set_cookies=(), chunks=None, encoding: str = "utf-8"):
        self.url = url
        self.encoding = encoding
        if location and status == 200:
            status = 302
        self.status_code = status
        self.is_redirect = bool(location) or status in (301, 302, 303, 307, 308)
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            ctype = ctype or "application/json; charset=utf-8"
        else:
            raw = body.encode("utf-8") if isinstance(body, str) else body
            ctype = "text/html; charset=utf-8" if ctype is None else ctype
        self._chunks = list(chunks) if chunks is not None else ([raw] if raw else [])
        self.headers = _Headers({"content-type": ctype, **({"location": location} if location else {})})
        self.headers._lists = {"set-cookie": list(set_cookies)}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_bytes(self):
        yield from self._chunks
