// ---- Chat image lightbox viewer (WeChat-style zoom & prev/next navigation) ----
const IV_MIN_SCALE = 1;
const IV_MAX_SCALE = 5;
const IV_ZOOM_STEP = 1.35;
const IV_SWIPE_PX = 48;

const IV_LEFT_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg>';
const IV_RIGHT_SVG = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18l6-6-6-6"/></svg>';
const IV_CLOSE_SVG = '<svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M3 3l8 8M11 3l-8 8"/></svg>';
const IV_ZOOM_OUT_SVG = _svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.8-3.8"/><line x1="8" y1="11" x2="14" y2="11"/>', 15);
const IV_ZOOM_IN_SVG = _svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.8-3.8"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/>', 15);
const IV_ROTATE_SVG = _svg('<path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>', 15);
const IV_LOCATE_SVG = _svg('<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>', 14.5);
const IV_DOWNLOAD_SVG = _svg('<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 20h14"/>', 15);

const iv = {
  open: false, chat: "", items: [], idx: -1, curKey: "",
  scale: 1, rot: 0, tx: 0, ty: 0, swipeX: 0, failed: false,
  prevFocus: null, seq: 0, closeTimer: null,
  drag: null, swipe: null, pinch: null, lastTap: null, lastTouchEnd: 0, flashTimer: null,
};

// A browser follows a touch double-tap with its own dblclick (touch-action: none turns off its double-tap zoom);
// touchend has already toggled the zoom, so that dblclick must not toggle it back.
const IV_TOUCH_DBLCLICK_MS = 800;

function chatImageKey(i, seen) {
  const base = `${i.time}|${i.bot ? 1 : 0}|${i.self ? 1 : 0}|${i.image}`;
  const n = (seen.get(base) || 0) + 1;
  seen.set(base, n);
  return `${base}#${n}`;
}

// Chronological list of viewable photos in `c` (excludes stickers, expired images without files, and pending rows).
function chatImagesOf(c) {
  if (!c?.items?.length) return [];
  const seen = new Map(), out = [];
  for (let idx = 0; idx < c.items.length; idx++) {
    const i = c.items[idx];
    if (i.kind !== "msg" || i.pending || i.type !== "image" || !i.image) continue;
    out.push({
      itemIdx: idx,
      key: chatImageKey(i, seen),
      image: i.image,
      src: `/media/${encodeURIComponent(i.image)}`,
      who: msgWhoLabel(i, c) || (c.is_group ? "群成员" : (c.name || "")),
      time: i.time,
      alt: i.text && i.text !== "[图片]" ? i.text : "图片",
    });
  }
  return out;
}

function imgViewerShellHtml() {
  return `<div class="iv-top">
      <div class="iv-info">
        <span class="iv-count" id="ivCount"></span>
        <span class="iv-meta truncate" id="ivMeta"></span>
      </div>
      <button type="button" class="iv-close" id="ivClose" onclick="closeChatImage()" title="关闭（Esc）" aria-label="关闭图片预览">${IV_CLOSE_SVG}</button>
    </div>
    <div class="iv-stage" id="ivStage">
      <button type="button" class="iv-nav prev" id="ivPrev" onclick="stepChatImage(-1)" title="上一张（←）" aria-label="上一张">${IV_LEFT_SVG}</button>
      <div class="iv-canvas" id="ivCanvas">
        <img class="iv-img" id="ivImg" alt="" draggable="false">
        <div class="iv-err" id="ivErr" hidden>图片无法加载或已清理</div>
      </div>
      <button type="button" class="iv-nav next" id="ivNext" onclick="stepChatImage(1)" title="下一张（→）" aria-label="下一张">${IV_RIGHT_SVG}</button>
    </div>
    <div class="iv-foot">
      <div class="iv-thumbs" id="ivThumbs" role="list" aria-label="会话图片缩略图"></div>
      <div class="iv-bar" role="toolbar" aria-label="图片操作">
        <button type="button" class="iv-tool" id="ivZoomOut" onclick="zoomChatImage(-1)" title="缩小（-）" aria-label="缩小">${IV_ZOOM_OUT_SVG}</button>
        <button type="button" class="iv-tool iv-pct" id="ivZoomReset" onclick="resetChatImageTransform()" title="重置缩放与旋转（0）" aria-label="重置缩放">100%</button>
        <button type="button" class="iv-tool" id="ivZoomIn" onclick="zoomChatImage(1)" title="放大（+）" aria-label="放大">${IV_ZOOM_IN_SVG}</button>
        <span class="iv-sep" aria-hidden="true"></span>
        <button type="button" class="iv-tool" id="ivRotate" onclick="rotateChatImage()" title="旋转 90°（R）" aria-label="旋转">${IV_ROTATE_SVG}</button>
        <button type="button" class="iv-tool" id="ivLocate" onclick="locateChatImage()" title="定位到聊天位置" aria-label="定位到聊天位置">${IV_LOCATE_SVG}</button>
        <a class="iv-tool" id="ivDownload" href="#" download title="下载原图" aria-label="下载原图">${IV_DOWNLOAD_SVG}</a>
      </div>
    </div>`;
}

