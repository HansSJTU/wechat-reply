"""One request to a provider: a short connect timeout, one retry when the connection never opened or dropped (a
dead IP of a CDN-fronted API, a reset during a long upload), recorded by ai.usage; and its errors as one line."""
from . import usage


def send(url: str, *, timeout: float, method: str = "post", rewind=None, **kw):
    """httpx.<method>(url, ...) with the retry. rewind: a file being uploaded, sent again from its start."""
    import httpx  # looked up per call, so tests patching httpx.post reach it

    t = httpx.Timeout(timeout, connect=min(10.0, timeout), pool=10.0)
    for attempt in range(2):
        if rewind is not None:
            rewind.seek(0)
        try:
            return getattr(httpx, method)(url, timeout=t, **kw)
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.RemoteProtocolError):
            if attempt == 1:
                raise


def post(m, api: str, url: str, *, timeout: float, action: str | None = None, **kw):
    """One recorded model call (ai.usage: tokens, latency, the feature asking)."""
    return usage.post(m.provider, api, m.name, url, action=action, send=send, timeout=float(timeout), **kw)


def error(m, r, what: str = "", err=None) -> RuntimeError:
    """A failed answer as one line: the provider's own message (`err`, else the body's "error"), else the body.
    A string code leads it (Ark: "InvalidParameter …"); Ark's " Request id: …" tail is dropped."""
    if err is None:
        try:
            err = r.json().get("error")
        except (ValueError, AttributeError):
            err = None
    if isinstance(err, dict):
        code = err.get("code") if isinstance(err.get("code"), str) else ""
        message = str(err.get("message") or "").split(" Request id")[0]
        detail = f"{code} {message}".strip()
    else:
        detail = str(err or "")
    return RuntimeError(f"{m.brand}{what} HTTP {r.status_code}: {detail or ' '.join(r.text.split())[:300]}")


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}
