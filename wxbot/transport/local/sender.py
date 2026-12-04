# SPDX-License-Identifier: GPL-3.0-or-later
"""Resident native text sender (Frida agent inside ~/Applications/WeChat-debug.app).

Attaches lazily on the first send and re-attaches after WeChat restarts (Frida reports the
detach; nothing polls the process). Sending needs a seed: the agent clones one from any text
WeChat itself sends, so after each WeChat launch one manual text send is required.
"""
import json
import os
import re
import secrets
import struct
import subprocess
import threading
import time
from pathlib import Path

import frida

from ...log import log
from ...sites import TooBig  # a video over the cap is a skip, not a failure (the chat view's chain)
from ..base import NotReady, Refused
from ...pb import field as _field, parse as _parse_pb, signed32 as _signed32

AGENT = Path(__file__).with_name("agent.js")
DEBUG_EXECUTABLE = str(Path.home() / "Applications/WeChat-debug.app/Contents/MacOS/WeChat")
WECHAT_TMP = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/tmp"  # WeChat may write here


SEND_EMOJI_CGI = 175
SEND_EMOJI_URI = "/cgi-bin/micromsg-bin/sendemoji"
_CLIENT_VERSION = -234876404  # macOS WeChat 4.2.0.12 (0xf200120c)
_OS_TYPE = "UnifiedPCMac 27 arm64"
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_EMOJI_CHUNK = 32768


def _base_request(uin: int) -> bytes:
    return (
        _field(1, b"\x00")
        + _field(2, int(uin))
        + _field(3, b"0" * 16)
        + _field(4, _CLIENT_VERSION)
        + _field(5, _OS_TYPE)
        + _field(6, 0)
    )


def emoji_proto(
    uin: int,
    to: str,
    md5: str,
    total_len: int,
    emoji_type: int,
    client_msg_id: str,
    *,
    start_pos: int = 0,
    chunk: bytes = b"",
    extern_xml: str = "",
) -> bytes:
    """Build UploadEmojiRequest protobuf for CGI 175 (/cgi-bin/micromsg-bin/sendemoji)."""
    sk_buf = _field(1, len(chunk)) + _field(2, chunk)
    item = (
        _field(1, md5)
        + _field(2, int(start_pos))
        + _field(3, int(total_len))
        + _field(4, sk_buf)
        + _field(5, int(emoji_type))
        + _field(6, to)
        + _field(7, extern_xml or "")
        + _field(8, "")
        + _field(9, client_msg_id)
        + _field(10, "<msgsource><alnode><fr>1</fr></alnode></msgsource>")
        + _field(11, 0)
    )
    return _field(1, _base_request(uin)) + _field(2, 1) + _field(3, item) + _field(4, int(time.time()))


def _parse_emoji_resp(raw: bytes) -> dict:
    """Decode UploadEmojiResponse -> {base_ret, ret, start_pos, total_len, md5, msg_id, new_msg_id}."""
    base_ret = None
    item_ret = None
    start_pos = total_len = msg_id = new_msg_id = 0
    md5 = ""
    for fn, wt, val in _parse_pb(raw):
        if fn == 1 and wt == 2:
            for bfn, bwt, bval in _parse_pb(val):
                if bfn == 1 and bwt == 0:
                    base_ret = _signed32(bval)
        elif fn == 3 and wt == 2:
            for efn, ewt, eval_ in _parse_pb(val):
                if efn == 1 and ewt == 0:
                    item_ret = _signed32(eval_)
                elif efn == 2 and ewt == 0:
                    start_pos = int(eval_)
                elif efn == 3 and ewt == 0:
                    total_len = int(eval_)
                elif efn == 4 and ewt == 2:
                    md5 = eval_.decode("utf-8", "replace")
                elif efn == 5 and ewt == 0:
                    msg_id = int(eval_)
                elif efn == 6 and ewt == 0:
                    new_msg_id = int(eval_)
    return {
        "base_ret": base_ret,
        "ret": item_ret,
        "start_pos": start_pos,
        "total_len": total_len,
        "md5": md5,
        "msg_id": msg_id,
        "new_msg_id": new_msg_id,
    }


def text_proto(to: str, text: str, msg_id: int) -> bytes:
    body = (_field(1, _field(1, to.encode())) + _field(2, text.encode()) + _field(3, 1) +
            _field(4, int(time.time())) + _field(5, msg_id) +
            _field(6, b"<msgsource><alnode><fr>1</fr></alnode></msgsource>"))
    return _field(1, 1) + _field(2, body)


