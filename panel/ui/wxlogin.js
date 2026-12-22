// Full-screen WeChat-Web-style QR login for the bot's agent-wechat account (macOS Sequoia Aurora aesthetic).

const WX_QR_POLL_MS = 1600;
const WX_QR_RETRY_MS = 2800;
const WX_QR_TRIES = 3;  // polls in a row that may fail before the screen says so
const _wxQr = {
  open: false,
  auto: false,
  forceQr: false,
  state: "loading",   // loading | waiting | scanned | approve | authenticating | expired | error | offline | config_error | wrong_account | ok
  token: "",
  image: "",
  detail: "",
  username: "",
  nickname: "",
  timer: null,
  doneTimer: null,
  seq: 0,
  errs: 0,
};

let _wxSkippedMem = false;
function wxLoginSkipped() {
  if (_wxSkippedMem) return true;
  try { return typeof sessionStorage !== "undefined" && sessionStorage.getItem("wxLoginSkipped") === "1"; }
  catch { return false; }
}
function setWxLoginSkipped(v) {
  _wxSkippedMem = Boolean(v);
  try {
    if (typeof sessionStorage !== "undefined") {
      if (v) sessionStorage.setItem("wxLoginSkipped", "1");
      else sessionStorage.removeItem("wxLoginSkipped");
    }
  } catch {}
}

function wxAccountLabel(info) {
  if (!info) return "";
  const u = (info.username || "").trim();
  const n = (info.nickname || "").trim();
  if (n && u && n !== u) return `${n}（${u}）`;
  return n || u || (info.alias ? `账号 ${info.alias}` : "");
}

let _wxCancelling = Promise.resolve();  // the last cancel: the daemon runs one sign-in at a time, so a new one waits for it
function _cancelWxQrRemote(token, keepalive = false) {
  if (!token || typeof fetch !== "function") return;
  try {
    _wxCancelling = fetch("/api/agent/wechat/qr/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
      keepalive,
    }).catch(() => {});
  } catch {}
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pagehide", () => {
    if (_wxQr.open && _wxQr.token) _cancelWxQrRemote(_wxQr.token, true);
  });
}

const _WX_BUBBLE_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="#fff" aria-hidden="true">'
  + '<path fill-rule="evenodd" d="M8.691 2.188C3.891 2.188 0 5.476 0 9.53c0 2.212 1.17 4.203 3.002 5.55a.59.59 0 0 1 .213.665l-.39 1.48c-.019.07-.048.141-.048.213 0 .163.13.295.29.295a.326.326 0 0 0 .167-.054l1.903-1.114a.864.864 0 0 1 .717-.098 10.16 10.16 0 0 0 2.837.403c.276 0 .543-.027.811-.05-.857-2.578.157-4.972 1.932-6.446 1.703-1.415 3.882-1.98 5.853-1.838-.576-3.583-4.196-6.348-8.596-6.348zM5.785 5.991c.642 0 1.162.529 1.162 1.18a1.17 1.17 0 0 1-1.162 1.178A1.17 1.17 0 0 1 4.623 7.17c0-.651.52-1.18 1.162-1.18zm5.813 0c.642 0 1.162.529 1.162 1.18a1.17 1.17 0 0 1-1.162 1.178 1.17 1.17 0 0 1-1.162-1.178c0-.651.52-1.18 1.162-1.18zm5.34 2.867c-1.797-.052-3.746.512-5.28 1.786-1.72 1.428-2.687 3.72-1.78 6.22.942 2.453 3.666 4.229 6.884 4.229.826 0 1.622-.12 2.361-.336a.722.722 0 0 1 .598.082l1.584.926a.272.272 0 0 0 .14.047c.134 0 .24-.111.24-.247 0-.06-.023-.12-.038-.177l-.327-1.233a.582.582 0 0 1-.023-.156.49.49 0 0 1 .201-.398C23.024 18.48 24 16.82 24 14.98c0-3.21-2.931-5.837-6.656-6.088V8.890c-.135-.01-.27-.027-.407-.03zm-2.53 3.274c.535 0 .969.44.969.982a.976.976 0 0 1-.969.983.976.976 0 0 1-.969-.983c0-.542.434-.982.97-.982zm4.844 0c.535 0 .969.44.969.982a.976.976 0 0 1-.969.983.976.976 0 0 1-.969-.983c0-.542.434-.982.969-.982z"/></svg>';
