#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["cryptography", "zstandard", "httpx", "lunar_python", "cronsim", "feedparser", "PyJWT", "tomlkit", "holidays", "segno"]
# ///
"""The local management panel server:

  http://127.0.0.1:8766/agent    the bot's management panel: chats, memory, reminders, plugins, settings, usage

  uv run panel/server.py serve [--port 8766]
  scripts/install.sh panel       keep it running in the background under launchd

Everything stays on this machine; the server only listens on 127.0.0.1.
"""
import argparse
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai import usage  # noqa: E402
from panel import agent_panel, chat_view  # noqa: E402
from wxbot import bootstrap, housekeeping  # noqa: E402
from wxbot.core.config import load_config  # noqa: E402
from wxbot.core.paths import DATA  # noqa: E402

PORT = 8766
UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
# the page's scripts in load order (as index.html lists them); they share globals, and main.js comes last
SCRIPTS = tuple(re.findall(r'<script src="/static/([^"]+)"></script>', Path(UI, "index.html").read_text("utf-8")))
STATIC = {"style.css": "text/css; charset=utf-8", **{n: "text/javascript; charset=utf-8" for n in SCRIPTS}}
MEDIA_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
               "webp": "image/webp", "mp4": "video/mp4", "wav": "audio/wav"}


def ui_js() -> str:
    """The page's JavaScript as one text, without main.js's start-up code (the tests run it under node)."""
    return "\n".join(Path(UI, n).read_text("utf-8") for n in SCRIPTS[:-1])


