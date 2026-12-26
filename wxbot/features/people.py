"""Members of a group by what they are called: the reply model writes names, an @ needs the member's ID.

A person is {"id", "name"}: `id` "" when it can't be told whom the name means; `name` as the chat log shows them."""
import re

LABEL = re.compile(r"^(.+)（([^（）]+)）$")  # transport.base.member_label: 原名（群昵称）
MAX_PEOPLE = 20
EVERYONE = frozenset(("全群", "大家", "所有人", "全体", "全体成员", "各位", "all"))  # nobody in particular: said to the group, no @
_ID = re.compile(r"[A-Za-z0-9_@.-]{1,128}")


def normalize(name) -> str:
    """Lowercase, whitespace collapsed: for exact matching."""
    return " ".join(str(name or "").split()).lower()


def name_forms(raw: str, *, exclude_norm: str = "") -> list[str]:
    """Normalized forms of a member's name, `原名（群昵称）` expanded into its parts too."""
    s = " ".join(str(raw or "").split())
    m = LABEL.match(s)
    forms = map(normalize, [s, *(m.groups() if m else ())])
    return list(dict.fromkeys(f for f in forms if f and f != exclude_norm))


def called(person: dict) -> str:
    """What to call them in a message: the 群昵称 everybody sees, else the name."""
    m = LABEL.match(person["name"])
    return m[2] if m else person["name"]


def check(people) -> list[dict]:
    """`people` as a panel sends them, each once; ValueError for what is none."""
    if not isinstance(people, list) or len(people) > MAX_PEOPLE:
        raise ValueError(f"最多 {MAX_PEOPLE} 个人")
    out = {}
    for p in people:
        uid, name = (str((p if isinstance(p, dict) else {}).get(k) or "").strip() for k in ("id", "name"))
        if not name or len(name) > 100 or (uid and not _ID.fullmatch(uid)):
            raise ValueError("成员不对")
        out.setdefault(uid or name, {"id": uid, "name": name})
    return list(out.values())


def merged(*lists) -> list[dict]:
    """The people of all of `lists`, each once."""
    return list({p["id"] or p["name"]: p for who in lists for p in who}.values())


def speaker(ctx) -> dict | None:
    """Who the reply answers: the last one in its batch to speak to the bot, else the last to speak."""
    said = [e for e in ctx.live_batch if e.get("sender") and not e.get("is_self")]
    ev = next(reversed([e for e in said if e.get("mentions_me") or e.get("quotes_me")] or said), None)
    return {"id": ev["sender"], "name": ev.get("sender_name") or ev["sender"]} if ev else None


def find(ctx, names) -> list[dict]:
    """The members `names` mean. `原名（群昵称）` goes by the whole of it, then 原名, and only then the 群昵称, which others
    may have too; each first among those the messages being answered are from or @, then in the whole group."""
    near: dict[str, list[str]] = {}
    for ev in ctx.live_batch:
        if ev.get("sender") and not ev.get("is_self"):
            near.setdefault(ev["sender"], []).append(ev.get("sender_name") or "")
        if (q := ev.get("quote") or {}).get("sender_id"):
            near.setdefault(q["sender_id"], []).append(q.get("sender") or "")
        for uid in ev.get("mentioned_ids") or ():
            near.setdefault(uid, [])
    known: dict[str, list[str]] = {}
    group = None

    def called_so(form: str, ids) -> list[str]:
        for uid in ids:
            if uid not in known:
                known[uid] = [k for k in (*near.get(uid, ()), *(ctx.member_names(uid) if ctx.member_names else ())) if k]
        return [uid for uid in ids if any(form in name_forms(k) for k in known[uid])]

    def match(name: str) -> dict | None:
        nonlocal group
        for form in name_forms(name):
            if not (hits := called_so(form, near)):
                if group is None:
                    group = [u for u in (ctx.group_members() if ctx.group_members else ()) if u not in near]
                hits = called_so(form, group)
            if hits:  # more than one: it can't be told which
                return {"id": hits[0], "name": known[hits[0]][0]} if len(hits) == 1 else None
        return None

    out = {}
    for raw in names or ():
        if not (name := " ".join(str(raw or "").split()).lstrip("@＠").strip()[:100]) or name.lower() in EVERYONE:
            continue
        p = (speaker(ctx) if name in ("我", "自己", "本人") else match(name)) or {"id": "", "name": name}
        out.setdefault(p["id"] or p["name"], p)
    return list(out.values())[:MAX_PEOPLE]
