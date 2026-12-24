"""Stickers the reply model may send: the send_sticker tool over the bot.db catalog, its cooldowns and
per-turn caps, and cleaning the reply text around a sticker. The stickers themselves (parsing, files,
vision tags) are wxbot/media/emoticons.py."""
import re
import time

from ..core.config import chat_emoji_cfg
from . import Ability, TurnContext, TurnContribution, TurnOutcome, register_reply_feature

EMOJI_ONLY = "[仅表情]"
# a line copying how the bot's own sent stickers appear in the history ("[表情包] …"): never sent as text
STICKER_ECHO = re.compile(r"^\[表情包\] .*\n?", re.M)


def clean_reply(text: str) -> str:
    """The reply text to send: without the [仅表情] marker or lines echoing '[表情包] …' history rows."""
    return STICKER_ECHO.sub("", text.replace(EMOJI_ONLY, "")).strip()


# ---- LLM sticker selection tools & cooldown gate -----------------------------
SEARCH_HITS = 10  # stickers one search offers


def on_cooldown(chat: str, store, ecfg: dict, live_batch: list[dict] | None, now: float) -> bool:
    """Too soon after the chat's last sticker, or the hour's stickers are used up."""
    replying_to_sticker = any(ev.get("type") == "emoji" for ev in (live_batch or ()))
    min_gap = float(ecfg["reply_to_sticker_cooldown_seconds" if replying_to_sticker else "min_gap_seconds"])
    sent, last_sent = store.sticker_sends(chat, now - 3600)
    return sent >= int(ecfg["max_per_hour"]) or now - last_sent < min_gap


def build_tools(chat: str, store, ecfg: dict, live_batch: list[dict] | None = None,
                now: float | None = None) -> tuple[list[dict], dict, list[dict]]:
    """Return `(tools, handlers, planned_stickers)` for one reply turn: no tools when sending is disabled, on cooldown,
    or the catalog is empty. The catalog is only searched, never listed: a reply seldom sends one."""
    none = [], {}, []
    if not ecfg["enabled"] or not ecfg["send_enabled"]:
        return none
    now = time.time() if now is None else now
    max_per_turn = int(ecfg["max_per_turn"])
    if on_cooldown(chat, store, ecfg, live_batch, now):
        return none

    all_ready = store.list_stickers(sendable_only=True, ready_only=True, limit=500)
    if not all_ready:
        return none

    by_md5 = {st["md5"]: st for st in all_ready}
    planned: list[dict] = []

    def _resolve_id(raw_id: str) -> dict | None:
        key = (raw_id or "").strip().lower()
        hits = [st for m, st in by_md5.items() if m.startswith(key)] if key else []
        return hits[0] if len(hits) == 1 else None

    def _send_sticker(sticker_id: str):
        if len(planned) >= max_per_turn:
            return {"ok": False, "error": f"每次回复最多只能发送 {max_per_turn} 个表情包，本轮已选满。"}
        st = _resolve_id(sticker_id)
        if not st:
            return {"ok": False, "error": f"未找到可用的表情包 ID：{sticker_id!r}，先用 search_stickers 找，填它返回的 id。"}
        if any(p["md5"] == st["md5"] for p in planned):
            return {"ok": True, "id": st["md5"][:8], "summary": st.get("summary") or st.get("official_desc") or ""}
        planned.append(st)
        return {
            "ok": True,
            "id": st["md5"][:8],
            "summary": st.get("summary") or st.get("official_desc") or "",
            "note": "已选中该表情包，将在本次回复时发出。若只需单发此表情包不发文字，直接输出 [仅表情]；否则正常写出文字回复。",
        }

    tools = [{
        "type": "function",
        "name": "send_sticker",
        "description": (
            "发一个 search_stickers 找到的微信表情包，跟在本次回复的文字后面，也可以单发。多数聊天只回文字："
            "情绪特别到位、接梗斗图、对方刚发了表情包，或对方明确要你发时才用。"
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["sticker_id"],
            "properties": {
                "sticker_id": {"type": "string", "description": "search_stickers 返回的 id"},
            },
        },
    }]

    def _search_stickers(query: str = ""):
        hits = store.search_stickers(query, limit=SEARCH_HITS)
        if not hits:
            return {"stickers": [], "note": "没有对得上的：换几个近义词再搜一次，还没有就别发表情包"}
        return {"stickers": [{"id": h["md5"][:8], "summary": h["summary"] or h["official_desc"], "tags": h["tags"]}
                             for h in hits]}

    tools.append({
        "type": "function",
        "name": "search_stickers",
        "description": "按情绪、画面或关键词找能发的微信表情包，想发表情包先用它。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "几个情绪或场景的近义词，用空格分隔，如 '大笑 开心' 或 '无语 摸鱼'"},
            },
        },
    })
    handlers = {"send_sticker": _send_sticker, "search_stickers": _search_stickers}

    return tools, handlers, planned


def chat_send_cfg(cfg, chat: str, *, resolved=None, can_send: bool = True) -> dict:
    """The chat's [emoji] settings; sending is off where the transport cannot send stickers."""
    ecfg = chat_emoji_cfg(cfg, chat, resolved=resolved)
    return ecfg if can_send else {**ecfg, "send_enabled": False}


def _sends(ctx: TurnContext) -> bool:
    ecfg = chat_send_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_stickers)
    return bool(ecfg["enabled"] and ecfg["send_enabled"] and ctx.store is not None
                and ctx.store.list_stickers(sendable_only=True, ready_only=True, limit=1))


def _ability_text(ctx: TurnContext) -> str:
    """Says so while the tools are held back, or the model promises a sticker it cannot send."""
    ecfg = chat_send_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_stickers)
    wait = on_cooldown(ctx.chat, ctx.store, ecfg, ctx.live_batch, ctx.now)
    return "发微信表情包" + ("（刚发过，这一轮发不了；有人要就说过会儿再发）" if wait else "")


class _EmojiFeature:
    id = "emoji"
    order = 70
    abilities = (Ability("emoji", "发表情包", _ability_text, on=_sends),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        ecfg = chat_send_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_stickers)
        e_tools, e_handlers, planned = (
            build_tools(ctx.chat, ctx.store, ecfg, live_batch=ctx.live_batch, now=ctx.now)
            if ctx.store is not None else ([], {}, [])
        )

        def finish(outcome: TurnOutcome, declined: bool) -> None:
            if planned and not declined and outcome.text:
                outcome.stickers.extend(planned)

        return TurnContribution(
            specs=e_tools,
            handlers=e_handlers,
            shown_in_steps=False,
            finish=finish,
            finish_order=20,
            clean_text=clean_reply,
        )


register_reply_feature(_EmojiFeature())