function _isIvBackdrop(t) {
  return Boolean(t && (t.id === "imgViewer" || t.id === "ivStage" || t.id === "ivCanvas" || t.classList?.contains?.("iv-foot")));
}

function _bindImgViewerEvents(root) {
  if (root._ivBound || !root.addEventListener) return;
  root._ivBound = true;
  let downBackdrop = false, downX = 0, downY = 0;

  root.addEventListener("mousedown", e => {
    downBackdrop = e.button === 0 && _isIvBackdrop(e.target);
    downX = e.clientX || 0; downY = e.clientY || 0;
  });
  root.addEventListener("click", e => {
    if (!iv.open) return;
    if (downBackdrop && _isIvBackdrop(e.target) && Math.hypot((e.clientX || 0) - downX, (e.clientY || 0) - downY) < 8) {
      closeChatImage();
    }
    downBackdrop = false;
  });
  root.addEventListener("dblclick", e => {
    if (!iv.open || e.target?.id !== "ivImg") return;
    e.preventDefault();
    if (e.sourceCapabilities?.firesTouchEvents || Date.now() - iv.lastTouchEnd < IV_TOUCH_DBLCLICK_MS) return;
    if (iv.scale > 1.01) setChatImageScale(1);
    else setChatImageScale(2, e.clientX, e.clientY);
  });
  root.addEventListener("wheel", e => {
    if (!iv.open) return;
    const strip = e.target?.closest?.("#ivThumbs");
    if (strip) {
      if (strip.scrollWidth > strip.clientWidth && Math.abs(e.deltaY || 0) > Math.abs(e.deltaX || 0)) {
        e.preventDefault();
        strip.scrollLeft += e.deltaY;
      }
      return;
    }
    e.preventDefault();
    const factor = Math.exp(-(e.deltaY || 0) * (e.ctrlKey ? 0.01 : 0.0025));
    setChatImageScale(iv.scale * factor, e.clientX, e.clientY);
  }, { passive: false });

  // Pointer drag pans the photo when zoomed in (mouse or 1-finger pointer).
  root.addEventListener("pointerdown", e => {
    if (!iv.open || e.target?.id !== "ivImg" || iv.scale <= 1.001) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (e.pointerType === "touch") return;  // touch pan & pinch handled by touch listeners below
    e.preventDefault();
    iv.drag = { id: e.pointerId, x: e.clientX, y: e.clientY, tx: iv.tx, ty: iv.ty };
    e.target.setPointerCapture?.(e.pointerId);
    _applyIvTransform({ instant: true });
  });
  root.addEventListener("pointermove", e => {
    if (!iv.open || !iv.drag || e.pointerId !== iv.drag.id) return;
    const dx = e.clientX - iv.drag.x, dy = e.clientY - iv.drag.y;
    [iv.tx, iv.ty] = clampIvPan(iv.drag.tx + dx, iv.drag.ty + dy, iv.scale);
    _applyIvTransform({ instant: true });
  });
  const endDrag = e => {
    if (!iv.drag || (e && e.pointerId !== iv.drag.id)) return;
    iv.drag = null;
    if (iv.open) _applyIvTransform();
  };
  root.addEventListener("pointerup", endDrag);
  root.addEventListener("pointercancel", endDrag);

  // Touch: 2-finger pinch-zoom, 1-finger pan when zoomed, or 1-finger horizontal swipe to switch photos at 1x.
  root.addEventListener("touchstart", e => {
    if (!iv.open || e.target?.closest?.("button, a, .iv-thumbs, .iv-bar, .iv-top")) return;
    if (e.touches.length === 2) {
      iv.swipe = null; iv.swipeX = 0;
      const [a, b] = e.touches;
      iv.pinch = {
        dist: Math.max(1, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY)),
        scale: iv.scale,
        cx: (a.clientX + b.clientX) / 2,
        cy: (a.clientY + b.clientY) / 2,
      };
      return;
    }
    if (e.touches.length !== 1) return;
    const t = e.touches[0];
    if (iv.scale > 1.001) {
      iv.swipe = { mode: "pan", x: t.clientX, y: t.clientY, tx: iv.tx, ty: iv.ty, moved: false };
    } else {
      iv.swipe = { mode: "nav", x: t.clientX, y: t.clientY, locked: "", moved: false };
    }
  }, { passive: true });

  root.addEventListener("touchmove", e => {
    if (!iv.open) return;
    if (e.touches.length === 2 && iv.pinch) {
      e.preventDefault();
      const [a, b] = e.touches;
      const dist = Math.max(1, Math.hypot(b.clientX - a.clientX, b.clientY - a.clientY));
      setChatImageScale(iv.pinch.scale * (dist / iv.pinch.dist), iv.pinch.cx, iv.pinch.cy);
      return;
    }
    if (e.touches.length !== 1 || !iv.swipe) return;
    const t = e.touches[0];
    const dx = t.clientX - iv.swipe.x, dy = t.clientY - iv.swipe.y;
    if (Math.hypot(dx, dy) > 6) iv.swipe.moved = true;
    if (iv.swipe.mode === "pan") {
      e.preventDefault();
      [iv.tx, iv.ty] = clampIvPan(iv.swipe.tx + dx, iv.swipe.ty + dy, iv.scale);
      _applyIvTransform({ instant: true });
      return;
    }
    if (!iv.swipe.locked && Math.hypot(dx, dy) > 10) {
      iv.swipe.locked = Math.abs(dx) > Math.abs(dy) * 1.15 ? "x" : "y";
    }
    if (iv.swipe.locked === "x") {
      e.preventDefault();
      const atEdge = (dx > 0 && iv.idx <= 0) || (dx < 0 && iv.idx >= iv.items.length - 1);
      iv.swipeX = dx * (atEdge ? 0.25 : 0.85);
      _applyIvTransform({ instant: true });
    }
  }, { passive: false });

  const endTouch = e => {
    if (!iv.open) return;
    iv.lastTouchEnd = Date.now();
    if (iv.pinch && (!e.touches || e.touches.length < 2)) {
      iv.pinch = null;
      _applyIvTransform();
    }
    if (!iv.swipe) return;
    const sw = iv.swipe;
    iv.swipe = null;
    const ct = e.changedTouches?.[0];
    if (!sw.moved && ct && e.type === "touchend" && e.target?.id === "ivImg") {
      const now = Date.now();
      if (iv.lastTap && now - iv.lastTap.t < 280 && Math.hypot(ct.clientX - iv.lastTap.x, ct.clientY - iv.lastTap.y) < 24) {
        iv.lastTap = null;
        iv.swipeX = 0;
        if (iv.scale > 1.01) setChatImageScale(1);
        else setChatImageScale(2, ct.clientX, ct.clientY);
        return;
      }
      iv.lastTap = { t: now, x: ct.clientX, y: ct.clientY };
    }
    if (sw.mode === "nav" && sw.locked === "x") {
      const dx = (ct ? ct.clientX : sw.x) - sw.x;
      iv.swipeX = 0;
      if (dx <= -IV_SWIPE_PX && iv.idx < iv.items.length - 1) { stepChatImage(1); return; }
      if (dx >= IV_SWIPE_PX && iv.idx > 0) { stepChatImage(-1); return; }
    }
    iv.swipeX = 0;
    _applyIvTransform();
  };
  root.addEventListener("touchend", endTouch);
  root.addEventListener("touchcancel", endTouch);
}

