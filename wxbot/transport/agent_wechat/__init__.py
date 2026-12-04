"""The agent-wechat transport: the bot account runs in the agent-wechat daemon (https://github.com/thisnick/agent-wechat),
which signs in with a QR code and talks to WeChat itself, so no official client, key capture or Frida is needed.

Layout:
- `client.py`: daemon HTTP/SSE client, token loading, error mapping, account picker, contacts.
- `messages.py`: daemon message/quote/mention payloads -> shared event dict.
- `media.py`: asset variant polling, media transfers, image/voice/file/video helpers.
- `send.py`: text & sticker sends (saved / pack / prepared upload) with idempotency recovery.
- `stickers.py`: Saved custom sticker & official pack catalog sync into bot.db.
- `transport.py`: resident `AgentWeChat` runtime (SSE loop, cursor/410 recovery, worker retries, echo tracking).
- `cli.py`: one-shot `AgentWeChatCli` commands (login, chats, send, send-emoji, sync-emoji).
"""
from .cli import AgentWeChatCli
from .client import ApiError, Client, Contacts, NoAccountError, TerminalSendError, load_token, pick_account, settings
from .send import send_sticker, send_text
from .stickers import sync_stickers
from .transport import AgentWeChat

__all__ = [
    "AgentWeChat",
    "AgentWeChatCli",
    "ApiError",
    "Client",
    "Contacts",
    "NoAccountError",
    "TerminalSendError",
    "load_token",
    "pick_account",
    "send_sticker",
    "send_text",
    "settings",
    "sync_stickers",
]
