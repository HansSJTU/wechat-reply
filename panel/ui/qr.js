// Sites' QR-code logins (媒体与内容 → <site>): inline QR image, macOS native window, and Linux remote browser modal.

// ---- Generic QR-code login (in 媒体与内容 → <source>) ----
const QR_POLL_MS = 2000;
const QR_WINDOW_POLL_MS = 1000;
const RL_MOVE_BATCH_MS = 40;
const RL_MAX_BATCH = 32;
const _isSessionQrMode = m => m === "window" || m === "remote";

const _sourceQr = {
  open: false, source: "", mode: "", state: "", token: "", image: "", detail: "",
  width: 920, height: 680, frameSeq: 0, url: "",
  timer: null, seq: 0, errs: 0, polling: false,
};

const _rl = {
  open: false,
  frameTimer: null,
  frameWake: null,
  moveTimer: null,
  queue: [],
  moveBuf: [],
  inFlight: false,
  dragging: false,
  pointerId: null,
  button: "left",
  hasFrame: false,
  frameErrs: 0,
};

function _cancelSourceQrRemote(sourceId, token, keepalive = false) {
  if (!sourceId || !token || typeof fetch !== "function") return;
  try {
    fetch("/api/agent/source/qr/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: sourceId, token }),
      keepalive,
    }).catch(() => {});
  } catch (_) {}
}

function _remoteHostLabel(url) {
  if (!url) return "";
  try {
    const u = new URL(url);
    if (u.protocol === "http:" || u.protocol === "https:") return u.hostname || "";
  } catch (_) {}
  return "";
}

function _rlStatusInnerHtml() {
  const st = _sourceQr.state;
  if (st === "loading") return '<span class="dot gray"></span><span>正在启动…</span>';
  if (st === "waiting") {
    return _rl.hasFrame
      ? '<span class="dot green"></span><span>等待扫码</span>'
      : '<span class="dot gray"></span><span>正在加载登录页…</span>';
  }
  if (st === "expired") return '<span class="dot red"></span><span>已超时</span>';
  if (st === "error") return '<span class="dot red"></span><span>登录异常</span>';
  return '<span class="dot green"></span><span>等待扫码</span>';
}

function _rlOverlayInnerHtml(src) {
  const st = _sourceQr.state;
  if (st === "waiting" && _rl.hasFrame) return "";
  const sid = src?.id || _sourceQr.source;
  const name = src?.name || sid;
  if (st === "expired" || st === "error") {
    const title = st === "expired" ? "登录窗口已超时" : "远程登录异常";
    const sub = _sourceQr.detail || (st === "expired" ? "请点击「重新打开」重试" : "请重试");
    return `<div class="rl-ov-title">${esc(title)}</div>
      <div class="rl-ov-sub">${esc(sub)}</div>
      <div class="rl-ov-acts">
        <button type="button" class="ios-btn pri" onclick="startSourceQr('${esc(sid)}')">重新打开</button>
        <button type="button" class="ios-btn" onclick="stopSourceQr(true)">关闭</button>
      </div>`;
  }
  return `<span class="spin rl-spin"></span>
    <div class="rl-ov-sub">${esc(`正在加载${name}登录页面…`)}</div>`;
}

