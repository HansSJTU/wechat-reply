"""Panel-facing WeChat sign-in helpers for agent-wechat: account status, QR login start, poll, and cancel."""
import base64
import contextlib
import json
import re
import time
import uuid
from urllib.parse import quote

import httpx

from ...core.log import log
from . import client as client_mod
from .client import ApiError, Client, NoAccountError, call_with_auth, pick_account, unwrap

_TOKEN_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SCANNED_STATES = ("awaiting_approval", "scanned", "confirming", "waiting_for_confirmation", "confirm")
_STATUS_TIMEOUT = 5.0    # the panel waits for these answers: don't hang as long as the client's default
_BUSY_RETRIES = 12       # a cancelled sign-in lets go of the account when its 2 s poll comes round, or a bit later
_BUSY_WAIT = 0.5
# what the daemon's own error codes for a failed sign-in mean to the person at the phone
_LOGIN_FAILURES = {
    "account_identity_mismatch": "扫码的微信号不是这个 agent-wechat 账号原来登录的那个，请用原来的微信号扫码",
    "login_lan_challenge_failed": "同网校验没有通过：手机要能访问运行 agent-wechat 的电脑（连同一个 Wi-Fi、关掉代理），然后重新扫码",
}


class AccountConfigError(ValueError):
    """[wechat] agent_wechat_account doesn't say which of the daemon's accounts is the bot's."""


@contextlib.contextmanager
def _use_client(cfg: dict, client: Client | None = None):
    s = client_mod.settings(cfg)
    if client is not None:
        yield s, client
        return
    c = Client(s["url"], client_mod.load_token(s["url"]))
    try:
        yield s, c
    finally:
        c.http.close()


def _reload_auth(client: Client, url: str) -> bool:
    old = client.headers.get("Authorization")
    client.set_token(client_mod.load_token(url))
    return client.headers.get("Authorization") != old


def _pick_for_panel(client: Client, wanted: str) -> dict:
    """Like `pick_account`, converting CLI `SystemExit` config mismatches into `AccountConfigError`."""
    try:
        return pick_account(client, wanted, timeout=_STATUS_TIMEOUT)
    except SystemExit as e:
        msg = str(e)
        if "multiple accounts" in msg:
            raise AccountConfigError("agent-wechat 中存在多个账号，请先在「系统设定 › 存储与高级」填写要使用的账号名") from None
        if "has no account" in msg:
            raise AccountConfigError(f"agent-wechat 中未找到账号 {wanted!r}，请检查「存储与高级」中的账号设置") from None
        raise AccountConfigError(msg) from None


def split_qr_token(token: str) -> tuple[str, str]:
    raw = str(token or "").strip()
    acc, sep, op_id = raw.partition(":")
    if not sep or not _TOKEN_PART_RE.fullmatch(acc) or not _TOKEN_PART_RE.fullmatch(op_id):
        raise ValueError("无效的扫码会话 token")
    return acc, op_id


def _account_fields(acc: dict, chat_names: dict | None = None) -> dict:
    own = (acc.get("ownUsername") or "").strip()
    nick = (acc.get("nickname") or acc.get("displayName") or "").strip()
    if not nick and own and chat_names:
        nick = str(chat_names.get(own) or "").strip()
    return {
        "account": str(acc.get("id") or ""),
        "alias": str(acc.get("alias") or ""),
        "username": own,
        "nickname": nick,
    }


def account_status(cfg: dict, *, chat_names: dict | None = None, client: Client | None = None) -> dict:
    """One quick status check of the configured agent-wechat account for the /agent panel."""
    with _use_client(cfg, client) as (s, c):
        url = s["url"]
        try:
            acc = call_with_auth(lambda: _pick_for_panel(c, s["account"]),
                                 on_auth_error=lambda: _reload_auth(c, url))
        except NoAccountError:
            return {
                "transport": "agent-wechat",
                "state": "needs_login",
                "authenticated": False,
                "url": url,
                "account": "",
                "alias": s["account"] or "bot",
                "username": "",
                "nickname": "",
            }
        except AccountConfigError as e:
            return {
                "transport": "agent-wechat",
                "state": "config_error",
                "authenticated": False,
                "url": url,
                "detail": str(e),
            }
        except ApiError as e:
            detail = ("agent-wechat 访问令牌无效，请检查 secrets/keys.toml 中的 agent_wechat_token"
                      if e.status in (401, 403)
                      else f"agent-wechat 守护进程返回异常（HTTP {e.status}）")
            return {
                "transport": "agent-wechat",
                "state": "offline",
                "authenticated": False,
                "url": url,
                "detail": detail,
            }
        except httpx.HTTPError:
            return {
                "transport": "agent-wechat",
                "state": "offline",
                "authenticated": False,
                "url": url,
                "detail": f"未连上 agent-wechat 守护进程（{url}）",
            }

        authed = bool(acc.get("authenticated") and (acc.get("ownUsername") or "").strip())
        return {
            "transport": "agent-wechat",
            "state": "ready" if authed else "reconnecting" if acc.get("connection") == "reconnecting" else "needs_login",
            "authenticated": authed,
            "url": url,
            **_account_fields(acc, chat_names),
        }