class Handler(BaseHTTPRequestHandler):
    """Listens on 127.0.0.1 only and refuses requests another website makes the browser send."""

    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype: str, headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _answer(self, fn):
        """An API answer: `fn()`'s result, a ValueError as a 400 the page shows, anything else as a 502."""
        try:
            self._json(fn())
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            self._json({"error": f"{type(e).__name__}: {e}"}, 502)

    def _hostname(self) -> str:
        return self.headers.get("Host", "").rsplit(":", 1)[0]

    def _foreign(self) -> bool:
        """A request some other website made the browser send. DNS rebinding carries the attacker's host name;
        a cross-site POST can only be application/json after a CORS preflight, which we never answer."""
        if self._hostname() not in ("127.0.0.1", "localhost"):
            return True
        return self.command == "POST" and self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"

    def _read_json(self) -> dict | None:
        """The POST body as a JSON object; None (after answering 400) when it is not one."""
        try:
            r = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if not isinstance(r, dict):
                raise ValueError("JSON object expected")
            return r
        except ValueError:  # also bad JSON and a bad Content-Length
            self._json({"error": "invalid json"}, 400)
            return None

    def _send_file(self, fpath: str | None, ctype: str | None):
        """A file with Range support (without it the browser can't seek audio or video); 404 without one. Sent in
        chunks: a video's first request is `bytes=0-`, the whole file. A player that seeks drops the connection
        mid-send, which is no error."""
        if not fpath or not os.path.isfile(fpath):
            return self._send(404, b"not found", "text/plain")
        size = os.path.getsize(fpath)
        a, b, code, extra = 0, size - 1, 200, {"Accept-Ranges": "bytes"}
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if m and (m[1] or m[2]):
            a, b = (int(m[1]), int(m[2] or size - 1)) if m[1] else (max(0, size - int(m[2])), size - 1)
            b = min(b, size - 1)
            if a > b or a >= size:
                return self._send(416, b"", ctype, {"Content-Range": f"bytes */{size}"})
            code, extra = 206, {**extra, "Content-Range": f"bytes {a}-{b}/{size}"}
        self.send_response(code)
        for k, v in {"Content-Type": ctype, **extra, "Content-Length": str(b - a + 1), "Cache-Control": "no-store"}.items():
            self.send_header(k, v)
        self.end_headers()
        try:
            with open(fpath, "rb") as f:
                f.seek(a)
                left = b - a + 1
                while left > 0 and (chunk := f.read(min(left, 1 << 16))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    @staticmethod
    def _get_api(q: dict) -> dict:
        """GET /api routes -> the answer's maker (run under _answer: a bad parameter is a 400, not a dropped
        connection)."""
        def usage_stats():
            chat = q.get("chat")  # none: every chat; __global__: background calls (chat "")
            return agent_panel.get_usage_stats(
                days=int(q.get("days", 14)), day=q.get("day", ""), kind=q.get("kind", ""),
                feature=q.get("feature", ""), model=q.get("model", ""), chat="" if chat == "__global__" else chat)

        def search():
            days = q.get("days", "").strip()
            return agent_panel.search_chat_memory(q.get("c", ""), query=q.get("q", ""), speaker=q.get("speaker", ""),
                                                  days_back=int(days) if days.isdigit() else None)

        return {
            "/api/chats": lambda: {"chats": chat_view.chats()},
            "/api/chat": lambda: chat_view.chat(q.get("c", "")),
            "/api/chat/stamp": lambda: {"stamp": chat_view.stamp()},
            "/api/agent/config": agent_panel.config_view,
            "/api/agent/plugins": lambda: {"plugins": agent_panel.list_plugins()},
            "/api/agent/skill": lambda: agent_panel.get_skill(q.get("name", "")),
            "/api/agent/skill/file": lambda: agent_panel.get_skill_file(q.get("name", ""), q.get("path", "")),
            "/api/agent/stickers": lambda: {"stickers": agent_panel.list_stickers()},
            "/api/agent/usage": usage_stats,
            "/api/agent/chats": lambda: {"chats": agent_panel.list_chats()},
            "/api/agent/directory": agent_panel.chat_directory,
            "/api/agent/chat": lambda: agent_panel.get_chat_detail(q.get("c", "")),
            "/api/agent/search": search,
        }

    def do_GET(self):
        if self._foreign():
            return self._send(403, b"forbidden", "text/plain")
        parsed = urlparse(self.path)
        path = parsed.path
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/agent":
            with open(os.path.join(UI, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path.startswith("/static/"):
            name = path.removeprefix("/static/")
            if name not in STATIC:
                return self._send(404, b"not found", "text/plain")
            with open(os.path.join(UI, name), "rb") as f:
                self._send(200, f.read(), STATIC[name])
        elif path in (api := self._get_api(q)):
            self._answer(api[path])
        elif path.startswith("/media/"):  # images and videos saved by the bot (data/media only)
            name = os.path.basename(unquote(path.removeprefix("/media/")))
            ctype = MEDIA_TYPES.get(os.path.splitext(name)[1][1:].lower())
            self._send_file(os.path.join(DATA, "media", name) if ctype else None, ctype)
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        posts = {
            "/api/agent/fact": agent_panel.mutate_fact,
            "/api/agent/episode": agent_panel.mutate_episode,
            "/api/agent/reminder": agent_panel.mutate_reminder,
            "/api/agent/watch": agent_panel.mutate_watch,
            "/api/agent/extract": lambda r: agent_panel.trigger_extract(r.get("chat", "")),
            "/api/agent/plugin/test": lambda r: agent_panel.test_plugin(r.get("chat", ""), r.get("plugin", "")),
            "/api/agent/config/system": agent_panel.save_system_config,
            "/api/agent/config/chat": agent_panel.save_chat_config,
            "/api/agent/config/chat/plugin": agent_panel.mutate_chat_plugin,
            "/api/agent/source/check": agent_panel.check_source,
            "/api/agent/source/qr/start": agent_panel.source_qr_start,
            "/api/agent/source/qr/poll": agent_panel.source_qr_poll,
            "/api/agent/source/qr/cancel": agent_panel.source_qr_cancel,
            "/api/agent/source/logout": agent_panel.logout_source,
            "/api/agent/secret": agent_panel.save_secret,
            "/api/agent/model/test": lambda r: agent_panel.test_model(r.get("role", ""), r.get("chat", "")),
            "/api/agent/chat_switch": agent_panel.set_chat_switch,
            "/api/agent/sticker": agent_panel.mutate_sticker,
            "/api/agent/skill": agent_panel.mutate_skill,
            "/api/agent/skill/test": agent_panel.test_skill,
        }
        path = urlparse(self.path).path
        if path not in posts:
            return self._send(404, b"not found", "text/plain")
        if self._foreign():
            return self._send(403, b"forbidden", "text/plain")
        r = self._read_json()
        if r is None:
            return
        self._answer(lambda: posts[path](r))


def serve(port: int):
    bootstrap.load_all()
    usage.set_sink(agent_panel.get_store().record_usage)  # 立即整理, plugin tests, login checks call models
    housekeeping.start(load_config, media=False)  # rotates data/panel.out (live-reloads [housekeeping])
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"panel: http://127.0.0.1:{port}/agent", flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=PORT)
    a = ap.parse_args()
    if a.cmd == "serve":
        serve(a.port)


if __name__ == "__main__":
    main()