function _remoteLoginHtml(src) {
  const w = _sourceQr.width || 920;
  const h = _sourceQr.height || 680;
  const title = `${src?.name || _sourceQr.source}扫码登录`;
  const host = _remoteHostLabel(_sourceQr.url) || "正在连接…";
  return `<div class="rl-sheet" role="dialog" aria-modal="true" aria-labelledby="rlTitle">
    <div class="rl-top">
      <div class="rl-title-wrap">
        <h3 class="rl-title" id="rlTitle">${esc(title)}</h3>
        <span class="rl-host truncate" id="rlHost" title="当前页面域名（只读）">${esc(host)}</span>
        <span class="rl-status" id="rlStatus">${_rlStatusInnerHtml()}</span>
      </div>
      <div class="rl-tools">
        <button type="button" class="ios-btn" id="rlReloadBtn" onclick="sendRemoteControl('reload')">刷新</button>
        <button type="button" class="ios-btn" id="rlHomeBtn" onclick="sendRemoteControl('home')">回登录页</button>
        <button type="button" class="ios-btn" id="rlCloseBtn" onclick="stopSourceQr(true)">关闭</button>
      </div>
    </div>
    <div class="rl-stage">
      <div class="rl-frame" id="rlFrame" style="--rl-ar:${w}/${h};--rl-ratio:${(w / h).toFixed(5)}">
        <img class="rl-screen" id="rlScreen" alt="${esc(title)}画面" draggable="false">
        <div class="rl-ov" id="rlOverlay">${_rlOverlayInnerHtml(src)}</div>
      </div>
    </div>
    <div class="rl-bar">
      <input type="text" class="ios-field rl-text-in" id="rlTextInput"
        placeholder="如需输入手机号或验证码，输入后点「发送」" autocomplete="off" spellcheck="false" maxlength="128"
        onkeydown="onRemoteTextKeydown(event)">
      <div class="rl-bar-btns">
        <button type="button" class="ios-btn pri" id="rlSendBtn" onclick="sendRemoteText()">发送</button>
        <button type="button" class="ios-btn" id="rlEnterBtn" onclick="sendRemoteKey('Enter')">回车</button>
        <button type="button" class="ios-btn" id="rlBackspaceBtn" onclick="sendRemoteKey('Backspace')">退格</button>
      </div>
    </div>
  </div>`;
}

function _paintRemoteChrome() {
  if (!_rl.open) return;
  const src = state.config?.sources?.find(s => s.id === _sourceQr.source);
  const stEl = $("#rlStatus");
  if (stEl) stEl.innerHTML = _rlStatusInnerHtml();
  const ov = $("#rlOverlay");
  if (ov) {
    const html = _rlOverlayInnerHtml(src);
    ov.hidden = !html;
    if (html) ov.innerHTML = html;
  }
}

function _onRemoteLoginKey(e) {
  if (!_rl.open || e.isComposing || e.keyCode === 229) return;
  if (typeof _dlg !== "undefined" && _dlg.open) return;
  if (e.key === "Escape") {
    e.preventDefault?.();
    stopSourceQr(true);
  }
}

function _rlMapPoint(screen, e) {
  const rect = screen?.getBoundingClientRect?.();
  const w = _sourceQr.width || 920;
  const h = _sourceQr.height || 680;
  if (!rect || !rect.width || !rect.height) return { x: 0, y: 0 };
  const rx = (e.clientX - rect.left) / rect.width;
  const ry = (e.clientY - rect.top) / rect.height;
  return {
    x: Math.round(Math.max(0, Math.min(w, rx * w)) * 10) / 10,
    y: Math.round(Math.max(0, Math.min(h, ry * h)) * 10) / 10,
  };
}

function _rlEnqueueInput(events, seq) {
  if (!_sourceQr.open || _sourceQr.mode !== "remote" || _sourceQr.state !== "waiting") return;
  if (_sourceQr.seq !== seq || !_sourceQr.token || !events.length) return;
  for (const ev of events) {
    if (ev.type === "wheel" && _rl.queue.length && _rl.queue[_rl.queue.length - 1].type === "wheel") {
      const prev = _rl.queue[_rl.queue.length - 1];
      prev.dx = Math.max(-2000, Math.min(2000, prev.dx + ev.dx));
      prev.dy = Math.max(-2000, Math.min(2000, prev.dy + ev.dy));
    } else {
      _rl.queue.push(ev);
    }
  }
  _rlPumpInput(seq);
}

async function _rlPumpInput(seq) {
  if (_rl.inFlight) return;
  _rl.inFlight = true;
  try {
    while (_rl.queue.length && _sourceQr.open && _sourceQr.seq === seq && _sourceQr.mode === "remote" && _sourceQr.token) {
      const batch = _rl.queue.splice(0, RL_MAX_BATCH);
      await api("/api/agent/source/qr/input", {
        source: _sourceQr.source,
        token: _sourceQr.token,
        events: batch,
      });
    }
  } catch (_) {
    // Session ended or transient input failure; frame/poll loop handles session state.
  } finally {
    _rl.inFlight = false;
  }
}

function _rlFlushMoveBuf(seq) {
  if (!_rl.moveBuf.length) return;
  const moves = _rl.moveBuf;
  _rl.moveBuf = [];
  _rlEnqueueInput(moves, seq);
}

