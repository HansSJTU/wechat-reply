"""Standalone headless Linux Chromium helper (`render`, `fetch`, `login`) powered by Playwright.

ZERO imports from `wxbot`, `panel`, or `ai` (pure stdlib + lazy `playwright`) so it runs both as a
standalone subprocess (`python wxbot/infra/web_chromium.py <render|fetch|login> ...`) and as an
importable module for offline unit tests on platforms without Playwright installed.

Security boundaries:
- Explicitly passes `chromium_sandbox=True` (Playwright defaults to `--no-sandbox`).
- `fetch` and `login` refuse `euid == 0` and never auto-disable the sandbox unless the user
  explicitly sets `WXBOT_CHROMIUM_NO_SANDBOX=1` (emitting a warning to stderr on every launch).
- `render` runs strictly offline (deny-all proxy + `page.route` serving only local HTML with
  `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; script-src 'none'`).
- `fetch` and `login` route all Chromium traffic through an in-process loopback forward proxy with
  `bypass="<-loopback>"` and `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`, pinning
  DNS to verified global unicast IPs and enforcing port allowlists + CDP `Fetch.requestPaused`
  document navigation checks.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import contextlib
import ipaddress
import json
import math
import os
import platform
import re
import signal
import socket
import struct
import sys
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from urllib.parse import urlsplit

_DEFAULT_RENDER_TIMEOUT = 30.0
_DEFAULT_FETCH_TIMEOUT = 15.0
_DEFAULT_LOGIN_TIMEOUT = 300.0
_PAGE_DATA_POLL = 0.3
_RETRY_GRACE = 3.0
_LOGIN_POLL_INTERVAL = 0.5
_LOGIN_POPUP_TIMEOUT = 8.0
_PROXY_STOP_TIMEOUT = 1.0
_PROXY_CLOSE_TIMEOUT = 0.5
_LOGIN_CAPTURE_DEBOUNCE = 0.35
_LOGIN_MAX_FPS = 10.0
_LOGIN_FRAME_INTERVAL = 1.0 / _LOGIN_MAX_FPS
_RENDER_MAX_PHYSICAL_HEIGHT = 16000.0
_RENDER_MAX_PHYSICAL_PIXELS = 15_000_000.0
_MAX_PROXY_HTTP_BODY = 16 * 1024 * 1024
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_RENDER_URL = "http://render.local/report.html"
_RENDER_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; script-src 'none'"
)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_BASE_CHROMIUM_ARGS: tuple[str, ...] = (
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
)

_ALLOWED_LOGIN_KEYS: frozenset[str] = frozenset({
    "Backspace",
    "Delete",
    "Enter",
    "Escape",
    "Tab",
    "ArrowLeft",
    "ArrowRight",
    "ArrowUp",
    "ArrowDown",
})

_VERSION_RE = re.compile(r"(\d+)(?:\.\d+){0,3}")

_MEASURE_JS = """() => {
  document.documentElement.style.overflow = 'hidden';
  if (document.body) { document.body.style.overflow = 'visible'; }
  const root = document.getElementById('report-root');
  if (root) {
    const r = root.getBoundingClientRect();
    return Math.ceil(Math.max(r.height, root.scrollHeight));
  }
  const bH = document.body ? Math.ceil(document.body.scrollHeight) : 0;
  const dH = Math.ceil(document.documentElement.scrollHeight || 0);
  return Math.max(bH, dH);
}"""

_UNITS_JS = """() => {
  const root = document.getElementById('report-root') || document.body;
  const top0 = root.getBoundingClientRect().top;
  return Array.from(document.querySelectorAll('[data-u]')).map(el =>
    Math.round((el.getBoundingClientRect().top - top0) * 10) / 10
  );
}"""

_RENDER_DATA_JS = """() => {
  const e = document.getElementById('RENDER_DATA');
  return (e && document.readyState !== 'loading' && e.textContent) || '';
}"""

_DIAG_JS = """() => ({
  href: String(location.href || ''),
  render_data: (document.getElementById('RENDER_DATA') && document.getElementById('RENDER_DATA').textContent) || '',
  text: ((document.body && document.body.innerText) || '').slice(0, 300)
})"""


# ---------------------------------------------------------------------------
# Pure-Python helpers (directly unit-testable without Playwright)
# ---------------------------------------------------------------------------

def _norm_domain(domain: str | None) -> str:
    return (domain or "").strip().lower().strip(".")


def _split_csv(csv: str | None) -> list[str]:
    return [s for part in (csv or "").split(",") if (s := part.strip())]


def _split_domains(csv: str | None) -> tuple[str, ...]:
    return tuple(d for part in (csv or "").split(",") if (d := _norm_domain(part)))


def _host_in_domains(host: str | None, domains: Sequence[str]) -> bool:
    h = _norm_domain(host)
    if not h:
        return False
    for raw in domains:
        d = _norm_domain(raw)
        if not d:
            continue
        if h == d or h.endswith("." + d):
            return True
    return False


def _clean_cookie_value(raw) -> str:
    if raw is None:
        return ""
    raw_s = str(raw)
    if "\r" in raw_s or "\n" in raw_s:
        return ""
    v = raw_s.strip()
    unq = v.strip("\"'")
    return v if unq and unq.lower() != "deleted" else ""


def _parse_cookie_header(raw: str, domain: str) -> list[dict]:
    """Parse `k=v; ...` Cookie header into Playwright `context.add_cookies()` dicts."""
    d = _norm_domain(domain)
    if not raw or not d:
        return []
    dot_domain = "." + d
    out: list[dict] = []
    for part in raw.split(";"):
        if "\r" in part or "\n" in part:
            continue
        s = part.strip()
        name, sep, val = s.partition("=")
        name, val = name.strip(), val.strip()
        if not sep or not name or not val:
            continue
        out.append({
            "name": name,
            "value": val,
            "domain": dot_domain,
            "path": "/",
            "secure": True,
        })
    return out


def _parse_ip_global(addr: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP address string, unwrap IPv6-mapped IPv4, and require a global unicast address.

    Rejects loopback, RFC1918/private, link-local (169.254.169.254 / fe80::), multicast,
    unspecified, reserved, 6to4 (`2002::/16`), Teredo (`2001::/32`), NAT64 (`64:ff9b::/96`,
    `64:ff9b:1::/48`), deprecated IPv4-compatible IPv6 (`::/96`), and invalid inputs.
    """
    if not addr:
        return None
    s = addr.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif (
            ip.sixtofour is not None
            or ip.teredo is not None
            or ip in _NAT64_WELL_KNOWN
            or ip in _NAT64_LOCAL
            or int(ip) <= 0xFFFFFFFF
        ):
            return None
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return None
    return ip