function clampIvPan(tx, ty, scale = iv.scale) {
  if (scale <= IV_MIN_SCALE + 0.001) return [0, 0];
  const stage = $("#ivStage"), img = $("#ivImg");
  const sw = stage?.clientWidth || (typeof window !== "undefined" && window.innerWidth) || 1200;
  const sh = stage?.clientHeight || (typeof window !== "undefined" && window.innerHeight) || 800;
  const quarter = Math.abs(Math.round(iv.rot / 90)) % 2 === 1;
  const iw = img?.offsetWidth || 0, ih = img?.offsetHeight || 0;
  const bw = iw && ih ? (quarter ? ih : iw) : sw * 0.72;
  const bh = iw && ih ? (quarter ? iw : ih) : sh * 0.72;
  const maxX = Math.max((bw * scale - Math.min(bw, sw * 0.35)) / 2, (scale - 1) * 200);
  const maxY = Math.max((bh * scale - Math.min(bh, sh * 0.35)) / 2, (scale - 1) * 160);
  return [Math.min(maxX, Math.max(-maxX, tx)), Math.min(maxY, Math.max(-maxY, ty))];
}

function _applyIvTransform({ instant = false } = {}) {
  const img = $("#ivImg");
  const quarter = Math.abs(Math.round(iv.rot / 90)) % 2 === 1;
  if (img) {
    img.classList?.toggle("quarter", quarter);
    img.classList?.toggle("zoomed", iv.scale > 1.001);
    img.classList?.toggle("dragging", Boolean(iv.drag));
    const noAnim = Boolean(instant || iv.drag || iv.swipe || iv.pinch);
    img.classList?.toggle("instant", noAnim);
    const x = Math.round((iv.tx + (iv.swipeX || 0)) * 100) / 100;
    const y = Math.round(iv.ty * 100) / 100;
    const s = Math.round(iv.scale * 1000) / 1000;
    if (img.style) img.style.transform = `translate3d(${x}px, ${y}px, 0) scale(${s}) rotate(${iv.rot}deg)`;
    if (instant && !iv.drag && !iv.swipe && !iv.pinch) {
      void img.offsetWidth;
      img.classList?.remove("instant");
    }
  }
  const outBtn = $("#ivZoomOut"), inBtn = $("#ivZoomIn"), pctBtn = $("#ivZoomReset");
  const atMin = iv.scale <= IV_MIN_SCALE + 0.001, atMax = iv.scale >= IV_MAX_SCALE - 0.001;
  const active = typeof document !== "undefined" ? document.activeElement : null;
  if (outBtn) {
    if (atMin && active === outBtn) (inBtn && !atMax ? inBtn : pctBtn)?.focus?.({ preventScroll: true });
    outBtn.disabled = atMin;
  }
  if (inBtn) {
    if (atMax && active === inBtn) (outBtn && !atMin ? outBtn : pctBtn)?.focus?.({ preventScroll: true });
    inBtn.disabled = atMax;
  }
  if (pctBtn) {
    pctBtn.textContent = `${Math.round(iv.scale * 100)}%`;
    pctBtn.classList?.toggle("active", iv.scale > 1.001 || (iv.rot % 360) !== 0);
  }
}