const _WX_LOCK_SVG = _svg('<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>', 12);
const _WX_SHIELD_SVG = _svg('<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><line x1="12" y1="8" x2="12" y2="12.5"/><line x1="12" y1="16" x2="12.01" y2="16"/>', 15);
const _WX_WIFI_SVG = _svg('<path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><circle cx="12" cy="20" r="1" fill="currentColor" stroke="none"/>', 15);
const _WX_MUTE_SVG = _svg('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><line x1="2" y1="2" x2="22" y2="22"/>', 15);
const _WX_PHONE_OK_SVG = _svg('<rect x="6" y="2" width="12" height="20" rx="2.5"/><line x1="12" y1="18" x2="12.01" y2="18"/><path d="M9.5 10.5l1.8 1.8 3.5-3.6"/>', 22);
const _WX_REFRESH_SVG = _svg('<path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>', 13);

function wxLoginStageInnerHtml() {
  const st = _wxQr.state;
  const hasImg = Boolean(_wxQr.image);
  const blurred = st !== "waiting" && hasImg;
  const imgHtml = hasImg
    ? `<img class="wxl-qr-img${blurred ? " blurred" : ""}" src="${esc(_wxQr.image)}" alt="助手微信扫码登录二维码">`
    : "";
  const beamHtml = st === "waiting" && hasImg ? '<div class="wxl-beam"></div>' : "";

  let ovHtml = "";
  if (st === "loading" || st === "authenticating" || (st === "waiting" && !hasImg)) {
    ovHtml = `<div class="wxl-ov plain">
      <span class="spin wxl-spin"></span>
      <div class="wxl-ov-sub">${esc(_wxQr.detail || "正在获取微信登录二维码…")}</div>
    </div>`;
  } else if (st === "scanned") {
    ovHtml = `<div class="wxl-ov">
      <span class="sq wxl-round-ic" style="background:linear-gradient(145deg,#2AD07E,#07C160)">${_WX_PHONE_OK_SVG}</span>
      <div class="wxl-ov-title">扫码成功</div>
      <div class="wxl-ov-sub">${esc(_wxQr.detail || "请在手机微信上确认不是大号后，轻点「登录」")}</div>
      <div class="wxl-ov-acts">
        <button type="button" class="ios-btn wxl-ghost-btn" onclick="startWxQr(true)">换号重扫</button>
      </div>
    </div>`;
  } else if (st === "approve") {
    ovHtml = `<div class="wxl-ov">
      <span class="sq wxl-round-ic" style="background:linear-gradient(145deg,#2AD07E,#07C160)">${_WX_PHONE_OK_SVG}</span>
      <div class="wxl-ov-title">请在手机上确认</div>
      <div class="wxl-ov-sub">${esc(_wxQr.detail)}</div>
      <div class="wxl-ov-acts">
        <button type="button" class="ios-btn wxl-ghost-btn" onclick="startWxQr(true)">改用二维码</button>
      </div>
    </div>`;
  } else if (st === "expired" || st === "error") {
    const title = st === "expired" ? "二维码已失效" : "扫码未完成";
    const sub = _wxQr.detail || (st === "expired" ? "超时未确认，点击下方重新获取" : "请刷新二维码后重试");
    ovHtml = `<div class="wxl-ov">
      <div class="wxl-ov-title">${esc(title)}</div>
      <div class="wxl-ov-sub">${esc(sub)}</div>
      <button type="button" class="ios-btn pri wxl-ov-btn" onclick="startWxQr(true)">${_WX_REFRESH_SVG}<span>刷新二维码</span></button>
    </div>`;
  } else if (st === "offline" || st === "config_error") {
    const isCfg = st === "config_error";
    ovHtml = `<div class="wxl-ov">
      <span class="sq lg" style="background:linear-gradient(145deg,#8E8E93,#636366)">${UI_ICONS.plug}</span>
      <div class="wxl-ov-title">${isCfg ? "账号设置需要确认" : "未连上 agent-wechat"}</div>
      <div class="wxl-ov-sub">${esc(_wxQr.detail || "守护进程暂未响应")}${isCfg ? "" : `<br><code class="wxl-cmd">${esc(state.config?.setup_cmd || "")}</code>`}</div>
      <div class="wxl-ov-acts">
        <button type="button" class="ios-btn wxl-ghost-btn" onclick="reconnectWxQr()">重新连接</button>
        ${isCfg ? '<button type="button" class="ios-btn pri" onclick="skipWxLogin(true)">去设置</button>' : ""}
      </div>
    </div>`;
  } else if (st === "wrong_account") {
    ovHtml = `<div class="wxl-ov">
      <div class="wxl-ov-title">登录的微信号不对</div>
      <div class="wxl-ov-sub">现在登录的是 ${esc(wxAccountLabel(_wxQr))}。重新扫码换不了号，要换一个 agent-wechat 账号</div>
      <button type="button" class="ios-btn pri wxl-ov-btn" onclick="skipWxLogin(true)">去设置</button>
    </div>`;
  } else if (st === "ok") {
    const who = wxAccountLabel(_wxQr) || wxAccountLabel(state.wxAuth) || "助手号已就绪";
    ovHtml = `<div class="wxl-ov">
      <svg class="wxl-ok-ring" viewBox="0 0 48 48" aria-hidden="true">
        <circle cx="24" cy="24" r="20"/><path d="M15.5 24.5l6 6 11.5-12.5"/>
      </svg>
      <div class="wxl-ov-title">助手微信号已连接</div>
      <div class="wxl-ov-sub">${esc(who)}</div>
      <button type="button" class="ios-btn wxl-wx-btn wxl-ov-btn" onclick="finishWxLoginNow()">进入管理面板 ›</button>
    </div>`;
  }

  return `${imgHtml}${beamHtml}${ovHtml}`;
}

