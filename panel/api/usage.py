"""/agent 用量统计 over bot.db (panel/usage_stats.py), chats named as in the chat list."""
from panel import usage_stats
from panel.api import shared


def get_usage_stats(db_path: str | None = None, **filters) -> dict:
    """/agent 统计 over bot.db (usage_stats.summarize), chats named as in the chat list."""
    st = shared.get_store(db_path)
    names = {**(st.get_state("chat_names", {}) or {}),
             **{c: v["name"] for c, v in shared.chat_name_map().items() if v.get("name")}}
    return usage_stats.summarize(st, chat_names=names, **filters)


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/usage": lambda q: get_usage_stats(  # chat: none = every chat; __global__ = background calls (chat "")
        days=int(q.get("days", 14)), day=q.get("day", ""), kind=q.get("kind", ""), feature=q.get("feature", ""),
        model=q.get("model", ""), chat="" if q.get("chat") == "__global__" else q.get("chat")),
}
POST = {}
