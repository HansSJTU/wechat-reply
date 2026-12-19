// ---- 聊天 tab (panel/chat_view.py via /api/chat) ----
const f2 = x => x == null ? "–" : Number(x).toFixed(2);
// follow the newest message only while the view is at the bottom. Images load lazily: when scrolling up
// brings an older one in, its load must not pull the view back down
// seq: loads started; shown: the newest one drawn (an older answer arriving late is not drawn over it)
const cv = {
  last: "", stick: true, lastTop: 0, seq: 0, shown: 0, status: null, scrollingUntil: 0,
  data: null, dataAt: 0, fetchP: null, refreshing: false,
  stale: 0,  // the log misses an update (a load failed, or a video was playing): when to try again, 0 = up to date
  seenChat: "", seen: new Set(), unread: 0, jumping: false, jumpTimer: null,
  search: { chat: "", open: false, raw: "", terms: [], hits: [], idx: -1, curKey: "", listOpen: false, loading: false },
};

const SEARCH_SVG = '<svg class="cv-s-ic" width="13.5" height="13.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.8-3.8"/></svg>';
const UP_CHEV_SVG = '<svg width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M2.5 7.5L6 4L9.5 7.5" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const DOWN_CHEV_SVG = '<svg width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M2.5 4.5L6 8L9.5 4.5" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const DOWN_ARROW_SVG = '<svg class="cv-j-ic" width="14.5" height="14.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 5v14"/><path d="M18.5 12.5L12 19l-6.5-6.5"/></svg>';
const CHAT_SEARCH_POP_CAP = 120;
const CHAT_STICK_PX = 80;
const CHAT_JUMP_PX = 220;
const CHAT_JUMP_FALLBACK_MS = 900;

const escRe = s => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const cvSearchActive = (chat = state.sel) => Boolean(chat && cv.search.chat === chat && cv.search.terms.length);
// a search with matches holds the log on the current one; without matches the log follows the newest as usual
const cvOnMatch = (chat = state.sel) => cvSearchActive(chat) && cv.search.hits.length > 0;
const activeChatHitItemIdx = () => cvSearchActive() && cv.search.hits[cv.search.idx] ? cv.search.hits[cv.search.idx].itemIdx : -1;

function chatSearchTerms(q) {
  return [...new Set(String(q || "").trim().toLowerCase().split(/\s+/).filter(Boolean))]
    .sort((a, b) => b.length - a.length);
}

function hlEsc(s, terms) {
  const str = String(s ?? "");
  if (!str || !terms?.length) return esc(str);
  const re = new RegExp(terms.map(escRe).join("|"), "gi");
  let out = "", last = 0, m;
  while ((m = re.exec(str)) !== null) {
    if (!m[0]) { re.lastIndex++; continue; }
    out += esc(str.slice(last, m.index)) + `<mark class="cv-hl">${esc(m[0])}</mark>`;
    last = m.index + m[0].length;
  }
  return out + esc(str.slice(last));
}

const hasScrollMetrics = log => Number.isFinite(log?.scrollHeight - log?.scrollTop - log?.clientHeight);
const chatBottomDist = log => hasScrollMetrics(log) ? Math.max(0, log.scrollHeight - log.scrollTop - log.clientHeight) : 0;

// Stable across late transcripts, emoji descriptions, file metadata, briefs and judge verdicts (chat_view.py).
// A bot message's sender is the bot's current name (chat_view.py bot_sender): renaming the bot must not make
// every reply it sent look new, so its key leaves the name out.
function msgSeenKey(i, counts) {
  const base = `${i.time}|${i.bot ? 1 : 0}|${i.self ? 1 : 0}|${i.type}|${i.bot ? "" : i.sender || ""}`;
  const n = (counts.get(base) || 0) + 1;
  counts.set(base, n);
  return `${base}#${n}`;
}

function markChatSeen(c) {
  if (!c?.chat) return;
  const seen = new Set(), counts = new Map();
  for (const i of c.items || []) {
    if (i.kind === "msg" && !i.pending) seen.add(msgSeenKey(i, counts));
  }
  cv.seenChat = c.chat;
  cv.seen = seen;
  cv.unread = 0;
}

function countUnseenMessages(c) {
  if (!c?.chat || cv.seenChat !== c.chat) return 0;
  let n = 0;
  const counts = new Map();
  for (const i of c.items || []) {
    if (i.kind === "msg" && !i.pending && !cv.seen.has(msgSeenKey(i, counts))) n++;
  }
  return n;
}

function chatJumpHtml(unread = cv.unread) {
  return unread > 0
    ? `<span class="dot green cv-j-dot" aria-hidden="true"></span><span class="cv-j-txt">${unread} 条新消息</span>${DOWN_ARROW_SVG}`
    : `${DOWN_ARROW_SVG}<span class="cv-j-txt">回到底部</span>`;
}

function syncChatJumpBtn(log = $("#log")) {
  const btn = $("#cvJump");
  if (!btn || !log) return;
  const dist = chatBottomDist(log);
  if (hasScrollMetrics(log) && !cv.jumping && dist < CHAT_STICK_PX && cv.unread) {
    if (cv.data?.chat === state.sel) markChatSeen(cv.data);
    else cv.unread = 0;
  }
  const unread = cv.unread;
  const show = !cv.jumping && (dist > CHAT_JUMP_PX || (unread > 0 && dist >= CHAT_STICK_PX));
  const label = unread > 0 ? `${unread} 条新消息，回到底部` : "回到底部";
  const html = chatJumpHtml(unread);
  if (btn._html !== html) { btn.innerHTML = html; btn._html = html; }
  if (btn._unread !== unread) {
    btn._unread = unread;
    btn.classList.toggle("has-new", unread > 0);
    btn.setAttribute?.("aria-label", label);
    btn.title = label;
  }
  if (btn._shown !== show) {
    btn._shown = show;
    if (!show && typeof document !== "undefined" && document.activeElement === btn) btn.blur?.();
    btn.classList.toggle("show", show);
    btn.tabIndex = show ? 0 : -1;
    btn.setAttribute?.("aria-hidden", String(!show));
  }
}

function jumpChatBottom() {
  const log = $("#log");
  if (!log) return;
  clearTimeout(cv.jumpTimer);
  if (cv.data?.chat === state.sel) markChatSeen(cv.data);
  else cv.unread = 0;
  cv.stick = true;
  cv.jumping = true;
  closeChatSearchList();
  syncChatJumpBtn(log);
  const dist = chatBottomDist(log);
  if (dist <= 0 || reduceMotion() || typeof log.scrollTo !== "function") {
    log.scrollTop = log.scrollHeight;
    cv.lastTop = log.scrollTop;
    cv.jumping = false;
    syncChatJumpBtn(log);
    return;
  }
  // Skip distant off-screen rows first so smooth scrolling doesn't wake dozens of lazy images on the way down.
  const glide = Math.min(360, Math.max(180, (log.clientHeight || 400) * 0.6));
  if (dist > glide * 2) {
    log.scrollTop = Math.max(log.scrollTop, log.scrollHeight - (log.clientHeight || 0) - glide);
    cv.lastTop = log.scrollTop;
  }
  log.scrollTo({ top: log.scrollHeight, behavior: "smooth" });
  // The glide ends on scrollend (renderChatTab), however long the browser animates it. This only bounds a jump
  // that never reaches the bottom (no scrollend, or rows that keep growing) and snaps the rest of the way.
  cv.jumpTimer = setTimeout(() => { if (cv.jumping) finishChatJump(log, true); }, CHAT_JUMP_FALLBACK_MS);
}

function finishChatJump(log, snap) {
  clearTimeout(cv.jumpTimer);
  cv.jumping = false;
  if (snap && cv.stick && log.isConnected !== false && chatBottomDist(log) > 2) {
    log.scrollTop = log.scrollHeight;
    cv.lastTop = log.scrollTop;
  }
  syncChatJumpBtn(log);
}

window.addEventListener?.("resize", () => {
  const log = $("#log");
  if (log) syncChatJumpBtn(log);
});