function _bindRemoteScreenEvents(screen, seq) {
  if (!screen || typeof screen.addEventListener !== "function") return;
  screen.addEventListener("contextmenu", e => e.preventDefault?.());

  screen.addEventListener("pointerdown", e => {
    if (!_rl.open || _sourceQr.seq !== seq || _sourceQr.state !== "waiting" || _sourceQr.mode !== "remote") return;
    if (typeof e.button === "number" && e.button !== 0 && e.button !== 2 && e.button !== -1) return;
    e.preventDefault?.();
    const pt = _rlMapPoint(screen, e);
    const button = e.button === 2 ? "right" : "left";
    _rl.dragging = true;
    _rl.pointerId = e.pointerId ?? 1;
    _rl.button = button;
    _rl.moveBuf = [];
    clearTimeout(_rl.moveTimer);
    _rl.moveTimer = null;
    try { screen.setPointerCapture?.(e.pointerId); } catch (_) {}
    _rlEnqueueInput([{ type: "mousedown", x: pt.x, y: pt.y, button }], seq);
  });

  screen.addEventListener("pointermove", e => {
    if (!_rl.open || _sourceQr.seq !== seq || !_rl.dragging) return;
    if ((e.pointerId ?? 1) !== _rl.pointerId) return;
    e.preventDefault?.();
    const pt = _rlMapPoint(screen, e);
    const last = _rl.moveBuf[_rl.moveBuf.length - 1];
    if (!last || last.x !== pt.x || last.y !== pt.y) {
      if (_rl.moveBuf.length >= 16) _rl.moveBuf.shift();
      _rl.moveBuf.push({ type: "mousemove", x: pt.x, y: pt.y });
    }
    if (!_rl.moveTimer) {
      _rl.moveTimer = setTimeout(() => {
        _rl.moveTimer = null;
        _rlFlushMoveBuf(seq);
      }, RL_MOVE_BATCH_MS);
    }
  });

  const endPointer = e => {
    if (!_rl.dragging) return;
    if ((e.pointerId ?? 1) !== _rl.pointerId) return;
    e.preventDefault?.();
    try { screen.releasePointerCapture?.(e.pointerId); } catch (_) {}
    const pt = _rlMapPoint(screen, e);
    const button = _rl.button || "left";
    clearTimeout(_rl.moveTimer);
    _rl.moveTimer = null;
    const batch = _rl.moveBuf.concat({ type: "mouseup", x: pt.x, y: pt.y, button });
    _rl.moveBuf = [];
    _rl.dragging = false;
    _rl.pointerId = null;
    _rlEnqueueInput(batch, seq);
  };
  screen.addEventListener("pointerup", endPointer);
  screen.addEventListener("pointercancel", endPointer);

  screen.addEventListener("wheel", e => {
    if (!_rl.open || _sourceQr.seq !== seq || _sourceQr.state !== "waiting" || _sourceQr.mode !== "remote") return;
    e.preventDefault?.();
    const dx = Math.max(-2000, Math.min(2000, Math.round(e.deltaX || 0)));
    const dy = Math.max(-2000, Math.min(2000, Math.round(e.deltaY || 0)));
    if (!dx && !dy) return;
    _rlEnqueueInput([{ type: "wheel", dx, dy }], seq);
  }, { passive: false });
}

function sendRemoteControl(op) {
  if (op !== "reload" && op !== "home") return;
  _rlEnqueueInput([{ type: op }], _sourceQr.seq);
}

function sendRemoteKey(key) {
  if (!key) return;
  _rlEnqueueInput([{ type: "key", key }], _sourceQr.seq);
}

function sendRemoteText() {
  const input = $("#rlTextInput");
  if (!input) return;
  const cleaned = String(input.value || "").replace(/[\x00-\x1f\x7f]/g, "").slice(0, 128);
  if (!cleaned) return;
  input.value = "";
  _rlEnqueueInput([{ type: "type", text: cleaned }], _sourceQr.seq);
}

function onRemoteTextKeydown(e) {
  if (!e || e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") {
    e.preventDefault?.();
    const input = $("#rlTextInput");
    const cleaned = String(input?.value || "").replace(/[\x00-\x1f\x7f]/g, "").slice(0, 128);
    if (cleaned) sendRemoteText();
    else sendRemoteKey("Enter");
  }
}