// Chats already 开启 answer again as soon as the bot is back, held replies included: only a panel with none is 静默
const wxOnChats = () => mergedChats().filter(c => c.on).length;

function wxQuietHtml() {
  const n = wxOnChats();
  const [title, help] = !state.chatsLoaded
    ? ["登录后，已开启的会话会恢复回复",
       "还没读到会话列表。积压的回复也会发出；不想立刻恢复，请先在面板里关闭这些会话。聊天记录与密钥只留在本机。"]
    : n
    ? [`登录后，已开启的 ${n} 个会话会恢复回复`,
       "积压的回复也会发出；不想立刻恢复，请先在面板里关闭这些会话。其他好友和群仍为「关闭」，聊天记录与密钥只留在本机。"]
    : ["登录后默认静默，不会自动回复任何人",
       "聊天记录与密钥只留在本机；扫码成功后所有好友和群默认均为「关闭」，需进面板手动添加并开启指定会话才会回复。"];
  return `<div class="set-title-row"><span class="set-title">${title}</span></div><div class="set-help">${help}</div>`;
}

function wxLoginStatusHtml() {
  const st = _wxQr.state;
  if (st === "loading") return '<span class="dot gray"></span><span>正在连接守护进程获取二维码…</span>';
  if (st === "waiting") {
    return `<span class="dot green"></span><span>${esc(_wxQr.detail || "等待扫码 · 二维码过期前将自动刷新")}</span>`
      + `<button type="button" class="wxl-mini-refresh" title="刷新二维码" aria-label="刷新二维码" onclick="startWxQr(true)">${_WX_REFRESH_SVG}</button>`;
  }
  if (st === "scanned") return '<span class="dot orange"></span><span>已扫码 · 等待手机端点击确认</span>';
  if (st === "approve") return '<span class="dot orange"></span><span>等待手机端点击确认</span>';
  if (st === "authenticating") return '<span class="dot orange"></span><span>手机已确认 · 正在登录</span>';
  if (st === "wrong_account") return '<span class="dot red"></span><span>登录的不是面板绑定的助手号</span>';
  if (st === "ok") {
    const n = wxOnChats();
    return `<span class="dot green"></span><span>${n ? `登录成功 · ${n} 个已开启的会话恢复回复` : state.chatsLoaded ? "登录成功 · 会话默认静默未开启" : "登录成功"}</span>`;
  }
  if (st === "expired") return '<span class="dot red"></span><span>二维码已过期</span>';
  if (st === "offline") return '<span class="dot red"></span><span>agent-wechat 守护进程未响应</span>';
  if (st === "config_error") return '<span class="dot orange"></span><span>请先确认 agent-wechat 账号配置</span>';
  return `<span class="dot red"></span><span>${esc(_wxQr.detail || "扫码异常，请刷新重试")}</span>`;
}

