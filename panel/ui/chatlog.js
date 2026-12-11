// The 聊天 tab (panel/chat_view.py via /api/chat).
// ---- 聊天 tab (panel/chat_view.py via /api/chat) ----
const COLORS = ["#5b8def", "#e8833a", "#3fb27f", "#c35bd1", "#d65a5a", "#2aa3b8", "#8a7a3e", "#6a6fd8"];
const color = s => COLORS[[...String(s)].reduce((a, c) => a + c.charCodeAt(0), 0) % COLORS.length];
const initial = s => [...String(s || "?").replace(/[（(].*/, "")].slice(-1)[0] || "?";
const f2 = x => x == null ? "–" : Number(x).toFixed(2);
// follow the newest message only while the view is at the bottom. Images load lazily: when scrolling up
// brings an older one in, its load must not pull the view back down
// seq: loads started; shown: the newest one drawn (an older answer arriving late is not drawn over it)
const cv = { last: "", stick: true, lastTop: 0, seq: 0, shown: 0 };

function renderChatTab() {
  const b = bodyEl("chatmode");
  b.innerHTML = '<div class="cvhead" id="cvHead"><span class="sub">加载中…</span></div><div id="log"></div>';
  cv.last = ""; cv.stick = true; cv.lastTop = 0;
  // Only the reader unsticks it, by scrolling up: scrollTop drops. Content growing below never lowers it.
  $("#log").addEventListener("scroll", e => {
    const log = e.currentTarget;
    if (log.scrollHeight - log.scrollTop - log.clientHeight < 80) cv.stick = true;
    else if (log.scrollTop < cv.lastTop) cv.stick = false;
    cv.lastTop = log.scrollTop;
  });
  loadChatLog(true);
}

function strip(c) {
  const t0 = c.periods[0]?.from, t1 = Math.max(Date.now() / 1000, ...c.items.map(i => i.time));
  if (!t0 || t1 <= t0) return "";
  const x = t => ((t - t0) / (t1 - t0) * 100).toFixed(2) + "%";
  const bars = c.periods.map(p => `<div class="bar" style="left:${x(p.from)};width:calc(${x(p.to ?? t1)} - ${x(p.from)});
      background:var(--${p.on ? "on" : "off"})" title="${p.on ? "开启" : "关闭"}：${day(p.from)} ${hm(p.from)} → ${p.to ? day(p.to) + " " + hm(p.to) : "现在"}"></div>`).join("");
  const ticks = c.items.filter(i => i.kind === "switch").map(s =>
    `<div class="tick" style="left:${x(s.time)}" title="${esc(s.by)} ${s.on ? "开启" : "关闭"} · ${day(s.time)} ${hm(s.time)}"></div>`).join("");
  return `<div class="strip">${bars}${ticks}<div class="ends"><span>${day(t0)} ${hm(t0)}</span><span>现在</span></div></div>`;
}

function onAt(c, t) {
  const p = c.periods.find(p => t >= p.from && (p.to == null || t < p.to));
  return p ? p.on : c.on;
}

function sttCard(i, c) {
  let top;
  if (i.mandarin) top = `<div class="md">${esc(i.mandarin)}</div>`;
  else if (i.stt_error) top = `<div class="err">识别失败：${esc(i.stt_error)}</div>`;
  else if (i.stt_chain?.state === "running")  // still waiting or going through the chain above
    top = `<div class="none">${progStale(i.stt_chain) ? "没转写完：机器人中途停了" : "正在转写…"}</div>`;
  else if (!onAt(c, i.time)) top = `<div class="none">机器人没有转写这条（当时是关闭的）</div>`;
  else top = `<div class="none">${i.key ? "这条没有转写记录" : "没取到这条语音的音频，没有转写"}</div>`;
  top += sttMetaCard(i.stt_meta);
  const cand = Object.entries(i.candidates || {});
  const rows = cand.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("");
  return `<div class="stt">${top}${rows ? `<details><summary>识别明细（${cand.length}）</summary><table>${rows}</table></details>` : ""}</div>`;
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
  const spoke = dc.reply && !dc.skipped;
  const verdict = spoke ? "开口" : dc.reply ? "想开口，没说" : "不开口";
  const why = dc.skipped && dc.skipped !== "judge: no" ? ` · ${esc(dc.skipped)}` : "";
  const th = k => Math.max(c.fact_thresholds[k] ?? c.threshold, dc.voice ? c.voice_threshold : 0);
  const scored = Object.keys(dc.facts).length > 0;  // judge_api = responses: the model decided, no facts
  const rule = !scored ? `模型判断${dc.reply && dc.rule ? `：${RULE[dc.rule] || KIND[dc.rule] || dc.rule}` : ""}`
    : dc.need.length ? `按「${RULE[dc.rule] || dc.rule}」最弱 ${f2(dc.p)} / 阈值 ${f2(dc.th)}`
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
// escaped text with its URLs clickable (escaping first keeps it safe; &amp; in an href is still the same URL)
const linkify = s => esc(s).replace(URL_RE, u => {
  const tail = u.match(/[.,;:!?]+$/)?.[0] || "", href = u.slice(0, u.length - tail.length);
  return `<a href="${href}" target="_blank" rel="noopener noreferrer">${href}</a>${tail}`;
});
function linkCard(l, video) {
  let host = "";
  try { host = new URL(l.url).hostname.toLowerCase(); } catch {}
  const hasHost = (...ds) => ds.some(d => host === d || host.endsWith("." + d));
  const site = host === "mp.weixin.qq.com" ? "公众号文章"
    : hasHost("xiaohongshu.com", "rednote.com", "xhslink.com") ? "小红书"
    : hasHost("douyin.com", "iesdouyin.com") ? "抖音"
    : hasHost("zhihu.com") ? "知乎"
    : hasHost("bilibili.com", "b23.tv", "acg.tv") ? "哔哩哔哩"
    : hasHost("weibo.com", "weibo.cn", "t.cn") ? "微博"
    : hasHost("douban.com") ? "豆瓣"
    : hasHost("toutiao.com") ? "今日头条"
    : hasHost("inews.qq.com", "news.qq.com", "new.qq.com", "xw.qq.com") ? "腾讯新闻"
    : host;
  if (video) {
    return `<div class="bub vcard"><video controls preload="metadata" playsinline src="/media/${encodeURIComponent(video)}"></video>
      <a class="vt" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" style="display:block;color:inherit;text-decoration:none">${esc(l.title)}</a>
      <div class="vs"><span>${esc(l.source || site)}</span><a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" style="color:inherit">原链接</a></div></div>`;
  }
  return `<a class="bub link" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" title="${esc(l.url)}">
    <div class="lt">${esc(l.title)}</div>${l.description ? `<div class="ld">${esc(l.description)}</div>` : ""}
    <div class="ls">${esc(l.source || site)}</div></a>`;
}

function finderCard(i) {
  const f = i.finder;
  const meta = ["视频号", f.author, f.duration ? `${f.duration}秒` : ""].filter(Boolean).join(" · ");
  const vid = i.video
    ? `<video controls preload="metadata" playsinline src="/media/${encodeURIComponent(i.video)}"></video>`
    : "";
  const desc = f.desc ? `<div class="vt">${esc(f.desc)}</div>` : "";
  const note = i.video ? "" : `<span>未下载或已清理</span>`;
  return `<div class="bub vcard">${vid}${desc}<div class="vs"><span>${esc(meta)}</span>${note}</div></div>`;
}
function videoCard(i) {
  const meta = ["视频", i.duration ? `${i.duration}秒` : ""].filter(Boolean).join(" · ");
  if (i.video) {
    return `<div class="bub vcard"><video controls preload="metadata" playsinline src="/media/${encodeURIComponent(i.video)}"></video><div class="vs"><span>${esc(meta)}</span></div></div>`;
  }
  return `<div class="bub">${esc(i.text || "[视频]")}</div>`;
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
// what a chain looks like now, for the reload check: a quick step can go run → ok within one `at`
const chainSig = p => p && [p.state, p.at, progressRunning(p), (p.steps || []).map(s => s.name + s.state).join()];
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

function msgHtml(i, c) {
  const right = i.bot || i.self;
  const who = i.bot ? (c.bot_name || "机器人") : i.self ? "本账号（手动）" : i.sender;
  let inner;
  if (i.pending) {  // a reply still being written: its steps so far (panel/chat_view.py reply_pending)
    inner = `<div class="bub pend">正在回复…</div>`;
  } else if (i.type === "voice") {
    const w = Math.min(260, 70 + (i.seconds || 0) * 6);
    // how the bot transcribed it (stt_chain, panel/chat_view.py), then what came out
    inner = `<div class="bub voice" data-key="${esc(i.key)}" style="width:${w}px"><span class="ic">▶</span>${i.seconds || ""}″</div>`
      + chainHtml(i.stt_chain) + sttCard(i, c);
  } else if (i.type === "image" && i.image) {
    inner = `<div class="bub"><img loading="lazy" src="/media/${encodeURIComponent(i.image)}" alt="${esc(i.text || "图片")}"></div>`;
  } else if (i.type === "emoji" && i.emoji_img) {
    inner = `<div class="bub"><img loading="lazy" src="/media/${encodeURIComponent(i.emoji_img)}" alt="表情包" style="max-width:140px;max-height:140px;border-radius:6px"></div>`
      + (i.emoji_desc ? `<div class="brief"><b>表情</b>${esc(i.emoji_desc)}</div>` : "");
  } else if (i.finder) {
    inner = finderCard(i);
  } else if (i.type === "video") {
    inner = videoCard(i);
  } else if (i.link) {
    inner = linkCard(i.link, i.video);
  } else {
    inner = `<div class="bub">${linkify(i.text ?? `[${i.type}]`)}</div>`;
    if (i.video) inner += videoCard(i);
  }
  inner += chainHtml(i.progress);
  for (const b of i.briefs || []) inner += `<div class="brief"><b>简介</b>${esc(b)}</div>`;
  if (i.progress?.note && i.progress.state !== "running")
    inner += `<div class="brief why ${i.progress.state === "failed" ? "bad" : ""}"><b>${
      i.progress.state === "failed" ? "失败" : i.briefs ? "说明" : "没有简介"}</b>${esc(i.progress.note)}</div>`;
  if (i.decision) inner += decCard(i.decision, c);
  else if (i.named) inner += `<div class="dec"><div class="hd"><span class="v yes">点名 → 直接回复</span>
    <span class="q">语音里叫了「${esc(c.bot_name || "机器人")}」，算作 @，不经开口判断</span></div></div>`;
  const off = !i.bot && !i.self && !onAt(c, i.time);
  return `<div class="m ${right ? "right" : ""} ${off ? "offp" : ""}">
    <div class="av" style="background:${right ? "#888" : color(who)}">${esc(initial(who))}</div>
    <div class="body">${c.is_group || i.bot || i.self ? `<div class="who">${esc(who)}</div>` : ""}${inner}</div></div>`;
}

async function loadChatLog(scroll) {
  const chat = state.sel;
  const live = () => state.view === "chat" && state.tab === "chat" && state.sel === chat && $("#log");
  if (!chat || !live()) return;
  const seq = ++cv.seq;
  let c;
  try { c = await api("/api/chat?c=" + encodeURIComponent(chat)); } catch (e) { return toast("加载聊天失败: " + e.message); }
  if (!live() || seq < cv.shown) return;  // another chat or tab was picked while loading, or a newer load landed
  cv.shown = seq;
  const sig = JSON.stringify([chat, c.on, c.items.length, c.items.filter(i => i.mandarin).length,
    c.items.filter(i => i.decision).length, c.items.filter(i => i.decision?.skipped).length,
    c.items.filter(i => i.briefs).length, c.items.filter(i => i.video).length,
    c.items.filter(i => i.image).length,
    c.items.filter(i => i.emoji_img || i.emoji_desc).length,
    c.items.map(i => chainSig(i.progress)), c.items.map(i => chainSig(i.stt_chain))]);
  // while a message is still being read, refresh every 2 s instead of the 10 s poll
  clearTimeout(cv.fast);
  if (c.items.some(i => progressRunning(i.progress) || progressRunning(i.stt_chain)))
    cv.fast = setTimeout(() => loadChatLog(false), 2000);
  if (sig === cv.last && !scroll) return;
  const playingVid = [...$("#log").querySelectorAll("video")].some(v => !v.paused && !v.ended);
  if (playingVid && !scroll) return;  // don't interrupt an actively playing video on 10s poll
  cv.last = sig;
  const bot = c.bot_name || "机器人";
  const lastSw = [...c.items].reverse().find(i => i.kind === "switch");
  const modeDesc = c.is_group
    ? (c.group_auto ? `群：@${esc(bot)} 必回，也会酌情主动插话` : `群：@${esc(bot)} 才回复`)
    : "私聊：每条都回复";
  $("#cvHead").innerHTML = `<div class="row">
      <span class="pill ${c.on ? "on" : "off"}">${c.on ? "开启" : "关闭"}</span>
      <span class="sub">${modeDesc} · 发${c.is_group ? `「@${esc(bot)} 开启/关闭」` : "「开启/关闭」"}切换
      ${lastSw ? ` · 最近一次切换：${day(lastSw.time)} ${hm(lastSw.time)}，${esc(lastSw.by.replace(/^（(.*)）$/, "$1"))}${lastSw.on ? "开启" : "关闭"}` : ""}</span></div>
    ${strip(c)}
    <div class="legend"><span><i style="background:var(--on)"></i>开启：语音转文字、会回复</span><span><i style="background:var(--off)"></i>关闭：只记录</span><span>竖线：切换</span>
      ${c.is_group ? `<span>判断卡：<i style="background:var(--on)"></i>达标 <i style="background:var(--warn)"></i>没达标 <i style="background:var(--muted);opacity:.5"></i>这类不看</span>` : ""}</div>`;
  const log = $("#log");
  if (scroll) cv.stick = true;
  let html = "", prev = 0;
  for (const i of c.items) {
    if (i.time - prev > 300) html += `<div class="tsep">${day(i.time)} ${hm(i.time)}</div>`;
    prev = i.time;
    html += i.kind === "switch"
      ? `<div class="sw ${i.on ? "on" : "off"}"><span>${esc(i.by)} ${i.on ? "开启" : "关闭"}了机器人 · ${hm(i.time)}</span></div>`
      : msgHtml(i, c);
  }
  log.innerHTML = html || '<div class="empty">没有消息</div>';
  log.querySelectorAll(".voice").forEach(el => el.onclick = () => play(el));
  if (cv.stick) log.scrollTop = log.scrollHeight;
  // stay at the newest message while images / videos load and grow the list, unless the reader has scrolled up since
  log.querySelectorAll("img").forEach(img => img.addEventListener("load", () => { if (cv.stick) log.scrollTop = log.scrollHeight; }));
  log.querySelectorAll("video").forEach(v => v.addEventListener("loadedmetadata", () => { if (cv.stick) log.scrollTop = log.scrollHeight; }));
}

function play(el) {
  const p = $("#player");
  document.querySelectorAll(".voice.playing").forEach(x => x.classList.remove("playing"));
  if (p.dataset.key === el.dataset.key && !p.paused) { p.pause(); return; }
  p.src = "/media/" + encodeURIComponent(el.dataset.key); p.dataset.key = el.dataset.key;
  el.classList.add("playing"); p.play();
  p.onended = () => el.classList.remove("playing");
}