function _openRemoteLoginModal(src, seq) {
  const root = $("#remoteLogin");
  if (!root) return;
  _rl.open = true;
  _rl.hasFrame = false;
  _rl.frameErrs = 0;
  _rl.queue = [];
  _rl.moveBuf = [];
  _rl.inFlight = false;
  _rl.dragging = false;
  _rl.pointerId = null;
  clearTimeout(_rl.moveTimer);
  _rl.moveTimer = null;
  root.innerHTML = _remoteLoginHtml(src);
  root.classList?.remove?.("closing");
  root.hidden = false;
  if (typeof bindDimClose === "function") bindDimClose(root, () => stopSourceQr(true));
  document.addEventListener?.("keydown", _onRemoteLoginKey);
  _bindRemoteScreenEvents($("#rlScreen"), seq);
}

function _closeRemoteLoginDom() {
  clearTimeout(_rl.frameTimer);
  clearTimeout(_rl.moveTimer);
  const wake = _rl.frameWake;
  Object.assign(_rl, {
    open: false,
    frameTimer: null,
    frameWake: null,
    moveTimer: null,
    queue: [],
    moveBuf: [],
    inFlight: false,
    dragging: false,
    pointerId: null,
    hasFrame: false,
    frameErrs: 0,
  });
  wake?.();
  document.removeEventListener?.("keydown", _onRemoteLoginKey);
  const root = $("#remoteLogin");
  if (!root) return;
  root.hidden = true;
  root.classList?.remove?.("closing");
  root.innerHTML = "";
}

async function _remoteFrameLoop(sourceId, seq) {
  while (_sourceQr.open && _sourceQr.seq === seq && _sourceQr.source === sourceId && _sourceQr.mode === "remote") {
    if (state.view !== "system" || state.sysTab !== sourceTab(sourceId) || state.sub !== `source:${sourceId}`) {
      stopSourceQr();
      return;
    }
    try {
      const res = await api("/api/agent/source/qr/frame", {
        source: sourceId,
        token: _sourceQr.token,
        after: _sourceQr.frameSeq,
      });
      if (!_sourceQr.open || _sourceQr.seq !== seq) return;
      _rl.frameErrs = 0;
      if (res.width > 0 && res.height > 0 && (res.width !== _sourceQr.width || res.height !== _sourceQr.height)) {
        _sourceQr.width = res.width;
        _sourceQr.height = res.height;
        const frameBox = $("#rlFrame");
        if (frameBox?.style?.setProperty) {
          frameBox.style.setProperty("--rl-ar", `${res.width}/${res.height}`);
          frameBox.style.setProperty("--rl-ratio", (res.width / res.height).toFixed(5));
        }
      }
      if (typeof res.seq === "number" && res.seq >= _sourceQr.frameSeq) {
        _sourceQr.frameSeq = res.seq;
      }
      if (typeof res.url === "string" && res.url !== _sourceQr.url) {
        _sourceQr.url = res.url;
        const hostEl = $("#rlHost");
        const host = _remoteHostLabel(res.url);
        if (hostEl && host) hostEl.textContent = host;
      }
      if (res.changed && res.image) {
        _rl.hasFrame = true;
        const screen = $("#rlScreen");
        if (screen) screen.src = res.image;
        _paintRemoteChrome();
      }
      if (res.state && res.state !== "waiting") {
        pollSourceQr(sourceId, seq);
        return;
      }
    } catch (_) {
      if (!_sourceQr.open || _sourceQr.seq !== seq) return;
      if (++_rl.frameErrs >= 3) {
        pollSourceQr(sourceId, seq);
        return;
      }
      await new Promise(resolve => {
        _rl.frameWake = resolve;
        _rl.frameTimer = setTimeout(() => {
          _rl.frameTimer = null;
          _rl.frameWake = null;
          resolve();
        }, 600);
      });
    }
  }
}

