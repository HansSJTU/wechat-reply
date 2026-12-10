"""One-shot CLI commands (`monitor.py login / chats / send / send-emoji / sync-emoji`) for agent-wechat."""
import json
import os
import shutil
import subprocess
import time
import uuid
from urllib.parse import quote

import httpx

from ...infra import runtime
from .. import base
from . import client as client_mod
from . import send, stickers
from .client import ApiError, Client, NoAccountError, list_chats, pick_account, unwrap

_DAEMON_HINT = "Install and start it: scripts/setup.sh (or scripts/install.sh wx)"


def _unreachable(url: str, err) -> SystemExit:
    return SystemExit(f"agent-wechat daemon not reachable at {url} ({err}). {_DAEMON_HINT}")


class AgentWeChatCli:
    """monitor.py chats / send / login with agent-wechat."""
    kind = "agent-wechat"

    def __init__(self, cfg, client=None):
        self.s = client_mod.settings(cfg)
        self.client = client or Client(self.s["url"], client_mod.load_token(self.s["url"]))
        self._pinned: dict | None = None

    def _account(self, need_auth=True):
        if self._pinned is not None and (not need_auth or self._pinned.get("authenticated")):
            return self._pinned
        try:
            acc = pick_account(self.client, self.s["account"])
        except NoAccountError as e:
            raise SystemExit(str(e))
        except (httpx.TransportError, ApiError) as e:
            raise _unreachable(self.s["url"], e)
        if need_auth and not acc.get("authenticated"):
            raise SystemExit("the agent-wechat account is not signed in: run `uv run monitor.py login`")
        if need_auth:
            self._pinned = acc
        return acc

    def account_username(self) -> str:
        return (self._account().get("ownUsername") or "").strip()

    def list_chats(self, query):
        acc = self._account()
        list_chats(self.client, acc["id"], query, (acc.get("ownUsername") or "").strip())

    def send_text(self, to, text, wait):
        print(send.send_text(self.client, self._account()["id"], to, text))

    def send_emoji(self, to, st):
        print(send.send_sticker(self.client, self._account()["id"], to, st))

    def sync_emoji(self, store, cfg, tag_limit, no_vision):
        from ...core.config import chat_llm_cfg
        lcfg = None if no_vision else chat_llm_cfg(cfg, "")
        stats = stickers.sync_stickers(self.client, self._account()["id"], store, cfg, llm_cfg=lcfg,
                                       tag_limit=tag_limit, remote_sync=True, max_attempts=0)
        print(f"agent-wechat stickers: {stats}")

    def login(self, force_qr=False, timeout=300):
        """Sign in: the saved device if it still works, else a QR code to scan with the bot account's phone."""
        self._pinned = None
        try:
            items = self.client.get("/accounts").get("items") or []
        except (httpx.TransportError, ApiError) as e:
            raise _unreachable(self.s["url"], e)
        if not items:
            alias = self.s["account"] or "bot"
            acc = unwrap(self.client.post("/accounts", {"alias": alias}), "account")
            print(f"created agent-wechat account {acc.get('id')} (alias={alias})")
        acc = self._account(need_auth=False)
        a = acc["id"]
        if acc.get("authenticated") and not force_qr:
            print(f"already signed in as {acc.get('ownUsername')} (account {a}); --qr to sign in again")
            return
        op = unwrap(self.client.post(f"/accounts/{a}/auth/login",
                                     {"strategy": "qr" if force_qr else "auto", "timeoutSeconds": timeout,
                                      "qrRefresh": {"mode": "auto", "maxRefreshes": 3}}, key=uuid.uuid4().hex),
                    "operation")
        op_id = op.get("id")
        if not op_id:
            raise SystemExit(f"agent-wechat did not start a sign-in: {op}")
        qr_path = os.path.join(base.DATA, "agent-wechat-login-qr.png")
        os.makedirs(base.DATA, mode=0o700, exist_ok=True)
        shown = None
        deadline = time.monotonic() + timeout + 30
        op_path = f"/accounts/{a}/operations/{quote(str(op_id), safe='')}"  # 4.0 dropped login-attempts
        while time.monotonic() < deadline:
            op = unwrap(self.client.get(op_path), "operation")
            state = op.get("state")
            if state == "succeeded":
                acc = unwrap(self.client.get(f"/accounts/{a}"), "account")
                print(f"signed in as {acc.get('ownUsername')} (account {a})")
                return
            if state in ("failed", "expired", "rejected", "cancelled", "needs_login", "needs_review"):
                detail = op.get("reason") or op.get("error") or op.get("result") or ""
                if isinstance(detail, (dict, list)):
                    detail = json.dumps(detail, ensure_ascii=False)
                raise SystemExit(f"sign-in {state}: {detail}".rstrip(": "))
            try:
                png = self.client.get_bytes(f"{op_path}/qr", 2_000_000)
            except ApiError:
                png = None  # no QR yet (or a saved device is being tried)
            if png and png.startswith(b"\x89PNG") and png != shown:
                runtime.atomic_write(qr_path, png)
                shown = png
                print(f"Scan the QR code with the bot account's WeChat: {qr_path}", flush=True)
                if shutil.which("open"):  # macOS; elsewhere open the printed file yourself
                    subprocess.run(["open", qr_path], check=False, capture_output=True)
            time.sleep(2)
        raise SystemExit("sign-in timed out")