def _op_detail(op: dict) -> str:
    raw = op.get("reason") or op.get("error") or op.get("message") or op.get("detail") or op.get("result") or ""
    if isinstance(raw, dict):
        raw = raw.get("message") or raw.get("reason") or raw.get("detail") or json.dumps(raw, ensure_ascii=False)
    elif isinstance(raw, list):
        raw = json.dumps(raw, ensure_ascii=False)
    return str(raw or "").strip()


def _op_states(op: dict) -> set[str]:
    """Every word the operation uses for where it is: its state, and a finer phase next to it or in its result."""
    result = op.get("result")
    return {str(d.get(k) or "").strip().lower() for d in (op, result) if isinstance(d, dict)
            for k in ("state", "phase", "stage", "step", "substate")}


def _is_scanned(op: dict) -> bool:
    if _op_states(op) & set(_SCANNED_STATES):
        return True
    msg = _op_detail(op).lower()
    return any(w in msg for w in ("waiting for confirmation", "approve the login", "已扫码", "确认登录"))


def _inspect_operation(client: Client, url: str, account: str, op_id: str,
                       chat_names: dict | None = None) -> dict:
    token = f"{account}:{op_id}"
    op_path = f"/accounts/{quote(account, safe='')}/operations/{quote(op_id, safe='')}"
    op = unwrap(call_with_auth(lambda: client.get(op_path, timeout=8.0),
                               on_auth_error=lambda: _reload_auth(client, url)), "operation")
    st = str(op.get("state") or "").strip().lower()
    if st in ("succeeded", "completed"):
        acc = unwrap(client.get(f"/accounts/{quote(account, safe='')}", timeout=5.0), "account")
        return {
            "state": "ok",
            "token": token,
            "detail": "助手微信号已连接",
            **_account_fields(acc, chat_names),
        }
    if st == "expired":
        return {"state": "expired", "token": token, "detail": "二维码已过期，请点击刷新"}
    if st in ("cancelled", "canceled"):
        return {"state": "canceled", "token": token, "detail": "已取消扫码登录"}
    if st in ("failed", "rejected", "needs_login", "needs_review"):
        raw = _op_detail(op)
        result = op.get("result")
        known = _LOGIN_FAILURES.get(str(result.get("code"))) if isinstance(result, dict) else None
        if known:
            detail = known
        elif st == "rejected":
            detail = "手机端已取消或拒绝本次登录，请重新扫码"
        elif st == "needs_review":
            detail = "微信要求安全验证，请在手机微信按提示完成后重试" + (f"（{raw}）" if raw else "")
        else:
            detail = f"扫码登录未完成：{raw}" if raw else "扫码登录未完成，请刷新二维码重试"
        return {"state": "error", "token": token, "detail": detail}
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    lan = result.get("lanChallenge") == "waiting_for_phone"
    if st == "awaiting_approval" and result.get("qrAvailable") is False:  # a saved device: the phone is asked, no scan
        return {"state": "approve", "token": token, "image": "",
                "detail": "微信正在做同网校验：手机要能访问运行 agent-wechat 的电脑（连同一个 Wi-Fi），再点「登录」"
                if lan else "登录请求已发到助手号的手机微信，请在手机上点「登录」"}
    if "authenticating" in _op_states(op):  # approved on the phone: the QR code is gone, the sign-in is finishing
        return {"state": "authenticating", "token": token, "image": "", "detail": "手机已确认，正在登录…"}

    image = ""
    try:
        png = client.get_bytes(f"{op_path}/qr", 2_000_000, timeout=5.0)
        if png and png.startswith(b"\x89PNG"):
            image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    except ApiError:
        image = ""

    if _is_scanned(op):
        detail = ("微信正在做同网校验：手机要能访问运行 agent-wechat 的电脑（连同一个 Wi-Fi），再点「登录」"
                  if lan else "请在手机微信上确认不是大号后，轻点「登录」")
        return {"state": "scanned", "token": token, "image": image, "detail": detail}
    if image:
        detail = ("微信要求同网校验：手机要能访问运行 agent-wechat 的电脑（连同一个 Wi-Fi），再扫码"
                  if lan else "打开助手号的手机微信「扫一扫」")
        return {"state": "waiting", "token": token, "image": image, "detail": detail}
    return {"state": "loading", "token": token, "image": "", "detail": "正在连接微信获取登录二维码…"}