function _preloadAdjacentChatImages() {
  if (typeof Image !== "function" || !iv.open) return;
  for (const k of [iv.idx - 1, iv.idx + 1]) {
    const item = iv.items[k];
    if (item?.src) { const pre = new Image(); pre.src = item.src; }
  }
}

function ivThumbHtml(item, idx, active, curIdx = idx) {
  const tip = [item.who, item.time ? chatSearchTime(item.time) : ""].filter(Boolean).join(" · ");
  const lazy = Math.abs(idx - curIdx) > 10 ? ' loading="lazy"' : "";
  return `<button type="button" class="iv-th${active ? " on" : ""}" data-idx="${idx}" onclick="goChatImage(${idx})"
      tabindex="${active ? "0" : "-1"}" aria-current="${active ? "true" : "false"}"${tip ? ` title="${esc(tip)}"` : ""} aria-label="第 ${idx + 1} 张图片">
    <img${lazy} decoding="async" src="${esc(item.src)}" alt="" draggable="false" onerror="this.classList.add('broken')">
  </button>`;
}

function _centerIvThumb(strip, curBtn, instant) {
  if (!strip || !curBtn || strip.scrollWidth <= strip.clientWidth) return;
  // .iv-thumbs is positioned (and has backdrop-filter), so curBtn.offsetLeft is already relative to strip.
  const relLeft = (curBtn.offsetLeft || 0) - (curBtn.offsetParent === strip ? 0 : (strip.offsetLeft || 0));
  const raw = relLeft - (strip.clientWidth - (curBtn.offsetWidth || 0)) / 2;
  const left = Math.max(0, Math.min(strip.scrollWidth - strip.clientWidth, raw));
  if (instant || reduceMotion() || typeof strip.scrollTo !== "function") strip.scrollLeft = left;
  else strip.scrollTo({ left, behavior: "smooth" });
}