function wxLoginHtml() {
  const signedIn = Boolean(state.wxAuth?.authenticated);
  const skipLbl = signedIn || !_wxQr.auto ? "返回管理面板" : "先进入面板配置";
  const bound = (state.wxAuth?.bound_account || state.config?.bound_account || "").trim();
  const boundBanner = bound
    ? `<div class="wxl-bound">当前面板数据已绑定助手号 <code>${esc(bound)}</code>，请使用同一微信号扫码</div>`
    : "";

  return `
    <div class="wxl-aurora" aria-hidden="true"></div>
    <div class="wxl-stage">
      <div class="wxl-top">
        <div class="wxl-brand">
          <img src="/static/wechat-reply.png" alt="" width="28" height="28">
          <span class="wxl-brand-title">Agent 管理面板</span>
          <span class="wxl-local-pill">${_WX_LOCK_SVG}<span>127.0.0.1 本机运行</span></span>
        </div>
        <button type="button" class="wxl-skip-btn" onclick="skipWxLogin(false)">
          <span>${skipLbl}</span>${CHEV_SVG}
        </button>
      </div>

      <div class="wxl-sheet" role="dialog" aria-modal="true" aria-labelledby="wxlTitle">
        <div class="wxl-head">
          <h2 id="wxlTitle">扫码登录助手微信号</h2>
          <p>打开助手号的手机微信「扫一扫」，连接后即可在面板管理会话</p>
          ${boundBanner}
        </div>

        <div class="wxl-qr-stage" id="wxlQrStage">${wxLoginStageInnerHtml()}</div>
        <div class="wxl-status" id="wxlStatus">${wxLoginStatusHtml()}</div>

        <section class="wxl-notices" aria-label="扫码前注意事项">
          <div class="ios-sec-hd wxl-sec-hd">
            <span>扫码前请留意</span>
            <span class="wxl-sec-tag">agent-wechat 通道</span>
          </div>
          <div class="ios-card wxl-inset-card">
            <div class="set-row has-icon wxl-nrow">
              <span class="sq md" style="background:linear-gradient(145deg,#FF9F0A,#FF6B35)">${_WX_SHIELD_SVG}</span>
              <div class="set-lbl">
                <div class="set-title-row">
                  <span class="set-title">请勿使用日常主力大号</span>
                  <span class="wxl-badge-warn">重要</span>
                </div>
                <div class="set-help">第三方协议接入存在被风控限制的可能。强烈建议准备<b>独立的备用小号</b>扫码，既不波及个人主号，拉入群聊后也方便大家直接 <code>@助手</code> 互动。</div>
              </div>
            </div>

            <div class="set-row has-icon wxl-nrow">
              <span class="sq md" style="background:linear-gradient(145deg,#32ADE6,#007AFF)">${_WX_WIFI_SVG}</span>
              <div class="set-lbl">
                <div class="set-title-row"><span class="set-title">新注册小号先养号，同网络扫码更稳</span></div>
                <div class="set-help">刚注册的全新号直接登录易触发安全验证；建议正常使用几天后再接入，扫码时手机与这台 Mac 尽量连同一 Wi-Fi 并关闭手机全局代理。</div>
              </div>
            </div>

            <div class="set-row has-icon wxl-nrow">
              <span class="sq md" style="background:linear-gradient(145deg,#34C759,#28A745)">${_WX_MUTE_SVG}</span>
              <div class="set-lbl" id="wxlQuiet">${wxQuietHtml()}</div>
            </div>
          </div>
          <div class="ios-sec-ft wxl-sec-ft">
            若希望走官方客户端、风控更低或支持视频号原片，可<button type="button" class="wxl-inline-link" onclick="skipWxLogin(true)">先进入面板</button>在「系统设定 › 存储与高级」切换为本机原生微信通道。
          </div>
        </section>
      </div>

      <div class="wxl-foot">wechat-reply · 所有消息、记忆与 API Key 仅存储在本地 127.0.0.1</div>
    </div>`;
}

