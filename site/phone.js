// The visitor's phone beside the real panel: what the people in the chat see, and where the visitor types.
// Talks to panel/live.js in the frame by postMessage ({wr: 2} out, {wr: 1} in); knows nothing the group wouldn't.
{
// The message box is the chat's size, under 16px: iOS Safari would zoom the page on focus. maximum-scale stops that
// there and leaves pinch zoom alone (iOS ignores it for pinching); other browsers never get it, as it would block theirs.
if (/iP(hone|ad|od)/.test(navigator.platform) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) {
  const v = document.querySelector('meta[name=viewport]'); if (v && !/maximum-scale/.test(v.content)) v.content += ",maximum-scale=1";
}
const root = document.getElementById("phone"), frame = document.getElementById("panel"), stage = document.getElementById("stage"), note = document.getElementById("note");
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const TIPS = {
  "家庭群": ["明天会下雨吗？", "{name}，点菜要注意什么？", "爸爸，你开车去吗？", "刚包了一大盘饺子", "@{name} 周六上午九点提醒大家出门", "@{name} 看看我的八字", "谁去买菜？", "今天农历几号？", "@{name} 总结", "@{name} 关闭"],
  "周末徒步小队": ["山顶日落是几点？", "@{name} 画一下西线的爬升剖面", "{name}，选路线要注意什么？", "老周，你带炉子吗？", "刚拍到一片云海", "在哪集合？", "@{name} 从东门开车到西岭要多久？", "好的，收到"],
  "读书会": ["@{name} 深度分析一下小林发的那篇文章", "{name}，我们一般什么时候讨论？", "五万字要读多久？", "第三章谁来讲？", "终于读完第二章了", "@{name} 周四晚上七点提醒大家带书"],
  "小禾": ["明天会下雨吗？", "起一卦，要不要换工作", "今日运势怎么样", "记住我不吃辣", "点菜要注意什么？", "关闭", "开启"],
};
// what to try, one per ability: [label, chat, text or {kind}, sender, what they ask once it has been read]
const SHOW_ME = [
  ["语音问路", "家庭群", {kind: "voice", text: "{name}，从南站打车到外婆家要多久？"}, "小雨"],
  ["主动接话", "家庭群", "明天会下雨吗？", "妈妈"],
  ["不插嘴", "家庭群", "爸爸，你开车去吗？", "妈妈"],
  ["看视频", "周末徒步小队", {kind: "video"}, "阿南"],
  ["小红书笔记", "家庭群", {kind: "note"}, "爸爸", "@{name} 这里面哪种最快能吃上？"],
  ["深度分析", "读书会", "@{name} 深度分析一下小林发的那篇文章", "大宇"],
  ["算一卦", "家庭群", "@{name} 起一卦，周末出门顺不顺", "小雨"],
  ["记提醒", "家庭群", "@{name} 周六上午九点提醒大家出门", "妈妈"],
];
const PHOTO = {"周末徒步小队": "clouds.jpg", "阳台种菜小组": "tomato.jpg"};
const TINT = ["#5b7fb8", "#b86b5b", "#5c9a72", "#8f6bb5", "#b58a45", "#4b98a3"];
const tint = n => TINT[[...n].reduce((h, c) => h + c.charCodeAt(0), 0) % TINT.length];
let rooms = [], cur = null, me = {}, voice = false, list = false, plus = false, typing = {}, clock = "09:33";
const $ = s => root.querySelector(s), room = () => rooms.find(r => r.chat === cur);
const example = (text, r) => text.replace("{name}", () => r.names[0]);
const send = m => frame.contentWindow.postMessage({wr: 2, ...m}, "*");

root.innerHTML = `<div class="glass"><div class="bar"><span class="clk"></span><span class="isl"></span><svg width="62" height="13" viewBox="0 0 62 13" fill="currentColor" aria-hidden="true"><rect y="8" width="3" height="5" rx="1"/><rect x="5" y="5" width="3" height="8" rx="1"/><rect x="10" y="2" width="3" height="11" rx="1"/><path d="M27 3.200c3 0 5.500 1.100 7.400 2.900l-1.500 1.600A8.500 8.500 0 0 0 27 5.400a8.500 8.500 0 0 0-5.900 2.300l-1.500-1.600C21.500 4.300 24 3.200 27 3.200Zm0 4.300c1.700 0 3.200.700 4.300 1.700L27 13l-4.300-3.800A6.200 6.200 0 0 1 27 7.500Z"/><rect x="39.500" y="1.500" width="19" height="10" rx="3" fill="none" stroke="currentColor"/><rect x="41" y="3" width="14" height="7" rx="1.700"/><rect x="60" y="4.500" width="1.800" height="4" rx=".9"/></svg></div>
<div class="nav"><button class="bk" aria-label="会话列表"><svg width="11" height="19" viewBox="0 0 11 19" fill="none" stroke="currentColor" stroke-width="2.200" stroke-linecap="round" stroke-linejoin="round"><path d="M9.500 1.500 1.500 9.500l8 8"/></svg></button><b></b><span></span></div>
<div class="feed" tabindex="0" aria-live="polite" aria-label="群聊"></div><div class="rooms" hidden></div>
<div class="foot"><div class="tips"></div><form><button type="button" class="mic" aria-label="切换语音"></button><input id="say" maxlength="80" autocomplete="off" enterkeyhint="send"><button type="button" class="more" aria-label="发照片、链接或文件" aria-expanded="false"><svg width="28" height="28" viewBox="0 0 28 28" fill="none" stroke="currentColor" stroke-width="1.900" stroke-linecap="round"><circle cx="14" cy="14" r="11.500"/><path d="M14 8.500v11M8.500 14h11"/></svg></button><button class="go" hidden>发送</button></form>
<div class="plus" hidden></div><button type="button" class="who"></button></div><div class="big" hidden></div></div>`;
const MIC = `<svg width="28" height="28" viewBox="0 0 28 28" fill="none" stroke="currentColor" stroke-width="1.900" stroke-linecap="round"><circle cx="14" cy="14" r="11.500"/><path d="M11.500 11.800a3.200 3.200 0 0 1 0 4.400M14.300 9.600a6.300 6.300 0 0 1 0 8.800"/></svg>`;
const KEYS = `<svg width="28" height="28" viewBox="0 0 28 28" fill="none" stroke="currentColor" stroke-width="1.900" stroke-linecap="round"><circle cx="14" cy="14" r="11.500"/><path d="M9 11h.1M12.300 11h.1M15.600 11h.1M19 11h.1M9 14.300h.1M19 14.300h.1M12.300 14.300h3.400M11 17.600h6"/></svg>`;

const av = (n, bot) => bot ? `<i class="av bot"><img src="logo.png" alt=""></i>` : `<i class="av" style="background:${tint(n)}">${esc([...n][0])}</i>`;
function row(i) {
  const mine = !i.bot && i.sender === me[cur]; let b;
  if (i.type === "voice") b = `<div class="bb v" style="width:${Math.min(190, 64 + i.seconds * 9)}px">${mine ? `${i.seconds}″ <svg width="13" height="16" viewBox="0 0 13 16"><path d="M10 3a7 7 0 0 0 0 10M6.500 5a4.400 4.400 0 0 0 0 6M3.200 7a1.600 1.600 0 0 0 0 2" fill="none" stroke="currentColor" stroke-width="1.700" stroke-linecap="round"/></svg>` : `<svg width="13" height="16" viewBox="0 0 13 16"><path d="M3 3a7 7 0 0 1 0 10M6.500 5a4.400 4.400 0 0 1 0 6M9.800 7a1.600 1.600 0 0 1 0 2" transform="matrix(-1 0 0 1 13 0)" fill="none" stroke="currentColor" stroke-width="1.700" stroke-linecap="round"/></svg> ${i.seconds}″`}</div>`;
  else if (i.image) b = `<button type="button" class="open" data-big="${esc(i.image)}" aria-label="看大图"><img class="pic${/^(fortune|report)/.test(i.image) ? " tall" : ""}" src="panel/media/${esc(i.image)}" alt="${esc(i.text)}"></button>`;
  else if (i.sticker) b = `<img class="stk" src="panel/media/${esc(i.sticker)}" alt="${esc(i.text)}">`;
  else if (i.type === "video") b = `<video class="pic" controls playsinline preload="metadata" src="panel/media/${esc(i.video)}"></video>`;
  else if (i.packet) b = `<div class="rp"><b>${esc(i.packet)}</b><small>红包</small></div>`;
  else if (i.link) b = `<div class="card"><b>${esc(i.link.title)}</b><span>${esc(i.link.description)}</span><small>${esc(i.link.source)}</small></div>`;
  else if (/^\[文件\]/.test(i.text)) b = `<div class="card doc"><b>${esc(i.text.replace(/^\[文件\]\s*|（.*$/g, ""))}</b><span>${esc((/（(.*)）/.exec(i.text) || [])[1] || "")}</span><em>PDF</em></div>`;
  else b = `<div class="bb">${esc(i.text)}</div>`;
  return `<div class="r${mine ? " me" : ""}" data-id="${i.id}">${av(i.sender, i.bot)}<div>${!mine && room().group ? `<small>${esc(i.bot ? room().names[0] : i.sender)}</small>` : ""}${b}${i.quote ? `<div class="q">${esc(i.quote.sender)}：${esc(i.quote.text)}</div>` : ""}</div></div>`;
}
const pair = pairScroll(() => $(".feed"), () => [...$(".feed").querySelectorAll(".r")].map(r => [+r.dataset.id, r]), pos => send({type: "scroll", chat: cur, pos}));
function feed(toEnd) {  // stays where it was read to, unless it was at the end
  const r = room(), f = $(".feed"), top = f.scrollTop; toEnd ||= f.scrollHeight - f.clientHeight - top < 60; let last = "";
  f.innerHTML = r.items.map(i => { const t = i.time !== last && (!last || Math.abs(mins(i.time) - mins(last)) >= 3) ? `<time>${i.time}</time>` : ""; last = i.time; return t + row(i); }).join("");
  f.scrollTop = toEnd ? f.scrollHeight : top;
}
const mins = t => +t.slice(0, 2) * 60 + +t.slice(3);
function draw(toEnd) {
  const r = room(); if (!r) return;
  me[cur] ||= r.who[0] === "妈妈" ? r.who.find(w => w === "小雨") || r.who[0] : r.who[0];
  if (r.name === "家庭群" && !draw.once) { me[cur] = "小雨"; draw.once = 1; }
  $(".clk").textContent = clock;
  $(".nav b").textContent = list ? "微信群" : typing[cur] ? "对方正在输入…" : r.group ? `${r.name}(${r.who.length + 1})` : r.names[0];
  $(".bk").hidden = list; $(".feed").hidden = $(".foot").hidden = list; $(".rooms").hidden = !list;
  if (list) { $(".nav b").textContent = "聊天"; $(".rooms").innerHTML = rooms.map(x => { const l = x.items.at(-1); return `<button data-room="${esc(x.chat)}">${av(x.group ? x.name : x.names[0], !x.group)}<span><b>${esc(x.group ? x.name : x.names[0])}</b><small>${l ? esc((x.group ? l.sender + "：" : "") + (l.type === "voice" ? "[语音]" : l.image ? "[图片]" : l.text)) : ""}</small></span><time>${l?.time || ""}</time></button>`; }).join(""); return; }
  $(".mic").innerHTML = voice ? KEYS : MIC; $(".mic").setAttribute("aria-pressed", voice);
  $("#say").placeholder = voice ? "打一句，当作语音发出" : "发消息"; $("#say").setAttribute("aria-label", $("#say").placeholder);
  $(".tips").innerHTML = (TIPS[r.name] || ["@{name} 在吗？", "好久不见"]).map(t => example(t, r)).map(t => `<button type="button" data-tip="${esc(t)}">${esc(t)}</button>`).join("");
  $(".plus").hidden = !plus; $(".more").setAttribute("aria-expanded", plus);
  $(".plus").innerHTML = [["image", "照片"], ["video", "视频"], ["sticker", "表情包"], ["packet", "红包"], ["link", "公众号"], ["note", "小红书"], ["clip", "抖音"], ["file", "PDF"]].map(([k, l]) => `<button type="button" data-send="${k}">${l}</button>`).join("");
  $(".who").hidden = !r.group; $(".who").innerHTML = `你现在是 <b>${esc(me[cur])}</b>，点这里换人`;
  feed(toEnd);
}
const SAY = {
  wait: "等几秒，看看有没有群友接话。",
  spoke: "助手已回复，面板可查看过程。",
  no: "助手没接话，面板里有原因。",
  held: "发言规则阻止了这次回复。",
  quiet: "主动发言已关闭，点名才会回复。",
  off: "机器人已关闭，只在本机记录消息。",
  call: "已点名，助手会直接回复。",
  read: "正在读取内容，稍后显示简介。",
  packet: "家庭群已开启自动拆红包。",
  working: "正在生成研报，稍后发到群里。",
  idle: "点一个示例，或点进聊天里翻看、打字。",
};
const STATE = {wait: "busy", call: "busy", read: "busy", packet: "busy", working: "busy", spoke: "spoke", no: "quiet", quiet: "quiet", held: "held", off: "off", idle: "idle"};
const status = (text, state) => { note.lastChild.textContent = text; note.dataset.state = state; };
const tell = k => {
  status(SAY[k], STATE[k]);
  const busy = STATE[k] === "busy";
  for (const b of document.querySelectorAll("#tries [aria-pressed=true]")) b.toggleAttribute("aria-busy", busy), busy && b.setAttribute("aria-busy", "true"); if (stage.dataset.view === "phone" && ["spoke", "no", "held"].includes(k)) stage.dataset.news = 1;
};
function say(text, kind = voice ? "voice" : "text") {
  if (kind === "packet" && !text) text = "恭喜发财，大吉大利";
  const r = room(); if (!r) return; plus = false;
  send({type: "say", chat: cur, who: r.group ? me[cur] : r.name, text, kind, image: kind === "image" ? PHOTO[r.name] || "dumplings.jpg" : kind === "sticker" ? ["sticker-love.png", "sticker-rain.png", "sticker-sleep.png"][r.items.length % 3] : undefined});
  const called = r.names.find(n => text.includes("@" + n) || (kind === "voice" && text.includes(n)));
  const cmd = /^(关闭|开启|打开)$/.test((called ? text.replace("@" + called, "").replace(called, "") : text).trim());
  if (!cmd) tell(!r.on ? "off" : ["link", "note", "clip", "file"].includes(kind) ? "read" : kind === "packet" ? "packet" : !r.group || called ? "call" : "wait");
}
root.addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || !room()) return; const d = b.dataset;
  if (d.tip) say(d.tip); else if (d.send) { say("", d.send); draw(); }
  else if (d.big) { const b = $(".big"); b.innerHTML = `<button type="button" class="shut" aria-label="关闭"><svg width="16" height="16" viewBox="0 0 16 16" stroke="currentColor" stroke-width="2.200" stroke-linecap="round"><path d="m2 2 12 12M14 2 2 14"/></svg></button><div tabindex="0"><img src="panel/media/${esc(d.big)}" alt=""></div>`; b.hidden = false; $(".shut").focus(); }
  else if (b.className === "shut") $(".big").hidden = true;
  else if (d.room) { cur = d.room; list = false; draw(true); send({type: "open", chat: cur}); }
  else if (b.className === "bk") { list = true; draw(); }
  else if (b.className === "mic") { voice = !voice; draw(); } else if (b.className === "more") { plus = !plus; draw(); }
  else if (b.className === "who") { const w = room().who; me[cur] = w[(w.indexOf(me[cur]) + 1) % w.length]; draw(); }
});
$(".feed").addEventListener("scroll", pair.moved, {passive: true});
$("form").addEventListener("submit", e => { e.preventDefault(); const i = $("#say"), t = i.value.trim(); if (!t) return; i.value = ""; mode(); say(t); });
const mode = () => { const on = !!$("#say").value.trim(); $(".go").hidden = !on; $(".more").hidden = on; };
$("#say").addEventListener("input", mode);