function _paintIvThumbs({ instant = false } = {}) {
  const strip = $("#ivThumbs");
  if (!strip) return;
  const keys = iv.items.map((x, n) => `${n}:${x.key}`);
  const hadFocusOnThumb = Boolean(typeof document !== "undefined" && document.activeElement?.classList?.contains?.("iv-th"));
  const changed = updateRows(strip, keys, (_, n) => ivThumbHtml(iv.items[n], n, n === iv.idx, iv.idx));
  if (!changed && strip._activeIdx === iv.idx && !instant) return;
  for (const el of strip.querySelectorAll?.(".iv-th.on") || []) {
    if (Number(el.dataset?.idx) !== iv.idx) {
      el.classList?.remove("on");
      el.setAttribute?.("aria-current", "false");
      el.setAttribute?.("tabindex", "-1");
    }
  }
  const curBtn = strip.querySelector?.(`.iv-th[data-idx="${iv.idx}"]`) || strip.children?.[iv.idx];
  if (curBtn) {
    curBtn.classList?.add("on");
    curBtn.setAttribute?.("aria-current", "true");
    curBtn.setAttribute?.("tabindex", "0");
    const thImg = curBtn.querySelector?.("img");
    if (thImg && thImg.loading === "lazy") thImg.loading = "eager";
    if (hadFocusOnThumb) curBtn.focus?.({ preventScroll: true });
    _centerIvThumb(strip, curBtn, instant);
  }
  strip._activeIdx = iv.idx;
}