// Only what changed is redrawn: a poll that finds nothing new must not restart the animations or take the focus
function _paintWxPart(el, html) {
  if (!el || el._wxHtml === html) return;
  el._wxHtml = html;
  el.innerHTML = html;
}

function _paintWxQr() {
  const root = $("#wxLogin");
  if (!root || !_wxQr.open) return;
  const stage = $("#wxlQrStage"), bar = $("#wxlStatus");
  if (stage && bar) {
    _paintWxPart(stage, wxLoginStageInnerHtml());
    _paintWxPart(bar, wxLoginStatusHtml());
    _paintWxPart($("#wxlQuiet"), wxQuietHtml());
  } else {
    root.innerHTML = wxLoginHtml();
  }
}

function _onWxLoginKey(e) {
  if (e.key === "Escape" && _wxQr.open) {
    e.preventDefault();
    skipWxLogin(false);
  }
}

function openWxLogin({ forceQr = false, auto = false } = {}) {
  const root = $("#wxLogin");
  if (!root) return;
  if (_wxLoggingOut) return toast("正在退出登录，请稍候");
  clearTimeout(_wxQr.doneTimer);
  Object.assign(_wxQr, { open: true, auto, forceQr, state: "loading", image: "", detail: "", errs: 0 });
  root.innerHTML = wxLoginHtml();
  root.classList.remove("closing");
  root.hidden = false;
  document.addEventListener("keydown", _onWxLoginKey);
  startWxQr(forceQr);
}

function _hideWxLoginDom() {
  const root = $("#wxLogin");
  document.removeEventListener("keydown", _onWxLoginKey);
  if (!root || root.hidden) return;
  if (typeof reduceMotion === "function" && reduceMotion()) {
    root.hidden = true;
    root.innerHTML = "";
    return;
  }
  root.classList.add("closing");
  setTimeout(() => {
    if (!_wxQr.open) {
      root.hidden = true;
      root.classList.remove("closing");
      root.innerHTML = "";
    }
  }, 220);
}

function stopWxQr({ notify = true } = {}) {
  const prevTok = _wxQr.token;
  _wxQr.seq++;
  clearTimeout(_wxQr.timer);
  clearTimeout(_wxQr.doneTimer);
  Object.assign(_wxQr, { open: false, state: "loading", token: "", image: "", detail: "", timer: null, doneTimer: null, errs: 0 });
  if (notify && prevTok) _cancelWxQrRemote(prevTok);
}

function skipWxLogin(toStorage = false) {
  setWxLoginSkipped(true);
  stopWxQr({ notify: true });
  _hideWxLoginDom();
  if (toStorage) selectSystem("storage");
}

function finishWxLoginNow() {
  stopWxQr({ notify: false });
  _hideWxLoginDom();
  loadChats(true);
}