def _resolve_proxy_targets(
    host: str,
    port: int,
    *,
    mode: str,
    resolver: Callable | None = None,
) -> list[tuple[str, int]]:
    """Validate `(host, port)` for `mode` (`fetch` / `login` / `render`) and return pinned `(ip, port)` list.

    Every IP returned by DNS resolution must pass `_parse_ip_global`; if ANY returned IP is
    non-global, the entire target is rejected with `PermissionError`.
    """
    if mode == "fetch":
        allowed_ports = (443,)
    elif mode == "login":
        allowed_ports = (80, 443)
    elif mode == "render":
        raise PermissionError("network disabled in render mode")
    else:
        raise ValueError(f"unknown proxy mode: {mode}")

    if not isinstance(port, int) or isinstance(port, bool) or port not in allowed_ports:
        raise PermissionError(f"disallowed port {port} for {mode}")

    h = (host or "").strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or any(c.isspace() or ord(c) < 32 for c in h):
        raise ValueError(f"invalid host: {host!r}")

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(h, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise PermissionError(f"failed to resolve host {h}: {e}") from e
    if not infos:
        raise PermissionError(f"no DNS records for host {h}")

    targets: list[tuple[str, int]] = []
    seen: set[str] = set()
    for info in infos:
        raw_addr = str(info[4][0])
        ip = _parse_ip_global(raw_addr)
        if ip is None:
            raise PermissionError(f"non-public address for {h}: {raw_addr}")
        ip_str = str(ip)
        if ip_str not in seen:
            seen.add(ip_str)
            targets.append((ip_str, port))
    if not targets:
        raise PermissionError(f"no valid addresses for host {h}")
    return targets


def _check_proxy_target(
    host: str,
    port: int,
    *,
    mode: str,
    resolver: Callable | None = None,
) -> tuple[str, int]:
    """Validate `(host, port)` for `mode` and return the primary pinned `(ip_str, port)`."""
    return _resolve_proxy_targets(host, port, mode=mode, resolver=resolver)[0]


def _validate_main_url(url: str, *, mode: str, allow_hosts: Sequence[str] = ()) -> bool:
    """Validate a main-frame URL for `fetch` or `login` mode."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return False
    scheme = (p.scheme or "").lower()
    if mode == "fetch":
        if scheme in ("about", "blob", "data"):
            return True
        if scheme != "https" or not p.hostname:
            return False
        return _host_in_domains(p.hostname, allow_hosts)
    if mode == "login":
        if scheme in ("about", "blob", "data"):
            return True
        if scheme not in ("http", "https") or not p.hostname:
            return False
        if allow_hosts:
            return _host_in_domains(p.hostname, allow_hosts)
        return True
    return False


def _check_document_request(
    url: str,
    *,
    frame_id: str,
    main_frame_id: str,
    mode: str,
    allow_hosts: Sequence[str] = (),
) -> bool:
    """Decide whether a CDP `Fetch.requestPaused` (`resourceType: Document`) request is allowed.

    In `fetch` mode, main-frame hops (`frame_id == main_frame_id`) must also match `allow_hosts`,
    while subframes (`frame_id != main_frame_id`) remain allowed for third-party captcha/SSO iframes
    (still bounded by the proxy's public-IP and port policy).
    """
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return False
    scheme = (p.scheme or "").lower()
    if mode == "fetch":
        allowed_schemes = ("https", "about", "blob", "data")
    elif mode == "login":
        allowed_schemes = ("http", "https", "about", "blob", "data")
    else:
        return False
    if scheme not in allowed_schemes:
        return False
    if scheme in ("about", "blob", "data"):
        return True
    if not p.hostname:
        return False
    if mode == "fetch" and frame_id == main_frame_id:
        return _host_in_domains(p.hostname, allow_hosts)
    return True


def _make_chrome_ua(browser_version: str) -> str:
    """Build a standard Linux Chrome User-Agent from Playwright's `browser.version` (no HeadlessChrome)."""
    m = _VERSION_RE.search(str(browser_version or ""))
    major = m.group(1) if m else "136"
    arch = "aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"
    return (
        f"Mozilla/5.0 (X11; Linux {arch}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def _resolve_sandbox_policy(
    mode: str,
    *,
    euid: int | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, bool, str | None]:
    """Return `(chromium_sandbox, allow_fallback, warning_msg)` for `mode`.

    - `fetch` / `login`: refuse `euid == 0`; never auto-disable sandbox; disable only when
      `WXBOT_CHROMIUM_NO_SANDBOX=1` is explicitly set (with stderr warning).
    - `render`: refuse `euid == 0` unless `WXBOT_CHROMIUM_NO_SANDBOX=1` is explicitly set; for
      non-root, attempt `chromium_sandbox=True` first with fallback to `False` if unavailable.
    """
    uid = os.geteuid() if euid is None else euid
    environ = os.environ if env is None else env
    no_sandbox = (environ.get("WXBOT_CHROMIUM_NO_SANDBOX") or "").strip() == "1"
    warn = "[web_chromium] WARNING: WXBOT_CHROMIUM_NO_SANDBOX=1 已显式禁用 Chromium 沙箱"

    if mode in ("fetch", "login"):
        if uid == 0:
            raise PermissionError("禁止以 root 运行浏览器抓取/登录")
        if no_sandbox:
            return False, False, warn
        return True, False, None

    if uid == 0 and not no_sandbox:
        raise PermissionError(
            "禁止以 root 运行浏览器渲染（如确需在 root 容器运行请显式设置 WXBOT_CHROMIUM_NO_SANDBOX=1）"
        )
    if no_sandbox:
        return False, False, warn
    return True, True, None


def _chromium_launch_options(
    mode: str,
    *,
    proxy_config: dict | None,
    chromium_sandbox: bool,
    env: dict[str, str] | None = None,
) -> dict:
    """Construct Playwright `p.chromium.launch(...)` keyword arguments for `mode`."""
    environ = os.environ if env is None else env
    args = list(_BASE_CHROMIUM_ARGS)
    if mode == "fetch":
        args.extend([
            # Explicit design-doc Chromium launch flag (no JS navigator.webdriver override script).
            "--disable-blink-features=AutomationControlled",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ])
    elif mode == "login":
        args.extend([
            # Explicit design-doc Chromium launch flag (no JS navigator.webdriver override script).
            "--disable-blink-features=AutomationControlled",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--autoplay-policy=user-gesture-required",
        ])

    opts: dict = {
        "headless": True,
        "chromium_sandbox": chromium_sandbox,
        "args": args,
    }
    if proxy_config is not None:
        opts["proxy"] = proxy_config

    exec_path = (environ.get("WXBOT_CHROMIUM_PATH") or "").strip()
    if exec_path:
        opts["executable_path"] = exec_path
    elif mode in ("fetch", "login"):
        opts["channel"] = "chromium"
    return opts


def _compute_render_scale(
    logical_width: float,
    logical_height: float,
    requested_scale: float,
) -> tuple[float, int, int]:
    """Auto-adapt render scale under physical height & pixel-area caps and lock `pixelWidth / logicalWidth`."""
    eff_scale = float(requested_scale)
    capped = False
    if logical_height * eff_scale > _RENDER_MAX_PHYSICAL_HEIGHT:
        eff_scale = _RENDER_MAX_PHYSICAL_HEIGHT / logical_height
        capped = True
    logical_area = logical_width * logical_height
    if logical_area > 0.0 and logical_area * eff_scale * eff_scale > _RENDER_MAX_PHYSICAL_PIXELS:
        eff_scale = math.sqrt(_RENDER_MAX_PHYSICAL_PIXELS / logical_area)
        capped = True
    if eff_scale < 1.0:
        eff_scale = 1.0
    if capped and eff_scale > 1.0:
        pixel_width = max(int(round(logical_width)), int(math.floor(logical_width * eff_scale)))
    else:
        pixel_width = max(1, int(round(logical_width * eff_scale)))
    locked_scale = pixel_width / logical_width
    pixel_height = int(round(logical_height * locked_scale))
    return locked_scale, pixel_width, pixel_height


def _plan_render_capture(
    logical_width: float,
    measured_height: float,
    requested_scale: float,
    max_height: float,
) -> tuple[float, int, int, int, bool]:
    """Compute `(locked_scale, total_logical_h, pixel_w, pixel_h, clipped)` ensuring physical
    pixel height NEVER exceeds `_RENDER_MAX_PHYSICAL_HEIGHT` (16000px, within Chromium's 16384px limit)."""
    clipped = measured_height > max_height
    total_logical_h = int(math.ceil(min(measured_height, max_height)))
    locked_scale, pixel_w, pixel_h = _compute_render_scale(
        logical_width, float(total_logical_h), requested_scale,
    )
    max_logical_h = max(1, int(_RENDER_MAX_PHYSICAL_HEIGHT / locked_scale))
    if total_logical_h > max_logical_h:
        total_logical_h = max_logical_h
        clipped = True
        pixel_h = int(round(total_logical_h * locked_scale))
    while pixel_h > int(_RENDER_MAX_PHYSICAL_HEIGHT) and total_logical_h > 1:
        total_logical_h -= 1
        clipped = True
        pixel_h = int(round(total_logical_h * locked_scale))
    return locked_scale, total_logical_h, pixel_w, pixel_h, clipped


def _is_finite_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _sanitize_login_event(raw: str | dict, width: int, height: int) -> dict | None:
    """Validate and clamp an inbound NDJSON remote-login input event; returns sanitized dict or `None`."""
    if isinstance(raw, str):
        if len(raw) > 4096:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
    elif isinstance(raw, dict):
        obj = raw
    else:
        return None
    if not isinstance(obj, dict):
        return None

    ev_type = obj.get("type")
    if ev_type in ("mousedown", "mousemove", "mouseup"):
        x, y = obj.get("x"), obj.get("y")
        if not (_is_finite_number(x) and _is_finite_number(y)):
            return None
        cx = max(0.0, min(float(width), float(x)))
        cy = max(0.0, min(float(height), float(y)))
        if ev_type == "mousemove":
            return {"type": "mousemove", "x": cx, "y": cy}
        button = obj.get("button", "left")
        if button not in ("left", "right"):
            return None
        return {"type": ev_type, "x": cx, "y": cy, "button": button}

    if ev_type == "wheel":
        dx = obj.get("dx", 0.0)
        dy = obj.get("dy", 0.0)
        if not (_is_finite_number(dx) and _is_finite_number(dy)):
            return None
        return {
            "type": "wheel",
            "dx": max(-2000.0, min(2000.0, float(dx))),
            "dy": max(-2000.0, min(2000.0, float(dy))),
        }

    if ev_type == "type":
        text = obj.get("text")
        if not isinstance(text, str):
            return None
        cleaned = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)[:128]
        if not cleaned:
            return None
        return {"type": "type", "text": cleaned}

    if ev_type == "key":
        key = obj.get("key")
        if not isinstance(key, str) or key not in _ALLOWED_LOGIN_KEYS:
            return None
        return {"type": "key", "key": key}

    if ev_type in ("reload", "home"):
        return {"type": ev_type}

    return None


def _match_cookies(
    cookies: Sequence[dict],
    *,
    domain: str,
    allow_names: Sequence[str],
    required_names: Sequence[str],
    now: float | None = None,
) -> dict[str, str] | None:
    """Match cookies with exact `web_login.m` rules: domain/subdomain match, root precedence,
    skip expired/`deleted`/CR/LF values; returns matched dict once all `required_names` exist."""
    root_domain = _norm_domain(domain)
    if not root_domain or not required_names:
        return None
    sub_suffix = "." + root_domain
    allow_set = set(allow_names)
    ts = time.time() if now is None else now
    found: dict[str, str] = {}
    from_root: set[str] = set()

    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        if name not in allow_set:
            continue
        d = _norm_domain(c.get("domain"))
        is_root = d == root_domain
        if not is_root and not d.endswith(sub_suffix):
            continue
        exp = c.get("expires")
        # Playwright / CDP uses -1 (or omitted/None) for session cookies; >= 0 is epoch seconds
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp >= 0 and exp <= ts:
            continue
        val = _clean_cookie_value(c.get("value"))
        if not val:
            continue
        if name not in found or (is_root and name not in from_root):
            found[name] = val
            if is_root:
                from_root.add(name)

    for req in required_names:
        if not found.get(req):
            return None
    return found


# ---------------------------------------------------------------------------
# In-process loopback forward HTTP/HTTPS (CONNECT) proxy with DNS pinning
# ---------------------------------------------------------------------------

def _parse_connect_authority(target: str) -> tuple[str, int]:
    t = (target or "").strip()
    if t.startswith("["):
        end = t.find("]")
        if end < 0 or end + 2 > len(t) or t[end + 1] != ":":
            raise ValueError(f"invalid IPv6 CONNECT authority: {target!r}")
        host = t[1:end]
        port_str = t[end + 2:]
    else:
        if t.count(":") != 1:
            raise ValueError(f"invalid CONNECT authority: {target!r}")
        host, port_str = t.split(":", 1)
    if not host or not port_str.isdigit():
        raise ValueError(f"invalid CONNECT authority: {target!r}")
    port = int(port_str)
    if port < 1 or port > 65535:
        raise ValueError(f"invalid CONNECT port: {port}")
    return host, port


class _LoopbackProxy:
    """Minimal asyncio forward HTTP / HTTPS CONNECT proxy bound to `127.0.0.1:0`.

    Enforces public-IP-only DNS pinning and per-mode port allowlists. Paired with Playwright's
    `proxy={"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}` so Chromium cannot
    silently bypass the proxy for loopback targets.
    """

    def __init__(
        self,
        *,
        mode: str = "fetch",
        resolver: Callable | None = None,
        connector: Callable | None = None,
        connect_timeout: float = 15.0,
    ) -> None:
        self.mode = mode
        self._resolver = resolver
        self._connector = connector or asyncio.open_connection
        self._connect_timeout = connect_timeout
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task] = set()
        # Its own pool: asyncio.run() waits for the loop's default one, and a stuck DNS lookup cannot be cancelled
        self._dns_pool = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="proxy-dns")
        self.port: int = 0

    def playwright_config(self) -> dict[str, str]:
        if not self.port:
            raise RuntimeError("proxy not started")
        return {
            "server": f"http://127.0.0.1:{self.port}",
            "bypass": "<-loopback>",
        }

    async def start(self) -> int:
        self._server = await asyncio.start_server(
            self._spawn_client,
            host="127.0.0.1",
            port=0,
        )
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        """Stop listening and drop every connection, without waiting for upstreams that never answer."""
        server, self._server = self._server, None
        if server is not None:
            server.close()
        # Before wait_closed(), which since Python 3.12 returns only once every connection has ended
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_PROXY_STOP_TIMEOUT)
        self._tasks.clear()
        if server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=_PROXY_STOP_TIMEOUT)
        self._dns_pool.shutdown(wait=False, cancel_futures=True)

    def _spawn_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _send_error(writer: asyncio.StreamWriter, code: int, reason: str) -> None:
        resp = (
            f"HTTP/1.1 {code} {reason}\r\n"
            f"Content-Length: 0\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        with contextlib.suppress(OSError, ConnectionError):
            writer.write(resp)
            await writer.drain()

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(32768)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except (OSError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if dst.can_write_eof():
                with contextlib.suppress(OSError, ConnectionError):
                    dst.write_eof()

    async def _connect_pinned(
        self,
        targets: list[tuple[str, int]],
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last_err: Exception | None = None
        for ip_str, port in targets:
            try:
                return await asyncio.wait_for(
                    self._connector(ip_str, port),
                    timeout=self._connect_timeout,
                )
            except (OSError, TimeoutError, asyncio.TimeoutError) as e:
                last_err = e
        raise last_err or OSError("connection failed")

    async def _resolve_in_executor(self, host: str, port: int) -> list[tuple[str, int]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._dns_pool,
            lambda: _resolve_proxy_targets(host, port, mode=self.mode, resolver=self._resolver),
        )

    @staticmethod
    def _parse_plain_http_headers(
        header_lines: list[str],
        *,
        method: str,
        path: str,
        host: str,
        port: int,
    ) -> tuple[bytes, int]:
        """Validate and rewrite plain-HTTP request headers for single-request forwarding.

        Rejects `Transfer-Encoding` (`NotImplementedError` -> 501), invalid/negative/conflicting
        `Content-Length` (`ValueError` -> 400), and oversized bodies (`OverflowError` -> 413).
        """
        fwd_lines = [f"{method} {path} HTTP/1.1"]
        has_host = False
        content_length: int | None = None
        for hdr in header_lines:
            if not hdr:
                continue
            if ":" not in hdr:
                raise ValueError("malformed header")
            k, v = hdr.split(":", 1)
            if not k or any(c.isspace() for c in k):
                raise ValueError("invalid header name")
            kl = k.lower()
            if kl == "transfer-encoding":
                raise NotImplementedError("Transfer-Encoding not supported")
            if kl == "content-length":
                val_s = v.strip()
                if not val_s or not val_s.isascii() or not val_s.isdigit():
                    raise ValueError("invalid Content-Length")
                parsed_cl = int(val_s)
                if parsed_cl > _MAX_PROXY_HTTP_BODY:
                    raise OverflowError("Content-Length too large")
                if content_length is not None:
                    if parsed_cl != content_length:
                        raise ValueError("conflicting Content-Length")
                    continue
                content_length = parsed_cl
                fwd_lines.append(f"Content-Length: {parsed_cl}")
                continue
            if kl in ("proxy-connection", "proxy-authorization", "connection", "keep-alive", "upgrade"):
                continue
            if kl == "host":
                has_host = True
            fwd_lines.append(hdr)
        if not has_host:
            host_hdr = f"[{host}]" if ":" in host else host
            if port != 80:
                host_hdr = f"{host_hdr}:{port}"
            fwd_lines.append(f"Host: {host_hdr}")
        fwd_lines.append("Connection: close")
        fwd_raw = ("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1")
        return fwd_raw, (content_length or 0)

    async def _relay_single_http_response(
        self,
        method: str,
        up_reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Read one upstream HTTP response, force `Connection: close` + `Proxy-Connection: close`,
        and relay only that response body before returning so the caller closes both sockets."""
        status_code = 0
        resp_lines: list[str] = []
        for _ in range(5):
            try:
                raw_resp = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=30.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, asyncio.TimeoutError):
                await self._send_error(writer, 502, "Bad Gateway")
                return
            if len(raw_resp) > 65536:
                await self._send_error(writer, 502, "Bad Gateway")
                return
            resp_lines = raw_resp[:-4].decode("latin-1").split("\r\n")
            if not resp_lines:
                await self._send_error(writer, 502, "Bad Gateway")
                return
            status_parts = resp_lines[0].split(" ", 2)
            if len(status_parts) < 2 or not status_parts[0].startswith("HTTP/") or not status_parts[1].isdigit():
                await self._send_error(writer, 502, "Bad Gateway")
                return
            status_code = int(status_parts[1])
            if 100 <= status_code < 200 and status_code != 101:
                writer.write(raw_resp)
                await writer.drain()
                continue
            break
        else:
            await self._send_error(writer, 502, "Bad Gateway")
            return

        out_lines = [resp_lines[0]]
        resp_chunked = False
        resp_content_length: int | None = None
        for hdr in resp_lines[1:]:
            if not hdr or ":" not in hdr:
                continue
            rk, rv = hdr.split(":", 1)
            rkl = rk.strip().lower()
            if rkl in ("connection", "proxy-connection", "keep-alive"):
                continue
            if rkl == "transfer-encoding" and "chunked" in rv.lower():
                resp_chunked = True
            elif rkl == "content-length":
                val_s = rv.strip()
                if val_s.isascii() and val_s.isdigit():
                    resp_content_length = int(val_s)
            out_lines.append(hdr)
        out_lines.append("Connection: close")
        out_lines.append("Proxy-Connection: close")
        writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

        if method == "HEAD" or status_code in (204, 304) or (100 <= status_code < 200):
            return

        if resp_chunked:
            while True:
                try:
                    size_line = await asyncio.wait_for(up_reader.readuntil(b"\r\n"), timeout=30.0)
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, asyncio.TimeoutError):
                    return
                writer.write(size_line)
                await writer.drain()
                size_tok = size_line[:-2].split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_tok, 16)
                except ValueError:
                    return
                if chunk_size < 0:
                    return
                if chunk_size == 0:
                    while True:
                        try:
                            trailer = await asyncio.wait_for(up_reader.readuntil(b"\r\n"), timeout=30.0)
                        except (
                            asyncio.IncompleteReadError,
                            asyncio.LimitOverrunError,
                            TimeoutError,
                            asyncio.TimeoutError,
                        ):
                            return
                        writer.write(trailer)
                        await writer.drain()
                        if trailer == b"\r\n":
                            return
                rem = chunk_size + 2
                while rem > 0:
                    try:
                        data = await asyncio.wait_for(up_reader.read(min(32768, rem)), timeout=30.0)
                    except (TimeoutError, asyncio.TimeoutError):
                        return
                    if not data:
                        return
                    writer.write(data)
                    await writer.drain()
                    rem -= len(data)
            return

        if resp_content_length is not None:
            rem = resp_content_length
            while rem > 0:
                try:
                    data = await asyncio.wait_for(up_reader.read(min(32768, rem)), timeout=30.0)
                except (TimeoutError, asyncio.TimeoutError):
                    return
                if not data:
                    return
                writer.write(data)
                await writer.drain()
                rem -= len(data)
            return

        await self._pipe(up_reader, writer)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            try:
                raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, asyncio.TimeoutError):
                await self._send_error(writer, 400, "Bad Request")
                return
            if len(raw_head) > 65536:
                await self._send_error(writer, 431, "Request Header Fields Too Large")
                return

            lines = raw_head[:-4].decode("latin-1").split("\r\n")
            if not lines:
                await self._send_error(writer, 400, "Bad Request")
                return
            parts = lines[0].split(" ")
            if len(parts) != 3:
                await self._send_error(writer, 400, "Bad Request")
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]
            if not version.startswith("HTTP/"):
                await self._send_error(writer, 400, "Bad Request")
                return

            if method == "CONNECT":
                try:
                    host, port = _parse_connect_authority(target)
                except ValueError:
                    await self._send_error(writer, 400, "Bad Request")
                    return
                try:
                    targets = await self._resolve_in_executor(host, port)
                except (PermissionError, ValueError):
                    await self._send_error(writer, 403, "Forbidden")
                    return
                try:
                    up_reader, up_writer = await self._connect_pinned(targets)
                except OSError:
                    await self._send_error(writer, 502, "Bad Gateway")
                    return

                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                t1 = asyncio.create_task(self._pipe(reader, up_writer))
                t2 = asyncio.create_task(self._pipe(up_reader, writer))
                try:
                    _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    if pending:
                        await asyncio.wait(pending, timeout=2.0)
                finally:  # also when stop() cancels this connection
                    t1.cancel()
                    t2.cancel()
                    await asyncio.gather(t1, t2, return_exceptions=True)
                return

            # Plain HTTP proxy request (only allowed in `login` mode on allowlisted ports; strictly
            # bounded to one request/response cycle so Chromium can never smuggle a second origin).
            if self.mode != "login":
                await self._send_error(writer, 403, "Forbidden")
                return
            try:
                parsed = urlsplit(target)
                if parsed.scheme.lower() != "http" or not parsed.hostname:
                    await self._send_error(writer, 403, "Forbidden")
                    return
                host = parsed.hostname
                port = parsed.port or 80
            except ValueError:
                await self._send_error(writer, 400, "Bad Request")
                return

            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            try:
                fwd_raw, content_length = self._parse_plain_http_headers(
                    lines[1:], method=method, path=path, host=host, port=port,
                )
            except NotImplementedError:
                await self._send_error(writer, 501, "Not Implemented")
                return
            except OverflowError:
                await self._send_error(writer, 413, "Content Too Large")
                return
            except ValueError:
                await self._send_error(writer, 400, "Bad Request")
                return

            try:
                targets = await self._resolve_in_executor(host, port)
            except (PermissionError, ValueError):
                await self._send_error(writer, 403, "Forbidden")
                return
            try:
                up_reader, up_writer = await self._connect_pinned(targets)
            except OSError:
                await self._send_error(writer, 502, "Bad Gateway")
                return

            up_writer.write(fwd_raw)
            await up_writer.drain()
            if content_length > 0:
                remaining = content_length
                while remaining > 0:
                    try:
                        chunk = await asyncio.wait_for(
                            reader.read(min(32768, remaining)),
                            timeout=15.0,
                        )
                    except (TimeoutError, asyncio.TimeoutError):
                        await self._send_error(writer, 408, "Request Timeout")
                        return
                    if not chunk:
                        await self._send_error(writer, 400, "Bad Request")
                        return
                    up_writer.write(chunk)
                    await up_writer.drain()
                    remaining -= len(chunk)

            await self._relay_single_http_response(method, up_reader, writer)
        except (OSError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writers = [w for w in (up_writer, writer) if w is not None]
            for w in writers:
                with contextlib.suppress(Exception):
                    w.close()
            with contextlib.suppress(Exception):  # a peer that stopped reading never lets the last bytes out
                await asyncio.wait_for(
                    asyncio.gather(*(w.wait_closed() for w in writers), return_exceptions=True),
                    timeout=_PROXY_CLOSE_TIMEOUT,
                )
            for w in writers:  # closed by now, or still holding bytes that nobody will read
                with contextlib.suppress(Exception):
                    w.transport.abort()


# ---------------------------------------------------------------------------
# Process I/O & signal utilities
# ---------------------------------------------------------------------------

def _emit_json(payload: dict) -> None:
    try:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        line = '{"status":"error","detail":"serialize failed"}'
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _start_stdin_eof_watcher(loop: asyncio.AbstractEventLoop, on_eof: Callable[[], None]) -> None:
    """Watch `sys.stdin.buffer` in a daemon thread so EOF works on pipes, sockets, files, and `/dev/null`."""
    def _watch() -> None:
        try:
            while True:
                chunk = sys.stdin.buffer.read(64)
                if not chunk:
                    break
        except OSError:
            pass
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(on_eof)

    threading.Thread(target=_watch, name="web-chromium-stdin", daemon=True).start()


def _start_stdin_line_reader(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    """Stream NDJSON lines from `sys.stdin.buffer` into an asyncio Queue (`None` marks EOF)."""
    def _read() -> None:
        try:
            while True:
                raw = sys.stdin.buffer.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    loop.call_soon_threadsafe(queue.put_nowait, line)
        except OSError:
            pass
        finally:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=_read, name="web-chromium-stdin-lines", daemon=True).start()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, on_cancel: Callable[[], None]) -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, on_cancel)


def _sandbox_fields(sandbox: bool, sandbox_warning: str | None) -> dict:
    fields: dict = {"sandbox": bool(sandbox)}
    if sandbox_warning:
        fields["sandbox_warning"] = sandbox_warning
    return fields


async def _launch_chromium(pw, mode: str, *, proxy_config: dict | None) -> tuple[object, bool, str | None]:
    """Launch Playwright Chromium honoring `_resolve_sandbox_policy`.

    Returns `(browser, sandbox_enabled, sandbox_warning)`.
    """
    sandbox, allow_fallback, warn = _resolve_sandbox_policy(mode)
    if warn:
        sys.stderr.write(warn + "\n")
        sys.stderr.flush()
    opts = _chromium_launch_options(mode, proxy_config=proxy_config, chromium_sandbox=sandbox)
    try:
        browser = await pw.chromium.launch(**opts)
        return browser, sandbox, warn
    except Exception as first_err:
        if not allow_fallback:
            raise
        fb_warn = (
            f"[web_chromium] render sandbox unavailable ({type(first_err).__name__}), "
            "falling back to chromium_sandbox=False (offline CSP no-script)"
        )
        sys.stderr.write(fb_warn + "\n")
        sys.stderr.flush()
        fallback_opts = _chromium_launch_options(mode, proxy_config=proxy_config, chromium_sandbox=False)
        browser = await pw.chromium.launch(**fallback_opts)
        return browser, False, fb_warn


async def _attach_document_guard(
    context,
    page,
    *,
    mode: str,
    allow_hosts: Sequence[str] = (),
    tasks: set[asyncio.Task] | None = None,
):
    """Install CDP `Fetch.requestPaused` guard for `resourceType: Document` requests."""
    cdp = await context.new_cdp_session(page)
    tree = await cdp.send("Page.getFrameTree")
    main_frame_id = str(tree["frameTree"]["frame"]["id"])
    bg_tasks: set[asyncio.Task] = tasks if tasks is not None else set()

    def _on_paused(params: dict) -> None:
        req_id = params.get("requestId")
        req = params.get("request") or {}
        url = str(req.get("url") or "")
        frame_id = str(params.get("frameId") or "")
        allowed = _check_document_request(
            url,
            frame_id=frame_id,
            main_frame_id=main_frame_id,
            mode=mode,
            allow_hosts=allow_hosts,
        )

        async def _finish() -> None:
            try:
                if allowed:
                    await cdp.send("Fetch.continueRequest", {"requestId": req_id})
                else:
                    await cdp.send(
                        "Fetch.failRequest",
                        {"requestId": req_id, "errorReason": "BlockedByClient"},
                    )
            except Exception:
                pass

        task = asyncio.create_task(_finish())
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)

    cdp.on("Fetch.requestPaused", _on_paused)
    await cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document"}]})
    return cdp, main_frame_id


# ---------------------------------------------------------------------------
# Subcommand: render
# ---------------------------------------------------------------------------

async def _run_render(args: argparse.Namespace) -> int:
    width = float(args.width)
    scale = float(args.scale)
    max_height = float(args.max_height)
    timeout = float(args.timeout)
    if timeout < 3.0 or timeout > 120.0:
        timeout = _DEFAULT_RENDER_TIMEOUT

    if (
        not args.input
        or (not args.output and not args.measure_only)
        or width < 240.0
        or width > 2000.0
        or scale < 1.0
        or scale > 4.0
        or max_height < 400.0
        or max_height > 30000.0
    ):
        _emit_json({"status": "error", "detail": "invalid arguments"})
        return 2

    try:
        with open(args.input, encoding="utf-8") as f:
            html_doc = f.read()
    except OSError as e:
        _emit_json({"status": "error", "detail": str(e) or "failed to read html"})
        return 1

    # Enforce root / sandbox policy upfront before launching Chromium
    try:
        _resolve_sandbox_policy("render")
    except PermissionError as e:
        _emit_json({"status": "error", "detail": str(e)})
        return 1

    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        _emit_json({"status": "error", "detail": f"playwright 未安装：{e}"})
        return 1

    loop = asyncio.get_running_loop()
    canceled = asyncio.Event()
    _install_signal_handlers(loop, canceled.set)
    if args.watch_stdin:
        _start_stdin_eof_watcher(loop, canceled.set)

    async def _do_render() -> tuple[dict, int]:
        proxy = _LoopbackProxy(mode="render")
        await proxy.start()
        browser = None
        tmp_path = ""
        try:
            async with async_playwright() as pw:
                browser, sandbox_on, sandbox_warn = await _launch_chromium(
                    pw, "render", proxy_config=proxy.playwright_config(),
                )
                logical_w = int(round(width))

                async def _open_html_page(dsf: float, view_h: int):
                    ctx = await browser.new_context(
                        viewport={"width": logical_w, "height": view_h},
                        device_scale_factor=dsf,
                        locale="zh-CN",
                        timezone_id="Asia/Shanghai",
                        accept_downloads=False,
                    )
                    pg = await ctx.new_page()

                    async def _route_handler(route) -> None:
                        u = route.request.url
                        if u == _RENDER_URL:
                            await route.fulfill(
                                status=200,
                                headers={
                                    "Content-Type": "text/html; charset=utf-8",
                                    "Content-Security-Policy": _RENDER_CSP,
                                },
                                body=html_doc,
                            )
                        elif u.startswith("data:"):
                            await route.continue_()
                        else:
                            await route.abort("blockedbyclient")

                    await pg.route("**/*", _route_handler)
                    await pg.goto(_RENDER_URL, wait_until="load", timeout=int(timeout * 1000))
                    with contextlib.suppress(Exception):
                        await pg.evaluate("() => document.fonts ? document.fonts.ready.then(() => true) : true")
                    await asyncio.sleep(0.08)
                    return ctx, pg

                ctx, pg = await _open_html_page(scale, 100)
                try:
                    measured = await pg.evaluate(_MEASURE_JS)
                    measured_f = float(measured) if isinstance(measured, (int, float)) else 0.0
                    if measured_f < 1.0:
                        return {"status": "error", "detail": "rendered document has zero height"}, 1

                    if args.measure_only:
                        units = await pg.evaluate(_UNITS_JS)
                        return {
                            "status": "ok",
                            "logical_width": logical_w,
                            "logical_height": int(math.ceil(measured_f)),
                            "units": units if isinstance(units, list) else [],
                            **_sandbox_fields(sandbox_on, sandbox_warn),
                        }, 0

                    locked_scale, total_logical_h, pixel_w, pixel_h, clipped = _plan_render_capture(
                        width, measured_f, scale, max_height,
                    )

                    cap_pg = pg
                    extra_ctx = None
                    try:
                        if abs(locked_scale - scale) > 1e-4:
                            extra_ctx, cap_pg = await _open_html_page(locked_scale, total_logical_h)
                            await cap_pg.evaluate(_MEASURE_JS)
                        else:
                            await cap_pg.set_viewport_size({"width": logical_w, "height": total_logical_h})
                            await asyncio.sleep(0.03)

                        out_dir = os.path.dirname(os.path.abspath(args.output))
                        if out_dir:
                            os.makedirs(out_dir, exist_ok=True)
                        tmp_path = f"{args.output}.{os.getpid()}.tmp"
                        shot_kw: dict = {
                            "path": tmp_path,
                            "type": "png",
                            "animations": "disabled",
                        }
                        if clipped:
                            shot_kw["clip"] = {
                                "x": 0,
                                "y": 0,
                                "width": logical_w,
                                "height": total_logical_h,
                            }
                        else:
                            shot_kw["full_page"] = True
                        await cap_pg.screenshot(**shot_kw)

                        with open(tmp_path, "rb") as f:
                            head = f.read(24)
                        file_size = os.path.getsize(tmp_path)
                        if len(head) >= 24 and head.startswith(_PNG_MAGIC):
                            actual_w, actual_h = struct.unpack(">II", head[16:24])
                        else:
                            actual_w, actual_h = pixel_w, pixel_h
                        os.replace(tmp_path, args.output)
                        tmp_path = ""

                        out = {
                            "status": "ok",
                            "width": actual_w,
                            "height": actual_h,
                            "logical_width": logical_w,
                            "logical_height": total_logical_h,
                            "tiles": 1,
                            "bytes": file_size,
                            **_sandbox_fields(sandbox_on, sandbox_warn),
                        }
                        if clipped:
                            out["clipped"] = True
                        return out, 0
                    finally:
                        if extra_ctx is not None:
                            with contextlib.suppress(Exception):
                                await asyncio.wait_for(extra_ctx.close(), timeout=2.0)
                finally:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(ctx.close(), timeout=2.0)
        finally:
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            if browser is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(browser.close(), timeout=2.0)
            await proxy.stop()

    render_task = asyncio.create_task(_do_render())
    cancel_task = asyncio.create_task(canceled.wait())
    try:
        done, pending = await asyncio.wait(
            {render_task, cancel_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if render_task in done and not render_task.cancelled():
            exc = render_task.exception()
            if exc is not None:
                _emit_json({"status": "error", "detail": str(exc) or type(exc).__name__})
                return 1
            payload, code = render_task.result()
            _emit_json(payload)
            return code
        if cancel_task in done and canceled.is_set():
            _emit_json({"status": "canceled"})
            return 1
        _emit_json({"status": "timeout", "detail": "render timed out"})
        return 1
    finally:
        for t in (render_task, cancel_task):
            if not t.done():
                t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(render_task, cancel_task, return_exceptions=True), timeout=3.0)


# ---------------------------------------------------------------------------
# Subcommand: fetch
# ---------------------------------------------------------------------------

async def _run_fetch(args: argparse.Namespace) -> int:
    url = (args.url or "").strip()
    allow_hosts = _split_domains(args.allow_hosts)
    api_match = args.api_match or ""
    body_match = args.body_match or ""
    cookie_domain = args.cookie_domain or ""
    want_render_data = bool(args.render_data)
    timeout = float(args.timeout)
    if timeout < 2.0 or timeout > 120.0:
        timeout = _DEFAULT_FETCH_TIMEOUT

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    p = urlsplit(url)
    if (
        p.scheme.lower() != "https"
        or not allow_hosts
        or not _host_in_domains(p.hostname, allow_hosts)
        or (not api_match and not want_render_data)
    ):
        _emit_json({"status": "error", "detail": "invalid arguments"})
        return 2

    if cookie_domain and not _host_in_domains(cookie_domain, allow_hosts):
        _emit_json({"status": "error", "detail": "cookie domain outside allow-hosts"})
        return 2

    raw_cookies = ""
    if args.cookies_stdin:
        raw_line = sys.stdin.buffer.readline()
        if not raw_line:
            _emit_json({"status": "canceled"})
            return 0
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            _emit_json({"status": "error", "detail": "invalid stdin cookie payload"})
            return 2
        if not isinstance(obj, dict):
            _emit_json({"status": "error", "detail": "invalid stdin cookie payload"})
            return 2
        raw_cookies = str(obj.get("cookies") or "")
        stdin_domain = str(obj.get("domain") or "")
        if stdin_domain:
            cookie_domain = stdin_domain
        if raw_cookies and (not cookie_domain or not _host_in_domains(cookie_domain, allow_hosts)):
            _emit_json({"status": "error", "detail": "cookie domain outside allow-hosts"})
            return 2
    else:
        raw_cookies = os.environ.pop("WEBFETCH_COOKIES", "")

    # Enforce root / sandbox policy upfront before launching Chromium
    try:
        _resolve_sandbox_policy("fetch")
    except PermissionError as e:
        _emit_json({"status": "error", "detail": str(e)})
        return 1

    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        _emit_json({"status": "error", "detail": f"playwright 未安装：{e}"})
        return 1

    result_fut: asyncio.Future[dict] = loop.create_future()

    def _finish(payload: dict) -> None:
        if not result_fut.done():
            result_fut.set_result(payload)

    _install_signal_handlers(loop, lambda: _finish({"status": "canceled"}))
    if args.watch_stdin:
        _start_stdin_eof_watcher(loop, lambda: _finish({"status": "canceled"}))

    proxy = _LoopbackProxy(mode="fetch")
    await proxy.start()
    browser = None
    bg_tasks: set[asyncio.Task] = set()
    retry_handle: asyncio.TimerHandle | None = None
    timeout_handle: asyncio.TimerHandle | None = None
    pending_payload: dict | None = None

    def _spawn(coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t

    try:
        async with async_playwright() as pw:
            browser, sandbox_on, sandbox_warn = await _launch_chromium(
                pw, "fetch", proxy_config=proxy.playwright_config(),
            )
            ua = _make_chrome_ua(browser.version)
            context = await browser.new_context(
                user_agent=ua,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1280, "height": 800},
                accept_downloads=False,
            )
            try:
                if raw_cookies and cookie_domain:
                    cookies = _parse_cookie_header(raw_cookies, cookie_domain)
                    if cookies:
                        await context.add_cookies(cookies)

                page = await context.new_page()
                await _attach_document_guard(
                    context, page, mode="fetch", allow_hosts=allow_hosts, tasks=bg_tasks,
                )

                async def _route_media(route) -> None:
                    if route.request.resource_type == "media":
                        await route.abort("blockedbyclient")
                    else:
                        await route.continue_()

                await page.route("**/*", _route_media)

                def _on_popup(popup) -> None:
                    _spawn(popup.close())

                page.on("popup", _on_popup)

                if api_match:
                    def _on_response(response) -> None:
                        if result_fut.done() or api_match not in (response.url or ""):
                            return

                        async def _inspect() -> None:
                            nonlocal pending_payload, retry_handle
                            try:
                                if result_fut.done():
                                    return
                                if response.frame != page.main_frame:
                                    return
                                page_host = urlsplit(page.url or "").hostname
                                if page_host and not _host_in_domains(page_host, allow_hosts):
                                    return
                                code = int(response.status)
                                body = await response.text()
                            except Exception:
                                return
                            if result_fut.done():
                                return
                            if not (code >= 400) and not body.lstrip().startswith("{"):
                                return
                            payload = {
                                "status": "ok",
                                "url": response.url,
                                "http_status": code,
                                "body": body,
                            }
                            if 200 <= code < 300 and (not body_match or body_match in body):
                                _finish(payload)
                                return
                            first = pending_payload is None
                            pending_payload = payload
                            if first:
                                def _emit_pending() -> None:
                                    if pending_payload is not None:
                                        _finish(pending_payload)

                                retry_handle = loop.call_later(_RETRY_GRACE, _emit_pending)

                        _spawn(_inspect())

                    page.on("response", _on_response)

                if want_render_data:
                    async def _poll_render_data() -> None:
                        while not result_fut.done():
                            await asyncio.sleep(_PAGE_DATA_POLL)
                            if result_fut.done():
                                return
                            try:
                                cur_url = page.url or ""
                                if not _host_in_domains(urlsplit(cur_url).hostname, allow_hosts):
                                    continue
                                data = await page.evaluate(_RENDER_DATA_JS)
                                if isinstance(data, str) and data:
                                    _finish({
                                        "status": "ok",
                                        "href": cur_url,
                                        "render_data": data,
                                    })
                                    return
                            except Exception:
                                pass

                    _spawn(_poll_render_data())

                async def _on_timeout() -> None:
                    if result_fut.done():
                        return
                    if pending_payload is not None:
                        _finish(pending_payload)
                        return
                    payload: dict = {"status": "timeout"}
                    try:
                        diag = await asyncio.wait_for(page.evaluate(_DIAG_JS), timeout=1.0)
                        if isinstance(diag, dict):
                            payload.update(diag)
                    except Exception:
                        pass
                    _finish(payload)

                remaining = max(0.5, deadline - loop.time())
                timeout_handle = loop.call_later(
                    remaining,
                    lambda: _spawn(_on_timeout()),
                )

                async def _navigate() -> None:
                    try:
                        nav_ms = int(max(0.5, deadline - loop.time()) * 1000)
                        await page.goto(url, wait_until="domcontentloaded", timeout=nav_ms)
                    except Exception as e:
                        if result_fut.done() or pending_payload is not None:
                            return
                        msg = str(e)
                        if "Timeout" in msg or "ERR_ABORTED" in msg:
                            return
                        _finish({"status": "error", "detail": msg or "navigation failed"})

                _spawn(_navigate())

                final_payload = await result_fut
                if final_payload.get("status") in ("ok", "timeout"):
                    final_payload = {**final_payload, **_sandbox_fields(sandbox_on, sandbox_warn)}
                _emit_json(final_payload)
                return 0
            finally:
                if retry_handle is not None:
                    retry_handle.cancel()
                if timeout_handle is not None:
                    timeout_handle.cancel()
                pending_tasks = list(bg_tasks)
                for t in pending_tasks:
                    if not t.done():
                        t.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(context.close(), timeout=2.0)
    except Exception as e:
        _emit_json({"status": "error", "detail": str(e) or type(e).__name__})
        return 1
    finally:
        if browser is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=2.0)
        await proxy.stop()


# ---------------------------------------------------------------------------
# Subcommand: login (Option C interactive screencast NDJSON protocol)
# ---------------------------------------------------------------------------

async def _run_login(args: argparse.Namespace) -> int:
    url = (args.url or "").strip()
    domain = _norm_domain(args.domain)
    cookie_names = _split_csv(args.cookies)
    required_names = _split_csv(args.require)
    timeout = float(args.timeout)
    if timeout < 10.0 or timeout > 1800.0:
        timeout = _DEFAULT_LOGIN_TIMEOUT
    width = max(320, min(1920, int(args.width)))
    height = max(320, min(1200, int(args.height)))

    p = urlsplit(url)
    if (
        p.scheme.lower() not in ("http", "https")
        or not p.hostname
        or not domain
        or not cookie_names
        or not required_names
    ):
        _emit_json({"type": "done", "status": "error", "detail": "invalid arguments"})
        return 2

    try:
        _resolve_sandbox_policy("login")
    except PermissionError as e:
        _emit_json({"type": "done", "status": "error", "detail": str(e)})
        return 1

    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        _emit_json({"type": "done", "status": "error", "detail": f"playwright 未安装：{e}"})
        return 1

    loop = asyncio.get_running_loop()
    done_fut: asyncio.Future[dict] = loop.create_future()
    emitted_done = False

    def _emit_stream(obj: dict) -> None:
        if not emitted_done:
            _emit_json(obj)

    def _finish(status: str, *, cookies: dict | None = None, detail: str = "") -> None:
        if done_fut.done():
            return
        payload: dict = {"type": "done", "status": status}
        if cookies is not None:
            payload["cookies"] = cookies
        if detail:
            payload["detail"] = detail
        done_fut.set_result(payload)

    _install_signal_handlers(loop, lambda: _finish("canceled"))

    stdin_queue: asyncio.Queue[str | None] = asyncio.Queue()
    _start_stdin_line_reader(loop, stdin_queue)

    proxy = _LoopbackProxy(mode="login")
    await proxy.start()
    browser = None
    bg_tasks: set[asyncio.Task] = set()
    timeout_handle: asyncio.TimerHandle | None = None
    flush_handle: asyncio.TimerHandle | None = None

    def _spawn(coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t

    try:
        async with async_playwright() as pw:
            browser, sandbox_on, sandbox_warn = await _launch_chromium(
                pw, "login", proxy_config=proxy.playwright_config(),
            )
            ua = _make_chrome_ua(browser.version)
            context = await browser.new_context(
                user_agent=ua,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": width, "height": height},
                accept_downloads=False,
            )
            cdp = None
            try:
                page = await context.new_page()
                cdp, _ = await _attach_document_guard(context, page, mode="login", tasks=bg_tasks)

                async def _route_media(route) -> None:
                    if route.request.resource_type == "media":
                        await route.abort("blockedbyclient")
                    else:
                        await route.continue_()

                await page.route("**/*", _route_media)

                page.on("filechooser", lambda _fc: None)
                page.on("dialog", lambda d: _spawn(d.dismiss()))

                nav_task: asyncio.Task | None = None

                def _navigate(action: Callable) -> None:
                    """Run a main-page navigation in the background, replacing the one still under way: a slow page
                    must not hold up the user's clicks or a second 回登录页."""
                    nonlocal nav_task

                    async def _run() -> None:
                        with contextlib.suppress(Exception):
                            await action()
                        if not done_fut.done() and frame_seq == 0:  # a still page may send no frame of its own
                            with contextlib.suppress(Exception):
                                raw = await page.screenshot(type="jpeg", quality=75)
                                if not done_fut.done() and frame_seq == 0:
                                    _emit_frame(base64.b64encode(raw).decode("ascii"))

                    if nav_task is not None and not nav_task.done():
                        nav_task.cancel()
                    nav_task = _spawn(_run())

                def _is_web_url(u: str | None) -> bool:
                    return urlsplit(u or "").scheme.lower() in ("http", "https")

                def _on_popup(popup) -> None:
                    async def _redirect() -> None:
                        try:
                            # A site may open about:blank first and set its location later
                            if not _is_web_url(popup.url):
                                await popup.wait_for_url(
                                    _is_web_url, wait_until="commit", timeout=int(_LOGIN_POPUP_TIMEOUT * 1000),
                                )
                            purl = popup.url
                            if _is_web_url(purl):
                                _navigate(lambda: page.goto(purl, wait_until="domcontentloaded"))
                        except Exception:
                            pass
                        finally:
                            with contextlib.suppress(Exception):
                                await popup.close()

                    _spawn(_redirect())

                page.on("popup", _on_popup)

                frame_seq = 0
                last_frame_at = 0.0
                pending_b64: str | None = None

                def _emit_frame(data_b64: str) -> None:
                    nonlocal frame_seq, last_frame_at
                    if done_fut.done():
                        return
                    frame_seq += 1
                    last_frame_at = time.monotonic()
                    _emit_stream({
                        "type": "frame",
                        "seq": frame_seq,
                        "mime": "image/jpeg",
                        "data": data_b64,
                        "url": page.url or "",
                    })

                def _flush_pending_frame() -> None:
                    nonlocal pending_b64, flush_handle
                    flush_handle = None
                    if pending_b64 is not None:
                        b64, pending_b64 = pending_b64, None
                        _emit_frame(b64)

                def _on_screencast_frame(params: dict) -> None:
                    nonlocal pending_b64, flush_handle
                    sid = params.get("sessionId")
                    if sid is not None:
                        async def _ack() -> None:
                            with contextlib.suppress(Exception):
                                await cdp.send("Page.screencastFrameAck", {"sessionId": sid})

                        _spawn(_ack())
                    if done_fut.done():
                        return
                    data_b64 = params.get("data")
                    if not isinstance(data_b64, str) or not data_b64:
                        return
                    now = time.monotonic()
                    elapsed = now - last_frame_at
                    if elapsed >= _LOGIN_FRAME_INTERVAL:
                        if flush_handle is not None:
                            flush_handle.cancel()
                            flush_handle = None
                        pending_b64 = None
                        _emit_frame(data_b64)
                    else:
                        pending_b64 = data_b64
                        if flush_handle is None:
                            delay = max(0.01, _LOGIN_FRAME_INTERVAL - elapsed)
                            flush_handle = loop.call_later(delay, _flush_pending_frame)

                cdp.on("Page.screencastFrame", _on_screencast_frame)
                await cdp.send(
                    "Page.startScreencast",
                    {
                        "format": "jpeg",
                        "quality": 75,
                        "maxWidth": width,
                        "maxHeight": height,
                        "everyNthFrame": 1,
                    },
                )
                _emit_stream({
                    "type": "ready",
                    "width": width,
                    "height": height,
                    **_sandbox_fields(sandbox_on, sandbox_warn),
                })

                async def _input_loop() -> None:
                    while not done_fut.done():
                        line = await stdin_queue.get()
                        if line is None:
                            if args.watch_stdin:
                                _finish("canceled")
                            return
                        ev = _sanitize_login_event(line, width, height)
                        if ev is None:
                            continue
                        try:
                            t = ev["type"]
                            if t == "mousemove":
                                await page.mouse.move(ev["x"], ev["y"])
                            elif t == "mousedown":
                                await page.mouse.move(ev["x"], ev["y"])
                                await page.mouse.down(button=ev["button"])
                            elif t == "mouseup":
                                await page.mouse.move(ev["x"], ev["y"])
                                await page.mouse.up(button=ev["button"])
                            elif t == "wheel":
                                await page.mouse.wheel(ev["dx"], ev["dy"])
                            elif t == "type":
                                await page.keyboard.insert_text(ev["text"])
                            elif t == "key":
                                await page.keyboard.press(ev["key"])
                            elif t == "reload":
                                _navigate(lambda: page.reload(wait_until="domcontentloaded"))
                            elif t == "home":
                                _navigate(lambda: page.goto(url, wait_until="domcontentloaded"))
                        except Exception:
                            pass

                async def _cookie_poll_loop() -> None:
                    while not done_fut.done():
                        await asyncio.sleep(_LOGIN_POLL_INTERVAL)
                        if done_fut.done():
                            return
                        try:
                            all_cookies = await context.cookies()
                            matched = _match_cookies(
                                all_cookies,
                                domain=domain,
                                allow_names=cookie_names,
                                required_names=required_names,
                            )
                            if matched is None:
                                continue
                            await asyncio.sleep(_LOGIN_CAPTURE_DEBOUNCE)
                            if done_fut.done():
                                return
                            final_cookies = await context.cookies()
                            confirmed = _match_cookies(
                                final_cookies,
                                domain=domain,
                                allow_names=cookie_names,
                                required_names=required_names,
                            )
                            if confirmed is not None:
                                _finish("ok", cookies=confirmed)
                                return
                        except Exception:
                            pass

                timeout_handle = loop.call_later(timeout, lambda: _finish("expired"))
                _spawn(_input_loop())
                _spawn(_cookie_poll_loop())
                _navigate(lambda: page.goto(url, wait_until="domcontentloaded"))

                final_payload = await done_fut
                emitted_done = True
                _emit_json(final_payload)
                return 0
            finally:
                if timeout_handle is not None:
                    timeout_handle.cancel()
                if flush_handle is not None:
                    flush_handle.cancel()
                pending_tasks = list(bg_tasks)
                for t in pending_tasks:
                    if not t.done():
                        t.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                if cdp is not None:
                    with contextlib.suppress(Exception):
                        await cdp.send("Page.stopScreencast")
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(context.close(), timeout=2.0)
    except Exception as e:
        emitted_done = True
        _emit_json({"type": "done", "status": "error", "detail": str(e) or type(e).__name__})
        return 1
    finally:
        if browser is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=2.0)
        await proxy.stop()


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="web_chromium.py", add_help=True)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_render = sub.add_parser("render")
    p_render.add_argument("--input", default="")
    p_render.add_argument("--output", default="")
    p_render.add_argument("--width", type=float, default=440.0)
    p_render.add_argument("--scale", type=float, default=2.0)
    p_render.add_argument("--max-height", dest="max_height", type=float, default=18000.0)
    p_render.add_argument("--timeout", type=float, default=_DEFAULT_RENDER_TIMEOUT)
    p_render.add_argument("--watch-stdin", action="store_true")
    p_render.add_argument("--measure-only", action="store_true")

    p_fetch = sub.add_parser("fetch")
    p_fetch.add_argument("--url", default="")
    p_fetch.add_argument("--allow-hosts", dest="allow_hosts", default="")
    p_fetch.add_argument("--api-match", dest="api_match", default="")
    p_fetch.add_argument("--body-match", dest="body_match", default="")
    p_fetch.add_argument("--cookie-domain", dest="cookie_domain", default="")
    p_fetch.add_argument("--cookies-stdin", dest="cookies_stdin", action="store_true")
    p_fetch.add_argument("--timeout", type=float, default=_DEFAULT_FETCH_TIMEOUT)
    p_fetch.add_argument("--watch-stdin", action="store_true")
    p_fetch.add_argument("--render-data", dest="render_data", action="store_true")

    p_login = sub.add_parser("login")
    p_login.add_argument("--url", default="")
    p_login.add_argument("--title", default="扫码登录")
    p_login.add_argument("--domain", default="")
    p_login.add_argument("--cookies", default="")
    p_login.add_argument("--require", default="")
    p_login.add_argument("--timeout", type=float, default=_DEFAULT_LOGIN_TIMEOUT)
    p_login.add_argument("--width", type=int, default=920)
    p_login.add_argument("--height", type=int, default=680)
    p_login.add_argument("--watch-stdin", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        code = int(e.code) if isinstance(e.code, int) else 2
        if code != 0:
            _emit_json({"status": "error", "detail": "invalid arguments"})
        return code

    if args.subcommand == "render":
        return asyncio.run(_run_render(args))
    if args.subcommand == "fetch":
        return asyncio.run(_run_fetch(args))
    if args.subcommand == "login":
        return asyncio.run(_run_login(args))
    _emit_json({"status": "error", "detail": f"unknown subcommand: {args.subcommand}"})
    return 2


def _run_and_exit() -> None:
    """Run `main()` and leave without interpreter finalization: the daemon thread blocked on stdin (the parent keeps
    it open) holds that buffer's lock, and finalization would abort (SIGABRT) trying to take it."""
    code = 1
    try:
        code = main()
    except BaseException:
        traceback.print_exc()
    finally:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        os._exit(code)


if __name__ == "__main__":
    _run_and_exit()
