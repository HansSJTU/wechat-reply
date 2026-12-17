"""WeChat bot account sign-in routes for /agent: live status check and inline QR login (start, poll, cancel)."""
import os

from panel.api import config as config_api
from panel.api import shared
from wxbot.core.config import CONFIG_LOCK, load_config
from wxbot.core.paths import ROOT
from wxbot.transport import base as transport_base
from wxbot.transport.agent_wechat import auth as aw_auth


def _load_cfg(root: str | None = None) -> tuple[str, dict]:
    r = root or ROOT
    with CONFIG_LOCK:
        base_p = os.path.join(r, "config.toml")
        return r, (load_config(base_p) if os.path.exists(base_p) else {})


def _state_meta(db_path: str | None = None) -> tuple[str, dict]:
    st = shared.get_store(db_path)
    bound = str(st.get_state("bot_account") or "").strip()
    names = st.get_state("chat_names", {}) or {}
    return bound, names


def _check_bound(cfg: dict, res: dict, bound: str, names: dict) -> dict:
    """A sign-in as another WeChat account than the one bot.db belongs to is no success: the bot refuses to run
    with it (`_bind_bot_account` in wxbot/app/main.py). Nor does scanning again help: an agent-wechat account takes
    only the WeChat user it first signed in, so the way back is another agent-wechat account, signed in or not."""
    user = str(res.get("username") or "").strip()
    if res.get("state") not in ("ok", "ready", "reconnecting", "needs_login") or not bound or not user or user == bound:
        return res
    want, got = (f"{n}（{u}）" if n and n != u else u
                 for n, u in ((names.get(bound), bound), (res.get("nickname"), user)))
    name = aw_auth.account_of(cfg, bound)
    fix = (f"请把下面的「agent-wechat 账号」改成 {name}" if name else
           "重新扫码换不了号：先在运行 agent-wechat 的电脑的终端里运行 wx accounts create --alias assistant，"
           "再把下面的「agent-wechat 账号」改成 assistant，然后扫码")
    return {**res, "state": "wrong_account", "authenticated": False,
            "detail": f"面板数据属于助手号 {want}，现在用的 agent-wechat 账号属于 {got}，机器人不会用它工作。{fix}，最后重启机器人"}


def wechat_status(q: dict | None = None, *, root: str | None = None, db_path: str | None = None) -> dict:
    """Current WeChat transport and sign-in status for the /agent login screen and settings views."""
    _, cfg = _load_cfg(root)
    bound, names = _state_meta(db_path)
    kind = transport_base.kind(cfg)
    if kind != "agent-wechat":
        return {"ok": True, "transport": kind, "state": "local", "authenticated": True, "bound_account": bound}
    res = _check_bound(cfg, aw_auth.account_status(cfg, chat_names=names), bound, names)
    return {"ok": True, **res, "bound_account": bound}


def wechat_qr_start(body: dict | None = None, *, root: str | None = None, db_path: str | None = None) -> dict:
    """Start or resume an inline WeChat QR login operation on agent-wechat."""
    r, cfg = _load_cfg(root)
    if transport_base.kind(cfg) != "agent-wechat":
        raise ValueError("当前连接方式不是 agent-wechat，无需在此扫码登录")
    bound, names = _state_meta(db_path)
    force_qr = bool((body or {}).get("force_qr"))
    res = _check_bound(cfg, aw_auth.qr_start(cfg, force_qr=force_qr, chat_names=names), bound, names)
    out = {"ok": True, **res, "bound_account": bound}
    if res.get("state") == "ok":
        out["config"] = config_api.config_view(root=r, db_path=db_path)
    return out


def wechat_qr_poll(body: dict | None = None, *, root: str | None = None, db_path: str | None = None) -> dict:
    """Poll an active inline WeChat QR login operation."""
    r, cfg = _load_cfg(root)
    if transport_base.kind(cfg) != "agent-wechat":
        raise ValueError("当前连接方式不是 agent-wechat")
    token = str((body or {}).get("token") or "").strip()
    bound, names = _state_meta(db_path)
    res = _check_bound(cfg, aw_auth.qr_poll(cfg, token, chat_names=names), bound, names)
    out = {"ok": True, **res, "bound_account": bound}
    if res.get("state") == "ok":
        out["config"] = config_api.config_view(root=r, db_path=db_path)
    return out


def wechat_qr_cancel(body: dict | None = None, *, root: str | None = None) -> dict:
    """Cancel an active inline WeChat QR login operation."""
    _, cfg = _load_cfg(root)
    if transport_base.kind(cfg) != "agent-wechat":
        return {"ok": True}
    token = str((body or {}).get("token") or "").strip()
    if not token:
        return {"ok": True}
    return aw_auth.qr_cancel(cfg, token)


def wechat_logout(body: dict | None = None, *, root: str | None = None, db_path: str | None = None) -> dict:
    """Sign the configured agent-wechat account out of WeChat."""
    r, cfg = _load_cfg(root)
    if transport_base.kind(cfg) != "agent-wechat":
        raise ValueError("当前连接方式不是 agent-wechat")
    bound, names = _state_meta(db_path)
    res = _check_bound(cfg, aw_auth.logout(cfg, chat_names=names), bound, names)
    return {"ok": True, **res, "bound_account": bound, "config": config_api.config_view(root=r, db_path=db_path)}


GET = {
    "/api/agent/wechat/status": wechat_status,
}
POST = {
    "/api/agent/wechat/qr/start": wechat_qr_start,
    "/api/agent/wechat/qr/poll": wechat_qr_poll,
    "/api/agent/wechat/qr/cancel": wechat_qr_cancel,
    "/api/agent/wechat/logout": wechat_logout,
}
