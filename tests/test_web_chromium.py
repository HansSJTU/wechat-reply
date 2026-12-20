"""Offline unit tests (plus guarded live Linux Chromium tests) for `wxbot/infra/web_chromium.py`
and the Linux dispatch paths in `wxbot/infra/webrender.py` and `wxbot/infra/webfetch.py`."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import gc
import importlib.util
import json
import os
import platform
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from wxbot.core import paths
from wxbot.infra import native_helper, net, web_chromium, webfetch, webrender

_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    + struct.pack(">I", 13)
    + b"IHDR"
    + struct.pack(">IIBBBBB", 880, 1200, 8, 2, 0, 0, 0)
    + b"\x00" * 16
)


def _has_playwright() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _fake_addrinfo(ip: str, port: int = 443):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    addr = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
    return (fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", addr)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


class TestWebChromiumIsolation(unittest.TestCase):
    def test_zero_internal_wxbot_imports(self):
        src_path = os.path.abspath(web_chromium.__file__)
        with open(src_path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        forbidden = {"wxbot", "panel", "ai"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "web_chromium.py must not use relative imports")
                if node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden)


class TestProxySSRFAndPinning(unittest.TestCase):
    def test_parse_ip_global_rejects_non_public_and_unwraps_ipv4_mapped(self):
        # Global unicast accepted
        self.assertEqual(str(web_chromium._parse_ip_global("8.8.8.8")), "8.8.8.8")
        self.assertEqual(str(web_chromium._parse_ip_global("93.184.216.34")), "93.184.216.34")
        self.assertEqual(str(web_chromium._parse_ip_global("2606:4700:4700::1111")), "2606:4700:4700::1111")
        self.assertEqual(str(web_chromium._parse_ip_global("[2606:4700:4700::1111]")), "2606:4700:4700::1111")
        self.assertEqual(str(web_chromium._parse_ip_global("2001:4860:4860::8888")), "2001:4860:4860::8888")
        # IPv6-mapped global IPv4 unwraps to IPv4
        self.assertEqual(str(web_chromium._parse_ip_global("::ffff:8.8.8.8")), "8.8.8.8")

        # Loopback, IPv6-mapped loopback, RFC1918, metadata, CGNAT, multicast, unspecified, reserved,
        # NAT64, 6to4, Teredo, deprecated IPv4-compatible IPv6 -> None
        blocked = [
            "127.0.0.1",
            "127.0.0.2",
            "::1",
            "[::1]",
            "::ffff:127.0.0.1",
            "[::ffff:127.0.0.1]",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.1",
            "::127.0.0.1",
            "::8.8.8.8",
            "64:ff9b::1.2.3.4",
            "64:ff9b::127.0.0.1",
            "64:ff9b:1::127.0.0.1",
            "2002::",
            "2002:7f00:0001::",
            "2001::",
            "2001:0:4136:e378:8000:63bf:3fff:fdd2",
            "169.254.169.254",
            "fe80::1%eth0",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "fc00::1",
            "100.64.0.1",
            "224.0.0.1",
            "ff02::1",
            "0.0.0.0",
            "::",
            "240.0.0.1",
            "198.18.0.1",
            "not-an-ip",
            "",
        ]
        for addr in blocked:
            self.assertIsNone(web_chromium._parse_ip_global(addr), addr)

    def test_check_proxy_target_ports_mixed_dns_and_modes(self):
        pub_dns = lambda h, p, **kw: [_fake_addrinfo("93.184.216.34", p)]
        self.assertEqual(
            web_chromium._check_proxy_target("example.com", 443, mode="fetch", resolver=pub_dns),
            ("93.184.216.34", 443),
        )
        # fetch allows ONLY 443
        for bad_port in (80, 22, 6174, 8080, 8766):
            with self.assertRaises(PermissionError, msg=bad_port):
                web_chromium._check_proxy_target("example.com", bad_port, mode="fetch", resolver=pub_dns)

        # login allows 80 and 443 ONLY
        self.assertEqual(
            web_chromium._check_proxy_target("example.com", 80, mode="login", resolver=pub_dns),
            ("93.184.216.34", 80),
        )
        self.assertEqual(
            web_chromium._check_proxy_target("example.com", 443, mode="login", resolver=pub_dns),
            ("93.184.216.34", 443),
        )
        for bad_port in (22, 6174, 8080, 8766):
            with self.assertRaises(PermissionError, msg=bad_port):
                web_chromium._check_proxy_target("example.com", bad_port, mode="login", resolver=pub_dns)

        # render denies everything
        with self.assertRaises(PermissionError):
            web_chromium._check_proxy_target("example.com", 443, mode="render", resolver=pub_dns)

        # Mixed DNS answer with one public and one loopback/mapped IP MUST be rejected
        for evil_ip in ("127.0.0.1", "::ffff:127.0.0.1", "169.254.169.254", "10.0.0.5"):
            mixed_dns = lambda h, p, e=evil_ip, **kw: [_fake_addrinfo("93.184.216.34", p), _fake_addrinfo(e, p)]
            with self.assertRaises(PermissionError, msg=evil_ip):
                web_chromium._check_proxy_target("rebind.example", 443, mode="fetch", resolver=mixed_dns)

    def test_loopback_proxy_blocks_ssrf_and_pins_dns(self):
        async def _scenario() -> None:
            connected_targets: list[tuple[str, int]] = []
            bg_echo: list[asyncio.Task] = []

            async def fake_connector(ip_str: str, port: int):
                connected_targets.append((ip_str, port))
                s_proxy, s_origin = socket.socketpair()
                pr, pw = await asyncio.open_connection(sock=s_proxy)
                or_, ow = await asyncio.open_connection(sock=s_origin)

                async def _echo() -> None:
                    try:
                        data = await or_.read(1024)
                        if data:
                            ow.write(b"ECHO:" + data)
                            await ow.drain()
                    finally:
                        ow.close()
                        await ow.wait_closed()

                bg_echo.append(asyncio.create_task(_echo()))
                return pr, pw

            dns_calls = {"n": 0}

            def rebinding_resolver(host: str, port: int, **kw):
                if host in ("127.0.0.1", "localhost", "::ffff:127.0.0.1", "169.254.169.254"):
                    ip = "127.0.0.1" if host == "localhost" else host
                    return [_fake_addrinfo(ip, port)]
                # Rebinding test: 1st call returns public IP, 2nd call would return loopback!
                dns_calls["n"] += 1
                if dns_calls["n"] == 1:
                    return [_fake_addrinfo("93.184.216.34", port)]
                return [_fake_addrinfo("127.0.0.1", port)]

            proxy = web_chromium._LoopbackProxy(
                mode="fetch", resolver=rebinding_resolver, connector=fake_connector,
            )
            await proxy.start()
            try:
                cfg = proxy.playwright_config()
                self.assertEqual(cfg["server"], f"http://127.0.0.1:{proxy.port}")
                self.assertEqual(cfg["bypass"], "<-loopback>")

                async def open_proxy_client():
                    s_client, s_srv = socket.socketpair()
                    cr, cw = await asyncio.open_connection(sock=s_client)
                    sr, sw = await asyncio.open_connection(sock=s_srv)
                    proxy._spawn_client(sr, sw)
                    return cr, cw

                async def raw_req(req_bytes: bytes) -> bytes:
                    r, w = await open_proxy_client()
                    try:
                        w.write(req_bytes)
                        await w.drain()
                        return await asyncio.wait_for(r.read(4096), timeout=3.0)
                    finally:
                        w.close()
                        await w.wait_closed()

                # SSRF / loopback / IPv6-mapped / metadata / disallowed port / plain HTTP in fetch -> 403
                blocked_reqs = [
                    b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n",
                    b"CONNECT localhost:443 HTTP/1.1\r\nHost: localhost:443\r\n\r\n",
                    b"CONNECT [::ffff:127.0.0.1]:443 HTTP/1.1\r\nHost: [::ffff:127.0.0.1]:443\r\n\r\n",
                    b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n",
                    b"CONNECT example.com:22 HTTP/1.1\r\nHost: example.com:22\r\n\r\n",
                    b"CONNECT example.com:80 HTTP/1.1\r\nHost: example.com:80\r\n\r\n",
                    b"CONNECT 127.0.0.1:6174 HTTP/1.1\r\nHost: 127.0.0.1:6174\r\n\r\n",
                    b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
                    b"GET http://example.com:443/ HTTP/1.1\r\nHost: example.com:443\r\n\r\n",
                ]
                for req in blocked_reqs:
                    resp = await raw_req(req)
                    self.assertTrue(resp.startswith(b"HTTP/1.1 403 Forbidden"), (req, resp))
                self.assertEqual(connected_targets, [])

                # Allowed CONNECT pins DNS (resolved once) and tunnels directly to verified IP
                r, w = await open_proxy_client()
                try:
                    w.write(b"CONNECT rebind.example:443 HTTP/1.1\r\nHost: rebind.example:443\r\n\r\n")
                    await w.drain()
                    head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=3.0)
                    self.assertTrue(head.startswith(b"HTTP/1.1 200 Connection Established"), head)
                    w.write(b"hello-pinned")
                    await w.drain()
                    body = await asyncio.wait_for(r.read(1024), timeout=3.0)
                    self.assertEqual(body, b"ECHO:hello-pinned")
                finally:
                    w.close()
                    await w.wait_closed()

                self.assertEqual(dns_calls["n"], 1)
                self.assertEqual(connected_targets, [("93.184.216.34", 443)])

                # Next connection hits rebinding resolver returning 127.0.0.1 -> blocked!
                resp2 = await raw_req(b"CONNECT rebind.example:443 HTTP/1.1\r\nHost: rebind.example:443\r\n\r\n")
                self.assertTrue(resp2.startswith(b"HTTP/1.1 403 Forbidden"), resp2)
            finally:
                await proxy.stop()
                if bg_echo:
                    await asyncio.gather(*bg_echo, return_exceptions=True)

        asyncio.run(_scenario())

    def test_loopback_proxy_login_plain_http_and_render_deny_all(self):
        async def _scenario() -> None:
            seen_http: list[bytes] = []
            pinned: list[tuple[str, int]] = []
            bg_origins: list[asyncio.Task] = []

            async def connector(ip: str, port: int):
                pinned.append((ip, port))
                s_proxy, s_origin = socket.socketpair()
                pr, pw = await asyncio.open_connection(sock=s_proxy)
                or_, ow = await asyncio.open_connection(sock=s_origin)

                async def _http_origin() -> None:
                    try:
                        raw = await or_.readuntil(b"\r\n\r\n")
                        seen_http.append(raw)
                        ow.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
                        await ow.drain()
                    finally:
                        ow.close()
                        await ow.wait_closed()

                bg_origins.append(asyncio.create_task(_http_origin()))
                return pr, pw

            pub_dns = lambda h, p, **kw: [_fake_addrinfo("93.184.216.34", p)]
            login_proxy = web_chromium._LoopbackProxy(mode="login", resolver=pub_dns, connector=connector)
            render_proxy = web_chromium._LoopbackProxy(mode="render", resolver=pub_dns, connector=connector)
            await login_proxy.start()
            await render_proxy.start()
            try:
                async def send_via(proxy_obj, req: bytes) -> bytes:
                    s_client, s_srv = socket.socketpair()
                    cr, cw = await asyncio.open_connection(sock=s_client)
                    sr, sw = await asyncio.open_connection(sock=s_srv)
                    proxy_obj._spawn_client(sr, sw)
                    try:
                        cw.write(req)
                        await cw.drain()
                        return await asyncio.wait_for(cr.read(4096), timeout=3.0)
                    finally:
                        cw.close()
                        await cw.wait_closed()

                # login mode forwards plain HTTP to port 80, strips Proxy-Connection, enforces Connection: close
                resp = await send_via(
                    login_proxy,
                    b"GET http://login.example/qr?a=1 HTTP/1.1\r\n"
                    b"Host: login.example\r\n"
                    b"Proxy-Connection: keep-alive\r\n\r\n",
                )
                self.assertIn(b"200 OK", resp)
                self.assertTrue(resp.endswith(b"OK"))
                self.assertEqual(pinned, [("93.184.216.34", 80)])
                self.assertTrue(seen_http[0].startswith(b"GET /qr?a=1 HTTP/1.1\r\n"))
                self.assertNotIn(b"Proxy-Connection", seen_http[0])
                self.assertIn(b"Connection: close\r\n", seen_http[0])

                # render mode denies all network requests
                resp2 = await send_via(
                    render_proxy,
                    b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n",
                )
                self.assertTrue(resp2.startswith(b"HTTP/1.1 403 Forbidden"), resp2)
            finally:
                await login_proxy.stop()
                await render_proxy.stop()
                if bg_origins:
                    await asyncio.gather(*bg_origins, return_exceptions=True)

        asyncio.run(_scenario())

    def test_loopback_proxy_login_plain_http_anti_smuggling_and_close_headers(self):
        async def _scenario() -> None:
            origin_received: list[bytes] = []
            origin_closed: list[bool] = []
            connect_calls: list[tuple[str, int]] = []
            bg_origins: list[asyncio.Task] = []
            next_resp = {"raw": b""}

            async def connector(ip: str, port: int):
                connect_calls.append((ip, port))
                s_proxy, s_origin = socket.socketpair()
                pr, pw = await asyncio.open_connection(sock=s_proxy)
                or_, ow = await asyncio.open_connection(sock=s_origin)
                resp_bytes = next_resp["raw"]

                async def _keepalive_origin() -> None:
                    try:
                        head = await or_.readuntil(b"\r\n\r\n")
                        cl = 0
                        for ln in head[:-4].decode("latin-1").split("\r\n")[1:]:
                            if ln.lower().startswith("content-length:"):
                                cl = int(ln.split(":", 1)[1].strip())
                        body = await or_.readexactly(cl) if cl > 0 else b""
                        # Intentionally keep origin socket OPEN (simulating keep-alive upstream
                        # ignoring Connection: close) and wait for the proxy to close us!
                        ow.write(resp_bytes)
                        await ow.drain()
                        trailing = await asyncio.wait_for(or_.read(4096), timeout=3.0)
                        origin_received.append(head + body + trailing)
                        origin_closed.append(trailing == b"")
                    finally:
                        ow.close()
                        await ow.wait_closed()

                bg_origins.append(asyncio.create_task(_keepalive_origin()))
                return pr, pw

            pub_dns = lambda h, p, **kw: [_fake_addrinfo("93.184.216.34", p)]
            proxy = web_chromium._LoopbackProxy(mode="login", resolver=pub_dns, connector=connector)
            await proxy.start()
            try:
                async def send_raw(req: bytes) -> tuple[bytes, bool]:
                    s_client, s_srv = socket.socketpair()
                    cr, cw = await asyncio.open_connection(sock=s_client)
                    sr, sw = await asyncio.open_connection(sock=s_srv)
                    proxy._spawn_client(sr, sw)
                    try:
                        cw.write(req)
                        await cw.drain()
                        resp = await asyncio.wait_for(cr.read(8192), timeout=3.0)
                        eof_after = await asyncio.wait_for(cr.read(16), timeout=3.0) == b""
                        return resp, eof_after
                    finally:
                        cw.close()
                        await cw.wait_closed()

                # 1) Transfer-Encoding on plain HTTP request -> rejected with 501, zero upstream connect
                te_resp, _ = await send_raw(
                    b"POST http://a.example/upload HTTP/1.1\r\n"
                    b"Host: a.example\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    b"0\r\n\r\n",
                )
                self.assertTrue(te_resp.startswith(b"HTTP/1.1 501"), te_resp)
                self.assertEqual(connect_calls, [])

                # 2) Invalid / negative / conflicting Content-Length & obfuscated header -> 400
                bad_cl_reqs = [
                    b"POST http://a.example/x HTTP/1.1\r\nHost: a.example\r\nContent-Length: -1\r\n\r\n",
                    b"POST http://a.example/x HTTP/1.1\r\nHost: a.example\r\nContent-Length: abc\r\n\r\n",
                    b"POST http://a.example/x HTTP/1.1\r\nHost: a.example\r\nContent-Length: 5, 5\r\n\r\n",
                    b"POST http://a.example/x HTTP/1.1\r\nHost: a.example\r\nContent-Length: 5\r\nContent-Length: 10\r\n\r\n",
                    b"POST http://a.example/x HTTP/1.1\r\nHost: a.example\r\nContent-Length : 5\r\n\r\n",
                ]
                for bad in bad_cl_reqs:
                    r_bad, _ = await send_raw(bad)
                    self.assertTrue(r_bad.startswith(b"HTTP/1.1 400"), (bad, r_bad))
                self.assertEqual(connect_calls, [])

                # 3) Pipelined 2nd request after GET (Content-Length 0): never forwarded to origin A;
                #    keep-alive response headers stripped and replaced with Connection/Proxy-Connection: close
                next_resp["raw"] = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 4\r\n"
                    b"Connection: keep-alive\r\n"
                    b"Proxy-Connection: keep-alive\r\n"
                    b"Keep-Alive: timeout=5, max=100\r\n\r\n"
                    b"PONG"
                )
                resp1, eof1 = await send_raw(
                    b"GET http://host-a.example/1 HTTP/1.1\r\nHost: host-a.example\r\n\r\n"
                    b"GET http://host-b.example/secret HTTP/1.1\r\nHost: host-b.example\r\nCookie: s=topsecret\r\n\r\n",
                )
                self.assertTrue(eof1)
                self.assertTrue(resp1.endswith(b"\r\n\r\nPONG"), resp1)
                hdr1 = resp1.split(b"\r\n\r\n", 1)[0].lower()
                self.assertNotIn(b"keep-alive", hdr1)
                self.assertIn(b"\r\nconnection: close", hdr1)
                self.assertIn(b"\r\nproxy-connection: close", hdr1)
                await asyncio.gather(*bg_origins)
                bg_origins.clear()
                self.assertTrue(origin_closed[-1])
                self.assertNotIn(b"host-b.example", origin_received[-1])
                self.assertNotIn(b"topsecret", origin_received[-1])

                # 4) POST with exact Content-Length + trailing smuggled request: only exact 11 bytes reach origin A
                next_resp["raw"] = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                    b"4\r\nDONE\r\n0\r\n\r\n"
                )
                resp2, eof2 = await send_raw(
                    b"POST http://host-a.example/form HTTP/1.1\r\n"
                    b"Host: host-a.example\r\n"
                    b"Content-Length: 11\r\n"
                    b"Content-Length: 11\r\n\r\n"
                    b"hello=world"
                    b"GET http://host-b.example/leak HTTP/1.1\r\nHost: host-b.example\r\nCookie: sid=LEAK\r\n\r\n",
                )
                self.assertTrue(eof2)
                self.assertIn(b"4\r\nDONE\r\n0\r\n\r\n", resp2)
                hdr2 = resp2.split(b"\r\n\r\n", 1)[0].lower()
                self.assertNotIn(b"keep-alive", hdr2)
                self.assertIn(b"\r\nconnection: close", hdr2)
                self.assertIn(b"\r\nproxy-connection: close", hdr2)
                await asyncio.gather(*bg_origins)
                bg_origins.clear()
                self.assertTrue(origin_closed[-1])
                self.assertTrue(origin_received[-1].endswith(b"\r\n\r\nhello=world"))
                self.assertNotIn(b"LEAK", origin_received[-1])

                # 5) HEAD response with Content-Length closes cleanly without waiting for a body
                next_resp["raw"] = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 999\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                )
                resp3, eof3 = await send_raw(
                    b"HEAD http://host-a.example/meta HTTP/1.1\r\nHost: host-a.example\r\n\r\n",
                )
                self.assertTrue(eof3)
                self.assertIn(b"Connection: close\r\nProxy-Connection: close\r\n\r\n", resp3)
                await asyncio.gather(*bg_origins)
                bg_origins.clear()
                self.assertTrue(origin_closed[-1])
            finally:
                await proxy.stop()
                if bg_origins:
                    await asyncio.gather(*bg_origins, return_exceptions=True)

        asyncio.run(_scenario())


class TestDocumentGuardUAAndSandbox(unittest.TestCase):
    def test_validate_main_url_and_cdp_document_request_main_vs_iframe(self):
        hosts = ("douyin.com", "iesdouyin.com")
        self.assertTrue(web_chromium._validate_main_url("https://www.douyin.com/video/1", mode="fetch", allow_hosts=hosts))
        self.assertTrue(web_chromium._validate_main_url("about:blank", mode="fetch", allow_hosts=hosts))
        self.assertFalse(web_chromium._validate_main_url("http://www.douyin.com/video/1", mode="fetch", allow_hosts=hosts))
        self.assertFalse(web_chromium._validate_main_url("https://evil.example/video/1", mode="fetch", allow_hosts=hosts))
        self.assertFalse(web_chromium._validate_main_url("file:///etc/passwd", mode="fetch", allow_hosts=hosts))

        # Main frame in fetch mode enforces allow_hosts
        self.assertTrue(web_chromium._check_document_request(
            "https://www.douyin.com/video/1", frame_id="F1", main_frame_id="F1", mode="fetch", allow_hosts=hosts,
        ))
        self.assertFalse(web_chromium._check_document_request(
            "https://evil.example/phish", frame_id="F1", main_frame_id="F1", mode="fetch", allow_hosts=hosts,
        ))
        # Subframe (iframe) in fetch mode allows third-party HTTPS captcha/SSO frames, but still blocks HTTP/file
        self.assertTrue(web_chromium._check_document_request(
            "https://captcha.bytedance.net/verify", frame_id="F2", main_frame_id="F1", mode="fetch", allow_hosts=hosts,
        ))
        self.assertFalse(web_chromium._check_document_request(
            "http://captcha.bytedance.net/verify", frame_id="F2", main_frame_id="F1", mode="fetch", allow_hosts=hosts,
        ))
        self.assertFalse(web_chromium._check_document_request(
            "file:///etc/passwd", frame_id="F2", main_frame_id="F1", mode="fetch", allow_hosts=hosts,
        ))

        # Login mode allows http/https/about/blob/data but blocks file/chrome/javascript
        self.assertTrue(web_chromium._check_document_request(
            "https://passport.weibo.com/signin", frame_id="F1", main_frame_id="F1", mode="login",
        ))
        self.assertTrue(web_chromium._check_document_request(
            "http://login.example/redirect", frame_id="F1", main_frame_id="F1", mode="login",
        ))
        for bad in ("file:///etc/shadow", "chrome://settings", "javascript:alert(1)", "ftp://example.com"):
            self.assertFalse(web_chromium._check_document_request(
                bad, frame_id="F1", main_frame_id="F1", mode="login",
            ), bad)

    def test_attach_document_guard_cdp_continue_vs_block(self):
        sent: list[tuple[str, dict]] = []
        handlers: dict = {}

        class _FakeCDP:
            async def send(self, method: str, params: dict | None = None):
                sent.append((method, params or {}))
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "MAIN_FRAME"}}}
                return {}

            def on(self, event: str, cb):
                handlers[event] = cb

        class _FakeContext:
            async def new_cdp_session(self, _page):
                return _FakeCDP()

        async def _scenario() -> None:
            _, main_id = await web_chromium._attach_document_guard(
                _FakeContext(), object(), mode="fetch", allow_hosts=("douyin.com",),
            )
            self.assertEqual(main_id, "MAIN_FRAME")
            self.assertEqual(sent[0][0], "Page.getFrameTree")
            self.assertEqual(sent[1], ("Fetch.enable", {"patterns": [{"resourceType": "Document"}]}))

            cb = handlers["Fetch.requestPaused"]
            # Allowed main-frame hop
            cb({"requestId": "r1", "frameId": "MAIN_FRAME", "request": {"url": "https://www.douyin.com/video/1"}})
            # Disallowed main-frame redirect
            cb({"requestId": "r2", "frameId": "MAIN_FRAME", "request": {"url": "https://evil.example/x"}})
            # Allowed third-party HTTPS subframe (captcha/SSO iframe)
            cb({"requestId": "r3", "frameId": "SUB_FRAME", "request": {"url": "https://captcha.example/widget"}})
            # Disallowed subframe plain HTTP
            cb({"requestId": "r4", "frameId": "SUB_FRAME", "request": {"url": "http://captcha.example/widget"}})
            await asyncio.sleep(0.05)

        asyncio.run(_scenario())
        actions = {p["requestId"]: (m, p) for m, p in sent[2:]}
        self.assertEqual(actions["r1"][0], "Fetch.continueRequest")
        self.assertEqual(actions["r2"], ("Fetch.failRequest", {"requestId": "r2", "errorReason": "BlockedByClient"}))
        self.assertEqual(actions["r3"][0], "Fetch.continueRequest")
        self.assertEqual(actions["r4"], ("Fetch.failRequest", {"requestId": "r4", "errorReason": "BlockedByClient"}))

    def test_attach_document_guard_retains_strong_task_refs_across_gc(self):
        sent: list[tuple[str, dict]] = []
        handlers: dict = {}

        async def _scenario() -> None:
            gate = asyncio.Event()
            entered = asyncio.Event()

            class _SlowCDP:
                async def send(self, method: str, params: dict | None = None):
                    if method == "Page.getFrameTree":
                        return {"frameTree": {"frame": {"id": "MAIN"}}}
                    if method == "Fetch.enable":
                        return {}
                    entered.set()
                    await gate.wait()
                    sent.append((method, params or {}))
                    return {}

                def on(self, event: str, cb):
                    handlers[event] = cb

            class _FakeContext:
                async def new_cdp_session(self, _page):
                    return _SlowCDP()

            tasks: set[asyncio.Task] = set()
            await web_chromium._attach_document_guard(
                _FakeContext(), object(), mode="fetch", allow_hosts=("douyin.com",), tasks=tasks,
            )
            handlers["Fetch.requestPaused"]({
                "requestId": "req_gc",
                "frameId": "MAIN",
                "request": {"url": "https://www.douyin.com/video/1"},
            })
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            self.assertEqual(len(tasks), 1)
            # Trigger aggressive GC while the CDP task is mid-await
            gc.collect()
            gc.collect()
            self.assertEqual(len(tasks), 1)
            gate.set()
            await asyncio.sleep(0.05)
            # Task completed and discarded itself from the set
            self.assertEqual(len(tasks), 0)

        asyncio.run(_scenario())
        self.assertEqual(sent, [("Fetch.continueRequest", {"requestId": "req_gc"})])

    def test_standalone_cli_validation_and_stdin_cookie_guards(self):
        helper = os.path.abspath(web_chromium.__file__)
        # Run with clean isolated env (no PYTHONPATH) to verify standalone execution
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp")}

        # Invalid args for render / fetch / login return exit 2 with JSON error
        for subcmd in (["render"], ["fetch"], ["login"]):
            res = subprocess.run(
                [sys.executable, helper, *subcmd],
                capture_output=True, text=True, timeout=10, env=env,
            )
            self.assertEqual(res.returncode, 2, subcmd)
            obj = json.loads(res.stdout.strip())
            self.assertEqual(obj["status"], "error")

        # fetch --cookies-stdin rejects cookie domain outside allow-hosts
        res_bad_dom = subprocess.run(
            [
                sys.executable, helper, "fetch",
                "--url", "https://www.douyin.com/video/1",
                "--allow-hosts", "douyin.com",
                "--render-data",
                "--cookies-stdin",
            ],
            input='{"cookies":"sessionid=abc","domain":"evil.com"}\n',
            capture_output=True, text=True, timeout=10, env=env,
        )
        self.assertEqual(res_bad_dom.returncode, 2)
        self.assertIn("outside allow-hosts", json.loads(res_bad_dom.stdout.strip())["detail"])

        # fetch --cookies-stdin immediate EOF -> canceled exit 0
        res_eof = subprocess.run(
            [
                sys.executable, helper, "fetch",
                "--url", "https://www.douyin.com/video/1",
                "--allow-hosts", "douyin.com",
                "--render-data",
                "--cookies-stdin",
            ],
            input="",
            capture_output=True, text=True, timeout=10, env=env,
        )
        self.assertEqual(res_eof.returncode, 0)
        self.assertEqual(json.loads(res_eof.stdout.strip()), {"status": "canceled"})

        # Root refusal in fetch and login via main()
        with patch.object(os, "geteuid", return_value=0):
            buf_fetch: list[dict] = []
            with patch.object(web_chromium, "_emit_json", side_effect=buf_fetch.append):
                rc = web_chromium.main([
                    "fetch", "--url", "https://www.douyin.com/video/1",
                    "--allow-hosts", "douyin.com", "--render-data",
                ])
            self.assertEqual(rc, 1)
            self.assertIn("禁止以 root 运行浏览器抓取/登录", buf_fetch[-1]["detail"])

            buf_login: list[dict] = []
            with patch.object(web_chromium, "_emit_json", side_effect=buf_login.append):
                rc2 = web_chromium.main([
                    "login", "--url", "https://www.zhihu.com/signin",
                    "--domain", "zhihu.com", "--cookies", "z_c0", "--require", "z_c0",
                ])
            self.assertEqual(rc2, 1)
            self.assertEqual(buf_login[-1]["type"], "done")
            self.assertIn("禁止以 root 运行浏览器抓取/登录", buf_login[-1]["detail"])

            # Root refusal in render via main() when WXBOT_CHROMIUM_NO_SANDBOX is unset
            with tempfile.TemporaryDirectory() as td:
                in_html = os.path.join(td, "in.html")
                out_png = os.path.join(td, "out.png")
                with open(in_html, "w", encoding="utf-8") as f:
                    f.write("<div id='report-root'>hi</div>")
                buf_render: list[dict] = []
                with patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": ""}, clear=False), \
                     patch.object(web_chromium, "_emit_json", side_effect=buf_render.append):
                    rc3 = web_chromium.main(["render", "--input", in_html, "--output", out_png])
                self.assertEqual(rc3, 1)
                self.assertEqual(buf_render[-1]["status"], "error")
                self.assertIn("禁止以 root 运行浏览器渲染", buf_render[-1]["detail"])

    def test_make_chrome_ua_has_no_headless_token(self):
        with patch.object(platform, "machine", return_value="x86_64"):
            ua = web_chromium._make_chrome_ua("136.0.7103.25")
            self.assertIn("X11; Linux x86_64", ua)
            self.assertIn("Chrome/136.0.0.0", ua)
            self.assertNotIn("Headless", ua)
            self.assertNotIn("HeadlessChrome", ua)

            ua2 = web_chromium._make_chrome_ua("HeadlessChrome/138.0.1.2")
            self.assertIn("Chrome/138.0.0.0", ua2)
            self.assertNotIn("Headless", ua2)

        for arm_arch in ("aarch64", "arm64", "ARM64"):
            with patch.object(platform, "machine", return_value=arm_arch):
                ua_arm = web_chromium._make_chrome_ua("136.0.7103.25")
                self.assertIn("X11; Linux aarch64", ua_arm)
                self.assertNotIn("x86_64", ua_arm)
                self.assertNotIn("Headless", ua_arm)

    def test_sandbox_policy_refuses_root_and_never_auto_disables_for_fetch_login(self):
        for mode in ("fetch", "login"):
            # Refuses root even if WXBOT_CHROMIUM_NO_SANDBOX=1 is set
            with self.assertRaisesRegex(PermissionError, "禁止以 root 运行浏览器抓取/登录"):
                web_chromium._resolve_sandbox_policy(mode, euid=0, env={"WXBOT_CHROMIUM_NO_SANDBOX": "1"})

            # Default non-root: sandbox=True, no fallback, no warning
            sb, fb, warn = web_chromium._resolve_sandbox_policy(mode, euid=1000, env={})
            self.assertEqual((sb, fb, warn), (True, False, None))

            # Explicit override disables sandbox with stderr warning, still no silent fallback
            sb2, fb2, warn2 = web_chromium._resolve_sandbox_policy(
                mode, euid=1000, env={"WXBOT_CHROMIUM_NO_SANDBOX": "1"},
            )
            self.assertFalse(sb2)
            self.assertFalse(fb2)
            self.assertIn("WXBOT_CHROMIUM_NO_SANDBOX=1", warn2)

        # render mode refuses root unless WXBOT_CHROMIUM_NO_SANDBOX=1 is explicitly set
        with self.assertRaisesRegex(PermissionError, "禁止以 root 运行浏览器渲染"):
            web_chromium._resolve_sandbox_policy("render", euid=0, env={})
        sb_r, fb_r, warn_r = web_chromium._resolve_sandbox_policy(
            "render", euid=0, env={"WXBOT_CHROMIUM_NO_SANDBOX": "1"},
        )
        self.assertEqual((sb_r, fb_r), (False, False))
        self.assertIn("WXBOT_CHROMIUM_NO_SANDBOX=1", warn_r)
        # Non-root render tries sandbox first and permits fallback
        self.assertEqual(web_chromium._resolve_sandbox_policy("render", euid=1000, env={}), (True, True, None))

        # Launch options
        proxy_cfg = {"server": "http://127.0.0.1:9999", "bypass": "<-loopback>"}
        fetch_opts = web_chromium._chromium_launch_options(
            "fetch", proxy_config=proxy_cfg, chromium_sandbox=True, env={},
        )
        self.assertTrue(fetch_opts["chromium_sandbox"])
        self.assertTrue(fetch_opts["headless"])
        self.assertEqual(fetch_opts["channel"], "chromium")
        self.assertEqual(fetch_opts["proxy"], proxy_cfg)
        for flag in (
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ):
            self.assertIn(flag, fetch_opts["args"])

        login_opts = web_chromium._chromium_launch_options(
            "login", proxy_config=proxy_cfg, chromium_sandbox=True, env={},
        )
        self.assertIn("--autoplay-policy=user-gesture-required", login_opts["args"])
        self.assertIn("--disable-blink-features=AutomationControlled", login_opts["args"])
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", login_opts["args"])

        # WXBOT_CHROMIUM_PATH sets executable_path and omits channel
        custom_opts = web_chromium._chromium_launch_options(
            "fetch", proxy_config=proxy_cfg, chromium_sandbox=True,
            env={"WXBOT_CHROMIUM_PATH": "/opt/chromium/chrome"},
        )
        self.assertEqual(custom_opts["executable_path"], "/opt/chromium/chrome")
        self.assertNotIn("channel", custom_opts)

        # render uses headless shell (no channel="chromium")
        render_opts = web_chromium._chromium_launch_options(
            "render", proxy_config=proxy_cfg, chromium_sandbox=True, env={},
        )
        self.assertNotIn("channel", render_opts)

    def test_launch_chromium_fallback_only_in_render_mode(self):
        calls: list[dict] = []

        class _FakeChromium:
            async def launch(self, **kw):
                calls.append(kw)
                if kw.get("chromium_sandbox"):
                    raise RuntimeError("no userns")
                return "browser-ok"

        fake_pw = type("PW", (), {"chromium": _FakeChromium()})()
        with patch.object(os, "geteuid", return_value=1000), \
             patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": ""}, clear=False):
            # render falls back to chromium_sandbox=False after sandbox failure and reports status
            got, sb, warn = asyncio.run(web_chromium._launch_chromium(fake_pw, "render", proxy_config=None))
            self.assertEqual((got, sb), ("browser-ok", False))
            self.assertIn("chromium_sandbox=False", warn)
            self.assertEqual([c["chromium_sandbox"] for c in calls], [True, False])

            # fetch NEVER auto-disables sandbox
            calls.clear()
            with self.assertRaisesRegex(RuntimeError, "no userns"):
                asyncio.run(web_chromium._launch_chromium(fake_pw, "fetch", proxy_config=None))
            self.assertEqual([c["chromium_sandbox"] for c in calls], [True])


class TestCookiesLoginEventsAndRenderScale(unittest.TestCase):
    def test_match_cookies_root_precedence_expiry_and_deleted(self):
        now = 1_700_000_000.0
        cookies = [
            {"name": "z_c0", "value": "sub_val", "domain": ".www.zhihu.com", "expires": -1},
            {"name": "z_c0", "value": "root_val", "domain": ".zhihu.com", "expires": now + 3600},
            {"name": "d_c0", "value": "expired_val", "domain": ".zhihu.com", "expires": now - 10},
            {"name": "d_c0", "value": "deleted", "domain": ".zhihu.com", "expires": -1},
            {"name": "d_c0", "value": "valid_dc0", "domain": "zhihu.com", "expires": None},
            {"name": "evil", "value": "x", "domain": ".evilzhihu.com", "expires": -1},
            {"name": "bad_crlf", "value": "a\r\nb", "domain": ".zhihu.com", "expires": -1},
        ]
        matched = web_chromium._match_cookies(
            cookies,
            domain="zhihu.com",
            allow_names=("z_c0", "d_c0", "evil", "bad_crlf"),
            required_names=("z_c0", "d_c0"),
            now=now,
        )
        self.assertEqual(matched, {"z_c0": "root_val", "d_c0": "valid_dc0"})

        # Missing required cookie -> None
        self.assertIsNone(web_chromium._match_cookies(
            cookies,
            domain="zhihu.com",
            allow_names=("z_c0", "d_c0", "missing"),
            required_names=("z_c0", "missing"),
            now=now,
        ))

        # Epoch 0 is expired
        self.assertIsNone(web_chromium._match_cookies(
            [{"name": "z_c0", "value": "v", "domain": ".zhihu.com", "expires": 0}],
            domain="zhihu.com",
            allow_names=("z_c0",),
            required_names=("z_c0",),
            now=now,
        ))

    def test_parse_cookie_header(self):
        parsed = web_chromium._parse_cookie_header(
            "sessionid=abc123; ttwid=t1; bad=\r\n1; empty=; noequals", "douyin.com",
        )
        self.assertEqual(parsed, [
            {"name": "sessionid", "value": "abc123", "domain": ".douyin.com", "path": "/", "secure": True},
            {"name": "ttwid", "value": "t1", "domain": ".douyin.com", "path": "/", "secure": True},
        ])

    def test_sanitize_login_event(self):
        # Mouse clamping & button allowlist
        self.assertEqual(
            web_chromium._sanitize_login_event('{"type":"mousedown","x":-50,"y":9999,"button":"left"}', 920, 680),
            {"type": "mousedown", "x": 0.0, "y": 680.0, "button": "left"},
        )
        self.assertEqual(
            web_chromium._sanitize_login_event({"type": "mouseup", "x": 100, "y": 200, "button": "right"}, 920, 680),
            {"type": "mouseup", "x": 100.0, "y": 200.0, "button": "right"},
        )
        self.assertEqual(
            web_chromium._sanitize_login_event({"type": "mousemove", "x": 12.5, "y": 34.5}, 920, 680),
            {"type": "mousemove", "x": 12.5, "y": 34.5},
        )
        self.assertIsNone(web_chromium._sanitize_login_event({"type": "mousedown", "x": 1, "y": 1, "button": "middle"}, 920, 680))
        self.assertIsNone(web_chromium._sanitize_login_event({"type": "mousedown", "x": True, "y": 1}, 920, 680))
        self.assertIsNone(web_chromium._sanitize_login_event({"type": "mousedown", "x": float("nan"), "y": 1}, 920, 680))

        # Wheel clamping
        self.assertEqual(
            web_chromium._sanitize_login_event({"type": "wheel", "dx": -5000, "dy": 9000}, 920, 680),
            {"type": "wheel", "dx": -2000.0, "dy": 2000.0},
        )

        # Text control-char stripping & 128-char cap
        self.assertEqual(
            web_chromium._sanitize_login_event({"type": "type", "text": "ab\x00\r\n\x1bcd\x7f"}, 920, 680),
            {"type": "type", "text": "abcd"},
        )
        long_ev = web_chromium._sanitize_login_event({"type": "type", "text": "x" * 200}, 920, 680)
        self.assertEqual(len(long_ev["text"]), 128)
        self.assertIsNone(web_chromium._sanitize_login_event({"type": "type", "text": "\x00\n\r"}, 920, 680))

        # Key allowlist
        for k in ("Backspace", "Delete", "Enter", "Escape", "Tab", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"):
            self.assertEqual(web_chromium._sanitize_login_event({"type": "key", "key": k}, 920, 680), {"type": "key", "key": k})
        for bad_k in ("F12", "Control+l", "Meta+q", "a", ""):
            self.assertIsNone(web_chromium._sanitize_login_event({"type": "key", "key": bad_k}, 920, 680))

        # reload / home / invalid
        self.assertEqual(web_chromium._sanitize_login_event({"type": "reload"}, 920, 680), {"type": "reload"})
        self.assertEqual(web_chromium._sanitize_login_event({"type": "home"}, 920, 680), {"type": "home"})
        self.assertIsNone(web_chromium._sanitize_login_event({"type": "eval", "code": "1+1"}, 920, 680))
        self.assertIsNone(web_chromium._sanitize_login_event("{not json", 920, 680))
        self.assertIsNone(web_chromium._sanitize_login_event("x" * 5000, 920, 680))

    def test_compute_render_scale_caps_height_and_pixel_area(self):
        sc, pw, ph = web_chromium._compute_render_scale(440.0, 1000.0, 2.0)
        self.assertEqual((sc, pw, ph), (2.0, 880, 2000))

        # Ultra-tall doc capped at physical height <= 16000
        sc2, pw2, ph2 = web_chromium._compute_render_scale(440.0, 12000.0, 2.0)
        self.assertGreaterEqual(sc2, 1.0)
        self.assertAlmostEqual(sc2, pw2 / 440.0, places=6)
        self.assertLessEqual(ph2, 16050)

        # Wide + tall doc capped by 15_000_000 pixel area
        sc3, pw3, ph3 = web_chromium._compute_render_scale(1400.0, 6000.0, 2.0)
        self.assertGreaterEqual(sc3, 1.0)
        self.assertLessEqual(pw3 * ph3, 15_200_000)

        # _plan_render_capture caps physical height <= 16000px and marks clipped=True
        sc_ok, lh_ok, pw_ok, ph_ok, cl_ok = web_chromium._plan_render_capture(440.0, 12000.0, 2.0, 18000.0)
        self.assertFalse(cl_ok)
        self.assertEqual(lh_ok, 12000)
        self.assertLessEqual(ph_ok, 16000)
        self.assertAlmostEqual(sc_ok, pw_ok / 440.0, places=6)

        sc_tall, lh_tall, pw_tall, ph_tall, cl_tall = web_chromium._plan_render_capture(440.0, 20000.0, 2.0, 24000.0)
        self.assertTrue(cl_tall)
        self.assertEqual((sc_tall, lh_tall, pw_tall, ph_tall), (1.0, 16000, 440, 16000))

        sc_1x, lh_1x, pw_1x, ph_1x, cl_1x = web_chromium._plan_render_capture(440.0, 17500.0, 1.0, 18000.0)
        self.assertTrue(cl_1x)
        self.assertLessEqual(ph_1x, 16000)
        self.assertEqual((sc_1x, lh_1x, pw_1x, ph_1x), (1.0, 16000, 440, 16000))

    def test_run_login_eof_watch_stdin_media_block_and_sandbox_field(self):
        route_handlers: list = []
        cdp_handlers: dict = {}
        ack_count = {"n": 0}
        cookie_state = {"list": []}

        class _FakeCDP:
            async def send(self, method: str, params: dict | None = None):
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "M1"}}}
                if method == "Page.screencastFrameAck":
                    ack_count["n"] += 1
                return {}

            def on(self, event: str, cb):
                cdp_handlers[event] = cb

        class _FakePage:
            url = "https://example.invalid/login"
            main_frame = object()

            async def route(self, pattern: str, cb):
                route_handlers.append((pattern, cb))

            def on(self, _ev: str, _cb):
                pass

            async def goto(self, *_a, **_kw):
                pass

            async def screenshot(self, **_kw):
                return b"\xff\xd8\xff"

        class _FakeContext:
            async def new_page(self):
                return _FakePage()

            async def new_cdp_session(self, _pg):
                return _FakeCDP()

            async def cookies(self):
                return list(cookie_state["list"])

            async def close(self):
                pass

        class _FakeBrowser:
            version = "136.0.7103.25"

            async def new_context(self, **_kw):
                return _FakeContext()

            async def close(self):
                pass

        class _FakePW:
            class _Chromium:
                async def launch(self, **_kw):
                    return _FakeBrowser()

            chromium = _Chromium()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        fake_pw_mod = types.ModuleType("playwright")
        fake_async_mod = types.ModuleType("playwright.async_api")
        fake_async_mod.async_playwright = lambda: _FakePW()
        fake_pw_mod.async_api = fake_async_mod

        def _fake_stdin_eof(_loop, queue):
            _loop.call_soon(queue.put_nowait, None)

        # 1) watch_stdin=False: stdin EOF must NOT cancel login; media route aborts media; ready has sandbox
        emitted: list[dict] = []
        cookie_state["list"] = []
        route_handlers.clear()
        cdp_handlers.clear()
        ack_count["n"] = 0

        async def _run_no_watch():
            args = web_chromium._build_parser().parse_args([
                "login", "--url", "https://example.invalid/login",
                "--domain", "example.invalid", "--cookies", "sid", "--require", "sid",
                "--timeout", "30",
            ])

            async def _deliver_cookie_later():
                await asyncio.sleep(0.08)
                # Still alive after stdin EOF (no `done` event emitted)!
                self.assertGreaterEqual(len(emitted), 1)
                self.assertEqual(emitted[0]["type"], "ready")
                self.assertIs(emitted[0]["sandbox"], True)
                self.assertFalse(any(e.get("type") == "done" for e in emitted), emitted)
                for i in range(15):
                    cdp_handlers["Page.screencastFrame"]({"sessionId": i, "data": "AA=="})
                await asyncio.sleep(0.05)
                self.assertEqual(ack_count["n"], 15)

                # Verify media route aborts resource_type == "media" and continues others
                _, r_cb = route_handlers[-1]
                aborted, continued = [], []

                class _FakeRoute:
                    def __init__(self, rtype: str):
                        self.request = types.SimpleNamespace(resource_type=rtype)

                    async def abort(self, reason):
                        aborted.append(reason)

                    async def continue_(self):
                        continued.append(True)

                await r_cb(_FakeRoute("media"))
                await r_cb(_FakeRoute("document"))
                self.assertEqual(aborted, ["blockedbyclient"])
                self.assertEqual(continued, [True])

                cookie_state["list"] = [{"name": "sid", "value": "ok_tok", "domain": ".example.invalid", "expires": -1}]

            driver = asyncio.create_task(_deliver_cookie_later())
            try:
                rc = await web_chromium._run_login(args)
                return rc
            finally:
                await driver

        with patch.dict(sys.modules, {"playwright": fake_pw_mod, "playwright.async_api": fake_async_mod}), \
             patch.object(os, "geteuid", return_value=1000), \
             patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": ""}, clear=False), \
             patch.object(web_chromium, "_LOGIN_POLL_INTERVAL", 0.02), \
             patch.object(web_chromium, "_LOGIN_CAPTURE_DEBOUNCE", 0.02), \
             patch.object(web_chromium, "_start_stdin_line_reader", side_effect=_fake_stdin_eof), \
             patch.object(web_chromium, "_emit_json", side_effect=emitted.append):
            rc = asyncio.run(_run_no_watch())
        self.assertEqual(rc, 0)
        self.assertEqual(emitted[-1]["type"], "done")
        self.assertEqual(emitted[-1]["status"], "ok")
        self.assertEqual(emitted[-1]["cookies"], {"sid": "ok_tok"})

        # 2) watch_stdin=True: stdin EOF cancels login cleanly
        emitted2: list[dict] = []
        cookie_state["list"] = []
        with patch.dict(sys.modules, {"playwright": fake_pw_mod, "playwright.async_api": fake_async_mod}), \
             patch.object(os, "geteuid", return_value=1000), \
             patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": "1"}, clear=False), \
             patch.object(web_chromium, "_start_stdin_line_reader", side_effect=_fake_stdin_eof), \
             patch.object(web_chromium, "_emit_json", side_effect=emitted2.append):
            args_watch = web_chromium._build_parser().parse_args([
                "login", "--url", "https://example.invalid/login",
                "--domain", "example.invalid", "--cookies", "sid", "--require", "sid",
                "--timeout", "30", "--watch-stdin",
            ])
            rc2 = asyncio.run(web_chromium._run_login(args_watch))
        self.assertEqual(rc2, 0)
        self.assertIs(emitted2[0]["sandbox"], False)
        self.assertIn("WXBOT_CHROMIUM_NO_SANDBOX=1", emitted2[0]["sandbox_warning"])
        self.assertEqual(emitted2[-1], {"type": "done", "status": "canceled"})

    def test_loopback_proxy_stop_does_not_wait_for_silent_upstream_or_dns(self):
        async def _run() -> list[float]:
            release = threading.Event()

            async def _never_connects(_ip, _port):
                await asyncio.sleep(60)

            def _stuck_dns(host, port, type=0):
                if host.startswith("dns."):
                    release.wait(20)
                return [(0, 0, 0, "", ("8.8.8.8", port))]

            took = []
            try:
                for host in ("tcp.example", "dns.example"):
                    proxy = web_chromium._LoopbackProxy(mode="fetch", resolver=_stuck_dns, connector=_never_connects)
                    await proxy.start()
                    _, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
                    try:
                        writer.write(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
                        await writer.drain()
                        await asyncio.sleep(0.1)
                        t0 = time.monotonic()
                        await proxy.stop()
                        took.append(time.monotonic() - t0)
                    finally:
                        await _close(writer)
                # asyncio.run() joins the loop's default pool: a lookup stuck there would hold up the exit
                self.assertIsNone(getattr(asyncio.get_running_loop(), "_default_executor", None))
            finally:
                release.set()
            return took

        for sec in asyncio.run(_run()):
            self.assertLess(sec, 1.0)

    def test_loopback_proxy_stop_ends_open_tunnels_and_unread_peers(self):
        async def _run() -> None:
            ended = asyncio.Event()

            async def _upstream(_reader, up):
                try:
                    while True:  # more than the client, which reads nothing, will ever take
                        up.write(b"x" * 65536)
                        await up.drain()
                except OSError:
                    pass
                finally:
                    up.close()
                    ended.set()

            server = await asyncio.start_server(_upstream, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            proxy = web_chromium._LoopbackProxy(
                mode="fetch",
                resolver=lambda _h, p, type=0: [(0, 0, 0, "", ("8.8.8.8", p))],
                connector=lambda _ip, _p: asyncio.open_connection("127.0.0.1", port),
            )
            await proxy.start()
            _, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            try:
                writer.write(b"CONNECT tunnel.example:443 HTTP/1.1\r\n\r\n")
                await writer.drain()
                pipes = lambda: [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_pipe"]
                await asyncio.sleep(0.3)
                self.assertEqual(len(pipes()), 2)
                t0 = time.monotonic()
                await proxy.stop()
                self.assertLess(time.monotonic() - t0, web_chromium._PROXY_STOP_TIMEOUT)
                self.assertEqual(pipes(), [])
            finally:
                await _close(writer)
                server.close()
            await asyncio.wait_for(ended.wait(), 5)

        asyncio.run(_run())

    def test_exit_is_clean_while_the_parent_keeps_stdin_open(self):
        code = (
            "import asyncio, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import web_chromium as w\n"
            "async def go():\n"
            "    w._start_stdin_eof_watcher(asyncio.get_running_loop(), lambda: None)\n"
            "    await asyncio.sleep(0.2)\n"
            "    w._emit_json({'status': 'ok'})\n"
            "    return 3\n"
            "w.main = lambda: asyncio.run(go())\n"
            "w._run_and_exit()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, os.path.dirname(os.path.abspath(web_chromium.__file__))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            out, rc = proc.stdout.read(), proc.wait(timeout=20)
            err = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
        self.assertEqual((rc, json.loads(out), err), (3, {"status": "ok"}, ""))

    def test_login_slow_reload_keeps_input_alive_and_blank_popup_is_followed(self):
        clicks: list[tuple] = []
        gotos: list[str] = []
        page_handlers: dict = {}
        emitted: list[dict] = []
        reload_state = {"started": False, "cancelled": False}
        first_load = {"cancelled": False}
        queue_box: dict = {}
        url = "https://example.invalid/login"

        class _Mouse:
            async def move(self, x, y):
                pass

            async def down(self, button="left"):
                clicks.append(("down", button))

            async def up(self, button="left"):
                clicks.append(("up", button))

        class _Page:
            main_frame = object()
            mouse = _Mouse()

            def __init__(self):
                self.url = url

            async def route(self, *_a):
                pass

            def on(self, ev, cb):
                page_handlers[ev] = cb

            async def goto(self, u, **_kw):
                gotos.append(u)
                if len(gotos) == 1:  # the first load hangs until something replaces it
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        first_load["cancelled"] = True
                        raise

            async def reload(self, **_kw):
                reload_state["started"] = True
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    reload_state["cancelled"] = True
                    raise

            async def screenshot(self, **_kw):
                return b"\xff\xd8\xff"

        class _Popup:
            """Opened as about:blank; gets its address (or never does) later."""

            def __init__(self, later: str):
                self.url, self.later, self.closed = "about:blank", later, False

            async def wait_for_url(self, matches, *, wait_until, timeout):
                await asyncio.sleep(0.02)
                if not self.later:
                    raise TimeoutError("popup stayed blank")
                assert matches(self.later) and not matches("about:blank")
                self.url = self.later

            async def close(self):
                self.closed = True

        class _CDP:
            async def send(self, method, _params=None):
                return {"frameTree": {"frame": {"id": "M1"}}} if method == "Page.getFrameTree" else {}

            def on(self, *_a):
                pass

        class _Context:
            async def new_page(self):
                return _Page()

            async def new_cdp_session(self, _pg):
                return _CDP()

            async def cookies(self):
                return []

            async def close(self):
                pass

        class _Browser:
            version = "136.0.7103.25"

            async def new_context(self, **_kw):
                return _Context()

            async def close(self):
                pass

        class _PW:
            async def __aenter__(self):
                async def launch(**_kw):
                    return _Browser()
                return types.SimpleNamespace(chromium=types.SimpleNamespace(launch=launch))

            async def __aexit__(self, *_exc):
                return False

        async def _until(cond):
            for _ in range(200):
                if cond():
                    return
                await asyncio.sleep(0.01)
            self.fail("condition not met in time")

        async def _run():
            args = web_chromium._build_parser().parse_args([
                "login", "--url", url, "--domain", "example.invalid", "--cookies", "sid", "--require", "sid",
                "--timeout", "30", "--watch-stdin",
            ])
            task = asyncio.create_task(web_chromium._run_login(args))
            await _until(lambda: "q" in queue_box and gotos == [url])
            send = lambda **ev: queue_box["q"].put_nowait(json.dumps(ev))

            send(type="reload")
            send(type="mousedown", x=1, y=1)
            send(type="mouseup", x=1, y=1)
            await _until(lambda: clicks == [("down", "left"), ("up", "left")])
            await _until(lambda: reload_state["started"])
            self.assertTrue(first_load["cancelled"])
            send(type="home")  # replaces the reload that never finished
            await _until(lambda: gotos == [url, url])
            self.assertTrue(reload_state["cancelled"])

            sso, blank = _Popup("https://sso.example.invalid/go"), _Popup("")
            page_handlers["popup"](sso)
            await _until(lambda: sso.closed)
            await _until(lambda: gotos[2:] == ["https://sso.example.invalid/go"])
            page_handlers["popup"](blank)
            await _until(lambda: blank.closed)
            self.assertEqual(len(gotos), 3)

            queue_box["q"].put_nowait(None)
            return await asyncio.wait_for(task, 5)

        fake_async = types.ModuleType("playwright.async_api")
        fake_async.async_playwright = lambda: _PW()
        fake_pw = types.ModuleType("playwright")
        fake_pw.async_api = fake_async
        with patch.dict(sys.modules, {"playwright": fake_pw, "playwright.async_api": fake_async}), \
             patch.object(os, "geteuid", return_value=1000), \
             patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": ""}, clear=False), \
             patch.object(web_chromium, "_start_stdin_line_reader",
                          side_effect=lambda _loop, q: queue_box.update(q=q)), \
             patch.object(web_chromium, "_emit_json", side_effect=emitted.append):
            self.assertEqual(asyncio.run(_run()), 0)
        self.assertEqual(emitted[-1], {"type": "done", "status": "canceled"})

    def test_run_fetch_timeout_includes_launch_time_and_emits_sandbox(self):
        class _FakeCDP:
            async def send(self, method: str, _params: dict | None = None):
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "M1"}}}
                return {}

            def on(self, _ev: str, _cb):
                pass

        class _FakePage:
            url = "https://www.douyin.com/video/1"
            main_frame = object()

            async def route(self, _p: str, _cb):
                pass

            def on(self, _ev: str, _cb):
                pass

            async def goto(self, *_a, **_kw):
                await asyncio.sleep(5.0)

            async def evaluate(self, _js: str):
                return {"href": self.url, "render_data": "", "text": "diag"}

        class _FakeContext:
            async def new_page(self):
                return _FakePage()

            async def new_cdp_session(self, _pg):
                return _FakeCDP()

            async def close(self):
                pass

        class _FakeBrowser:
            version = "136.0.7103.25"

            async def new_context(self, **_kw):
                return _FakeContext()

            async def close(self):
                pass

        launched = {"ok": False}

        class _SlowPW:
            class _Chromium:
                async def launch(self, **_kw):
                    await asyncio.sleep(0.35)
                    launched["ok"] = True
                    return _FakeBrowser()

            chromium = _Chromium()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        fake_pw_mod = types.ModuleType("playwright")
        fake_async_mod = types.ModuleType("playwright.async_api")
        fake_async_mod.async_playwright = lambda: _SlowPW()
        fake_pw_mod.async_api = fake_async_mod

        emitted: list[dict] = []
        armed_delays: list[float] = []

        async def _run():
            loop = asyncio.get_running_loop()
            orig_call_later = loop.call_later

            def _spy_call_later(delay, cb, *a, **kw):
                if launched["ok"] and 0.5 <= delay <= 2.0:
                    armed_delays.append(delay)
                    # Speed up firing once we've recorded the real computed remaining delay
                    return orig_call_later(0.05, cb, *a, **kw)
                return orig_call_later(delay, cb, *a, **kw)

            args = web_chromium._build_parser().parse_args([
                "fetch", "--url", "https://www.douyin.com/video/1",
                "--allow-hosts", "douyin.com", "--render-data", "--timeout", "2.0",
            ])
            with patch.object(loop, "call_later", side_effect=_spy_call_later):
                return await web_chromium._run_fetch(args)

        with patch.dict(sys.modules, {"playwright": fake_pw_mod, "playwright.async_api": fake_async_mod}), \
             patch.object(os, "geteuid", return_value=1000), \
             patch.dict(os.environ, {"WXBOT_CHROMIUM_NO_SANDBOX": "1"}, clear=False), \
             patch.object(web_chromium, "_emit_json", side_effect=emitted.append):
            rc = asyncio.run(_run())
        self.assertEqual(rc, 0)
        # Launch took ~0.35s out of 2.0s budget, so armed timeout must be strictly < 1.85s
        self.assertEqual(len(armed_delays), 1)
        self.assertLess(armed_delays[0], 1.85)
        self.assertGreaterEqual(armed_delays[0], 0.5)
        self.assertEqual(emitted[-1]["status"], "timeout")
        self.assertIs(emitted[-1]["sandbox"], False)
        self.assertIn("WXBOT_CHROMIUM_NO_SANDBOX=1", emitted[-1]["sandbox_warning"])


class TestLinuxDispatchWebrenderAndWebfetch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        webrender._chromium_ok = False
        webfetch._chromium_ok = False
        self.addCleanup(self._reset_cache)

    def _reset_cache(self):
        webrender._chromium_ok = False
        webfetch._chromium_ok = False

    def test_webrender_linux_dispatch_and_missing_playwright(self):
        with patch.object(sys, "platform", "linux"), \
             patch.object(webrender.importlib.util, "find_spec", return_value=None), \
             self.assertRaisesRegex(webrender.RenderError, "playwright"):
            webrender.ensure_chromium()

        seen = []

        def fake_run_helper(cmd, **kw):
            seen.append((list(cmd), kw))
            if "--output" in cmd:
                out_path = cmd[cmd.index("--output") + 1]
                with open(out_path, "wb") as f:
                    f.write(_VALID_PNG)
                return native_helper.HelperResult(
                    '{"status":"ok","width":880,"height":1200,"logical_width":440,"logical_height":600,"tiles":1}\n',
                    0,
                )
            return native_helper.HelperResult(
                '{"status":"ok","logical_width":440,"logical_height":600,"units":[0.0,120.5]}\n',
                0,
            )

        with patch.object(sys, "platform", "linux"), \
             patch.object(webrender.importlib.util, "find_spec", return_value=object()), \
             patch.object(native_helper, "run_helper", side_effect=fake_run_helper):
            img = webrender.render_html("<div id='report-root'>hi</div>", title="测试", width=440, scale=2.0)
            h, tops = webrender.measure_html("<div id='report-root'><p data-u>a</p></div>", width=440)

        self.assertEqual((img.width, img.height, img.logical_width, img.logical_height), (880, 1200, 440, 600))
        self.assertEqual((h, tops), (600, [0.0, 120.5]))

        cmd0, kw0 = seen[0]
        self.assertEqual(cmd0[0], sys.executable)
        self.assertTrue(cmd0[1].endswith("web_chromium.py"))
        self.assertEqual(cmd0[2], "render")
        self.assertTrue(kw0["browser_mode"])
        self.assertEqual(kw0["slot_kind"], "worker")

    def test_webfetch_linux_dispatch_passes_cookies_via_stdin_never_env_or_argv(self):
        with patch.object(sys, "platform", "linux"), \
             patch.object(webfetch.importlib.util, "find_spec", return_value=None), \
             self.assertRaisesRegex(RuntimeError, "playwright"):
            webfetch.ensure_chromium()

        seen = []

        def fake_run_helper(cmd, **kw):
            seen.append((list(cmd), kw))
            return native_helper.HelperResult(
                '{"status":"ok","url":"https://www.douyin.com/aweme/","http_status":200,"body":"{\\"ok\\":1}"}\n',
                0,
            )

        with patch.object(sys, "platform", "linux"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(net, "public_host", return_value="www.douyin.com"), \
             patch.object(webfetch.importlib.util, "find_spec", return_value=object()), \
             patch.object(native_helper, "run_helper", side_effect=fake_run_helper):
            res = webfetch.fetch_api_json(
                "https://www.douyin.com/video/1",
                api_match="/aweme/",
                allow_hosts=("douyin.com",),
                body_match="ok",
                cookie_header="sessionid=secret_linux_sid; ttwid=t1",
                cookie_domain="douyin.com",
            )

        self.assertEqual(res["status"], "ok")
        cmd, kw = seen[0]
        self.assertEqual(cmd[0], sys.executable)
        self.assertTrue(cmd[1].endswith("web_chromium.py"))
        self.assertEqual(cmd[2], "fetch")
        self.assertIn("--cookies-stdin", cmd)
        self.assertNotIn("secret_linux_sid", " ".join(cmd))
        self.assertIsNone(kw["env"])
        self.assertTrue(kw["browser_mode"])
        self.assertEqual(kw["slot_kind"], "worker")
        self.assertEqual(
            json.loads(kw["stdin_data"]),
            {"cookies": "sessionid=secret_linux_sid; ttwid=t1", "domain": "douyin.com"},
        )

    def test_sandbox_false_logs_warning_in_webrender_and_webfetch(self):
        logs: list[str] = []

        def fake_render_helper(cmd, **kw):
            if "--output" in cmd:
                out_path = cmd[cmd.index("--output") + 1]
                with open(out_path, "wb") as f:
                    f.write(_VALID_PNG)
            return native_helper.HelperResult(
                '{"status":"ok","width":880,"height":1200,"logical_width":440,"logical_height":600,'
                '"sandbox":false,"sandbox_warning":"render fallback no-sandbox"}\n',
                0,
            )

        with patch.object(sys, "platform", "linux"), \
             patch.object(webrender.importlib.util, "find_spec", return_value=object()), \
             patch.object(native_helper, "run_helper", side_effect=fake_render_helper), \
             patch.object(webrender, "log", side_effect=logs.append):
            webrender.render_html("<div id='report-root'>hi</div>", width=440)
        self.assertEqual(len(logs), 1)
        self.assertIn("render fallback no-sandbox", logs[0])

        # sandbox=True must not log a warning
        logs.clear()

        def fake_render_sb_ok(cmd, **kw):
            if "--output" in cmd:
                out_path = cmd[cmd.index("--output") + 1]
                with open(out_path, "wb") as f:
                    f.write(_VALID_PNG)
            return native_helper.HelperResult(
                '{"status":"ok","width":880,"height":1200,"logical_width":440,"logical_height":600,"sandbox":true}\n',
                0,
            )

        with patch.object(sys, "platform", "linux"), \
             patch.object(webrender.importlib.util, "find_spec", return_value=object()), \
             patch.object(native_helper, "run_helper", side_effect=fake_render_sb_ok), \
             patch.object(webrender, "log", side_effect=logs.append):
            webrender.render_html("<div id='report-root'>hi</div>", width=440)
        self.assertEqual(logs, [])

        # webfetch logs warning when sandbox=False
        fetch_logs: list[str] = []
        with patch.object(sys, "platform", "linux"), \
             patch.object(net, "public_host", return_value="www.douyin.com"), \
             patch.object(webfetch.importlib.util, "find_spec", return_value=object()), \
             patch.object(
                 native_helper,
                 "run_helper",
                 return_value=native_helper.HelperResult(
                     '{"status":"ok","href":"https://www.douyin.com/video/1","render_data":"{}", '
                     '"sandbox":false,"sandbox_warning":"WXBOT_CHROMIUM_NO_SANDBOX=1"}\n',
                     0,
                 ),
             ), \
             patch.object(webfetch, "log", side_effect=fetch_logs.append):
            webfetch.fetch_render_data("https://www.douyin.com/video/1", allow_hosts=("douyin.com",))
        self.assertEqual(len(fetch_logs), 1)
        self.assertIn("WXBOT_CHROMIUM_NO_SANDBOX=1", fetch_logs[0])


@unittest.skipUnless(sys.platform == "linux" and _has_playwright(), "requires Linux + Playwright Chromium")
class TestLiveLinuxChromium(unittest.TestCase):
    def test_live_render_measure_and_png_with_csp_no_script(self):
        html = (
            "<!doctype html><html><body style='margin:0'>"
            "<div id='report-root' style='width:440px;padding:20px;box-sizing:border-box;background:#fff'>"
            "<h1 data-u id='t'>Linux Chromium 渲染测试</h1>"
            "<p data-u>中文排版与离线渲染校验。</p>"
            "<script>document.getElementById('t').style.height='5000px';</script>"
            "</div></body></html>"
        )
        h, tops = webrender.measure_html(html, width=440, timeout=30.0)
        self.assertGreater(h, 40)
        self.assertLess(h, 1000)  # script-src 'none' prevented the 5000px mutation!
        self.assertEqual(len(tops), 2)

        img = webrender.render_html(html, title="live", width=440, scale=2.0, timeout=30.0)
        self.assertTrue(img.png.startswith(webrender.PNG_MAGIC))
        self.assertEqual(img.width, 880)
        self.assertGreater(img.height, 80)
        self.assertLess(img.height, 2000)

    def test_live_cli_arg_validation_and_login_eof_cancel(self):
        helper = os.path.abspath(web_chromium.__file__)
        bad = subprocess.run(
            [sys.executable, helper, "fetch"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stdout.strip())["status"], "error")

        # Login with closed stdin uses offline-safe .invalid URL and exits cleanly on EOF
        proc = subprocess.Popen(
            [
                sys.executable,
                helper,
                "login",
                "--url", "https://example.invalid/",
                "--domain", "example.invalid",
                "--cookies", "sid",
                "--require", "sid",
                "--timeout", "30",
                "--watch-stdin",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            proc.stdin.close()
            proc.stdin = None  # communicate() would flush the closed pipe
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
        lines = [json.loads(ln) for ln in out.splitlines() if ln.strip().startswith("{")]
        self.assertTrue(any(obj.get("type") == "done" and obj.get("status") == "canceled" for obj in lines), lines)

    def test_live_tall_render_capped_at_16000_with_clipped_true(self):
        helper = os.path.abspath(web_chromium.__file__)
        html = (
            "<!doctype html><html><body style='margin:0'>"
            "<div id='report-root' style='width:440px;height:20000px;background:#fff'>tall</div>"
            "</body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            in_html = os.path.join(td, "tall.html")
            out_png = os.path.join(td, "tall.png")
            with open(in_html, "w", encoding="utf-8") as f:
                f.write(html)
            res = subprocess.run(
                [
                    sys.executable, helper, "render",
                    "--input", in_html,
                    "--output", out_png,
                    "--width", "440",
                    "--scale", "2",
                    "--max-height", "24000",
                    "--timeout", "30",
                ],
                capture_output=True,
                text=True,
                timeout=40,
            )
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            payload = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(payload["status"], "ok")
            self.assertIs(payload.get("clipped"), True)
            self.assertIsInstance(payload.get("sandbox"), bool)
            self.assertLessEqual(payload["height"], 16000)
            self.assertLessEqual(payload["logical_height"], 16000)
            with open(out_png, "rb") as f:
                head = f.read(24)
            self.assertTrue(head.startswith(webrender.PNG_MAGIC))
            png_w, png_h = struct.unpack(">II", head[16:24])
            self.assertGreater(png_w, 0)
            self.assertLessEqual(png_h, 16000)

    def test_live_fetch_main_frame_302_redirect_to_disallowed_host_blocked(self):
        import datetime

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from playwright.async_api import async_playwright

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "allowed.invalid")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("allowed.invalid")]), critical=False)
            .sign(key, hashes.SHA256())
        )

        with tempfile.TemporaryDirectory() as td:
            cert_path = os.path.join(td, "cert.pem")
            key_path = os.path.join(td, "key.pem")
            with open(cert_path, "wb") as f:
                f.write(cert.public_bytes(serialization.Encoding.PEM))
            with open(key_path, "wb") as f:
                f.write(key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                ))

            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(cert_path, key_path)

            async def _scenario() -> None:
                proxied_connects: list[tuple[str, int]] = []

                async def _handle_tls(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                    try:
                        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
                        req_line = raw.split(b"\r\n", 1)[0].decode("latin-1")
                        req_path = req_line.split(" ")[1] if len(req_line.split(" ")) >= 2 else "/"
                        if req_path == "/start":
                            resp = (
                                b"HTTP/1.1 302 Found\r\n"
                                b"Location: https://evil.invalid/phish\r\n"
                                b"Content-Length: 0\r\n"
                                b"Connection: close\r\n\r\n"
                            )
                        else:
                            body = b"<h1>allowed</h1>"
                            resp = (
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: text/html; charset=utf-8\r\n"
                                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                                b"Connection: close\r\n\r\n" + body
                            )
                        writer.write(resp)
                        await writer.drain()
                    except Exception:
                        pass
                    finally:
                        writer.close()
                        await writer.wait_closed()

                tls_server = await asyncio.start_server(_handle_tls, host="127.0.0.1", port=0, ssl=ssl_ctx)
                tls_port = int(tls_server.sockets[0].getsockname()[1])

                def _resolver(host: str, port: int, **kw):
                    if host == "allowed.invalid":
                        return [_fake_addrinfo("93.184.216.34", port)]
                    if host == "evil.invalid":
                        return [_fake_addrinfo("93.184.216.35", port)]
                    raise OSError(f"unexpected host {host}")

                async def _connector(ip_str: str, port: int):
                    proxied_connects.append((ip_str, port))
                    if ip_str == "93.184.216.34" and port == 443:
                        return await asyncio.open_connection("127.0.0.1", tls_port)
                    raise OSError(f"blocked target {ip_str}:{port}")

                proxy = web_chromium._LoopbackProxy(mode="fetch", resolver=_resolver, connector=_connector)
                await proxy.start()
                browser = None
                try:
                    async with async_playwright() as pw:
                        browser, _, _ = await web_chromium._launch_chromium(
                            pw, "fetch", proxy_config=proxy.playwright_config(),
                        )
                        ctx = await browser.new_context(ignore_https_errors=True)
                        try:
                            page = await ctx.new_page()
                            await web_chromium._attach_document_guard(
                                ctx, page, mode="fetch", allow_hosts=("allowed.invalid",),
                            )

                            async def _route_media(route) -> None:
                                if route.request.resource_type == "media":
                                    await route.abort("blockedbyclient")
                                else:
                                    await route.continue_()

                            await page.route("**/*", _route_media)

                            # Allowed origin loads cleanly through proxy + CDP guard + page.route
                            await page.goto("https://allowed.invalid/ok", wait_until="domcontentloaded", timeout=15000)
                            self.assertIn("allowed", await page.content())

                            # Main-frame 302 redirect to off-allowlist host MUST be blocked by CDP Document guard
                            with self.assertRaises(Exception) as exc_ctx:
                                await page.goto(
                                    "https://allowed.invalid/start", wait_until="domcontentloaded", timeout=15000,
                                )
                            self.assertIn("ERR_BLOCKED_BY_CLIENT", str(exc_ctx.exception))
                            self.assertNotIn(("93.184.216.35", 443), proxied_connects)
                        finally:
                            await ctx.close()
                finally:
                    if browser is not None:
                        await browser.close()
                    await proxy.stop()
                    tls_server.close()
                    await tls_server.wait_closed()

            asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