function _paintChatImage({ dir = 0, keepTransform = false, instantThumbs = false } = {}) {
  const cur = iv.items[iv.idx];
  if (!cur) return;
  const total = iv.items.length;
  const countEl = $("#ivCount"), metaEl = $("#ivMeta");
  if (countEl) countEl.textContent = `${iv.idx + 1} / ${total}`;
  if (metaEl) metaEl.textContent = [cur.who, cur.time ? chatSearchTime(cur.time) : ""].filter(Boolean).join(" · ");

  const prevBtn = $("#ivPrev"), nextBtn = $("#ivNext"), closeBtn = $("#ivClose");
  const single = total <= 1;
  const prevDis = single || iv.idx <= 0, nextDis = single || iv.idx >= total - 1;
  const active = typeof document !== "undefined" ? document.activeElement : null;
  if (prevBtn) {
    if (prevDis && active === prevBtn) (!nextDis && nextBtn ? nextBtn : closeBtn)?.focus?.({ preventScroll: true });
    prevBtn.hidden = single;
    prevBtn.disabled = prevDis;
  }
  if (nextBtn) {
    if (nextDis && active === nextBtn) (!prevDis && prevBtn ? prevBtn : closeBtn)?.focus?.({ preventScroll: true });
    nextBtn.hidden = single;
    nextBtn.disabled = nextDis;
  }

  const locBtn = $("#ivLocate");
  if (locBtn) locBtn.hidden = !(cur.itemIdx >= 0 && state.view === "chat" && state.tab === "chat");

  const dl = $("#ivDownload");
  if (dl) {
    dl.href = cur.src;
    dl.setAttribute?.("download", cur.image);
  }

  const img = $("#ivImg"), errEl = $("#ivErr"), canvas = $("#ivCanvas");
  if (img && img.dataset?.key !== cur.key) {
    iv.failed = false;
    if (!keepTransform) { iv.scale = 1; iv.rot = 0; iv.tx = 0; iv.ty = 0; iv.swipeX = 0; }
    if (errEl) errEl.hidden = true;
    img.hidden = false;
    if (img.dataset) img.dataset.key = cur.key;
    img.alt = cur.alt || "图片";
    img.onload = () => {
      if (!iv.open || iv.items[iv.idx]?.key !== cur.key) return;
      iv.failed = false;
      img.hidden = false;
      if (errEl) errEl.hidden = true;
    };
    img.onerror = () => {
      if (!iv.open || iv.items[iv.idx]?.key !== cur.key) return;
      iv.failed = true;
      img.hidden = true;
      if (errEl) errEl.hidden = false;
    };
    img.src = cur.src;
    _applyIvTransform({ instant: true });
    if (dir && !reduceMotion()) {
      canvas?.animate?.(
        [{ opacity: 0.32, transform: `translateX(${dir > 0 ? 20 : -20}px)` }, { opacity: 1, transform: "none" }],
        { duration: 165, easing: "cubic-bezier(0.32, 0.72, 0, 1)" },
      );
    }
    _preloadAdjacentChatImages();
  } else {
    _applyIvTransform();
  }
  _paintIvThumbs({ instant: instantThumbs });
}

function openChatImage(target) {
  const root = $("#imgViewer");
  if (!root) return false;
  let itemIdx = -1, file = "", fallbackAlt = "图片";
  if (typeof target === "number") {
    itemIdx = target;
  } else if (target) {
    const rawIdx = target.closest?.(".m")?.dataset?.item;
    if (rawIdx != null && rawIdx !== "") itemIdx = Number(rawIdx);
    file = target.dataset?.image || "";
    fallbackAlt = target.alt || "图片";
  }
  const c = cv.data?.chat === state.sel ? cv.data : null;
  let items = c ? chatImagesOf(c) : [];
  if (!items.length && file) {
    items = [{
      itemIdx: Number.isInteger(itemIdx) ? itemIdx : -1,
      key: file,
      image: file,
      src: `/media/${encodeURIComponent(file)}`,
      who: "",
      time: 0,
      alt: fallbackAlt,
    }];
  }
  if (!items.length) return false;

  let idx = itemIdx >= 0 ? items.findIndex(x => x.itemIdx === itemIdx && (!file || x.image === file)) : -1;
  if (idx < 0 && itemIdx >= 0) idx = items.findIndex(x => x.itemIdx === itemIdx);
  if (idx < 0 && file) idx = items.findIndex(x => x.image === file);
  if (idx < 0) idx = items.length - 1;

  const history = $("#cvHead");
  if (history?.hidePopover && history.matches?.(":popover-open")) history.hidePopover();
  closeChatSearchList();

  clearTimeout(iv.closeTimer);
  iv.seq++;
  const wasOpen = iv.open;
  Object.assign(iv, {
    open: true,
    chat: c?.chat || state.sel || "",
    items,
    idx,
    curKey: items[idx].key,
    scale: 1, rot: 0, tx: 0, ty: 0, swipeX: 0, failed: false,
    drag: null, swipe: null, pinch: null, lastTap: null,
  });
  if (!wasOpen) {
    iv.prevFocus = typeof document !== "undefined" ? document.activeElement : null;
    document.addEventListener?.("keydown", _onImgViewerKey, true);
  }
  _bindImgViewerEvents(root);
  if (!root.querySelector?.("#ivImg")) root.innerHTML = imgViewerShellHtml();
  root.classList?.remove("closing");
  root.hidden = false;
  _paintChatImage({ dir: 0, instantThumbs: true });
  if (!wasOpen) $("#ivClose")?.focus?.({ preventScroll: true });
  return true;
}