function sourceQrInnerHtml(src) {
  const sessionMode = _isSessionQrMode(_sourceQr.mode) || _isSessionQrMode(src.qr_mode);
  const isRemote = _sourceQr.mode === "remote" || (!_sourceQr.mode && src.qr_mode === "remote");
  if (_sourceQr.state === "loading") {
    const msg = sessionMode ? `正在打开${src.name}登录窗口…` : "正在生成二维码…";
    return `<div class="qr-wrap"><div class="qr-info"><div class="qr-status">${esc(msg)}</div>
      <div class="qr-actions"><button type="button" class="ios-btn" onclick="stopSourceQr(true)">取消</button></div></div></div>`;
  }
  const meta = {
    waiting: ["green", "等待扫码", _sourceQr.detail || (isRemote
      ? `已在面板打开「${src.name}远程登录」窗口，请扫码或按提示完成验证`
      : sessionMode
        ? `请在弹出的${src.name}登录窗口中用手机${src.name} App 扫码`
        : `打开手机${src.name} App 扫一扫`)],
    scanned: ["orange", "已扫码", _sourceQr.detail || "请在手机上确认登录"],
    expired: ["red", "已过期", _sourceQr.detail || (sessionMode ? "登录窗口已超时，点「重新打开」重试" : "二维码已失效，点「重新生成」获取新的")],
    error: ["red", "扫码异常", _sourceQr.detail || "请重试"],
  }[_sourceQr.state] || ["gray", _sourceQr.detail || "等待扫码", ""];
  const img = _sourceQr.image
    ? `<div class="qr-card${_sourceQr.state === "expired" || _sourceQr.state === "error" ? " expired" : ""}"><img class="qr-img" src="${esc(_sourceQr.image)}" alt="${esc(src.name)}扫码登录二维码"></div>`
    : "";
  const retryLbl = sessionMode ? "重新打开" : "重新生成";
  const regen = _sourceQr.state === "expired" || _sourceQr.state === "error"
    ? `<button type="button" class="ios-btn pri" onclick="startSourceQr('${esc(src.id)}')">${retryLbl}</button>` : "";
  return `<div class="qr-wrap">${img}<div class="qr-info">
    <div class="qr-status"><span class="dot ${meta[0]}"></span>${esc(meta[1])}</div>
    <div class="qr-hint">${esc(meta[2])}</div>
    <div class="qr-actions">${regen}<button type="button" class="ios-btn" onclick="stopSourceQr(true)">取消</button></div>
  </div></div>`;
}

function sourceQrRowHtml(src) {
  return _sourceQr.open && _sourceQr.source === src.id
    ? `<div class="set-row qr-row" id="sourceQrRow" data-source="${esc(src.id)}">${sourceQrInnerHtml(src)}</div>`
    : "";
}

function _paintSourceQr() {
  const src = state.config?.sources?.find(s => s.id === _sourceQr.source);
  const row = $("#sourceQrRow");
  if (row && src && row.dataset.source === src.id) row.innerHTML = sourceQrInnerHtml(src);
  else if (state.view === "system" && state.sysTab === sourceTab(_sourceQr.source) && state.sub === `source:${_sourceQr.source}`) redrawConfig();
}

function stopSourceQr(redraw = false, opts = {}) {
  const wasOpen = _sourceQr.open;
  const prevSrc = _sourceQr.source, prevTok = _sourceQr.token, prevMode = _sourceQr.mode;
  _sourceQr.seq++;
  clearTimeout(_sourceQr.timer);
  _closeRemoteLoginDom();
  Object.assign(_sourceQr, {
    open: false, source: "", mode: "", state: "", token: "", image: "", detail: "",
    width: 920, height: 680, frameSeq: 0, url: "", timer: null, errs: 0, polling: false,
  });
  if (opts.notify !== false && _isSessionQrMode(prevMode) && prevSrc && prevTok) {
    _cancelSourceQrRemote(prevSrc, prevTok, Boolean(opts.keepalive));
  }
  if (redraw && wasOpen) redrawConfig();
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pagehide", () => {
    if (_sourceQr.open && _isSessionQrMode(_sourceQr.mode) && _sourceQr.token) {
      stopSourceQr(false, { notify: true, keepalive: true });
    }
  });
}

