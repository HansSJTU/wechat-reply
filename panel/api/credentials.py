"""Credentials in /agent: API keys and plugin secrets in secrets/keys.toml, checking a site's login, and
the sites' QR logins (start, poll, cancel) and logouts."""
import os
from urllib.parse import quote

import ai
from ai import keys as ai_keys
from panel.api import config as config_api
from panel.api import shared, sources
from wxbot import features
from wxbot.core.config import CONFIG_LOCK, load_config
from wxbot.core.paths import ROOT
from wxbot.infra import runtime


def _secret_owner(name: str, cfg: dict):
    """What a paste-managed secret belongs to: ("source", id), ("provider", id), or ("plugin", id);
    None for QR-only site keys or unknown keys."""
    for src in sources.all_sources().values():
        if src.auth.paste and src.auth.paste["key"] == name:
            return "source", src.id
    for pid, p in ai.providers(cfg).items():
        if p["key"] == name:
            return "provider", pid
    for pl in features.attachables().values():
        if name in {c["key"] for c in pl.secrets}:
            return "plugin", pl.id
    return None


def save_secret(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Store (or with `remove` delete) one credential in secrets/keys.toml: a model provider's API key,
    a plugin's credential, or a source's pasted credential (Zhihu's fallback cookie, 高德's key; QR-only sites reject paste)."""
    name = str(body.get("key") or "")
    with CONFIG_LOCK:
        cfg = load_config(os.path.join(root, "config.toml"))
    owner = _secret_owner(name, cfg)
    if not owner:
        if sources.is_auth_key(name):
            raise ValueError("该平台不支持手动保存 Cookie，请使用扫码登录或退出登录")
        raise ValueError("未知的密钥")
    if ai_keys.in_env(name):
        raise ValueError(f"{name} 由环境变量提供（优先于文件），请改环境变量")
    kind, oid = owner
    raw = "" if body.get("remove") else str(body.get("value") or "").strip()
    if kind == "source" and raw:
        src = sources.get(oid)
        value = src.auth.clean_paste(raw) if src.auth.clean_paste else raw
    else:
        value = raw
    if not value and not body.get("remove"):
        raise ValueError("没有可保存的内容")
    if kind == "source":
        src = sources.get(oid)
        if src.auth.qr_cancel:
            src.auth.qr_cancel("")
    ai_keys.set_value(name, value)
    st = shared.get_store(db_path)
    if kind == "source":
        runtime.forget_error(src.id, st)
        st.set_state(sources.CHECK_KEY + src.id, None)  # previous check was for the old cookie
    elif kind == "provider":
        runtime.forget_error("video", st)  # a key error there was likely this one
    return {"ok": True, "config": config_api.config_view(root=root, db_path=db_path)}


def check_source(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Check a 系统插件's stored login (or anonymous access): does reading work?"""
    src = sources.get(body.get("source"))
    if not src or not src.auth.check:
        raise ValueError("这个系统插件没有登录检测")
    res = sources.check(src, shared.get_store(db_path))
    return {"ok": True, "check": res, "config": config_api.config_view(root=root, db_path=db_path)}


def _qr_svg(url: str) -> str:
    """Render `url` as a self-contained SVG QR code (crisp in light and dark modes)."""
    import io

    import segno

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", xmldecl=False, omitsize=True, scale=5, border=2,
                                    light="#ffffff", dark="#111111")
    return buf.getvalue().decode("utf-8")


def _check_auth_writable(src: sources.Configurable) -> None:
    for name in src.auth.keys:
        if ai_keys.in_env(name):
            raise ValueError(f"{name} 由环境变量提供（优先于文件），请改环境变量")


def _qr_source(body: dict | None, *, writable: bool = True) -> sources.Configurable:
    sid = str((body or {}).get("source") or "").strip()
    src = sources.get(sid)
    if not src:
        raise ValueError(f"未知的系统插件：{sid!r}")
    if not src.auth.has_qr:
        raise ValueError(f"「{src.name}」不支持扫码登录")
    if writable:
        _check_auth_writable(src)
    return src