function closeChatImage({ restoreFocus = true } = {}) {
  if (!iv.open) return;
  const root = $("#imgViewer");
  const prevFocus = iv.prevFocus;
  Object.assign(iv, { open: false, prevFocus: null, drag: null, swipe: null, pinch: null, swipeX: 0, lastTap: null });
  document.removeEventListener?.("keydown", _onImgViewerKey, true);
  const seq = ++iv.seq;
  const finishHide = () => {
    if (iv.seq !== seq || iv.open || !root) return;
    root.hidden = true;
    root.classList?.remove("closing");
    root.innerHTML = "";
  };
  if (!root || reduceMotion()) {
    finishHide();
  } else {
    root.classList?.add("closing");
    iv.closeTimer = setTimeout(finishHide, 160);
  }
  if (restoreFocus) {
    try { if (prevFocus && prevFocus.isConnected !== false) prevFocus.focus?.({ preventScroll: true }); } catch {}
  }
}

function goChatImage(nextIdx) {
  if (!iv.open || !iv.items.length) return false;
  if (nextIdx < 0 || nextIdx >= iv.items.length || nextIdx === iv.idx) return false;
  const dir = nextIdx > iv.idx ? 1 : -1;
  iv.idx = nextIdx;
  iv.curKey = iv.items[nextIdx].key;
  iv.drag = null; iv.swipe = null; iv.pinch = null; iv.swipeX = 0;
  _paintChatImage({ dir });
  return true;
}

function stepChatImage(dir) {
  if (!iv.open || iv.items.length <= 1) return false;
  return goChatImage(iv.idx + (dir < 0 ? -1 : 1));
}

function setChatImageScale(nextScale, originX = null, originY = null) {
  if (!iv.open) return;
  const s0 = iv.scale;
  const s1 = Math.min(IV_MAX_SCALE, Math.max(IV_MIN_SCALE, Number(nextScale) || 1));
  if (s1 <= IV_MIN_SCALE + 0.001) {
    iv.scale = IV_MIN_SCALE;
    iv.tx = 0;
    iv.ty = 0;
  } else {
    let tx = iv.tx, ty = iv.ty;
    if (originX != null && originY != null && Math.abs(s1 - s0) >= 0.0005) {
      const rect = $("#ivCanvas")?.getBoundingClientRect?.();
      const cx = rect ? rect.left + rect.width / 2 : ((typeof window !== "undefined" && window.innerWidth) || 0) / 2;
      const cy = rect ? rect.top + rect.height / 2 : ((typeof window !== "undefined" && window.innerHeight) || 0) / 2;
      if (cx || cy) {
        const ox = originX - cx, oy = originY - cy;
        tx = ox - (ox - tx) * (s1 / s0);
        ty = oy - (oy - ty) * (s1 / s0);
      }
    }
    iv.scale = s1;
    [iv.tx, iv.ty] = clampIvPan(tx, ty, s1);
  }
  _applyIvTransform();
}

function zoomChatImage(dir) {
  if (!iv.open) return;
  setChatImageScale(dir > 0 ? iv.scale * IV_ZOOM_STEP : iv.scale / IV_ZOOM_STEP);
}

function rotateChatImage() {
  if (!iv.open) return;
  iv.rot += 90;
  [iv.tx, iv.ty] = clampIvPan(iv.tx, iv.ty, iv.scale);
  _applyIvTransform();
}

function resetChatImageTransform() {
  if (!iv.open) return;
  iv.scale = 1; iv.rot = 0; iv.tx = 0; iv.ty = 0; iv.swipeX = 0;
  _applyIvTransform();
}