async function startSourceQr(sourceId) {
  const prevSrc = _sourceQr.source, prevTok = _sourceQr.token, prevMode = _sourceQr.mode;
  const seq = ++_sourceQr.seq;
  clearTimeout(_sourceQr.timer);
  _closeRemoteLoginDom();
  if (_isSessionQrMode(prevMode) && prevSrc && prevTok && prevSrc !== sourceId) {
    _cancelSourceQrRemote(prevSrc, prevTok);
  }
  const src = state.config?.sources?.find(s => s.id === sourceId);
  const initMode = src?.qr_mode || "";
  Object.assign(_sourceQr, {
    open: true, source: sourceId, mode: initMode, state: "loading", token: "", image: "", detail: "",
    width: 920, height: 680, frameSeq: 0, url: "", timer: null, errs: 0, polling: false,
  });
  _paintSourceQr();
  try {
    const res = await api("/api/agent/source/qr/start", { source: sourceId });
    if (_sourceQr.seq !== seq) {
      if (_isSessionQrMode(res.mode || initMode) && res.token) _cancelSourceQrRemote(sourceId, res.token);
      return;
    }
    const mode = res.mode || initMode;
    const width = Number(res.width) > 0 ? Number(res.width) : 920;
    const height = Number(res.height) > 0 ? Number(res.height) : 680;
    Object.assign(_sourceQr, {
      state: "waiting", mode, token: res.token, image: res.image || "", detail: res.detail || "",
      width, height, frameSeq: 0, url: "",
    });
    _paintSourceQr();
    if (mode === "remote") {
      _openRemoteLoginModal(src, seq);
      _remoteFrameLoop(sourceId, seq);
    } else {
      _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), mode === "window" ? QR_WINDOW_POLL_MS : QR_POLL_MS);
    }
  } catch (e) {
    if (_sourceQr.seq !== seq) return;
    Object.assign(_sourceQr, { state: "error", detail: e.message });
    _paintSourceQr();
    _paintRemoteChrome();
  }
}

async function pollSourceQr(sourceId, seq) {
  if (!_sourceQr.open || _sourceQr.seq !== seq || _sourceQr.source !== sourceId || _sourceQr.polling) return;
  if (state.view !== "system" || state.sysTab !== sourceTab(sourceId) || state.sub !== `source:${sourceId}`) {
    stopSourceQr();
    return;
  }
  _sourceQr.polling = true;
  try {
    const res = await api("/api/agent/source/qr/poll", { source: sourceId, token: _sourceQr.token });
    if (_sourceQr.seq !== seq) return;
    _sourceQr.errs = 0;
    if (res.state === "ok") {
      stopSourceQr(false, { notify: false });
      state.config = res.config;
      toast(res.check?.detail || "扫码登录成功");
      renderSidebar();
      if (state.view === "system") renderSystemHeader();
      if (!hasUnsavedFields()) redrawConfig();
      else _needRedraw = true;
      return;
    }
    if (res.state === "canceled") {
      stopSourceQr(true, { notify: false });
      toast(res.detail || "已关闭登录窗口");
      return;
    }
    if (res.state === "expired") {
      Object.assign(_sourceQr, { state: "expired", detail: res.detail || "二维码已过期" });
      _paintSourceQr();
      _paintRemoteChrome();
      return;
    }
    if (res.state === "error") {
      Object.assign(_sourceQr, { state: "error", detail: res.detail || "扫码异常，请重试" });
      _paintSourceQr();
      _paintRemoteChrome();
      return;
    }
    if (_sourceQr.state !== res.state || _sourceQr.detail !== (res.detail || "")) {
      Object.assign(_sourceQr, { state: res.state, detail: res.detail || "" });
      _paintSourceQr();
      _paintRemoteChrome();
    }
    if (_sourceQr.mode === "remote") {
      _remoteFrameLoop(sourceId, seq);
    } else {
      _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), _sourceQr.mode === "window" ? QR_WINDOW_POLL_MS : QR_POLL_MS);
    }
  } catch (e) {
    if (_sourceQr.seq !== seq) return;
    if (++_sourceQr.errs < 3) {
      _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), 3000);
      return;
    }
    Object.assign(_sourceQr, { state: "error", detail: e.message });
    _paintSourceQr();
    _paintRemoteChrome();
  } finally {
    if (_sourceQr.seq === seq) _sourceQr.polling = false;
  }
}