def source_qr_start(body: dict | None = None) -> dict:
    """Start QR login for a content source: returns `{ok, source, token, image}` (SVG data URI),
    `{ok, source, token, mode: "window", image: "", detail}` for a macOS native login window,
    or `{ok, source, token, mode: "remote", width, height, image: "", detail}` for Linux remote login."""
    src = _qr_source(body)
    res = src.auth.qr_start()
    token = str(res.get("token") or "").strip()
    if not token:
        raise RuntimeError(f"申请{src.name}登录二维码失败（缺少 token）")
    mode = str(res.get("mode") or "")
    if mode == "window":
        return {
            "ok": True,
            "source": src.id,
            "token": token,
            "mode": "window",
            "image": "",
            "detail": str(res.get("detail") or ""),
        }
    if mode == "remote":
        return {
            "ok": True,
            "source": src.id,
            "token": token,
            "mode": "remote",
            "width": int(res.get("width") or 920),
            "height": int(res.get("height") or 680),
            "image": "",
            "detail": str(res.get("detail") or ""),
        }
    if url := str(res.get("url") or "").strip():
        return {"ok": True, "source": src.id, "token": token,
                "image": "data:image/svg+xml;charset=utf-8," + quote(_qr_svg(url))}
    raise RuntimeError(f"申请{src.name}登录二维码失败（无效的二维码内容）")


def source_qr_frame(body: dict) -> dict:
    """Wait briefly for the next remote-login browser screencast frame (`{ok, state, changed, seq, ...}`)."""
    src = _qr_source(body)
    if not src.auth.qr_frame:
        raise ValueError(f"「{src.name}」不支持远程登录画面")
    token = str((body or {}).get("token") or "").strip()
    raw_after = (body or {}).get("after", 0)
    if isinstance(raw_after, bool) or not isinstance(raw_after, int) or raw_after < 0:
        raise ValueError("无效的帧序号")
    res = src.auth.qr_frame(token, raw_after)
    return {"ok": True, **res}


def source_qr_input(body: dict) -> dict:
    """Forward sanitized mouse/wheel/keyboard events to an active remote-login browser session."""
    src = _qr_source(body)
    if not src.auth.qr_input:
        raise ValueError(f"「{src.name}」不支持远程登录交互")
    token = str((body or {}).get("token") or "").strip()
    events = (body or {}).get("events")
    if not isinstance(events, list):
        raise ValueError("events 必须是数组")
    res = src.auth.qr_input(token, events)
    return {"ok": True, **res}


def source_qr_cancel(body: dict | None = None) -> dict:
    """Cancel an active QR/window login session (e.g. close a native login window)."""
    src = _qr_source(body, writable=False)
    if src.auth.qr_cancel:
        src.auth.qr_cancel(str((body or {}).get("token") or "").strip())
    return {"ok": True}


def source_qr_poll(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Poll QR login state for a source; the site module saves its own session on `ok`, then we run `check_login`."""
    src = _qr_source(body)
    token = str((body or {}).get("token") or "").strip()
    res = src.auth.qr_poll(token)
    state = res.get("state")
    if state != "ok":
        return {"ok": True, "state": state, "detail": str(res.get("detail") or "")}
    st = shared.get_store(db_path)
    if src.auth.on_login:
        src.auth.on_login(st)
    runtime.forget_error(src.id, st)
    chk = sources.check(src, st) if src.auth.check else {"ok": True, "detail": str(res.get("detail") or "登录成功")}
    return {"ok": True, "state": "ok", "detail": chk["detail"], "check": chk,
            "config": config_api.config_view(root=root, db_path=db_path)}


def logout_source(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Remove stored login keys for a content source (refused when provided via environment variables)."""
    sid = str((body or {}).get("source") or "").strip()
    src = sources.get(sid)
    if not src or not src.auth.keys:
        raise ValueError("这个系统插件没有账号登录")
    _check_auth_writable(src)
    st = shared.get_store(db_path)
    if src.auth.qr_cancel:
        src.auth.qr_cancel("")
    if src.auth.on_logout:
        src.auth.on_logout(st)
    ai_keys.set_values({k: "" for k in src.auth.keys})
    runtime.forget_error(src.id, st)
    st.set_state(sources.CHECK_KEY + src.id, None)
    return {"ok": True, "config": config_api.config_view(root=root, db_path=db_path)}


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {}
POST = {
    "/api/agent/secret": save_secret,
    "/api/agent/source/check": check_source,
    "/api/agent/source/qr/start": source_qr_start,
    "/api/agent/source/qr/poll": source_qr_poll,
    "/api/agent/source/qr/cancel": source_qr_cancel,
    "/api/agent/source/qr/frame": source_qr_frame,
    "/api/agent/source/qr/input": source_qr_input,
    "/api/agent/source/logout": logout_source,
}