async function startWxQr(forceQr = false) {
  const prevTok = _wxQr.token;
  const seq = ++_wxQr.seq;
  clearTimeout(_wxQr.timer);
  clearTimeout(_wxQr.doneTimer);
  if (prevTok) _cancelWxQrRemote(prevTok);
  Object.assign(_wxQr, {
    open: true,
    forceQr: Boolean(forceQr),
    state: "loading",
    token: "",
    image: "",
    detail: forceQr ? "正在重新生成二维码…" : "正在获取微信登录二维码…",
    errs: 0,
  });
  _paintWxQr();
  try {
    await _wxCancelling;
    if (_wxQr.seq !== seq || !_wxQr.open) return;
    const res = await api("/api/agent/wechat/qr/start", { force_qr: Boolean(forceQr) });
    if (_wxQr.seq !== seq || !_wxQr.open) {
      if (res.token) _cancelWxQrRemote(res.token);
      return;
    }
    _applyWxQrStep(res, seq);
  } catch (e) {
    if (_wxQr.seq !== seq || !_wxQr.open) return;
    Object.assign(_wxQr, { state: "error", detail: e.message });
    _paintWxQr();
  }
}

// 重新连接: a sign-in under way goes on where it was (startWxQr would cancel it, scanned or not)
function reconnectWxQr() {
  if (!_wxQr.token) return startWxQr(_wxQr.forceQr);
  clearTimeout(_wxQr.timer);
  Object.assign(_wxQr, { state: "loading", detail: "正在重新连接…", errs: 0 });
  _paintWxQr();
  return pollWxQr(_wxQr.seq);
}

function _applyWxQrStep(res, seq) {
  if (res.state === "ok") {
    _wxLogins++;
    setWxLoginSkipped(false);
    state.wxAuth = {
      transport: "agent-wechat",
      state: "ready",
      authenticated: true,
      account: res.account || "",
      alias: res.alias || "",
      username: res.username || "",
      nickname: res.nickname || "",
      bound_account: res.bound_account || state.wxAuth?.bound_account || "",
    };
    if (res.config) state.config = res.config;
    Object.assign(_wxQr, {
      state: "ok",
      token: "",
      username: res.username || "",
      nickname: res.nickname || "",
      detail: res.detail || "助手微信号已连接",
    });
    _paintWxQr();
    renderSidebar();
    if (state.view === "system" && ["overview", "storage"].includes(state.sysTab) && !hasDirtyConfig()) renderSystemTab();
    _wxQr.doneTimer = setTimeout(() => {
      if (_wxQr.open && _wxQr.seq === seq && _wxQr.state === "ok") {
        toast("助手微信号已连接");
        finishWxLoginNow();
      }
    }, 1150);
    return;
  }

  // no QR code any more after a scan: the phone approved it and the sign-in is finishing, not starting over
  const finishing = res.state === "loading" && ["scanned", "approve", "authenticating"].includes(_wxQr.state);
  Object.assign(_wxQr, {
    state: finishing ? "authenticating" : res.state || "waiting",
    token: res.token || _wxQr.token,
    image: res.image || (res.state === "loading" ? "" : _wxQr.image),
    detail: finishing ? "手机已确认，正在登录…" : res.detail || "",
  });
  if (res.state === "wrong_account") {
    Object.assign(_wxQr, { token: "", username: res.username || "", nickname: res.nickname || "" });
    loadWxStatus({ allowAutoOpen: false });  // 概览 and 存储与高级 say it too
  }
  _paintWxQr();

  if (["loading", "waiting", "scanned", "approve", "authenticating"].includes(_wxQr.state) && _wxQr.token) {
    _wxQr.timer = setTimeout(() => pollWxQr(seq), WX_QR_POLL_MS);
  }
}