function renderChatTab() {
  const b = bodyEl("chatmode");
  b.innerHTML = `<section popover="auto" id="cvHead" class="cvhead" aria-labelledby="cvTitle">
    <div class="cv-title"><h2 id="cvTitle">运行记录</h2>
      <button type="button" class="cv-close" popovertarget="cvHead" popovertargetaction="hide" aria-label="关闭运行记录">${X_TINY_SVG}</button>
    </div>
    <div id="cvInfo"></div>
  </section><div id="log"></div>
  <button type="button" id="cvJump" class="cv-jump" tabindex="-1" aria-hidden="true" aria-label="回到底部" title="回到底部" onclick="jumpChatBottom()">${chatJumpHtml(0)}</button>`;
  clearTimeout(cv.deferred);
  clearTimeout(cv.fast);
  clearTimeout(cv.jumpTimer);
  cv.last = ""; cv.stick = !cvOnMatch(); cv.lastTop = 0; cv.scrollingUntil = 0;
  cv.seenChat = ""; cv.seen = new Set(); cv.unread = 0; cv.jumping = false;
  // Dismiss only when the reader returns to the conversation. Automatic
  // scrolling for new messages must leave the open history alone.
  const history = $("#cvHead");
  const log = $("#log");
  const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : fn => setTimeout(fn, 0);
  const dismiss = () => {
    if (history.hidePopover && history.matches(":popover-open")) history.hidePopover();
    closeChatSearchList();
  };
  log.addEventListener("wheel", dismiss, { passive: true });
  log.addEventListener("touchstart", dismiss, { passive: true });
  // Listen once, including for media added by later polls. Coalesce loads
  // so a batch of thumbnails only needs one layout read per frame.
  log.addEventListener("click", e => {
    const voice = e.target.closest?.(".voice");
    if (voice) return play(voice);
    const img = e.target.closest?.("img.cv-img");
    if (img) openChatImage(img);
  });
  // A photo is a role="button": Enter or Space opens it, as a click does
  log.addEventListener("keydown", e => {
    if ((e.key !== "Enter" && e.key !== " ") || e.repeat || e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;
    const img = e.target.closest?.("img.cv-img");
    if (!img) return;
    e.preventDefault();  // Space would scroll the log
    openChatImage(img);
  });
  // Pinned, follow the grown bottom; scrolled up or mid-jump, only re-read the distance for the jump button.
  let pending = false;
  function followMedia() {
    if (pending || log.isConnected === false) return;
    pending = true;
    raf(() => {
      pending = false;
      if (log.isConnected === false) return;
      if (cv.stick && !cv.jumping) log.scrollTop = log.scrollHeight;
      syncChatJumpBtn(log);
    });
  }
  log.addEventListener("load", followMedia, true);
  log.addEventListener("loadedmetadata", followMedia, true);
  // Only the reader unsticks it, by scrolling up: scrollTop drops. Content growing below never lowers it.
  log.addEventListener("scroll", () => {
    cv.scrollingUntil = performance.now() + 120;
    const dist = chatBottomDist(log);
    if (dist < CHAT_STICK_PX) {
      if (!cvOnMatch()) cv.stick = true;
      if (dist <= 2) { clearTimeout(cv.jumpTimer); cv.jumping = false; }
      if (cv.unread) {
        if (cv.data?.chat === state.sel) markChatSeen(cv.data);
        else cv.unread = 0;
      }
    } else if (log.scrollTop < cv.lastTop) {
      clearTimeout(cv.jumpTimer);
      cv.jumping = false;
      cv.stick = false;
    }
    cv.lastTop = log.scrollTop;
    syncChatJumpBtn(log);
  });
  // A jump's glide ended. Short of the bottom (rows grew meanwhile, or this ended the jump's instant first hop),
  // it glides on to the new bottom; jumpChatBottom's fallback timer bounds how long that can go on.
  log.addEventListener("scrollend", () => {
    if (!cv.jumping) return;
    if (chatBottomDist(log) <= 2) finishChatJump(log, false);
    else log.scrollTo({ top: log.scrollHeight, behavior: "smooth" });
  });
  if (cv.data?.chat === state.sel) {
    updateChatRows(log, cv.data);
    markChatSeen(cv.data);
    if (cvOnMatch()) scrollToActiveChatMatch(log);
    else if (cv.stick) log.scrollTop = log.scrollHeight;
    cv.lastTop = log.scrollTop;
    syncChatJumpBtn(log);
  }
  loadChatLog(true);
}

// The API returns the full timeline. Coalesce background polls during a
// fling so parsing it doesn't compete with scrolling. Opening a chat is immediate.
function pollChatLog() {
  refreshStaleChatSearchData(state.sel);
  clearTimeout(cv.deferred);
  const wait = cv.scrollingUntil - performance.now();
  if (wait > 0) cv.deferred = setTimeout(pollChatLog, wait);
  else loadChatLog(false);
}

// who turned the bot on or off: the member who sent the command, or the panel's switch (by "", chat_view.py)
const switchText = s => `${s.by ? `${s.by} ` : "在面板中"}${s.on ? "开启" : "关闭"}`;

function strip(c) {
  const t0 = c.periods[0]?.from, t1 = Math.max(Date.now() / 1000, ...c.items.map(i => i.time));
  if (!t0 || t1 <= t0) return "";
  const x = t => ((t - t0) / (t1 - t0) * 100).toFixed(2) + "%";
  const bars = c.periods.map(p => `<div class="bar" style="left:${x(p.from)};width:calc(${x(p.to ?? t1)} - ${x(p.from)});
      background:var(--${p.on ? "on" : "off"})" title="${p.on ? "开启" : "关闭"}：${day(p.from)} ${hm(p.from)} → ${p.to ? day(p.to) + " " + hm(p.to) : "现在"}"></div>`).join("");
  const ticks = c.items.filter(i => i.kind === "switch").map(s =>
    `<div class="tick" style="left:${x(s.time)}" title="${esc(switchText(s))} · ${day(s.time)} ${hm(s.time)}"></div>`).join("");
  return `<div class="strip">${bars}${ticks}<div class="ends"><span>${day(t0)} ${hm(t0)}</span><span>现在</span></div></div>`;
}

// The header and the log load independently. Keep the switch value tied to
// its chat so a late header refresh cannot lose it or show the previous one.
function syncChatStatus() {
  const btn = $("#cvStatus");
  if (!btn || cv.status?.chat !== state.sel) return;
  const on = cv.status.on;
  btn.hidden = false;
  btn.classList.toggle("enabled", on);
  btn.querySelector(".cv-label").textContent = on ? "机器人已开启" : "机器人已关闭";
}

function chatStatusRule(c) {
  const bot = esc(c.bot_name || "机器人");
  const rule = c.is_group ? (c.group_auto ? `@${bot} 必回，也可主动发言` : `仅在 @${bot} 时回复`) : "回复每条消息";
  return c.on ? rule : "仅记录消息，不自动回复";
}

function chatStatusDetailsHtml(c) {
  const bot = esc(c.bot_name || "机器人");
  const last = [...c.items].reverse().find(i => i.kind === "switch");
  const prefix = c.is_group ? `@${bot} ` : "";
  return `<div class="cv-history">
      ${last ? `<div class="cv-last"><strong>${esc(switchText(last))}了机器人</strong>
        <span>${day(last.time)} ${hm(last.time)}</span></div>` : ""}
      ${strip(c)}
      <div class="cv-key">
        <span><i class="dot green"></i>转写语音并回复</span>
        <span><i class="dot gray"></i>仅记录</span>
        ${last ? '<span><i class="cv-mark"></i>切换时间</span>' : ""}
      </div>
    </div>
    <div class="cv-guide">
      <div class="cv-command">${c.is_group ? "群聊" : "私聊"}指令 <code>${prefix}开启</code> <code>${prefix}关闭</code></div>
      ${c.is_group ? `<div class="cv-key">发言判断
        <span><i class="dot green"></i>达标</span><span><i class="dot red"></i>未达标</span>
        <span><i class="dot gray"></i>跳过</span></div>` : ""}
    </div>`;
}

function chatStatusHtml(c) {
  const sw = switchHtml(c.on, 'id="cvBotSwitch" onchange="toggleChatSwitch(this)" aria-label="启用机器人"');
  return `<div class="cv-toggle">
      <div class="cv-toggle-txt">
        <label class="cv-toggle-lbl" for="cvBotSwitch">启用机器人</label>
        <div class="cv-rule">${chatStatusRule(c)}</div>
      </div>
      ${sw}
    </div>
    <div class="cv-info">${chatStatusDetailsHtml(c)}</div>`;
}

function renderChatStatusInfo(c) {
  const info = $("#cvInfo");
  if (!info) return;
  const chat = c.chat || "";
  const sw = info.dataset.chat === chat ? info.querySelector("#cvBotSwitch") : null;
  const rule = sw && info.querySelector(".cv-rule");
  const details = sw && info.querySelector(".cv-info");
  if (sw && rule && details) {
    if (!sw.disabled) sw.checked = Boolean(c.on);
    rule.innerHTML = chatStatusRule(c);
    details.innerHTML = chatStatusDetailsHtml(c);
  } else {
    info.dataset.chat = chat;
    info.innerHTML = chatStatusHtml(c);
  }
}

function onAt(c, t) {
  const p = c.periods.find(p => t >= p.from && (p.to == null || t < p.to));
  return p ? p.on : c.on;
}

function sttCard(i, c, terms) {
  let top;
  if (i.mandarin) top = `<div class="md">${hlEsc(i.mandarin, terms)}</div>`;
  else if (i.stt_error) top = `<div class="err">识别失败：${esc(i.stt_error)}</div>`;
  else if (i.stt_chain?.state === "running")  // still waiting or going through the chain above
    top = `<div class="none">${progStale(i.stt_chain) ? "没转写完：机器人中途停了" : "正在转写…"}</div>`;
  else if (!onAt(c, i.time)) top = `<div class="none">机器人没有转写这条（当时是关闭的）</div>`;
  else top = `<div class="none">${i.key ? "这条没有转写记录" : "没取到这条语音的音频，没有转写"}</div>`;
  top += sttMetaCard(i.stt_meta);
  const cand = Object.entries(i.candidates || {});
  const rows = cand.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("");
  // red only when nothing usable came back (a transcript with a warning is not a failure), or the chain was left behind
  const bad = !i.mandarin && Boolean(i.stt_error || i.stt_chain?.state === "failed" || i.stt_meta?.error
    || (i.stt_chain?.state === "running" && progStale(i.stt_chain)));
  return `<div class="stt${bad ? " bad" : ""}">${top}${rows ? `<details><summary>识别明细（${cand.length}）</summary><table>${rows}</table></details>` : ""}</div>`;
}

// Optional structured metadata returned by an external HTTP STT service (summary + optional score bars).
function sttMetaCard(m) {
  if (!m || typeof m !== "object") return "";
  if (m.error) return `<div class="lang"><span class="err">${esc(m.error)}</span></div>`;
  const bars = (Array.isArray(m.scores) ? m.scores : []).filter(s => s && typeof s === "object").map(s => {
    const v = Number(s.value) || 0, need = s.threshold != null;
    const ok = s.ok ?? (need && v >= s.threshold);
    return `<div class="f ${need ? "need" : ""} ${ok ? "ok" : ""}"><span>${esc(s.label || "")}</span>
      <span class="bar"><i style="width:${Math.min(100, Math.max(0, Math.round(v * 100)))}%"></i></span><span class="n">${f2(v)}</span></div>`;
  }).join("");
  const title = m.title ? ` title="${esc(m.title)}"` : "";
  const hd = m.summary ? `<div class="hd"><span class="v ${m.ok ? "yes" : ""}">${esc(m.summary)}</span></div>` : "";
  return hd || bars ? `<div class="lang"${title}>${hd}${bars ? `<div class="facts">${bars}</div>` : ""}</div>` : "";
}

const TO = {bot: "跟机器人说", member: "跟某人说", group: "对全群", none: "自言自语/表态"};
const KIND = {question: "问问题", share: "分享", chat: "闲聊", other: "其他"};
const FACT = {needs_response: "要回应", answerable: "能答准", share_to_group: "在分享", can_comment: "能接话", unanswered: "没人接",
  hot_topic: "聊话题", opening: "可插话", life_chat: "聊生活"};
const RULE = {bot: "跟它说话", question: "答问题", share: "接分享", topic: "聊话题", chat: "聊生活"};

function decCard(dc, c) {
  if (dc.error)  // the judge itself failed: no verdict to draw
    return `<div class="dec bad" title="${esc(dc.error)}"><div class="hd"><span class="v">判断失败</span>
      <span class="q"><span class="err">${esc(dc.error)}</span>${dc.n > 1 ? ` · 合判 ${dc.n} 条` : ""}</span></div></div>`;
  const spoke = dc.reply && !dc.skipped;
  const verdict = spoke ? "开口" : dc.reply ? "想开口，没说" : "不开口";
  const why = dc.skipped && dc.skipped !== "judge: no" ? ` · ${esc(dc.skipped)}` : "";
  const th = k => Math.max(c.fact_thresholds[k] ?? c.threshold, dc.voice ? c.voice_threshold : 0);
  const scored = Object.keys(dc.facts).length > 0;  // judge_api = responses: the model decided, no facts
  const rule = !scored ? `模型判断${dc.reply && dc.rule ? `：${esc(RULE[dc.rule] || KIND[dc.rule] || dc.rule)}` : ""}`
    : dc.need.length ? `按「${esc(RULE[dc.rule] || dc.rule)}」最弱 ${f2(dc.p)} / 阈值 ${f2(dc.th)}`
    : "这类不主动说";
  const facts = Object.entries(FACT).filter(([k]) => k in dc.facts).map(([k, lab]) => {
    const v = dc.facts[k], need = dc.need.includes(k);
    return `<div class="f ${need ? "need" : ""} ${need && v >= th(k) ? "ok" : ""}" title="${k} · 阈值 ${f2(th(k))}${need ? "（这次要看的）" : ""}">
      <span>${lab}</span><span class="bar"><i style="width:${Math.round((v || 0) * 100)}%"></i></span><span class="n">${f2(v)}</span></div>`;
  }).join("");
  return `<div class="dec" title="${esc(dc.reason || "")}">
    <div class="hd"><span class="v ${spoke ? "yes" : ""}">${verdict}</span>
      <span class="q">对象 <b>${esc(TO[dc.to] || dc.to)}</b> ${scored ? f2(dc.conf.to) : ""}</span>
      <span class="q">类型 <b>${esc(KIND[dc.kind] || dc.kind)}</b> ${scored ? f2(dc.conf.kind) : ""}</span>
      ${dc.voice ? `<span class="q">全是语音，阈值至少 ${f2(c.voice_threshold)}</span>` : ""}
      <span class="q">${rule}${why}${dc.n > 1 ? ` · 合判 ${dc.n} 条` : ""}</span></div>
    <div class="facts">${facts}</div></div>`;
}

const URL_RE = /https?:\/\/[^\s\u3000-\u303f\u4e00-\u9fff\uff00-\uffef<>"'()（）【】\[\]]+/g;
// escaped text with its URLs clickable (matching raw text first so search <mark> never enters href="…")
function hlLinkify(s, terms) {
  const str = String(s ?? "");
  if (!str) return "";
  let out = "", last = 0, m;
  URL_RE.lastIndex = 0;
  while ((m = URL_RE.exec(str)) !== null) {
    const u = m[0];
    const tail = u.match(/[.,;:!?]+$/)?.[0] || "", rawHref = u.slice(0, u.length - tail.length);
    out += hlEsc(str.slice(last, m.index), terms)
      + `<a href="${esc(rawHref)}" target="_blank" rel="noopener noreferrer">${hlEsc(rawHref, terms)}</a>`
      + hlEsc(tail, terms);
    last = m.index + u.length;
  }
  return out + hlEsc(str.slice(last), terms);
}
const linkify = s => hlLinkify(s);

function safeHttpUrl(u) {
  const s = String(u || "").trim();
  return /^https?:\/\//i.test(s) ? s : "";
}

function linkCard(l, video, terms) {
  const safeUrl = safeHttpUrl(l.url);
  let host = "";
  try { if (safeUrl) host = new URL(safeUrl).hostname.toLowerCase(); } catch {}
  const hasHost = (...ds) => ds.some(d => host === d || host.endsWith("." + d));
  const site = host === "mp.weixin.qq.com" ? "公众号文章"
    : hasHost("xiaohongshu.com", "rednote.com", "xhslink.com") ? "小红书"
    : hasHost("douyin.com", "iesdouyin.com") ? "抖音"
    : hasHost("zhihu.com") ? "知乎"
    : hasHost("bilibili.com", "b23.tv", "acg.tv") ? "哔哩哔哩"
    : hasHost("youtube.com", "youtu.be", "youtube-nocookie.com") ? "YouTube"
    : hasHost("weibo.com", "weibo.cn", "t.cn") ? "微博"
    : hasHost("douban.com") ? "豆瓣"
    : hasHost("toutiao.com") ? "今日头条"
    : hasHost("inews.qq.com", "news.qq.com", "new.qq.com", "xw.qq.com") ? "腾讯新闻"
    : host;
  if (video) {
    const vt = safeUrl
      ? `<a class="vt" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" style="display:block;color:inherit;text-decoration:none">${hlEsc(l.title, terms)}</a>`
      : `<div class="vt">${hlEsc(l.title, terms)}</div>`;
    const orig = safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" style="color:inherit">原链接</a>` : "";
    return `<div class="bub vcard"><video controls preload="metadata" playsinline src="/media/${encodeURIComponent(video)}"></video>
      ${vt}
      <div class="vs"><span>${hlEsc(l.source || site, terms)}</span>${orig}</div></div>`;
  }
  if (!safeUrl) {
    return `<div class="bub link"><div class="lt">${hlEsc(l.title, terms)}</div>${l.description ? `<div class="ld">${hlEsc(l.description, terms)}</div>` : ""}
      <div class="ls">${hlEsc(l.source || site, terms)}</div></div>`;
  }
  return `<a class="bub link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" title="${esc(safeUrl)}">
    <div class="lt">${hlEsc(l.title, terms)}</div>${l.description ? `<div class="ld">${hlEsc(l.description, terms)}</div>` : ""}
    <div class="ls">${hlEsc(l.source || site, terms)}</div></a>`;
}

function finderCard(i, terms) {
  const f = i.finder;
  const meta = ["视频号", f.author, f.duration ? `${f.duration}秒` : ""].filter(Boolean).join(" · ");
  const vid = i.video
    ? `<video controls preload="metadata" playsinline src="/media/${encodeURIComponent(i.video)}"></video>`
    : "";
  const desc = f.desc ? `<div class="vt">${hlEsc(f.desc, terms)}</div>` : "";
  const note = i.video ? "" : `<span>未下载或已清理</span>`;
  return `<div class="bub vcard">${vid}${desc}<div class="vs"><span>${hlEsc(meta, terms)}</span>${note}</div></div>`;
}
function videoCard(i, terms) {
  const meta = ["视频", i.duration ? `${i.duration}秒` : ""].filter(Boolean).join(" · ");
  if (i.video) {
    return `<div class="bub vcard"><video controls preload="metadata" playsinline src="/media/${encodeURIComponent(i.video)}"></video><div class="vs"><span>${esc(meta)}</span></div></div>`;
  }
  return `<div class="bub">${hlEsc(i.text || "[视频]", terms)}</div>`;
}
// a red packet as WeChat draws it: orange while there is something to open, faded once taken or gone.
// i.red_packet: {wishing, state?: claimed | gone | skipped | failed, yuan?, why?} (panel/chat_view.py)
const RP_ICON = `<svg class="rp-ic" viewBox="0 0 28 36" aria-hidden="true"><rect x="1" y="1" width="26" height="34" rx="3.5" fill="#F35543"/><path d="M1 4.5A3.5 3.5 0 0 1 4.5 1h19A3.5 3.5 0 0 1 27 4.5V11c-3.6 3.4-8.2 5.2-13 5.2S4.6 14.4 1 11Z" fill="#E03F2E"/><circle cx="14" cy="16" r="4.6" fill="#FCD06A"/></svg>`;
const RP_DEFAULT_WISHING = "恭喜发财，大吉大利";  // what WeChat shows on a cover left blank
// the card's status line: how the bot's grab ended, "" when it never tried
function redPacketStatus(i) {
  const rp = i.red_packet || {};
  return rp.state === "claimed" ? (rp.yuan ? `已领取 ¥${rp.yuan}` : "已领取")
    : rp.state === "gone" ? (rp.why === "手慢了，已派完" ? "已被领完" : rp.why || "已被领完")
    : rp.state === "skipped" ? `未抢 · ${rp.why || ""}`
    : rp.state === "failed" ? (rp.why && rp.why.length <= 16 ? `没抢成 · ${rp.why}` : "没抢成")  // long: hover
    : progressRunning(i.progress) ? "等待拆开…" : "";
}
function redPacketCard(i, terms) {
  const rp = i.red_packet || {};
  const done = rp.state === "claimed" || rp.state === "gone";
  const status = redPacketStatus(i);
  const tip = rp.state === "failed" && rp.why ? ` title="${esc(rp.why)}"` : "";
  return `<div class="bub rp${done ? " done" : ""}"${tip}><div class="rp-main">${RP_ICON}<div class="rp-tx">
    <div class="rp-w">${hlEsc(rp.wishing || RP_DEFAULT_WISHING, terms)}</div>${status ? `<div class="rp-st">${hlEsc(status, terms)}</div>` : ""}
    </div></div><div class="rp-ft">微信红包</div></div>`;
}
function quoteLine(q) {
  if (!q || typeof q !== "object") return "";
  const who = String(q.sender || "").trim(), txt = String(q.text || "").trim();
  return who && txt ? `${who}：${txt}` : (txt || who);
}
function quoteHtml(q, terms) {
  const full = quoteLine(q);
  if (!full) return "";
  const who = String(q.sender || "").trim(), txt = String(q.text || "").trim();
  const inner = who && txt
    ? `<span class="q-who">${hlEsc(who, terms)}：</span>${hlLinkify(txt, terms)}`
    : hlLinkify(full, terms);
  return `<div class="quote" title="${esc(full)}">${inner}</div>`;
}

const PROG_STALE_S = 900;  // still "running" this long after its last step: the bot was restarted mid-way
const progStale = p => p.state === "running" && Date.now() / 1000 - (p.at || 0) > PROG_STALE_S;
const progressRunning = p => p?.state === "running" && !progStale(p);
function fmtDur(s) {
  s = Math.max(0, s);
  if (s < 10) return s.toFixed(1) + "s";
  const r = Math.round(s);  // rounded first: 119.6 s is 2分00秒, not 1分60秒
  return r < 60 ? r + "s" : `${Math.floor(r / 60)}分${String(r % 60).padStart(2, "0")}秒`;
}
// a running step's clock: filled in now and kept counting by the 1 s ticker
const tick = t0 => `<span class="ptick" data-t0="${t0}">${fmtDur(Date.now() / 1000 - t0)}</span>`;
// the processing chain under the bubble: each step with its time, the running one counting up
function chainHtml(p) {
  if (!p?.steps?.length) return "";
  const stale = progStale(p);
  return `<div class="chain">${p.steps.map(s => {
    const took = s.end > s.start ? ` <i>${fmtDur(s.end - s.start)}</i>` : "";  // none recorded: no time shown
    // a reply tool's step carries who did it (高德, 技能, 联网…), coloured by its kind (wxbot/reply_steps.py)
    const name = (s.tag ? `<span class="tg ${esc(s.kind || "")}">${esc(s.tag)}</span>` : "") + esc(s.name);
    if (s.state === "ok") return `<span class="st"${s.note ? ` title="${esc(s.note)}"` : ""}><span class="mk">✓</span>${name}${took}</span>`;
    if (s.state === "bad") return `<span class="st bad" title="${esc(s.note || "")}"><span class="mk">✗</span>${name}${took}</span>`;
    if (s.state === "skip") return `<span class="st skip" title="${esc(s.note || "")}">${name} · 跳过</span>`;
    if (stale) return `<span class="st skip">${name} · 中断</span>`;
    return `<span class="st run"${s.note ? ` title="${esc(s.note)}"` : ""}><span class="spin"></span>${name} <i>${tick(s.start)}</i></span>`;
  }).join(`<span class="arr">›</span>`)}</div>`;
}

// Contacts-style monograms. Skip account handles and parenthesized notes.
function chatInitials(name) {
  const display = String(name || "").trim().split(/[（(]/, 1)[0];
  if (/^wxid_|@(?:chatroom|im\.wechat|im\.bot)$/i.test(display)) return "";
  const words = display.normalize().match(/\p{L}+/gu);
  if (!words) return "";
  const first = [...words[0]][0], last = [...words.at(-1)][0];
  const pair = words.length > 1 && /^\p{Script=Latin}{2}$/u.test(first + last);
  return (pair ? first + last : first).toUpperCase();
}

const CONTACT_SILHOUETTE = _svg('<circle cx="12" cy="8" r="4.5"/><path d="M3.5 19.5c1.4-3.2 4.4-5 8.5-5s7.1 1.8 8.5 5a11.4 11.4 0 0 1-17 0Z"/>', 24);
function chatAvatar(i, c) {
  if (i.bot) return `<span class="chat-avatar bot" aria-hidden="true">${UI_ICONS.spark}</span>`;
  const initials = i.self ? "我" : chatInitials(i.sender) || (c.is_group ? "" : chatInitials(c.name));
  const style = [...initials].length > 1 ? " pair" : "";
  return `<span class="chat-avatar${style}" aria-hidden="true">${esc(initials) || CONTACT_SILHOUETTE}</span>`;
}

function continuesRun(i, previous) {
  return previous?.kind === "msg" && i.time - previous.time <= 300 && !!i.sender
    && previous.sender === i.sender && !!previous.bot === !!i.bot && !!previous.self === !!i.self;
}

function msgHtml(i, c, previous, { terms = null, itemIdx = null } = {}) {
  const right = i.bot || i.self;
  const who = i.bot ? (c.bot_name || "机器人") : i.self ? "本账号（手动）" : i.sender;
  const continued = continuesRun(i, previous);
  const label = !continued && (c.is_group || right) && who ? `<div class="who">${hlEsc(who, terms)}</div>` : "";
  let inner;
  if (i.pending) {  // a reply or deep-analysis job still running: its steps so far (panel/chat_view.py)
    if (i.pending_kind === "deep_analysis") {
      inner = `<div class="bub pend da"><span class="da-tag">深度分析</span><span>${esc(i.text || "正在深度分析…")}</span></div>`;
    } else {
      inner = `<div class="bub pend">${esc(i.text || "正在回复…")}</div>`;
    }
  } else if (i.type === "voice") {
    const w = Math.min(260, 70 + (Number(i.seconds) || 0) * 6);
    // how the bot transcribed it (stt_chain, panel/chat_view.py), then what came out
    inner = `<div class="bub voice" data-key="${esc(i.key)}" style="width:${w}px"><span class="ic">▶</span>${esc(i.seconds || "")}″</div>`
      + chainHtml(i.stt_chain) + sttCard(i, c, terms);
  } else if (i.type === "image" && i.image) {
    const imgTag = `<img class="cv-img" loading="lazy" decoding="async" data-image="${esc(i.image)}" src="/media/${encodeURIComponent(i.image)}" alt="${esc(i.report_title || i.text || "图片")}" role="button" tabindex="0" aria-label="点击放大查看图片">`;
    inner = i.deep_analysis
      ? `<div class="bub da-img"><div class="da-hd"><span class="da-tag">深度分析</span>${i.report_title ? `<span class="da-title" title="${esc(i.report_title)}">${hlEsc(i.report_title, terms)}</span>` : ""}</div>${imgTag}</div>`
      : `<div class="bub">${imgTag}</div>`;
  } else if (i.type === "emoji" && i.emoji_img) {
    inner = `<div class="bub"><img loading="lazy" decoding="async" src="/media/${encodeURIComponent(i.emoji_img)}" alt="表情包" style="max-width:140px;max-height:140px;border-radius:6px"></div>`;
  } else if (i.finder) {
    inner = finderCard(i, terms);
  } else if (i.type === "video") {
    inner = videoCard(i, terms);
  } else if (i.red_packet) {
    inner = redPacketCard(i, terms);
  } else if (i.link) {
    inner = linkCard(i.link, i.video, terms);
  } else {
    inner = `<div class="bub">${hlLinkify(i.text ?? `[${i.type}]`, terms)}</div>`;
    if (i.video) inner += videoCard(i, terms);
  }
  if (i.quote) inner += quoteHtml(i.quote, terms);
  if (i.type === "emoji" && i.emoji_img && i.emoji_desc)
    inner += `<div class="brief"><b>表情</b>${hlEsc(i.emoji_desc, terms)}</div>`;
  inner += chainHtml(i.progress);
  for (const b of i.briefs || []) inner += `<div class="brief"><b>简介</b>${hlEsc(b, terms)}</div>`;
  if (i.progress?.note && i.progress.state !== "running")
    inner += `<div class="brief why ${i.progress.state === "failed" ? "bad" : ""}"><b>${
      i.progress.state === "failed" ? "失败" : i.briefs ? "说明" : "没有简介"}</b>${hlEsc(i.progress.note, terms)}</div>`;
  if (i.decision) inner += decCard(i.decision, c);
  else if (i.named) inner += `<div class="dec"><div class="hd"><span class="v yes">点名 → 直接回复</span>
    <span class="q">语音里叫了「${esc(c.bot_name || "机器人")}」，算作 @，不经开口判断</span></div></div>`;
  const off = !i.bot && !i.self && !onAt(c, i.time);
  const idxAttr = itemIdx != null ? ` data-item="${itemIdx}"` : "";
  return `<div class="m ${right ? "right" : ""} ${off ? "offp" : ""} ${continued ? "continued" : ""}"${idxAttr}>
    ${label}${continued ? "" : chatAvatar(i, c)}
    <div class="body">${inner}</div></div>`;
}

function syncActiveMatchInDom(log) {
  if (!log?.querySelectorAll) return;
  for (const el of log.querySelectorAll(".m.search-cur")) el.classList.remove("search-cur");
  const curIdx = activeChatHitItemIdx();
  const cur = curIdx >= 0 ? log.querySelector?.(`.m[data-item="${curIdx}"]`) : null;
  if (cur) cur.classList.add("search-cur");
}

function updateChatRows(log, c) {
  const rows = [], rowItemIdx = [];
  for (let idx = 0; idx < c.items.length; idx++) {
    const i = c.items[idx];
    const prev = rows.at(-1);
    if (!prev || i.time - prev.time > 300) {
      rows.push({ kind: "time", time: i.time });
      rowItemIdx.push(-1);
    }
    rows.push(i);
    rowItemIdx.push(idx);
  }
  if (!rows.length) return updateRows(log, ['<div class="empty">没有消息</div>']);
  const active = Boolean(c.chat && cvSearchActive(c.chat));
  const terms = active ? cv.search.terms : null;
  const hitSet = active ? new Set(cv.search.hits.map(h => h.itemIdx)) : null;
  const termsKey = active ? terms.join("\n") : "";
  // A message can change without its timestamp or the list length changing
  // (transcripts, reply steps). Include context that affects its rendering.
  const keys = rows.map((i, n) => i.kind !== "msg" ? JSON.stringify(i) : JSON.stringify([
    i, continuesRun(i, rows[n - 1]), onAt(c, i.time), c.is_group, i.bot || i.named ? c.bot_name : null,
    !c.is_group && !i.bot && !i.self ? c.name : null,
    progressRunning(i.progress), progressRunning(i.stt_chain),
    i.decision ? [c.threshold, c.voice_threshold, c.fact_thresholds] : null,
    hitSet?.has(rowItemIdx[n]) ? termsKey : "",
    rowItemIdx[n],  // drawn as data-item, which the search finds the current match by
  ]));
  const changed = updateRows(log, keys, (_, n) => {
    const i = rows[n];
    if (i.kind === "time") return `<div class="tsep">${day(i.time)} ${hm(i.time)}</div>`;
    if (i.kind === "switch") return `<div class="sw ${i.on ? "on" : "off"}"><span>${esc(switchText(i))}了机器人 · ${hm(i.time)}</span></div>`;
    const itemIdx = rowItemIdx[n];
    return msgHtml(i, c, rows[n - 1], { terms: hitSet?.has(itemIdx) ? terms : null, itemIdx });
  });
  syncActiveMatchInDom(log);
  return changed;
}

const CHAT_RETRY_MS = 10000;  // after a failed load
const videoPlaying = log => [...log.querySelectorAll("video")].some(v => !v.paused && !v.ended);
// a missed update can be drawn now; main.js asks every second
function chatLogDue() {
  const log = $("#log");
  return Boolean(cv.stale && log && performance.now() >= cv.stale && !videoPlaying(log));
}

async function loadChatLog(scroll) {
  const chat = state.sel;
  const live = () => state.view === "chat" && state.tab === "chat" && state.sel === chat && $("#log");
  if (!chat || !live()) return;
  const seq = ++cv.seq;
  cv.stale = 0;
  let c;
  try { c = await api("/api/chat?c=" + encodeURIComponent(chat)); } catch (e) {
    if (live() && seq > cv.shown) cv.stale = performance.now() + CHAT_RETRY_MS;
    return toast("加载聊天失败: " + e.message);
  }
  if (!live() || seq < cv.shown) return;  // another chat or tab was picked while loading, or a newer load landed
  cv.shown = seq;
  cv.data = c; cv.dataAt = performance.now();
  if (iv.open && iv.chat === chat) syncChatImageViewer(c);
  if (cvSearchActive(chat)) {
    recomputeChatSearch(c, "poll");
    syncChatSearchUI();
  }
  // while a message is still being read, refresh every 2 s instead of the 60 s fallback poll
  clearTimeout(cv.fast);
  if (c.items.some(i => progressRunning(i.progress) || progressRunning(i.stt_chain)))
    cv.fast = setTimeout(pollChatLog, 2000);
  const log = $("#log");
  if (!scroll && videoPlaying(log)) { cv.stale = performance.now(); return; }  // drawn once it stops
  const changed = updateChatRows(log, c);
  const sig = JSON.stringify([chat, c.on, c.group_auto, c.bot_name, c.periods]);
  if (!changed && sig === cv.last && !scroll) return;
  cv.last = sig;
  cv.status = { chat, on: c.on };
  syncChatStatus();
  // Keep the popover, its switch and its close button mounted while updating the timeline.
  renderChatStatusInfo(c);
  if (scroll) {
    clearTimeout(cv.jumpTimer);
    cv.jumping = false;
  }
  if (cvOnMatch(chat) && (scroll || !cv.stick)) {
    if (scroll) {
      cv.stick = false;
      scrollToActiveChatMatch(log);
    }
  } else {
    if (scroll) cv.stick = true;
    if (cv.stick && !cv.jumping) log.scrollTop = log.scrollHeight;
  }
  cv.lastTop = log.scrollTop;
  if (scroll || cv.stick || cv.seenChat !== chat || (hasScrollMetrics(log) && chatBottomDist(log) < CHAT_STICK_PX)) {
    markChatSeen(c);
  } else {
    cv.unread = countUnseenMessages(c);
  }
  syncChatJumpBtn(log);
}

function play(el) {
  const p = $("#player");
  document.querySelectorAll(".voice.playing").forEach(x => x.classList.remove("playing"));
  if (p.dataset.key === el.dataset.key && !p.paused) { p.pause(); return; }
  p.src = "/media/" + encodeURIComponent(el.dataset.key); p.dataset.key = el.dataset.key;
  el.classList.add("playing"); p.play();
  p.onended = () => el.classList.remove("playing");
}

// ---- Chat history search (right side of the chat tab bar) ----
function msgWhoLabel(i, c) {
  return i.bot ? (c.bot_name || "机器人") : i.self ? "本账号（手动）" : (i.sender || (!c.is_group ? (c.name || "") : ""));
}

function msgSearchParts(i) {
  if (i.kind !== "msg" || i.pending) return [];
  const parts = [];
  if (i.type === "voice") {
    if (i.mandarin) parts.push(i.mandarin);
  } else if (i.type === "image" && i.image) {
    // only its 简介 below: the alt text is not on screen
  } else if (i.type === "emoji" && i.emoji_img) {
    if (i.emoji_desc) parts.push(i.emoji_desc);
  } else if (i.finder) {
    if (i.finder.desc) parts.push(i.finder.desc);
    if (i.finder.author) parts.push(i.finder.author);
  } else if (i.type === "video") {
    if (!i.video && i.text) parts.push(i.text);
  } else if (i.red_packet) {  // what the card shows (redPacketCard)
    parts.push(i.red_packet.wishing || RP_DEFAULT_WISHING, "微信红包");
    const st = redPacketStatus(i);
    if (st) parts.push(st);
  } else if (i.link) {
    for (const x of [i.link.title, i.link.description, i.link.source]) if (x) parts.push(x);  // the card hides the URL
  } else if (i.text != null) {
    parts.push(String(i.text));
  }
  if (i.quote) {
    const ql = quoteLine(i.quote);
    if (ql) parts.push(ql);
  }
  for (const b of i.briefs || []) if (b) parts.push(b);
  if (i.progress?.note && i.progress.state !== "running") parts.push(i.progress.note);
  return parts;
}

// Every term is in the message, or in the name drawn above it (a group member, the bot, 本账号), and at least one
// is in the message itself: a name alone would list everything that person said, with nothing to highlight.
function msgMatches(i, c, terms) {
  if (!terms?.length || i.kind !== "msg" || i.pending) return false;
  const text = msgSearchParts(i).join("\n").toLowerCase();
  if (!terms.some(t => text.includes(t))) return false;
  const who = (c.is_group || i.bot || i.self ? msgWhoLabel(i, c) : "").toLowerCase();
  return terms.every(t => text.includes(t) || who.includes(t));
}

function msgTypeTag(i) {
  if (i.type === "voice") return "语音";
  if (i.finder) return "视频号";
  if (i.red_packet) return "红包";
  if (i.link) return "链接";
  if (i.type === "emoji") return "表情";
  if (i.type === "video") return "视频";
  if (i.type === "image") return "图片";
  if (i.quote) return "引用";
  if (typeof i.text === "string" && i.text.startsWith("[文件]")) return "文件";
  return "";
}

function msgSearchSnippetHtml(i, terms) {
  const raw = msgSearchParts(i).join(" · ").replace(/\s+/g, " ").trim();
  if (!raw) {
    const fallback = { image: "[图片]", voice: "[语音]", video: "[视频]", emoji: "[表情]" }[i.type]
      || (i.finder ? "[视频号]" : "[消息]");
    return `<span class="muted">${esc(fallback)}</span>`;
  }
  let pos = -1;
  const low = raw.toLowerCase();
  for (const t of terms || []) {
    const k = low.indexOf(t);
    if (k >= 0 && (pos < 0 || k < pos)) pos = k;
  }
  let slice = raw;
  if (raw.length > 96) {
    let start = pos > 26 ? pos - 20 : 0;
    if (start > 0 && raw.charCodeAt(start) >= 0xDC00 && raw.charCodeAt(start) <= 0xDFFF) start--;
    let end = Math.min(raw.length, start + 96);
    if (end < raw.length && raw.charCodeAt(end - 1) >= 0xD800 && raw.charCodeAt(end - 1) <= 0xDBFF) end++;
    slice = (start > 0 ? "…" : "") + raw.slice(start, end) + (end < raw.length ? "…" : "");
  }
  return hlEsc(slice, terms);
}

function chatSearchTime(t) {
  const x = _dt(t), now = new Date();
  const md = `${x.getMonth() + 1}/${x.getDate()} ${hm(t)}`;
  return x.getFullYear() === now.getFullYear() ? md : `${x.getFullYear()}/${md}`;
}

function msgIdentityKey(i, seen) {
  const base = `${i.time}|${i.bot ? 1 : 0}|${i.self ? 1 : 0}|${i.type}|${i.key || i.text || ""}`;
  const n = (seen.get(base) || 0) + 1;
  seen.set(base, n);
  return `${base}#${n}`;
}

function recomputeChatSearch(c, reason = "poll") {
  const s = cv.search;
  if (!c || s.chat !== c.chat || !s.terms.length) {
    s.hits = []; s.idx = -1; s.curKey = "";
    return;
  }
  const seen = new Map(), hits = [];
  for (let idx = 0; idx < c.items.length; idx++) {
    const i = c.items[idx];
    const key = msgIdentityKey(i, seen);
    if (msgMatches(i, c, s.terms)) hits.push({ itemIdx: idx, key });
  }
  s.hits = hits;
  if (!hits.length) {
    s.idx = -1; s.curKey = "";
    return;
  }
  if (reason === "poll" && s.curKey) {
    const keep = hits.findIndex(h => h.key === s.curKey);
    s.idx = keep >= 0 ? keep : Math.min(Math.max(0, s.idx), hits.length - 1);
  } else {
    s.idx = hits.length - 1;  // newest matching message first
  }
  s.curKey = hits[s.idx].key;
}

function chatSearchToolsHtml(s) {
  if (!s.raw) return "";
  let status = "";
  if (s.terms.length) {
    if (s.loading) {
      status = `<span class="cv-s-cnt muted">…</span>`;
    } else if (!s.hits.length) {
      status = `<span class="cv-s-cnt empty">0</span>`;
    } else {
      status = `<button type="button" class="cv-s-cnt${s.listOpen ? " on" : ""}" onmousedown="event.preventDefault()" onclick="toggleChatSearchList()"
          title="查看全部匹配记录（共 ${s.hits.length} 条）" aria-expanded="${s.listOpen}">${s.idx + 1}/${s.hits.length}</button>`;
    }
  }
  return `${status}<button type="button" class="cv-s-clear" onmousedown="event.preventDefault()" onclick="clearChatSearch(true)" title="清除搜索（Esc）" aria-label="清除搜索">${X_CIRCLE_SVG}</button>`;
}

function chatSearchPopHtml(s) {
  const c = cv.data?.chat === state.sel ? cv.data : null;
  if (s.loading || !c) return `<div class="cv-sp-empty">正在加载聊天记录…</div>`;
  if (!s.hits.length) return `<div class="cv-sp-empty">没有找到匹配的聊天记录</div>`;
  const total = s.hits.length;
  const start = Math.max(0, total - CHAT_SEARCH_POP_CAP);
  let rows = "";
  for (let h = total - 1; h >= start; h--) {
    const i = c.items[s.hits[h].itemIdx];
    if (!i) continue;
    const who = msgWhoLabel(i, c) || (c.is_group ? "群成员" : "对方");
    const tag = msgTypeTag(i);
    const active = h === s.idx;
    rows += `<button type="button" class="cv-sp-row${active ? " on" : ""}" data-hit="${h}" onclick="jumpToChatMatch(${h})">
      <span class="cv-sp-top">
        <span class="cv-sp-who truncate">${hlEsc(who, s.terms)}</span>
        ${tag ? `<span class="cv-sp-tag">${tag}</span>` : ""}
        <span class="cv-sp-tm">${chatSearchTime(i.time)}</span>
      </span>
      <span class="cv-sp-txt">${msgSearchSnippetHtml(i, s.terms)}</span>
    </button>`;
  }
  const more = start > 0 ? `<div class="cv-sp-ft">仅列出最近 ${CHAT_SEARCH_POP_CAP} 条，可用 ↑ / ↓ 浏览全部 ${total} 条</div>` : "";
  const navBtns = total > 1 ? `<button type="button" class="cv-s-nav" onmousedown="event.preventDefault()" onclick="stepChatSearch(1)" title="上一条：更新的消息（↑ / Shift+Enter）" aria-label="上一条">${UP_CHEV_SVG}</button>
    <button type="button" class="cv-s-nav" onmousedown="event.preventDefault()" onclick="stepChatSearch(-1)" title="下一条：更早的消息（↓ / Enter）" aria-label="下一条">${DOWN_CHEV_SVG}</button>` : "";
  return `<div class="cv-sp-hd">
      <span>匹配记录 · 共 ${total} 条</span>
      <span class="cv-sp-acts">
        ${navBtns}
        <button type="button" class="cv-close" onmousedown="event.preventDefault()" onclick="closeChatSearchList()" aria-label="关闭匹配列表">${X_TINY_SVG}</button>
      </span>
    </div>
    <div class="cv-sp-list">${rows}${more}</div>`;
}

function chatSearchHtml() {
  const s = cv.search.chat === state.sel ? cv.search : { open: false, raw: "", terms: [], hits: [], idx: -1, listOpen: false, loading: false };
  const hasQ = Boolean(s.raw.trim());
  const expanded = Boolean(s.open || hasQ);
  const popOpen = Boolean(s.listOpen && hasQ);
  return `<div class="cv-search${expanded ? " open" : ""}${hasQ ? " has-q" : ""}" id="cvSearch" data-chat="${esc(state.sel || "")}" role="search" onfocusout="onChatSearchFocusOut(event)">
    <div class="cv-s-bar" onclick="if(!cv.search.open)openChatSearch()">
      <button type="button" class="cv-s-btn" onmousedown="if(cv.search.open)event.preventDefault()" onclick="onChatSearchIconClick(event)"
        title="搜索聊天记录（⌘F）" aria-label="搜索聊天记录" aria-expanded="${expanded}">${SEARCH_SVG}</button>
      <input id="cvSearchIn" class="cv-s-in" type="text" inputmode="search" enterkeyhint="search" ${expanded ? "" : 'tabindex="-1"'}
        value="${esc(s.raw)}" placeholder="搜索聊天记录" aria-label="搜索聊天记录" autocomplete="off" spellcheck="false"
        oninput="onChatSearchInput(event)" onkeydown="onChatSearchKey(event)" onfocus="onChatSearchFocus()">
      <span class="cv-s-tools" id="cvSearchTools">${chatSearchToolsHtml(s)}</span>
    </div>
    <div class="cv-spop" id="cvSearchPop" ${popOpen ? "" : "hidden"}>${popOpen ? chatSearchPopHtml(s) : ""}</div>
  </div>`;
}

function syncChatSearchUI() {
  const box = $("#cvSearch");
  if (!box) return;
  const s = cv.search.chat === state.sel ? cv.search : { open: false, raw: "", terms: [], hits: [], idx: -1, listOpen: false, loading: false };
  const hasQ = Boolean(s.raw.trim());
  const expanded = Boolean(s.open || hasQ);
  box.classList.toggle("open", expanded);
  box.classList.toggle("has-q", hasQ);
  const btn = box.querySelector?.(".cv-s-btn");
  if (btn) btn.setAttribute?.("aria-expanded", String(expanded));
  const input = $("#cvSearchIn");
  if (input) {
    if (expanded) input.removeAttribute?.("tabindex");
    else input.setAttribute?.("tabindex", "-1");
    // while the reader types, the box holds the text (an IME's unfinished pinyin is not in s.raw yet)
    if (input.value !== s.raw && document.activeElement !== input) input.value = s.raw;
  }
  // Polls call this every few seconds: rewrite only what changed, so the reader's place in
  // the list and a focused count / close button survive
  const tools = $("#cvSearchTools");
  if (tools) {
    const html = chatSearchToolsHtml(s);
    if (tools._html !== html) { tools.innerHTML = html; tools._html = html; }
  }
  const pop = $("#cvSearchPop");
  if (pop) {
    const popOpen = Boolean(s.listOpen && hasQ);
    pop.hidden = !popOpen;
    const html = popOpen ? chatSearchPopHtml(s) : "";
    if (pop._html === html) return;
    const keepTop = pop.querySelector?.(".cv-sp-list")?.scrollTop || 0;
    const moved = pop._idx !== s.idx || !pop._html;
    pop.innerHTML = html; pop._html = html; pop._idx = s.idx;
    if (popOpen) {
      const active = pop.querySelector?.(".cv-sp-row.on");
      const list = pop.querySelector?.(".cv-sp-list");
      if (list && !moved) list.scrollTop = keepTop;
      else if (active && list && list.clientHeight) {
        const top = active.offsetTop - list.offsetTop;
        if (top < list.scrollTop || top + active.offsetHeight > list.scrollTop + list.clientHeight) {
          list.scrollTop = Math.max(0, top - (list.clientHeight - active.offsetHeight) / 2);
        }
      }
    }
  }
}

function scrollToActiveChatMatch(log) {
  const curIdx = activeChatHitItemIdx();
  const row = curIdx >= 0 && log?.querySelector ? log.querySelector(`.m[data-item="${curIdx}"]`) : null;
  if (!row || !log.getBoundingClientRect) return;
  const target = row.querySelector?.("mark.cv-hl") || row;
  const lr = log.getBoundingClientRect(), tr = target.getBoundingClientRect();
  if (!lr.height) return;
  const top = log.scrollTop + (tr.top - lr.top) - Math.max(24, (lr.height - Math.min(tr.height, lr.height * 0.7)) / 2);
  log.scrollTop = Math.max(0, top);
  cv.lastTop = log.scrollTop;
  syncChatJumpBtn(log);
}

function refreshChatLogHighlights(scrollToCur) {
  const log = $("#log");
  if (state.view !== "chat" || state.tab !== "chat" || !log || cv.data?.chat !== state.sel) return;
  updateChatRows(log, cv.data);
  if (scrollToCur && cv.search.hits.length) {
    cv.stick = false;
    scrollToActiveChatMatch(log);
  } else if (!cvOnMatch() && hasScrollMetrics(log) && chatBottomDist(log) < CHAT_STICK_PX) {
    cv.stick = true;
  }
  syncChatJumpBtn(log);
}

async function ensureChatData(chat) {
  if (cv.data?.chat === chat) return cv.data;
  if (cv.fetchP?.chat === chat) return cv.fetchP.p;
  const p = api("/api/chat?c=" + encodeURIComponent(chat)).then(c => {
    if (state.sel === chat && cv.data?.chat !== chat) { cv.data = c; cv.dataAt = performance.now(); }
    return c;
  }).finally(() => {
    if (cv.fetchP?.p === p) cv.fetchP = null;
  });
  cv.fetchP = { chat, p };
  return p;
}

// 聊天 polls its own copy. On another tab the search answers from the copy it has, and refetches it when it
// is older than this, so a message that came in meanwhile can be found.
const CHAT_SEARCH_STALE_MS = 10000;
function refreshStaleChatSearchData(chat) {
  if (!cvSearchActive(chat) || state.tab === "chat" || cv.refreshing || cv.data?.chat !== chat
      || performance.now() - cv.dataAt < CHAT_SEARCH_STALE_MS) return;
  cv.refreshing = true;
  api("/api/chat?c=" + encodeURIComponent(chat)).then(c => {
    // 聊天 opened meanwhile: its own load draws the rows and must own the copy they index into
    if (state.sel !== chat || state.tab === "chat" || cv.data?.chat !== chat) return;
    cv.data = c; cv.dataAt = performance.now();
    if (cvSearchActive(chat)) { recomputeChatSearch(c, "poll"); syncChatSearchUI(); }
  }).catch(() => {}).finally(() => { cv.refreshing = false; });
}

async function setChatSearch(raw) {
  const chat = state.sel || "";
  const terms = chatSearchTerms(raw);
  const prevKey = cv.search.chat === chat ? cv.search.terms.join("\n") : "";
  const nextKey = terms.join("\n");
  const changed = prevKey !== nextKey;
  Object.assign(cv.search, { chat, open: true, raw: String(raw ?? ""), terms });
  if (!terms.length) {
    Object.assign(cv.search, { hits: [], idx: -1, curKey: "", listOpen: false, loading: false });
    syncChatSearchUI();
    refreshChatLogHighlights(false);
    return;
  }
  if (changed || !cv.search.listOpen) {
    cv.search.listOpen = true;
    const history = $("#cvHead");
    if (history?.hidePopover && history.matches?.(":popover-open")) history.hidePopover();
  }
  if (cv.data?.chat !== chat) {
    cv.search.loading = true;
    cv.search.hits = []; cv.search.idx = -1;
    syncChatSearchUI();
    try {
      const c = await ensureChatData(chat);
      if (state.sel !== chat || cv.search.chat !== chat) return;
      cv.search.loading = false;
      recomputeChatSearch(c, "input");
    } catch (e) {
      if (cv.search.chat === chat) cv.search.loading = false;
      syncChatSearchUI();
      return toast("加载聊天记录失败: " + e.message);
    }
  } else if (changed || !cv.search.hits.length && cv.search.idx < 0) {
    cv.search.loading = false;
    recomputeChatSearch(cv.data, "input");
  }
  syncChatSearchUI();
  refreshChatLogHighlights(changed);
  refreshStaleChatSearchData(chat);
}

function openChatSearch() {
  cv.search.chat = state.sel || "";
  cv.search.open = true;
  if (cv.search.terms.length) cv.search.listOpen = true;
  syncChatSearchUI();
  const input = $("#cvSearchIn");
  if (input) {
    input.focus?.();
    input.select?.();
  }
}

function closeChatSearch() {
  if (cv.search.raw) {
    resetChatSearch(state.sel || "");
    refreshChatLogHighlights(false);
  } else {
    cv.search.open = false;
    cv.search.listOpen = false;
  }
  $("#cvSearchIn")?.blur?.();
  syncChatSearchUI();
}

function onChatSearchIconClick(e) {
  e.stopPropagation();
  if (!cv.search.open && !cv.search.raw.trim()) {
    openChatSearch();
  } else if (!cv.search.raw.trim()) {
    closeChatSearch();
  } else {
    $("#cvSearchIn")?.focus?.();
    toggleChatSearchList();
  }
}

function onChatSearchFocusOut(e) {
  if (e.relatedTarget && e.currentTarget?.contains?.(e.relatedTarget)) return;
  setTimeout(() => {
    const box = $("#cvSearch");
    if (cv.search.open && !cv.search.raw.trim() && box && !box.contains?.(document.activeElement)) {
      closeChatSearch();
    }
  }, 0);
}

function onChatSearchInput(e) {
  // pinyin still being typed is not the query yet: searching it would jump the log at every letter.
  // compositionend (main.js) searches the committed text.
  if (e.isComposing) { cv.search.raw = e.target.value; return; }
  setChatSearch(e.target.value);
}

function onChatSearchCompositionEnd(e) {
  if (e.target?.id === "cvSearchIn") setChatSearch(e.target.value);
}

function onChatSearchFocus() {
  cv.search.chat = state.sel || "";
  cv.search.open = true;
  if (cv.search.terms.length && !cv.search.listOpen) cv.search.listOpen = true;
  syncChatSearchUI();
}

function onChatSearchKey(e) {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    if (cv.search.listOpen && cv.search.raw.trim() && state.tab === "chat") {
      closeChatSearchList();
    } else {
      closeChatSearch();
    }
    return;
  }
  if (e.key === "Enter") {
    e.preventDefault();
    if (!cv.search.hits.length) return;
    if (state.tab !== "chat") {
      jumpToChatMatch(cv.search.idx >= 0 ? cv.search.idx : cv.search.hits.length - 1);
    } else {
      stepChatSearch(e.shiftKey ? 1 : -1);
    }
    return;
  }
  // ↑ / ↓ move the way the reader sees: up the open list (newest first) is to newer matches,
  // up the log (oldest first) is to older ones
  const up = cv.search.listOpen && cv.search.raw.trim() ? 1 : -1;
  if (e.key === "ArrowUp" && cv.search.hits.length) {
    e.preventDefault();
    stepChatSearch(up);
  } else if (e.key === "ArrowDown" && cv.search.hits.length) {
    e.preventDefault();
    stepChatSearch(-up);
  }
}

function stepChatSearch(dir) {
  const s = cv.search;
  if (!s.hits.length) return;
  s.idx = (s.idx + dir + s.hits.length) % s.hits.length;
  s.curKey = s.hits[s.idx].key;
  syncChatSearchUI();
  const log = $("#log");
  if (state.view === "chat" && state.tab === "chat" && log) {
    cv.stick = false;
    syncActiveMatchInDom(log);
    scrollToActiveChatMatch(log);
  }
}

async function jumpToChatMatch(hitIdx) {
  const s = cv.search;
  if (hitIdx < 0 || hitIdx >= s.hits.length) return;
  s.idx = hitIdx;
  s.curKey = s.hits[hitIdx].key;
  if (state.tab !== "chat") {
    await setTab("chat");
    if (state.tab !== "chat") return;
  }
  s.listOpen = false;
  syncChatSearchUI();
  const log = $("#log");
  if (log) {
    if (cv.data?.chat === state.sel) updateChatRows(log, cv.data);
    cv.stick = false;
    syncActiveMatchInDom(log);
    scrollToActiveChatMatch(log);
  }
}

function toggleChatSearchList() {
  if (!cv.search.terms.length) return;
  cv.search.listOpen = !cv.search.listOpen;
  if (cv.search.listOpen) {
    const history = $("#cvHead");
    if (history?.hidePopover && history.matches?.(":popover-open")) history.hidePopover();
  }
  syncChatSearchUI();
}

function closeChatSearchList() {
  if (!cv.search.listOpen) return;
  cv.search.listOpen = false;
  syncChatSearchUI();
}

function clearChatSearch(focusInput = false) {
  resetChatSearch(state.sel || "", { open: focusInput });
  const input = $("#cvSearchIn");
  if (input) {
    input.value = "";
    if (focusInput) input.focus?.();
  }
  syncChatSearchUI();
  refreshChatLogHighlights(false);
}

function resetChatSearch(chat = "", { open = false } = {}) {
  Object.assign(cv.search, { chat, open, raw: "", terms: [], hits: [], idx: -1, curKey: "", listOpen: false, loading: false });
}
