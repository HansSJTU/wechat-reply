"""Recorded messages for tests of the chat view: what the transport, the pipeline and the judge leave in bot.db."""
import json
import os

from wxbot.core.store import Store


def record(where, messages=(), stt=(), decisions=()):
    """Write `messages` (a transport's events) to the bot.db of `where` (a folder, or an open Store), each linked to the
    history row of its local_id when there is one. stt: how voices were heard, {key: the clip's file name, ...};
    decisions: the judge's verdicts, {chat, ids, verdict, ...}, kept with the last of `ids`."""
    st = where if isinstance(where, Store) else Store(os.path.join(where, "bot.db"))
    try:
        rows = {(chat, lid): mid for mid, chat, lid in st.db.execute(
            "select id, chat, json_extract(meta, '$.local_id') from messages where meta is not null") if lid is not None}
        for ev in messages:
            if (mid := rows.get((ev["chat"], ev.get("local_id")))) is not None:
                st.event_recorded(st.event_add(ev), mid)
            else:
                st.event_add(ev)
        events = [(eid, json.loads(ev)) for eid, ev in st.db.execute("select id, event from events")]
        for r in stt:
            st.event_heard(next(i for i, ev in events if os.path.basename(ev.get("voice_path") or "") == r["key"]), r)
        for r in decisions:
            st.event_decided(next(i for i, ev in events if (ev["chat"], ev.get("local_id")) == (r["chat"], r["ids"][-1])), r)
    finally:
        if st is not where:
            st.db.close()