async function pollWxQr(seq) {
  if (!_wxQr.open || _wxQr.seq !== seq || !_wxQr.token) return;
  try {
    const res = await api("/api/agent/wechat/qr/poll", { token: _wxQr.token });
    if (!_wxQr.open || _wxQr.seq !== seq) return;
    if (res.state === "offline" && ++_wxQr.errs < WX_QR_TRIES) {
      _wxQr.timer = setTimeout(() => pollWxQr(seq), WX_QR_RETRY_MS);
      return;
    }
    if (res.state !== "offline") _wxQr.errs = 0;
    if (res.state === "canceled") {
      Object.assign(_wxQr, { state: "expired", detail: res.detail || "扫码已取消，请重新获取" });
      _paintWxQr();
      return;
    }
    _applyWxQrStep(res, seq);
  } catch (e) {
    if (!_wxQr.open || _wxQr.seq !== seq) return;
    if (++_wxQr.errs < WX_QR_TRIES) {
      _wxQr.timer = setTimeout(() => pollWxQr(seq), WX_QR_RETRY_MS);
      return;
    }
    Object.assign(_wxQr, { state: "error", detail: e.message });
    _paintWxQr();
  }
}

let _wxLogins = 0;  // sign-ins seen: a status asked for before one is out of date when it arrives

// Opens the sign-in screen by itself when only a scan helps. An account that has been reconnecting for too long is
// known from the bot's report, in state.config: loadChats asks again once that is in, whichever answer came first.
function autoOpenWxLogin() {
  const wx = state.wxAuth;
  if (wx?.transport !== "agent-wechat" || wx.authenticated || wxLoginSkipped() || _wxQr.open) return;
  if (wx.state === "needs_login" || (wx.state === "reconnecting" && senderState(state.config) === "needs_login"))
    openWxLogin({ forceQr: false, auto: true });
}

async function loadWxStatus({ allowAutoOpen = true } = {}) {
  const logins = _wxLogins;
  try {
    const res = await api("/api/agent/wechat/status");
    if (logins !== _wxLogins) return;
    const prev = state.wxAuth;
    state.wxAuth = res;
    if (res.authenticated) {
      setWxLoginSkipped(false);
    } else if (allowAutoOpen) {
      autoOpenWxLogin();
    }
    const changed = !prev || prev.state !== res.state || prev.username !== res.username || prev.authenticated !== res.authenticated;
    if (changed) {
      renderSidebar();
      redrawWxPage();
    }
  } catch {
    /* keep existing state.wxAuth if the panel status fetch fails momentarily */
  }
}

// Every 10 s (main.js): until the account is signed in and the running bot has seen it, which its next report in
// state.config tells. Then once a minute, to see it sign out or the daemon stop.
const WX_READY_MS = 60_000;
let _wxRefreshed = 0;
async function refreshWxLogin() {
  if (_wxQr.open || transportOf(state.config) !== "agent-wechat") return;
  const snd = senderState(state.config);
  const behind = ["needs_login", "detached", "unknown"].includes(snd) || (snd === "ready" && !state.wxAuth?.authenticated);
  if (state.wxAuth?.authenticated && !behind && Date.now() - _wxRefreshed < WX_READY_MS) return;
  _wxRefreshed = Date.now();
  await Promise.all([loadWxStatus({ allowAutoOpen: false }), behind && loadConfig().catch(() => {})]);
  if (senderState(state.config) === snd) return;
  renderSidebar();
  redrawWxPage();
}

// The pages that show the account (概览, 存储与高级) redraw when its state changes. With unsaved fields on the page,
// which a redraw would drop, only the account's own parts are, so a signed-out page never keeps a live 退出登录.
function redrawWxPage() {
  if (state.view !== "system" || !["overview", "storage"].includes(state.sysTab)) return;
  if (!hasDirtyConfig()) return renderSystemTab();
  const card = $("#wxAuthCard");
  if (card) card.innerHTML = wxStorageAuthCardHtml(state.config);
  if (!state.wxAuth?.authenticated) $(".overview-account")?.remove();
}

