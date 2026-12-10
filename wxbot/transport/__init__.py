"""How the bot reaches WeChat: `[wechat] transport` picks one (see base.py for the interface).

- "agent-wechat" (default): the agent-wechat daemon (https://github.com/thisnick/agent-wechat), signed in
  by scanning a QR code; any OS, no official client needed. `transport/agent_wechat/`.
- "local": the official macOS client, read from its encrypted databases and sent through a Frida hook in
  a re-signed copy of it (key capture with lldb, WeChat 4.2.0.12 for sending). `transport/local/`.

Imports are lazy, so loading this package pulls in neither Frida nor an HTTP client.
"""
from .base import DEFAULT_KIND, KINDS, NotReady, Refused, Unsupported, kind

__all__ = ["DEFAULT_KIND", "KINDS", "NotReady", "Refused", "Unsupported", "create", "kind"]


def create(cfg, store, *, dry_run=False, on_ready=None, on_status=None, on_contacts_reload=None):
    """The transport `cfg` asks for, connected to `store` (read positions) and the callbacks."""
    k = kind(cfg)
    if k == "local":
        from .local.transport import LocalTransport
        return LocalTransport(cfg, store, dry_run=dry_run, on_ready=on_ready, on_status=on_status)
    from .agent_wechat.transport import AgentWeChat
    return AgentWeChat(cfg, store, dry_run=dry_run, on_ready=on_ready, on_status=on_status,
                       on_contacts_reload=on_contacts_reload)


def for_cli(cfg):
    """A transport for the one-shot commands (chats, send, login): no store, no callbacks, no watching."""
    k = kind(cfg)
    if k == "local":
        from .local.transport import LocalCli
        return LocalCli(cfg)
    from .agent_wechat.cli import AgentWeChatCli
    return AgentWeChatCli(cfg)


def chat_directory(cfg) -> list[dict]:
    """The account's chats for the panel's picker (base.chat_directory_rows), read without a store or Frida."""
    if kind(cfg) == "local":
        from .local.source import chat_directory as local_directory
        return local_directory()
    from .agent_wechat.client import Client, load_token, pick_account, settings
    from .agent_wechat.client import chat_directory as aw_directory
    s = settings(cfg)
    acc = pick_account(client := Client(s["url"], load_token(s["url"])), s["account"])
    if not acc.get("authenticated"):
        raise RuntimeError("机器人的微信账号还没登录（uv run monitor.py login）")
    return aw_directory(client, acc["id"], (acc.get("ownUsername") or "").strip())
