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
SEND_INSTRUCTIONS = (
    "你可以使用 send_sticker 发送一个微信表情包（每次回复最多 1 个）。"
    "绝大多数正常聊天只回文字即可，不要每句都发表情包；"
    "只有在情绪特别到位、接梗斗图、对方刚发了表情包，或对方明确让你发表情包时才调用 send_sticker。"
    "可以一边调用 send_sticker 一边正常回复文字（先发文字再发表情包）；"
    "如果只想单发这个表情包不发文字，调用 send_sticker 后直接只输出 [仅表情]。"
    "如果最终决定不回复（输出 [不回]），不要调用 send_sticker。"
)


def _format_catalog_line(st: dict) -> str:
    desc = (st.get("summary") or st.get("official_desc") or "").strip()
    tags = (st.get("tags") or "").strip()
    tag_part = f" [{tags}]" if tags and tags != desc else ""
    return f"- {st['md5'][:8]}：{desc}{tag_part}"


def build_tools(chat: str, store, ecfg: dict, live_batch: list[dict] | None = None,
                now: float | None = None) -> tuple[list[dict], dict, str, str, list[dict]]:
    """Return `(tools, handlers, instructions, catalog_context, planned_stickers)` for one reply turn.
    Returns empty tools/instructions when sending is disabled, on cooldown, or catalog is empty."""
    none = [], {}, "", "", []
    if not ecfg["enabled"] or not ecfg["send_enabled"]:
        return none
    now = time.time() if now is None else now
    replying_to_sticker = any(ev.get("type") == "emoji" for ev in (live_batch or ()))
    min_gap = float(ecfg["reply_to_sticker_cooldown_seconds" if replying_to_sticker else "min_gap_seconds"])
    max_per_turn = int(ecfg["max_per_turn"])
    sent, last_sent = store.sticker_sends(chat, now - 3600)
    if sent >= int(ecfg["max_per_hour"]) or now - last_sent < min_gap:
        return none

    all_ready = store.list_stickers(sendable_only=True, ready_only=True, limit=500)
    if not all_ready:
        return none

    shown = all_ready[:int(ecfg["inline_catalog_limit"])]
    lines = [_format_catalog_line(st) for st in shown]
    extra_count = len(all_ready) - len(shown)
    header = f"【可用微信表情包（共 {len(all_ready)} 个，仅作选用参考）】"
    if extra_count > 0:
        lines.append(f"（另有 {extra_count} 个未列出，可调用 search_stickers 按情绪或关键词搜索）")
    catalog_context = header + "\n" + "\n".join(lines)

    by_md5 = {st["md5"]: st for st in all_ready}
    planned: list[dict] = []

    def _resolve_id(raw_id: str) -> dict | None:
        key = (raw_id or "").strip().lower()
        hits = [st for m, st in by_md5.items() if m.startswith(key)] if key else []
        return hits[0] if len(hits) == 1 else None

    def _send_sticker(sticker_id: str, reason: str = ""):
        if len(planned) >= max_per_turn:
            return {"ok": False, "error": f"每次回复最多只能发送 {max_per_turn} 个表情包，本轮已选满。"}
        st = _resolve_id(sticker_id)
        if not st:
            return {"ok": False, "error": f"未找到可用的表情包 ID：{sticker_id!r}，请从列表或 search_stickers 结果中选择。"}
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
        "description": "选中一个微信表情包随本次回复一起发送（或配合输出 [仅表情] 单发）。仅在情绪/语境很契合时使用。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["sticker_id", "reason"],
            "properties": {
                "sticker_id": {"type": "string", "description": "表情包 ID（8 位短 ID 或 32 位 MD5，来自可用表情包列表或 search_stickers）"},
                "reason": {"type": "string", "description": "简短说明为什么选这个表情包"},
            },
        },
    }]
    handlers = {"send_sticker": _send_sticker}

    if extra_count > 0:
        def _search_stickers(query: str = "", limit: int = 10):
            hits = store.search_stickers(query, limit=max(1, min(20, int(limit or 10))))
            return {"stickers": [{"id": h["md5"][:8], "summary": h["summary"] or h["official_desc"], "tags": h["tags"]}
                                 for h in hits]}

        tools.append({
            "type": "function",
            "name": "search_stickers",
            "description": "按情绪、画面或关键词搜索更多可用的微信表情包。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["query", "limit"],
                "properties": {
                    "query": {"type": "string", "description": "情绪或场景关键词，用空格分隔，如 '大笑 嘲笑' 或 '无语 摸鱼'"},
                    "limit": {"type": "integer", "description": "返回数量上限（1-20）"},
                },
            },
        })
        handlers["search_stickers"] = _search_stickers

    return tools, handlers, SEND_INSTRUCTIONS, catalog_context, planned


def chat_send_cfg(cfg, chat: str, *, resolved=None, can_send: bool = True) -> dict:
    """The chat's [emoji] settings; sending is off where the transport cannot send stickers."""
    ecfg = chat_emoji_cfg(cfg, chat, resolved=resolved)
    return ecfg if can_send else {**ecfg, "send_enabled": False}


def _sends(ctx: TurnContext) -> bool:
    ecfg = chat_send_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_stickers)
    return bool(ecfg["enabled"] and ecfg["send_enabled"] and ctx.store is not None
                and ctx.store.list_stickers(sendable_only=True, ready_only=True, limit=1))


class _EmojiFeature:
    id = "emoji"
    order = 70
    abilities = (Ability("emoji", "发表情包", "发微信表情包", on=_sends),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        ecfg = chat_send_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_stickers)
        e_tools, e_handlers, e_guide, e_ctx, planned = (
            build_tools(ctx.chat, ctx.store, ecfg, live_batch=ctx.live_batch, now=ctx.now)
            if ctx.store is not None else ([], {}, "", "", [])
        )

        def finish(outcome: TurnOutcome, declined: bool) -> None:
            if planned and not declined and outcome.text:
                outcome.stickers.extend(planned)

        return TurnContribution(
            specs=e_tools,
            handlers=e_handlers,
            guide=e_guide,
            context=e_ctx,
            shown_in_steps=False,
            finish=finish,
            finish_order=20,
            clean_text=clean_reply,
        )


register_reply_feature(_EmojiFeature())