// Inset-grouped status card for 系统设定 → 存储与高级 when agent-wechat is selected
function wxStorageAuthCardHtml(c) {
  const effTransport = getPath(c?.shared, "wechat.transport") || c?.transport || "agent-wechat";
  if (effTransport !== "agent-wechat") return "";
  const wx = state.wxAuth;
  const snd = senderState(c);
  let dot = "gray", txt = "检测中…", cls = "", signedIn = false;
  if (wx?.transport === "agent-wechat") {
    if (wx.authenticated) {
      dot = "green";
      txt = `已登录 · ${wxAccountLabel(wx) || "助手号"}`;
      signedIn = true;
    } else if (wx.state === "reconnecting" && snd !== "needs_login") {  // the bot says needs_login once it takes too long
      dot = "orange"; txt = "正在重新连接"; cls = "warn";
    } else if (wx.state === "offline") {
      dot = "red"; txt = "守护进程未响应"; cls = "err";
    } else if (wx.state === "config_error") {
      dot = "orange"; txt = "多账号需指定"; cls = "warn";
    } else if (wx.state === "wrong_account") {
      dot = "red"; txt = "登录的不是绑定的助手号"; cls = "err";
    } else {
      dot = "orange"; txt = "未扫码登录"; cls = "warn";
    }
  } else if (snd === "ready") {
    dot = "green"; txt = c.bound_account ? `已登录 · ${c.bound_account}` : "已连接"; signedIn = true;
  } else if (snd === "needs_login") {
    dot = "orange"; txt = "未扫码登录"; cls = "warn";
  } else if (snd === "detached") {
    dot = "red"; txt = "没连上守护进程"; cls = "err";
  }
  const btn = wx?.state === "wrong_account" ? ""  // scanning again cannot change the user; the detail above says how
    : `<button type="button" class="ios-btn${signedIn ? "" : " pri"}" onclick="openWxLogin(${signedIn ? "{ forceQr: true }" : ""})">${signedIn ? "重新扫码" : "扫码登录"}</button>`;
  // its own card under the account, like iOS Settings' 退出登录
  const logoutCard = signedIn
    ? secHtml("", `<div class="set-row center-act danger" role="button" tabindex="0" onclick="logoutWx(this)">退出登录</div>`)
    : "";
  const help = wx?.detail && !signedIn
    ? wx.detail
    : "请使用独立的备用微信号（勿用日常主力大号）在面板内扫码接入";
  return secHtml("助手微信号",
    infoRow("登录状态", `<span class="dot ${dot}"></span><span class="set-val ${cls}">${esc(txt)}</span>`, help)
    + (btn && infoRow("账号操作", btn)))
    + logoutCard;
}

let _wxLoggingOut = false;  // also once the button that started it is redrawn
async function logoutWx(btn) {
  if (_wxLoggingOut) return;
  if (!(await uiConfirm({
    title: "退出助手微信号登录？",
    body: "退出后机器人将暂停收发消息，之后可随时重新登录。",
    okText: "退出登录",
    danger: true,
  }))) return;
  if (_wxLoggingOut) return;
  _wxLoggingOut = true;
  btn.classList.add("off");
  btn.textContent = "退出中…";
  try {
    const res = await api("/api/agent/wechat/logout", {});
    _wxLogins++;
    setWxLoginSkipped(true);  // stay on the page they signed out from until they click 去扫码
    state.wxAuth = {
      transport: res.transport || "agent-wechat",
      state: res.state || "needs_login",
      authenticated: Boolean(res.authenticated),
      account: res.account || "",
      alias: res.alias || "",
      username: res.username || "",
      nickname: res.nickname || "",
      bound_account: res.bound_account || state.wxAuth?.bound_account || "",
      detail: res.detail || "",
    };
    if (res.config) state.config = res.config;
    if (res.warning) toast(res.warning, { ms: 8000 });
    else toast("已退出微信登录");
    renderSidebar();
    if (state.view === "system") renderSystemHeader();
    redrawWxPage();  // takes the button away
  } catch (e) {
    toast("退出登录失败：" + e.message);
    btn.classList.remove("off");
    btn.textContent = "退出登录";
    loadWxStatus({ allowAutoOpen: false });  // whatever became of it
  } finally {
    _wxLoggingOut = false;
  }
}
