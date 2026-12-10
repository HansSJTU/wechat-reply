// Sites' QR-code logins (媒体与内容 → <site>): start, poll until scanned or expired, cancel.

// ---- Generic QR-code login (in 媒体与内容 → <source>) ----
const QR_POLL_MS = 2000;
const QR_WINDOW_POLL_MS = 1000;
const _sourceQr = { open: false, source: "", mode: "", state: "", token: "", image: "", detail: "", timer: null, seq: 0, errs: 0 };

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

function sourceQrInnerHtml(src) {
  const win = _sourceQr.mode === "window" || src.qr_mode === "window";
  if (_sourceQr.state === "loading") {
    const msg = win ? `正在打开${src.name}登录窗口…` : "正在生成二维码…";
    return `<div class="qr-wrap"><div class="qr-info"><div class="qr-status">${esc(msg)}</div>
      <div class="qr-actions"><button type="button" class="ios-btn" onclick="stopSourceQr(true)">取消</button></div></div></div>`;
  }
  const meta = {
    waiting: ["green", "等待扫码", _sourceQr.detail || (win ? `请在弹出的${src.name}登录窗口中用手机${src.name} App 扫码` : `打开手机${src.name} App 扫一扫`)],
    scanned: ["orange", "已扫码", _sourceQr.detail || "请在手机上确认登录"],
    expired: ["red", "已过期", _sourceQr.detail || (win ? "登录窗口已超时，点「重新打开」重试" : "二维码已失效，点「重新生成」获取新的")],
    error: ["red", "扫码异常", _sourceQr.detail || "请重试"],
  }[_sourceQr.state] || ["gray", _sourceQr.detail || "等待扫码", ""];
  const img = _sourceQr.image
    ? `<div class="qr-card${_sourceQr.state === "expired" || _sourceQr.state === "error" ? " expired" : ""}"><img class="qr-img" src="${esc(_sourceQr.image)}" alt="${esc(src.name)}扫码登录二维码"></div>`
    : "";
  const retryLbl = win ? "重新打开" : "重新生成";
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
  Object.assign(_sourceQr, { open: false, source: "", mode: "", state: "", token: "", image: "", detail: "", timer: null, errs: 0 });
  if (opts.notify !== false && prevMode === "window" && prevSrc && prevTok) {
    _cancelSourceQrRemote(prevSrc, prevTok, Boolean(opts.keepalive));
  }
  if (redraw && wasOpen) redrawConfig();
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pagehide", () => {
    if (_sourceQr.open && _sourceQr.mode === "window" && _sourceQr.token) {
      stopSourceQr(false, { notify: true, keepalive: true });
    }
  });
}

async function startSourceQr(sourceId) {
  const prevSrc = _sourceQr.source, prevTok = _sourceQr.token, prevMode = _sourceQr.mode;
  const seq = ++_sourceQr.seq;
  clearTimeout(_sourceQr.timer);
  if (prevMode === "window" && prevSrc && prevTok && prevSrc !== sourceId) {
    _cancelSourceQrRemote(prevSrc, prevTok);
  }
  const src = state.config?.sources?.find(s => s.id === sourceId);
  const initMode = src?.qr_mode || "";
  Object.assign(_sourceQr, { open: true, source: sourceId, mode: initMode, state: "loading", token: "", image: "", detail: "", timer: null, errs: 0 });
  _paintSourceQr();
  try {
    const res = await api("/api/agent/source/qr/start", { source: sourceId });
    if (_sourceQr.seq !== seq) {
      if ((res.mode || initMode) === "window" && res.token) _cancelSourceQrRemote(sourceId, res.token);
      return;
    }
    const mode = res.mode || initMode;
    Object.assign(_sourceQr, { state: "waiting", mode, token: res.token, image: res.image || "", detail: res.detail || "" });
    _paintSourceQr();
    _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), mode === "window" ? QR_WINDOW_POLL_MS : QR_POLL_MS);
  } catch (e) {
    if (_sourceQr.seq !== seq) return;
    Object.assign(_sourceQr, { state: "error", detail: e.message });
    _paintSourceQr();
  }
}

async function pollSourceQr(sourceId, seq) {
  if (!_sourceQr.open || _sourceQr.seq !== seq || _sourceQr.source !== sourceId) return;
  if (state.view !== "system" || state.sysTab !== sourceTab(sourceId) || state.sub !== `source:${sourceId}`) {
    stopSourceQr();
    return;
  }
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
      return;
    }
    if (res.state === "error") {
      Object.assign(_sourceQr, { state: "error", detail: res.detail || "扫码异常，请重试" });
      _paintSourceQr();
      return;
    }
    if (_sourceQr.state !== res.state || _sourceQr.detail !== (res.detail || "")) {
      Object.assign(_sourceQr, { state: res.state, detail: res.detail || "" });
      _paintSourceQr();
    }
    _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), _sourceQr.mode === "window" ? QR_WINDOW_POLL_MS : QR_POLL_MS);
  } catch (e) {
    if (_sourceQr.seq !== seq) return;
    if (++_sourceQr.errs < 3) {
      _sourceQr.timer = setTimeout(() => pollSourceQr(sourceId, seq), 3000);
      return;
    }
    Object.assign(_sourceQr, { state: "error", detail: e.message });
    _paintSourceQr();
  }
}
