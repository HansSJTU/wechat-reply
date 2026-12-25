"""A chat's reminders and watch items in /agent."""
import time

from panel.api import shared
from wxbot import features
from wxbot.core.config import chat_llm_cfg, chat_timezone
from wxbot.core.cron import CronError
from wxbot.core.cron import build_rule as build_cron_rule
from wxbot.core.lunar import next_trigger_at, parse_local_iso, parse_lunar_iso, repeat_rule
from wxbot.features import memory


def _build_repeat_rule(body: dict) -> dict | None:
    adv = body.get("advance_days", [0])
    if isinstance(adv, str):  # "7,1,0" typed in the form
        adv = [int(x) for x in adv.split(",") if x.strip().isdigit()]
    return repeat_rule((body.get("repeat_type") or "").strip(), int(body.get("hour", 8)), int(body.get("minute", 0)),
                       weekday=int(body.get("weekday", 0)), month=int(body.get("month", 1)),
                       day=int(body.get("day", 1)), is_leap=bool(body.get("is_leap", False)), advance_days=adv)


def mutate_reminder(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    action = body.get("action")
    chat = (body.get("chat") or "").strip()
    tz = chat_timezone(cfg, chat, resolved=profiles)

    if action == "delete":
        rem = st.get_reminder(int(body["id"]))
        if rem and rem.get("source_key"):  # a watcher row: deleting it would let the next poll re-add it
            return {"ok": st.update_reminder(rem["id"], status="disabled")}
        return {"ok": st.delete_reminder(int(body["id"]))}
    if action == "toggle":
        rem = st.get_reminder(int(body["id"]))
        if not rem:
            raise ValueError("没有这条提醒，可能已经删掉了")
        new_status = "disabled" if rem["status"] == "pending" else "pending"
        upd = {"status": new_status}
        if new_status == "pending" and (not rem["trigger_at"] or rem["trigger_at"] <= time.time()):
            if not rem["repeat_rule"]:  # re-enabling would fire (or expire) at once
                raise ValueError("这个一次性提醒的时间已经过了，请新建一个")
            nxt = next_trigger_at(rem["repeat_rule"], rem["calendar_type"], tz, time.time())
            if not nxt:
                raise ValueError("无法计算下一次触发时间")
            upd["trigger_at"] = nxt
        return {"ok": st.update_reminder(rem["id"], **upd), "status": new_status}

    if action == "add":
        title = (body.get("title") or "").strip()
        if not chat or not title:
            raise ValueError("请填写提醒的事项")
        kind = body.get("kind") or "explicit"
        cal = body.get("calendar_type") or "solar"
        cal = cal if cal in ("solar", "lunar") else "solar"
        if (body.get("repeat_type") or "").strip() == "cron":
            gap = float((cfg.get("proactive") or {}).get("cron_min_gap_minutes", 30))
            try:
                rule, trig = build_cron_rule(body.get("cron_expr") or "", tz, time.time(), gap)
            except CronError as e:
                raise ValueError(f"cron 表达式无效：{e}") from None
            cal = "solar"
        else:
            rule = _build_repeat_rule(body)
            if rule is not None:
                trig = next_trigger_at(rule, cal, tz, time.time())
            elif cal == "lunar":
                trig = parse_lunar_iso(body.get("trigger_local") or "", tz, default_hour=8,
                                       is_leap=bool(body.get("is_leap", False)))
            else:
                trig = parse_local_iso(body.get("trigger_local") or "", tz, default_hour=8)
        if trig is None:
            raise ValueError("请填写有效的触发时间或周期规则")
        if rule is None and trig < time.time() - 60:
            raise ValueError("触发时间已经过了（按该群时区），请填一个将来的时间")
        look_up = bool(body.get("look_up", False)) and kind != "anniversary"
        if look_up and (err := memory.look_up_error(chat_llm_cfg(cfg, chat, resolved=profiles), rule, tz)):
            raise ValueError(err)
        rid = st.add_reminder(
            chat=chat,
            kind=kind if kind in ("explicit", "implicit", "anniversary") else "explicit",
            title=title,
            trigger_at=trig,
            target_who=(body.get("target_who") or "").strip(),
            calendar_type=cal,
            repeat_rule=rule,
            pre_check=bool(body.get("pre_check", kind != "anniversary")),
            allow_quiet_hours=bool(body.get("allow_quiet_hours", False)),
            context_note=(body.get("context_note") or "").strip(),
            payload={"look_up": True} if look_up else None,
        )
        return {"ok": True, "id": rid, "trigger_at": trig}
    raise ValueError(f"unknown action: {action}")


def mutate_watch(body: dict, db_path: str | None = None) -> dict:
    st = shared.get_store(db_path)
    action = body.get("action")
    if action == "delete":
        item = st.get_watch_item(int(body["id"]))
        if item is None or not st.delete_watch_item(item["id"]):
            return {"ok": False}
        if plug := features.attachable(item["watcher"]):
            plug.watch_item_deleted(st, item)
        return {"ok": True}
    if action == "toggle":
        wid = int(body["id"])
        return {"ok": st.update_watch_item(wid, enabled=bool(body.get("enabled", True)))}
    if action == "who":  # 盯消息: whom a task is for
        item = st.get_watch_item(int(body["id"]))
        if item is None or item["watcher"] != "watch":
            return {"ok": False}
        features.attachable("watch").set_who(st, item, body.get("who"))
        return {"ok": True}
    if action == "upsert":
        chat = (body.get("chat") or "").strip()
        watcher = (body.get("watcher") or "").strip()
        key = (body.get("item_key") or "").strip()
        plug = features.attachable(watcher)
        if not chat or not plug or not plug.supports_watch_items or not key:
            allowed = ", ".join(p.id for p in features.attachables().values() if p.supports_watch_items)
            raise ValueError(f"chat, watcher ({allowed}), and item_key required")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        key, label, params = plug.normalize_watch_item(key, label=(body.get("label") or "").strip(), params=params)
        rows = st.list_watch_items(chat, watcher=watcher)
        raw_id = body.get("id")
        old = next((r for r in rows if (str(r["id"]) == str(raw_id) if raw_id else r["item_key"] == key)), None)
        params = plug.watch_item_changed(old["params"], params) if old else params
        if raw_id is not None and raw_id != "" and not isinstance(raw_id, bool):
            wid = int(raw_id)
            if not any(row["id"] == wid for row in st.list_watch_items(chat, watcher=watcher)):
                raise ValueError("记录不存在或不属于当前会话")
            if not st.update_watch_item(wid, item_key=key, label=label, params=params,
                                        enabled=bool(body.get("enabled", True))):
                raise ValueError("记录不存在或不属于当前会话")
            return {"ok": True, "id": wid, "item_key": key}
        if watcher == "fortune":
            if any(row["item_key"] == key for row in st.list_watch_items(chat, watcher=watcher)):
                raise ValueError("该成员或姓名的生辰档案已存在，请点击对应行的「编辑」修改")
        wid = st.upsert_watch_item(chat, watcher, key, label=label, params=params,
                                   enabled=bool(body.get("enabled", True)))
        return {"ok": True, "id": wid, "item_key": key}
    raise ValueError(f"unknown action: {action}")


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {}
POST = {
    "/api/agent/reminder": mutate_reminder,
    "/api/agent/watch": mutate_watch,
}