def debug_pid() -> int | None:
    rows = subprocess.check_output(["ps", "-axo", "pid=,comm="], text=True).splitlines()
    pids = [int(p) for row in rows if len(bits := row.strip().split(None, 1)) == 2
            for p, exe in [bits] if exe == DEBUG_EXECUTABLE]
    if len(pids) > 1:
        raise RuntimeError(f"{len(pids)} WeChat-debug main processes")
    return pids[0] if pids else None


def _image_complete(data: bytes) -> bool | None:
    """True if `data` ends cleanly for its image format, False if truncated, None when no trailer exists."""
    if data.startswith(b"\xff\xd8\xff"):
        return data.rstrip(b"\x00").endswith(b"\xff\xd9")
    if data.startswith(b"\x89PNG"):
        return b"IEND" in data[-16:]
    if data.startswith(b"GIF8"):
        return data.endswith(b"\x3b")
    if data.startswith(b"RIFF") and len(data) >= 12:
        return len(data) >= 8 + struct.unpack("<I", data[4:8])[0]
    return None


class NativeSender:
    def __init__(self, on_event=None, on_status=None):
        self.on_event = on_event or (lambda ev: None)
        # "attached" (waiting for a manual text send as seed), "ready" (it can send) or "detached"
        self.on_status = on_status or (lambda status: None)
        self.lock = threading.Lock()
        self.session = self.script = None
        self.pid = None
        self.seed_ready = threading.Event()
        self._active_downloads = 0
        self._keep_until = 0.0
        self._cgi_seq = 0
        # own lock, never self.lock: cgi_done arrives on Frida's message thread, which also delivers the RPC
        # replies a self.lock holder may be waiting on
        self._cgi_lock = threading.Lock()
        self._cgi_waiters: dict[int, tuple[threading.Event, list]] = {}

    # ---- attachment ----------------------------------------------------------
    def _attach(self):
        pid = debug_pid()
        if pid is None:
            raise NotReady("WeChat-debug is not running")
        session = frida.attach(pid)
        try:
            script = session.create_script(AGENT.read_text())
            script.on("message", self._on_message)
            script.load()
            script.exports_sync.initialize()
        except Exception:
            try:
                session.detach()
            except Exception:
                pass
            raise
        self.session, self.script, self.pid = session, script, pid
        self.seed_ready.clear()
        session.on("detached", lambda reason, crash: self._on_detached(pid, reason))
        if getattr(session, "is_detached", False):
            self.session = self.script = self.pid = None
            raise NotReady("WeChat-debug detached during attach")
        log(f"sender: attached to WeChat-debug pid {pid}; waiting for one manual text send as seed")
        self.on_status("attached")

    def _on_detached(self, pid, reason):
        log(f"sender: detached from pid {pid} ({reason})")
        self.on_status("detached")
        with self.lock:
            if self.pid == pid:
                self.session = self.script = self.pid = None
                self.seed_ready.clear()
                with self._cgi_lock:
                    waiters, self._cgi_waiters = self._cgi_waiters, {}
                for ev, slot in waiters.values():
                    slot.append(("detached", reason))
                    ev.set()

    def _on_message(self, message, data):
        ev = message.get("payload") if message.get("type") == "send" else message
        if isinstance(ev, dict) and ev.get("type") == "cgi_done":
            cid = ev.get("id")
            with self._cgi_lock:  # never self.lock here (see __init__)
                w = self._cgi_waiters.pop(cid, None)
            if w is not None:
                done, slot = w
                slot.append(("ok", int(ev.get("errType", 0)), int(ev.get("errCode", 0)), bytes(data or b"")))
                done.set()
            return
        if isinstance(ev, dict) and ev.get("type") == "seed_ready":
            self.seed_ready.set()
            log(f"sender: send context captured (#{ev.get('seedCount')})")
            self.on_status("ready")
        elif message.get("type") == "error":
            log(f"sender agent error: {message.get('description')}")
        self.on_event(ev)

    def ensure(self):
        """Attach if needed. Raises NotReady if WeChat-debug is not running."""
        with self.lock:
            if self.script is None:
                self._attach()

    def status(self) -> dict:
        with self.lock:
            if self.script is None:
                return {"attached": False}
            return {"attached": True, **self.script.exports_sync.status()}

    def close(self):
        """Detach. If WeChat still holds tasks that call our serializer (or an image download is in
        flight), leave the agent in place."""
        with self.lock:
            session, script = self.session, self.script
            self.session = self.script = self.pid = None
            self.seed_ready.clear()
            keep_alive = self._active_downloads > 0 or time.monotonic() < self._keep_until
        if script is None:
            return
        try:
            if keep_alive or script.exports_sync.status()["inFlight"]:
                script.eternalize()
                log("sender: tasks/downloads in flight; agent stays loaded until WeChat exits")
            session.detach()
        except Exception as e:
            log(f"sender: close failed: {e}")

    # ---- sending -------------------------------------------------------------
    def send_text(self, to: str, text: str) -> dict:
        """Submit once (never retried). Raises NotReady when nothing was submitted.

        A returned result means WeChat accepted the task, not that the recipient got it.
        """
        if not to or not text.strip() or len(text.encode()) > 16000:
            raise ValueError("recipient and 1..16000 bytes of text required")
        self.ensure()
        if not self.seed_ready.is_set():
            raise NotReady("no send context yet: send any text from WeChat-debug once")
        msg_id = (1 << 34) | secrets.randbits(34)
        with self.lock:
            if self.script is None:
                raise NotReady("WeChat-debug went away")
            try:
                r = self.script.exports_sync.submit(msg_id, list(text_proto(to, text, msg_id)))
            except frida.core.RPCException as e:
                if "no send context" in str(e) or "not initialized" in str(e):
                    raise NotReady(str(e)) from e
                raise
        return {"clientMessageId": msg_id, **r}

    def send_emoji(
        self,
        to: str,
        md5: str,
        total_len: int = 0,
        emoji_type: int = 2,
        *,
        data: bytes | None = None,
        extern_xml: str = "",
        timeout: float = 15.0,
    ) -> dict:
        """Send a WeChat sticker (type 47) via CGI 175 (/cgi-bin/micromsg-bin/sendemoji).

        Seedless (uses call_cgi + uin; no manual send seed required). Sends an empty-buffer MD5
        probe first so WeChat delivers server-known stickers instantly without uploading; if the
        server asks for the file bytes (`start_pos < total_len` and `new_msg_id == 0`), uploads
        `data` in 32 KB chunks under the same ClientMsgID.
        """
        md5_l = (md5 or "").strip().lower()
        if not to or not _MD5_RE.match(md5_l):
            raise ValueError("recipient and 32-hex emoji md5 required")
        if data is not None and total_len <= 0:
            total_len = len(data)
        total_len = int(total_len or 0)
        if total_len <= 0:
            raise ValueError("positive emoji total_len required")
        etype = int(emoji_type or 2)
        if etype not in (1, 2):
            etype = 2

        uin = self.uin()
        client_msg_id = f"wxbot_em_{int(time.time() * 1000)}_{secrets.token_hex(4)}"

        req = emoji_proto(uin, to, md5_l, total_len, etype, client_msg_id, extern_xml=extern_xml)
        resp = _parse_emoji_resp(self.call_cgi(SEND_EMOJI_CGI, SEND_EMOJI_URI, req, timeout=timeout))
        if resp["base_ret"] not in (0, None) or resp["ret"] not in (0, None):
            raise RuntimeError(f"sendemoji failed: base_ret={resp['base_ret']} ret={resp['ret']}")
        if resp["new_msg_id"] or resp["start_pos"] >= total_len:
            return {
                "clientMessageId": client_msg_id,
                "md5": md5_l,
                "msgId": resp["msg_id"],
                "newMsgId": resp["new_msg_id"],
                "uploaded": False,
            }

        # Server doesn't have this MD5 yet: upload raw bytes in chunks under the same client_msg_id
        if not data or len(data) != total_len:
            raise RuntimeError(
                f"emoji {md5_l[:8]} not cached on WeChat server and raw bytes unavailable "
                f"(need {total_len}, have {len(data) if data else 0})"
            )
        pos = max(0, int(resp["start_pos"]))
        max_rounds = (total_len // _EMOJI_CHUNK) + 4
        for _ in range(max_rounds):
            chunk = data[pos : pos + _EMOJI_CHUNK]
            if not chunk:
                break
            req = emoji_proto(
                uin, to, md5_l, total_len, etype, client_msg_id,
                start_pos=pos, chunk=chunk, extern_xml=extern_xml,
            )
            resp = _parse_emoji_resp(self.call_cgi(SEND_EMOJI_CGI, SEND_EMOJI_URI, req, timeout=timeout))
            if resp["base_ret"] not in (0, None) or resp["ret"] not in (0, None):
                raise RuntimeError(f"sendemoji upload failed at {pos}: base_ret={resp['base_ret']} ret={resp['ret']}")
            if resp["new_msg_id"] or resp["start_pos"] >= total_len:
                return {
                    "clientMessageId": client_msg_id,
                    "md5": md5_l,
                    "msgId": resp["msg_id"],
                    "newMsgId": resp["new_msg_id"],
                    "uploaded": True,
                }
            if resp["start_pos"] <= pos:
                raise RuntimeError(f"sendemoji upload stalled at {pos}")
            pos = resp["start_pos"]
        raise RuntimeError(f"sendemoji upload did not finish ({pos}/{total_len})")

    # ---- generic CGI (seedless) ----------------------------------------------
    def uin(self) -> int:
        """Logged-in account's numeric uin. Raises NotReady without WeChat-debug."""
        self.ensure()
        with self.lock:
            if self.script is None:
                raise NotReady("WeChat-debug went away")
            val = int(self.script.exports_sync.uin())
        if not val:
            raise NotReady("WeChat-debug not logged in yet")
        return val

    def call_cgi(self, cgi_id: int, uri: str, req_bytes: bytes, timeout: float = 15.0) -> bytes:
        """Submit an arbitrary MMTLS CGI request (no send seed required) and return the decrypted
        response protobuf bytes. Raises NotReady without WeChat-debug."""
        self.ensure()
        done = threading.Event()
        slot: list = []
        with self.lock:
            if self.script is None:
                raise NotReady("WeChat-debug went away")
            self._cgi_seq += 1
            cid = self._cgi_seq
            with self._cgi_lock:
                self._cgi_waiters[cid] = (done, slot)
            try:
                r = self.script.exports_sync.call_cgi(cid, int(cgi_id), uri, list(req_bytes))
            except Exception:
                with self._cgi_lock:
                    self._cgi_waiters.pop(cid, None)
                raise
        res = int(r.get("result") or 0)
        res = res - (1 << 32) if res >= 1 << 31 else res
        if res < 0:  # submit's error codes are negative (sends log result 0); no cgi_done will follow
            with self._cgi_lock:
                self._cgi_waiters.pop(cid, None)
            raise RuntimeError(f"CGI {cgi_id} ({uri}) not submitted: result={res}")
        if not done.wait(timeout):
            with self._cgi_lock:
                self._cgi_waiters.pop(cid, None)
            with self.lock:
                self._keep_until = max(self._keep_until, time.monotonic() + 60.0)
            raise TimeoutError(f"CGI {cgi_id} ({uri}) timed out after {timeout:g}s")
        res = slot[0]
        if res[0] == "detached":
            raise NotReady(f"WeChat-debug detached during CGI {cgi_id} ({res[1]})")
        _, err_type, err_code, raw = res
        if err_type or err_code:
            raise RuntimeError(f"CGI {cgi_id} ({uri}) failed: errType={err_type}, errCode={err_code}")
        return raw

    # ---- media -----------------------------------------------------------------
    def download_image(self, me: str, cdn_url: str, aes_key: str, timeout: float = 10.0) -> bytes | None:
        """Have WeChat fetch a received image's full size (the `cdnmidimgurl` of its <img>).

        WeChat writes the decrypted image to a file in its own container; returns its bytes, or
        None if nothing complete arrived within `timeout`. Raises NotReady without WeChat-debug,
        Refused when WeChat refuses the request (-20003: the same image was requested a
        moment ago, e.g. by the client itself while the chat is open).
        """
        self.ensure()
        path = str(WECHAT_TMP / f"wxbot_img_{secrets.token_hex(8)}")
        with self.lock:
            if self.script is None:
                raise NotReady("WeChat-debug went away")
            self._active_downloads += 1
            try:
                r = self.script.exports_sync.download(me, cdn_url, aes_key, 2, path)
            except Exception:
                self._active_downloads -= 1
                raise
            if r["result"]:
                self._active_downloads -= 1
                raise Refused(f"WeChat refused the download ({r['result'] - (1 << 32) if r['result'] >= 1 << 31 else r['result']})")
        deadline, last, stable = time.monotonic() + timeout, -1, 0
        got = None
        try:
            while time.monotonic() < deadline:  # bounded wait for this one download
                time.sleep(0.25)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = -1
                if size > 0 and size == last:
                    stable += 1
                    try:
                        data = Path(path).read_bytes()
                    except OSError:
                        data = b""
                    if data:
                        complete = _image_complete(data)
                        if complete is True or (complete is None and stable >= 2) or stable >= 4:
                            got = data
                            return got
                else:
                    stable = 0
                last = size
            return None
        finally:
            with self.lock:
                self._active_downloads -= 1
                # WeChat may still hold/write the request after a timeout (or briefly after completion)
                self._keep_until = max(self._keep_until, time.monotonic() + (2.0 if got is not None else 60.0))
            Path(path).unlink(missing_ok=True)
            if got is None:
                late = threading.Timer(60, lambda: Path(path).unlink(missing_ok=True))
                late.daemon = True
                late.start()

    def download_video(self, me: str, cdn_url: str, aes_key: str, expected_size: int = 0,
                       timeout: float = 30.0, max_bytes: int = 50_000_000) -> bytes | None:
        """Have WeChat fetch a received chat video (the `cdnvideourl` / `aeskey` of its <videomsg>,
        fileType=4). WeChat writes the decrypted MP4 to a file in its container; returns its bytes,
        or None on timeout. Raises NotReady without WeChat-debug, Refused on -20003."""
        if expected_size and max_bytes and expected_size > max_bytes:
            raise TooBig(expected_size, max_bytes)
        self.ensure()
        path = str(WECHAT_TMP / f"wxbot_vid_{secrets.token_hex(8)}.mp4")
        with self.lock:
            if self.script is None:
                raise NotReady("WeChat-debug went away")
            self._active_downloads += 1
            try:
                r = self.script.exports_sync.download(me, cdn_url, aes_key, 4, path)
            except Exception:
                self._active_downloads -= 1
                raise
            if r["result"]:
                self._active_downloads -= 1
                raise Refused(f"WeChat refused the download ({r['result'] - (1 << 32) if r['result'] >= 1 << 31 else r['result']})")
        deadline, last, stable = time.monotonic() + timeout, -1, 0
        got = None
        try:
            while time.monotonic() < deadline:
                time.sleep(0.25)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = -1
                if max_bytes and size > max_bytes:
                    raise TooBig(size, max_bytes)
                if size > 0 and size == last:
                    stable += 1
                    ready = ((expected_size > 0 and size >= expected_size)
                             or (expected_size <= 0 and stable >= 4)
                             or stable >= 8)
                    if ready:
                        try:
                            data = Path(path).read_bytes()
                        except OSError:
                            data = b""
                        if len(data) >= 16 and data[4:8] == b"ftyp":
                            got = data
                            return got
                else:
                    stable = 0
                last = size
            return None
        finally:
            with self.lock:
                self._active_downloads -= 1
                self._keep_until = max(self._keep_until, time.monotonic() + (2.0 if got is not None else 60.0))
            Path(path).unlink(missing_ok=True)
            if got is None:
                late = threading.Timer(60, lambda: Path(path).unlink(missing_ok=True))
                late.daemon = True
                late.start()


def main():
    """Experiment: one seed, several sends spaced out in time.

    uv run -m wxbot.transport.local.sender --to <username> --at 0,60,360 --tag WXTEST-1114-03
    """
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", required=True)
    ap.add_argument("--tag", default="WXTEST")
    ap.add_argument("--at", default="0,60,360", help="seconds after the seed to send each message")
    ap.add_argument("--seed-timeout", type=int, default=300)
    a = ap.parse_args()
    s = NativeSender(on_event=lambda ev: print(json.dumps(ev, ensure_ascii=False), flush=True))
    s.ensure()
    import atexit
    atexit.register(s.close)
    print("Waiting for one manual text send from WeChat-debug …", flush=True)
    if not s.seed_ready.wait(a.seed_timeout):
        raise SystemExit("no seed captured; nothing sent")
    t0 = time.monotonic()
    for i, delay in enumerate(int(x) for x in a.at.split(",")):
        time.sleep(max(0, t0 + delay - time.monotonic()))
        text = f"【{a.tag}-{chr(97 + i)}】第 {i + 1} 条，种子后 {delay} 秒发送"
        try:
            print(json.dumps({"send": i + 1, "text": text, **s.send_text(a.to, text)}, ensure_ascii=False), flush=True)
        except Exception as e:
            print(json.dumps({"send": i + 1, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), flush=True)
    time.sleep(10)
    print(json.dumps({"final": s.status()}), flush=True)


if __name__ == "__main__":
    main()
