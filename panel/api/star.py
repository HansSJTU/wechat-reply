"""The two GitHub Star invitations. Only an explicit click can star the fixed project."""
import json
import os
import subprocess
import time

from panel.api import shared

# Unset until the first card is answered, then {"closed_at": time}, "starred" or "dismissed".
_KEY = "panel.star_invite"
_FIRST_REPLIES = 10
_SECOND_REPLIES = 100
_SECOND_AFTER = 5 * 86400  # seconds since the first card was closed
_REPO = "HansSJTU/wechat-reply"
_OWNER, _NAME = _REPO.split("/")
_QUERY = (f'query {{ viewer {{ login }} repository(owner: "{_OWNER}", name: "{_NAME}") '
          '{ viewerHasStarred } }')
# Messages are appended. The panel polls every ten seconds; only scan older history on first use.
_count_cache = (None, 0, 0)


def _replies(st) -> int:
    global _count_cache
    with st.lock:
        store, last, total = _count_cache
        if store is not st:
            last = total = 0
        # Same unit as Store.replies_since (one reply even for multi-page images), excluding
        # manual sends, unconfirmed deliveries and proactive pushes.
        newest, added = st.db.execute("""
            select max(id), count(*) filter (where role = 'assistant'
                and (meta is null or json_valid(meta))
                and json_extract(meta, '$.type') is not 'emoji'
                and not coalesce(json_extract(meta, '$.paired'), 0)
                and not coalesce(json_extract(meta, '$.manual'), 0)
                and not coalesce(json_extract(meta, '$.uncertain'), 0)
                and json_extract(meta, '$.proactive') is null)
            from messages where id > ?
        """, (last,)).fetchone()
        _count_cache = (st, newest or last, total + added)
        return total + added


def invitation() -> dict | None:
    st = shared.get_store()
    decision = st.get_state(_KEY)
    closed_at = decision.get("closed_at") if isinstance(decision, dict) else None
    if decision is None:
        stage, needed = "sidebar", _FIRST_REPLIES
    elif isinstance(closed_at, (int, float)) and time.time() - closed_at >= _SECOND_AFTER:
        stage, needed = "overview", _SECOND_REPLIES
    else:  # decided, too soon, or a value this version doesn't know: it must not fail /api/chats
        return None
    replies = _replies(st)
    return {"stage": stage, "replies": replies} if replies >= needed else None


def _gh(*args: str) -> bytes | None:
    """Never prompt for login, pass chat data or expose CLI diagnostics to the browser."""
    try:
        return subprocess.run(
            ["gh", "api", "--hostname", "github.com", *args],
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _account() -> dict:
    raw = _gh("graphql", "-f", f"query={_QUERY}")
    if raw:
        try:
            data = json.loads(raw)["data"]
            login = data["viewer"]["login"]
            starred = data["repository"]["viewerHasStarred"]
            if isinstance(login, str) and login and isinstance(starred, bool):
                return {"mode": "starred"} if starred else {"mode": "gh", "login": login}
        except (ValueError, TypeError, KeyError):
            pass
    return {"mode": "web"}


def star_status(body: dict) -> dict:
    offer = invitation()
    if not offer or offer["stage"] != body.get("stage"):
        return {"mode": "hidden"}
    account = _account()
    if account["mode"] == "starred":
        shared.get_store().set_state(_KEY, "starred")
    return account


def star_action(body: dict) -> dict:
    stage, action, login = body.get("stage"), body.get("action"), body.get("login")
    if stage not in ("sidebar", "overview") or action not in ("dismiss", "web", "star"):
        raise ValueError("无效的点星操作")
    if action == "star" and (not isinstance(login, str) or not login):
        raise ValueError("缺少 GitHub 账号")
    st = shared.get_store()
    if action == "web":
        # Opening the project is enough. We cannot observe the browser's GitHub account.
        st.set_state(_KEY, "starred")
        return {"result": "opened"}

    with st.lock:
        offer = invitation()
        if not offer or offer["stage"] != stage:
            return {"result": "hidden"}
        if action == "dismiss":
            st.set_state(_KEY, {"closed_at": time.time()} if stage == "sidebar" else "dismissed")
            return {"result": "dismissed"}
    # The active account may have changed since the invitation appeared.
    account = _account()
    if account["mode"] == "starred" or (
        account.get("login") == login and _gh("-X", "PUT", f"/user/starred/{_REPO}", "--silent") is not None
    ):
        st.set_state(_KEY, "starred")
        return {"result": "starred"}
    # Nothing is decided: the card stays and links to GitHub instead.
    return {"result": "failed"}


# Both require a local JSON request, even the read that launches gh.
GET = {}
POST = {
    "/api/agent/star/status": star_status,
    "/api/agent/star": star_action,
}