def _api_error(e: ApiError, url: str) -> dict:
    """What the sign-in screen shows for a refused daemon call: only a daemon that can't be used is `offline`."""
    if e.status in (401, 403):
        return {"state": "offline", "url": url,
                "detail": "agent-wechat 访问令牌无效，请检查 secrets/keys.toml 中的 agent_wechat_token"}
    if e.status >= 500:
        return {"state": "offline", "url": url, "detail": f"agent-wechat 守护进程返回异常（HTTP {e.status}）"}
    if e.status == 409 and e.code == "operation_in_progress":
        return {"state": "error", "detail": "已有一个登录正在进行（可能在另一个标签页或命令行），请先关掉它再刷新"}
    return {"state": "error", "detail": f"agent-wechat 返回错误：{e}"}


def _start_login(client: Client, account: str, body: dict) -> dict:
    """Start a sign-in, waiting briefly for one that was just cancelled to end. One key for every try: a start whose
    answer got lost gives the same operation again, not a second one the daemon refuses."""
    key, lost = uuid.uuid4().hex, False
    for left in range(_BUSY_RETRIES, -1, -1):
        try:
            return unwrap(client.post(f"/accounts/{quote(account, safe='')}/auth/login", body,
                                      key=key, timeout=8.0), "operation")
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            if lost or not left:
                raise
            lost = True
        except ApiError as e:
            if e.status != 409 or e.code != "operation_in_progress" or not left:
                raise
            time.sleep(_BUSY_WAIT)


def qr_start(cfg: dict, *, force_qr: bool = False, timeout: int = 300,
             chat_names: dict | None = None, client: Client | None = None) -> dict:
    """Start (or auto-resume) an agent-wechat login from the /agent panel."""
    with _use_client(cfg, client) as (s, c):
        url = s["url"]
        try:
            items = call_with_auth(lambda: c.get("/accounts", timeout=5.0),
                                   on_auth_error=lambda: _reload_auth(c, url)).get("items") or []
            if not items:
                alias = s["account"] or "bot"
                unwrap(c.post("/accounts", {"alias": alias}, timeout=5.0), "account")
            acc = _pick_for_panel(c, s["account"])
            a = acc["id"]
            if acc.get("authenticated") and (acc.get("ownUsername") or "").strip() and not force_qr:
                return {
                    "state": "ok",
                    "detail": "助手微信号已连接",
                    **_account_fields(acc, chat_names),
                }
            op = _start_login(c, a, {"strategy": "qr" if force_qr else "auto", "timeoutSeconds": timeout,
                                     "qrRefresh": {"mode": "auto", "maxRefreshes": 3}})
            op_id = str(op.get("id") or "").strip()
            if not op_id:
                raise RuntimeError("agent-wechat 未返回登录任务 ID")
            try:
                return _inspect_operation(c, url, a, op_id, chat_names=chat_names)
            except (ApiError, httpx.HTTPError):  # it did start: the panel polls it (and can cancel it) by its token
                return {"state": "loading", "token": f"{a}:{op_id}", "image": "", "detail": "正在连接微信获取登录二维码…"}
        except AccountConfigError as e:
            return {"state": "config_error", "url": url, "detail": str(e)}
        except ApiError as e:
            return _api_error(e, url)
        except httpx.HTTPError:
            return {"state": "offline", "url": url, "detail": f"未连上 agent-wechat 守护进程（{url}）"}


def qr_poll(cfg: dict, token: str, *, chat_names: dict | None = None, client: Client | None = None) -> dict:
    """Poll an active agent-wechat login operation started by `qr_start`."""
    account, op_id = split_qr_token(token)
    with _use_client(cfg, client) as (s, c):
        url = s["url"]
        try:
            return _inspect_operation(c, url, account, op_id, chat_names=chat_names)
        except ApiError as e:
            if e.status == 404:
                return {"state": "expired", "token": f"{account}:{op_id}", "detail": "登录会话已结束，请重新获取二维码"}
            return {**_api_error(e, url), "token": f"{account}:{op_id}"}
        except httpx.HTTPError:
            return {"state": "offline", "token": f"{account}:{op_id}", "url": url,
                    "detail": f"未连上 agent-wechat 守护进程（{url}）"}