function locateChatImage() {
  if (!iv.open) return false;
  const cur = iv.items[iv.idx];
  if (!cur || cur.itemIdx < 0) return false;
  closeChatImage({ restoreFocus: false });
  const log = $("#log");
  const row = log?.querySelector?.(`.m[data-item="${cur.itemIdx}"]`);
  if (!row) return false;
  if (log.getBoundingClientRect && row.getBoundingClientRect) {
    const lr = log.getBoundingClientRect(), rr = row.getBoundingClientRect();
    if (lr.height) {
      const top = log.scrollTop + (rr.top - lr.top) - Math.max(24, (lr.height - Math.min(rr.height, lr.height * 0.7)) / 2);
      log.scrollTop = Math.max(0, top);
      cv.lastTop = log.scrollTop;
      cv.stick = chatBottomDist(log) < CHAT_STICK_PX && !cvOnMatch();
      syncChatJumpBtn(log);
    }
  }
  clearTimeout(iv.flashTimer);
  for (const el of log.querySelectorAll?.(".m.iv-flash") || []) el.classList?.remove("iv-flash");
  row.classList?.add("iv-flash");
  iv.flashTimer = setTimeout(() => row.classList?.remove("iv-flash"), 1400);
  row.querySelector?.("img.cv-img")?.focus?.({ preventScroll: true });
  return true;
}

// Keep the open viewer synced when background polls append new messages or images to the conversation.
function syncChatImageViewer(c) {
  if (!iv.open || !c || iv.chat !== c.chat) return;
  const items = chatImagesOf(c);
  if (!items.length) { closeChatImage(); return; }
  const keep = items.findIndex(x => x.key === iv.curKey);
  iv.items = items;
  if (keep >= 0) {
    iv.idx = keep;
    _paintChatImage({ keepTransform: true });
  } else {
    iv.idx = Math.min(Math.max(0, iv.idx), items.length - 1);
    iv.curKey = items[iv.idx].key;
    _paintChatImage({ dir: 0 });
  }
}

function _onImgViewerKey(e) {
  if (!iv.open || _dlg.open || e.isComposing || e.keyCode === 229) return;
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    closeChatImage();
    return;
  }
  if (e.key === "Tab") {
    const root = $("#imgViewer");
    const items = [...(root?.querySelectorAll?.("button:not([disabled]):not([hidden]):not([tabindex='-1']), a[href]:not([hidden])") || [])];
    if (items.length) {
      const first = items[0], last = items[items.length - 1];
      const active = document.activeElement;
      if (e.shiftKey && (active === first || !items.includes(active))) {
        e.preventDefault();
        last.focus?.();
      } else if (!e.shiftKey && (active === last || !items.includes(active))) {
        e.preventDefault();
        first.focus?.();
      }
    }
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "ArrowLeft") {
    e.preventDefault();
    e.stopPropagation();
    stepChatImage(-1);
  } else if (e.key === "ArrowRight") {
    e.preventDefault();
    e.stopPropagation();
    stepChatImage(1);
  } else if ((e.key === "ArrowUp" || e.key === "ArrowDown") && iv.scale > 1.001) {
    e.preventDefault();
    [iv.tx, iv.ty] = clampIvPan(iv.tx, iv.ty + (e.key === "ArrowUp" ? 80 : -80), iv.scale);
    _applyIvTransform();
  } else if (e.key === "Home") {
    e.preventDefault();
    goChatImage(0);
  } else if (e.key === "End") {
    e.preventDefault();
    goChatImage(iv.items.length - 1);
  } else if (e.key === "+" || e.key === "=") {
    e.preventDefault();
    zoomChatImage(1);
  } else if (e.key === "-" || e.key === "_") {
    e.preventDefault();
    zoomChatImage(-1);
  } else if (e.key === "0") {
    e.preventDefault();
    resetChatImageTransform();
  } else if (e.key === "r" || e.key === "R") {
    e.preventDefault();
    rotateChatImage();
  }
}