addEventListener("message", e => {
  if (e.source !== frame.contentWindow) return; const m = e.data; if (m?.wr !== 1) return;
  const r = rooms.find(x => x.chat === m.chat);
  if (m.type === "rooms") {
    const first = !rooms.length;
    rooms = m.rooms; cur ||= m.sel; stage.classList.add("ready");
    if (first) tell("idle");
    draw(true);
    if (stage.dataset.view === "panel") send({type: "open", chat: cur, show: true});
    if (pendingExample !== null) runExample(pendingExample);
  }
  else if (m.type === "names") {
    for (const x of rooms) if (m.names[x.chat]) x.names = m.names[x.chat];
    draw();
  }
  else if (m.type === "open") { if (r && cur !== m.chat) { cur = m.chat; list = false; draw(true); } else if (!r) send({type: "hello"}); }
  else if (m.type === "msg" && r) { r.items.push(m.item); clock = m.item.time; if (m.chat === cur && !list) { $(".clk").textContent = clock; feed(!m.item.bot && m.item.sender === (r.group ? me[cur] : r.name)); } if (m.spoke && r.group && note.textContent !== SAY.working) tell("spoke"); else if (m.spoke && m.item.image?.startsWith("report")) tell("spoke"); }
  else if (m.type === "scroll") { if (m.chat === cur && !list) pair.apply(m.pos); }
  else if (m.type === "enter") enter(true);
  else if (m.type === "typing") { typing[m.chat] = m.on; if (m.chat === cur && !list) $(".nav b").textContent = m.on ? "对方正在输入…" : r.group ? `${r.name}(${r.who.length + 1})` : r.names[0]; }
  else if (m.type === "decided" && !m.spoke) tell(m.held ? "held" : "no");
  else if (m.type === "quiet") tell("quiet");
  else if (m.type === "working") tell("working");
  else if (m.type === "read" && asking?.chat === m.chat) { const a = asking; asking = null; if (cur === a.chat && !list) { me[cur] = a.who; say(a.ask, "text"); } }
  else if (m.type === "switch" && r) { r.on = m.on; status(m.on ? "已开启：点名会回复，也会自己判断要不要接话。" : "已关闭：群里的消息只记录，不回复。", m.on ? "spoke" : "off"); for (const b of document.querySelectorAll("#tries [aria-busy]")) b.removeAttribute("aria-busy"); }
  dispatchEvent(new CustomEvent("wr", {detail: {type: m.type === "msg" && m.spoke ? "reply" : m.type}}));
});
// The demo is as big as the screen, so it must not catch a swipe that only passes over it: its chats scroll after a
// tap or a click inside (here or in the panel), and go still again once the page has moved on.
let inside = null;  // where the page stood when the reader stepped in
function enter(on) {
  if (on !== (inside !== null)) { stage.classList.toggle("in", on); send({type: "hold", on: !on}); }
  inside = on ? scrollY : null;
}
stage.addEventListener("click", () => enter(true));
stage.addEventListener("focusin", e => { if (e.target.matches(":focus-visible")) enter(true); });
addEventListener("scroll", () => {
  if (inside !== null && Math.abs(scrollY - inside) > innerHeight * .3 && document.activeElement !== $("#say")) enter(false);
}, {passive: true});
let asking = null, pendingExample = null;
const tries = document.getElementById("tries");
tries.innerHTML = SHOW_ME.map(([l], i) => `<button type="button" class="try" data-try="${i}" aria-pressed="false"><i aria-hidden="true"></i>${l}</button>`).join("");
function runExample(id) {
  for (const b of tries.children) { b.setAttribute("aria-pressed", b.dataset.try === id); b.removeAttribute("aria-busy"); }
  const pick = tries.children[id]; pick?.scrollIntoView({block: "nearest", inline: "nearest", behavior: "smooth"});
  if (!rooms.length) { pendingExample = id; return; }
  pendingExample = null;
  const [, name, what, who, ask] = SHOW_ME[id], r = rooms.find(x => x.name === name);
  if (!r) { status("示例会话已移除，刷新页面即可恢复。", "off"); return; }
  if (who) me[r.chat] = who;
  send({type: "open", chat: r.chat, show: true, pos: {end: true}});
  cur = r.chat; list = false; $(".big").hidden = true; draw(true);
  asking = ask && {chat: r.chat, ask: example(ask, r), who};
  if (typeof what === "string") say(example(what, r), "text");
  else say(example(what.text || "", r), what.kind);
}
tries.addEventListener("click", e => {
  const button = e.target.closest("[data-try]");
  if (button) runExample(button.dataset.try);
});
for (const a of document.querySelectorAll("[data-example]")) {
  a.addEventListener("click", () => runExample(a.dataset.example));
}
frame.addEventListener("load", () => send({type: "hello"})); send({type: "hello"});
const views = stage.querySelectorAll(".seg button");
for (const b of views) b.addEventListener("click", () => {
  if (stage.dataset.view === b.dataset.view) return;
  const here = pair.where(), top = b.getBoundingClientRect().top;
  stage.dataset.view = b.dataset.view;
  delete stage.dataset.news;
  if (b.dataset.view === "panel" && cur) send({type: "open", chat: cur, show: true, pos: here});
  else if (room() && !pair.apply()) feed(true);
  for (const x of views) x.setAttribute("aria-pressed", x === b);
  // A short screen may have a taller handset than panel. Keep the controls under the finger.
  window.scrollBy({top: b.getBoundingClientRect().top - top, behavior: "instant"});
});
}