def qr_cancel(cfg: dict, token: str, *, client: Client | None = None) -> dict:
    """Best-effort cancel an active agent-wechat login operation. It holds the account while it runs: the bot can
    neither read nor send until it ends."""
    account, op_id = split_qr_token(token)
    op_path = f"/accounts/{quote(account, safe='')}/operations/{quote(op_id, safe='')}"
    with _use_client(cfg, client) as (s, c):
        url = s["url"]
        try:
            call_with_auth(lambda: c.delete(op_path, timeout=3.0),
                           on_auth_error=lambda: _reload_auth(c, url))
        except (ApiError, httpx.HTTPError) as e:
            log(f"agent-wechat: cancelling sign-in {op_id} failed ({type(e).__name__}: {e})")
    return {"ok": True}


def account_of(cfg: dict, username: str, *, client: Client | None = None) -> str:
    """The daemon's account (alias, else ID) that belongs to this WeChat user, "" when it has none."""
    with _use_client(cfg, client) as (s, c):
        try:
            items = call_with_auth(lambda: c.get("/accounts", timeout=_STATUS_TIMEOUT),
                                   on_auth_error=lambda: _reload_auth(c, s["url"])).get("items") or []
        except (ApiError, httpx.HTTPError):
            return ""
    return next((str(a.get("alias") or a.get("id") or "") for a in items
                 if isinstance(a, dict) and (a.get("ownUsername") or "").strip() == username), "")


_LOGOUT_PENDING = ("queued", "pending", "running", "submitting", "projecting")


def _post_logout(client: Client, account: str) -> dict:
    """Start `/accounts/{a}/logout`, retrying briefly if an earlier operation is still letting go of the account."""
    key, lost = uuid.uuid4().hex, False
    path = f"/accounts/{quote(account, safe='')}/logout"
    for left in range(_BUSY_RETRIES, -1, -1):
        try:
            return unwrap(client.post(path, {}, key=key, timeout=10.0), "operation")
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            if lost or not left:
                raise
            lost = True
        except ApiError as e:
            if e.status != 409 or e.code != "operation_in_progress" or not left:
                raise
            time.sleep(_BUSY_WAIT)


def _logout_confirmed(client: Client, account: str, op: dict, timeout: float) -> bool:
    """Whether WeChat's server took the sign-out, waiting up to `timeout` seconds for its answer."""
    op_path = f"/accounts/{quote(account, safe='')}/operations/{quote(str(op.get('id') or ''), safe='')}"
    deadline = time.monotonic() + timeout
    while (st := str(op.get("state") or "").strip().lower()) in _LOGOUT_PENDING:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.3)
        try:
            op = unwrap(client.get(op_path, timeout=_STATUS_TIMEOUT), "operation")
        except (ApiError, httpx.HTTPError):
            return False
    return st in ("succeeded", "completed")


def logout(cfg: dict, *, timeout: float = 15.0, chat_names: dict | None = None,
           client: Client | None = None) -> dict:
    """Sign the configured agent-wechat account out of WeChat and keep it from reconnecting by itself, also when it
    isn't signed in at the moment. The daemon has signed out here by the time it answers: what can still fail is
    WeChat's server taking note, which `warning` says."""
    with _use_client(cfg, client) as (s, c):
        url = s["url"]
        out = lambda acc: {"transport": "agent-wechat", "state": "needs_login", "authenticated": False, "url": url,
                           **_account_fields(acc, chat_names)}
        try:
            acc = call_with_auth(lambda: _pick_for_panel(c, s["account"]),
                                 on_auth_error=lambda: _reload_auth(c, url))
            a = acc["id"]
            op = call_with_auth(lambda: _post_logout(c, a), on_auth_error=lambda: _reload_auth(c, url))
        except NoAccountError:
            return out({"alias": s["account"] or "bot"})
        except ApiError as e:
            if e.status == 409 and e.code == "operation_in_progress":
                raise ValueError("另一个退出正在进行，请稍后再试") from None
            raise ValueError(_api_error(e, url)["detail"]) from None
        except httpx.HTTPError:
            raise ValueError(f"未连上 agent-wechat 守护进程（{url}）") from None

        confirmed = _logout_confirmed(c, a, op, timeout)
        try:
            acc = unwrap(c.get(f"/accounts/{quote(a, safe='')}", timeout=_STATUS_TIMEOUT), "account")
        except (ApiError, httpx.HTTPError):
            confirmed = False
        else:
            if acc.get("authenticated"):
                raise ValueError("退出后账号又登录了，请刷新状态后再试")
        return {**out(acc), **({} if confirmed else {
            "warning": "这台电脑上已退出，但微信没有确认，请在手机微信的登录设备里检查"})}
