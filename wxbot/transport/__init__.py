"""How the bot reaches WeChat: `[wechat] transport` picks one (see base.py for the interface).

- "agent-wechat" (default): the agent-wechat daemon (https://github.com/thisnick/agent-wechat), signed in
  by scanning a QR code; any OS, no official client needed. `transport/agent_wechat/`.
- "local": the official macOS client, read from its encrypted databases and sent through a Frida hook in
  a re-signed copy of it (key capture with lldb, WeChat 4.2.0.12 for sending). `transport/local/`.

Imports are lazy, so loading this package pulls in neither Frida nor an HTTP client.
"""
import sys
from collections.abc import Callable

from .base import DEFAULT_KIND, KINDS, NotReady, Refused, Unsupported, kind

__all__ = ["DEFAULT_KIND", "KINDS", "NotReady", "Refused", "Unsupported", "create", "kind"]

_LOCAL_MACOS_ONLY = 'local 原生客户端通道仅支持 macOS，Linux 请在 config.local.toml 中使用 transport = "agent-wechat"'


def create(cfg, store, *, dry_run=False, on_ready=None, on_status=None, on_contacts_reload=None):
    """The transport `cfg` asks for, connected to `store` (read positions) and the callbacks."""
    k = kind(cfg)
    if k == "local":
        if sys.platform != "darwin":
            raise SystemExit(_LOCAL_MACOS_ONLY)
        from .local.transport import LocalTransport
        return LocalTransport(cfg, store, dry_run=dry_run, on_ready=on_ready, on_status=on_status)
    from .agent_wechat.transport import AgentWeChat
    return AgentWeChat(cfg, store, dry_run=dry_run, on_ready=on_ready, on_status=on_status,
                       on_contacts_reload=on_contacts_reload)


def for_cli(cfg):
    """A transport for the one-shot commands (chats, send, login): no store, no callbacks, no watching."""
    k = kind(cfg)
    if k == "local":
        if sys.platform != "darwin":
            raise SystemExit(_LOCAL_MACOS_ONLY)
        from .local.transport import LocalCli
        return LocalCli(cfg)
    from .agent_wechat.cli import AgentWeChatCli
    return AgentWeChatCli(cfg)


def chat_directory(cfg) -> list[dict]:
    """The account's chats for the panel's picker (base.chat_directory_rows), read without a store or Frida."""
    if kind(cfg) == "local":
        if sys.platform != "darwin":
            raise RuntimeError(_LOCAL_MACOS_ONLY)
        from .local.source import chat_directory as local_directory
        return local_directory()
    from .agent_wechat.client import Client, load_token, pick_account, settings
    from .agent_wechat.client import chat_directory as aw_directory
    s = settings(cfg)
    acc = pick_account(client := Client(s["url"], load_token(s["url"])), s["account"])
    if not acc.get("authenticated"):
        raise RuntimeError("助手微信号还没登录，请先在面板扫码登录")
    return aw_directory(client, acc["id"], (acc.get("ownUsername") or "").strip())


def avatars(cfg) -> Callable[..., bytes | None]:
    """`fetch(user, fresh=False)` -> the picture of a person or group by ID, None without one. `fresh`: ask WeChat
    again instead of taking what the transport has saved. For one run of fetches: it keeps its connection."""
    if kind(cfg) == "local":
        if sys.platform != "darwin":
            raise RuntimeError(_LOCAL_MACOS_ONLY)
        from .local.source import avatars as local_avatars
        return local_avatars()
    from .agent_wechat.client import Client, avatar, load_token, pick_account, settings
    s = settings(cfg)
    acc = pick_account(client := Client(s["url"], load_token(s["url"])), s["account"])
    if not acc.get("authenticated"):
        raise RuntimeError("助手微信号还没登录")
    return lambda user, fresh=False: avatar(client, acc["id"], user, fresh=fresh)
