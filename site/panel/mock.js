// The panel's backend, in the browser: answers every /api/ call of panel/ui from fixture.js (recorded from the real
// panel code over invented chats, tools/record_panel.py) and keeps edits in memory until the page is reloaded.
// Loaded before the panel's own scripts. No network, no model, nothing stored.
{
const F = window.FIXTURE, copy = x => x === undefined ? x : JSON.parse(JSON.stringify(x));

// ---- the invented day: the clock starts at the fixture's moment and reads in its timezone, wherever the visitor is
const RealDate = Date, TZ = 8 * 3600e3;
let shift = F.now * 1000 - RealDate.now();
class DemoDate extends RealDate {
  constructor(...a) {
    if (!a.length) super(RealDate.now() + shift);
    else if (a.length > 1) super(RealDate.UTC(...a) - TZ);
    else super(a[0]);
  }
  static now() { return RealDate.now() + shift; }
  static UTC(...a) { return RealDate.UTC(...a); }
}
for (const k of ["FullYear", "Month", "Date", "Day", "Hours", "Minutes", "Seconds"])
  DemoDate.prototype["get" + k] = function () { return new RealDate(this.getTime() + TZ)["getUTC" + k](); };
window.Date = DemoDate;
const now = () => Date.now() / 1000;
const p2 = n => String(n).padStart(2, "0");
const local = t => { const d = new Date(t * 1000); return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}`; };
const epoch = (y, mo, d, h = 0, mi = 0) => (RealDate.UTC(y, mo - 1, d, h, mi) - TZ) / 1000;

// what the visitor opened last must not decide what the demo opens on
const mem = {chatsSel: "12345678@chatroom", agentTab: "chat", agentSysTab: "overview"};
Object.defineProperty(window, "localStorage", {configurable: true, value: {
  getItem: k => mem[k] ?? null, setItem: (k, v) => { mem[k] = String(v); }, removeItem: k => { delete mem[k]; }}});

// ---- state
const S = {logs: F.logs, recent: F.recent, details: F.details, stickers: F.stickers, config: F.config, skills: F.skills,
           usage: F.usage.rows.map(r => Object.fromEntries(F.usage.cols.map((c, i) => [c, r[i]]))), rev: 1, id: 60, added: new Set(Object.keys(F.details))};
const L = S.config.local;  // config.local.toml
const meta = Object.fromEntries(F.chats.map(c => [c.chat, c]));
const baseRoles = copy(S.config.models.roles);

const isObj = x => x && typeof x === "object" && !Array.isArray(x);
const merge = (a, b) => { const o = {...a}; for (const k in b) o[k] = isObj(o[k]) && isObj(b[k]) ? merge(o[k], b[k]) : b[k]; return o; };
const get = (o, segs) => segs.reduce((x, k) => isObj(x) ? x[k] : undefined, o);
const put = (o, segs, v) => { let x = o; for (const k of segs.slice(0, -1)) x = isObj(x[k]) ? x[k] : (x[k] = {}); x[segs.at(-1)] = v; };
const del = (o, segs) => {
  const path = [o]; for (const k of segs.slice(0, -1)) { const n = path.at(-1)[k]; if (!isObj(n)) return; path.push(n); }
  delete path.at(-1)[segs.at(-1)];
  for (let i = path.length - 1; i > 0 && !Object.keys(path[i]).length; i--) delete path[i - 1][segs[i - 1]];
};
const profile = chat => (L.chat_profiles ||= {})[chat] || {};
const section = (chat, name) => { const own = profile(chat)[name]; return merge(S.config.shared[name] || {}, isObj(own) ? own : own === undefined ? {} : {enabled: own}); };
// A group's aliases are configurable. The WeChat nickname also works for voice calls.
const botNames = chat => [...new Set([...(section(chat, "group").names || []), F.wx.nickname].filter(Boolean))];
const fail = msg => { throw new Error(msg); };

function roleRow(row, own, all) {  // a role after its [models] entry changed
  const seen = new Set(); let use = own?.use ?? row.defaults?.use ?? row.use;
  while (use && !use.includes("/") && !seen.has(use)) { seen.add(use); use = all?.[use]?.use; }
  const pid = (use || "").split("/")[0], p = S.config.models.providers.find(x => x.id === pid);
  if (!p) return {...row, error: `没有这个模型厂商：${pid}`, key_set: false, supported: false};
  const params = {...row.params}; for (const k in own || {}) if (k !== "use") params[k] = own[k];
  return {...row, use, provider: pid, provider_label: p.label, model: `${p.label} · ${use.slice(pid.length + 1)}`, key: p.key, key_set: p.set, params, error: "", test: undefined};
}

function configView() {
  const c = S.config;
  c.shared_local = copy(L); delete c.shared_local.chat_profiles;
  c.shared = merge(c.shared_defaults, c.shared_local);
  c.mtime = now(); c.config_applied = {...c.config_applied, applied_at: now(), local_mtime: c.mtime};
  c.profile_count = Object.keys(L.chat_profiles || {}).length;
  for (const s of c.sources) { const v = get(c.shared, [...s.section.split("."), s.switch]); if (v !== undefined) s.enabled = v; }
  const all = c.shared.models;
  const rows = Object.fromEntries(baseRoles.map(r => [r.id, L.models && (L.models[r.id] || (r.follows && L.models.reply)) ? roleRow(r, all[r.id], all) : r]));
  c.models.roles = c.models.roles.map(r => rows[r.id]);
  for (const g of c.models.groups) g.roles = g.roles.map(r => rows[r.id]);
  for (const p of c.models.providers) p.used_by = c.models.roles.filter(r => r.in_use && r.provider === p.id).map(r => r.label);
  return c;
}

function plugins(chat) {
  const prof = profile(chat), out = {};
  for (const [pid, raw] of Object.entries(prof.plugins || {})) {
    const card = copy(F.pluginCards[pid]); if (!card) continue;
    const own = isObj(raw) ? Object.fromEntries(Object.entries(raw).filter(([k]) => k !== "enabled")) : {};
    const params = {}; for (const k of new Set([...Object.keys(card.params), ...Object.keys(own)])) {
      const base = get(S.config.shared, ["plugins", pid, k]) ?? card.params[k]?.default;
      params[k] = {value: k in own ? own[k] : base, source: k in own ? "chat" : "system", default: base};
    }
    const on = isObj(raw) ? raw.enabled !== false : raw !== false;
    out[pid] = {...card, params, overrides: Object.fromEntries(Object.keys(own).map(k => [k, params[k]])), raw_enabled: on,
                enabled: on && (card.reply_tool || !!prof.proactive), snapshot: F.details[chat]?.plugins0?.[pid]?.snapshot ?? null};
  }
  return out;
}

const CAT = {member: "成员", fact: "事实", ongoing: "进行中", preference: "习惯"};
function preview(d) {
  if (!d.memory_enabled) return "";
  const facts = d.facts.filter(f => f.status === "active").map(f => `- (${CAT[f.category]}) ${f.subject ? `[${f.subject}] ` : ""}${f.content}`);
  const eps = d.episodes.slice(0, 6).reverse().map(e => `- [${e.day}] ${e.title}：${e.summary}`);
  const soon = d.reminders.filter(r => r.status === "pending" && r.trigger_at < now() + 7 * 86400).sort((a, b) => a.trigger_at - b.trigger_at).map(r => `- #${r.id} [${r.trigger_local.slice(5)}] ${r.title}${r.target_who ? `（${r.target_who}）` : ""}`);
  return [[`【本${d.is_group ? "群" : "聊天"}长期记忆】`, facts], ["【近期对话摘要】", eps], ["【未来7天待触发提醒】", soon]].filter(x => x[1].length).map(x => [x[0], ...x[1]].join("\n")).join("\n\n");
}

for (const d of Object.values(S.details)) d.plugins0 = d.plugins;
function detail(chat) {
  const d = S.details[chat] || fail("没有这个会话"), prof = profile(chat), c = S.config;
  const g = section(chat, "group"), role = c.models.roles.find(r => r.id === "reply");
  const order = {member: 1, fact: 0, ongoing: 2, preference: 3};
  d.facts.sort((a, b) => (a.status === "active" ? 0 : 1) - (b.status === "active" ? 0 : 1) || order[a.category] - order[b.category] || b.updated_at - a.updated_at);
  Object.assign(d, {profile: prof, weather_place: prof.location || {}, memory_enabled: !!prof.memory, proactive_enabled: !!prof.proactive, on: S.logs[chat].on,
    timezone: prof.timezone || c.shared.proactive.timezone, quiet_hours: prof.quiet_hours || c.shared.proactive.quiet_hours, bot_names: g.names || [],
    red_packet_enabled: !!(S.logs[chat].on && section(chat, "red_packet").enabled), plugins: plugins(chat),
    reply_role: prof.models?.reply ? roleRow(role, prof.models.reply, {...c.shared.models}) : {...role}});
  d.today = local(now()).slice(0, 10);
  for (const r of d.reminders) Object.assign(r, upcoming(r));
  d.prompt_preview = {guide: d.prompt_preview?.guide || "", tools: d.prompt_preview?.tools || [], context: preview(d)};
  return d;
}

const chatRows = () => [...S.added].map(id => {
  const d = detail(id), ids = Object.keys(d.plugins);
  return {...(meta[id] || {}), chat: id, name: d.name, is_group: d.is_group, on: d.on, memory: d.memory_enabled, proactive: d.proactive_enabled,
    red_packet: d.red_packet_enabled, timezone: d.timezone, quiet_hours: d.quiet_hours, location: d.profile.location || {},
    facts_count: d.facts.filter(f => f.status === "active").length, reminders_count: d.reminders.filter(r => r.status === "pending").length,
    plugins: ids, plugins_count: ids.length, plugins_active: ids.filter(p => d.plugins[p].enabled)};
});

function chatLog(chat) {
  const c = S.logs[chat] || fail("没有这个会话"), g = section(chat, "group");
  return Object.assign(c, {bot_name: botNames(chat)[0], group_auto: !!g.auto, threshold: g.reply_threshold, fact_thresholds: g.fact_thresholds || {}, voice_threshold: g.voice_reply_threshold});
}

// ---- saving settings, as panel/api/config.py does
const synced = () => ({bot_running: true, applied_live: true, reload_error: "", sync_pending: false});
const segsOf = path => path.split(".").map(s => s.trim());
function saveSystem({updates = {}, resets = []}) {
  for (const p of resets || []) del(L, segsOf(p));
  for (const [p, v] of Object.entries(updates || {})) put(L, segsOf(p), v);
  touch();
  return {ok: true, config: configView(), ...synced()};
}
function saveChat({chat, updates, resets, watch_list}) {
  if (watch_list !== undefined && watch_list !== null) {
    for (const k of ["chats", "mention", "listen"]) if (L[k]) L[k] = L[k].filter(x => x !== chat);
    if (watch_list) { (L[watch_list] ||= []).push(chat); addChat(chat); }
    else { S.added.delete(chat); delete (L.chat_profiles || {})[chat]; S.recent = S.recent.filter(r => r.chat !== chat); }
  }
  const prof = (L.chat_profiles ||= {})[chat] ||= {}, flat = S.config.flat_keys;
  const open = s => { if (s.length > 1 && typeof prof[s[0]] === "boolean") prof[s[0]] = {enabled: prof[s[0]]}; if (s[0] === "plugins" && s.length === 3 && !isObj(prof.plugins?.[s[1]])) put(prof, s.slice(0, 2), {enabled: prof.plugins?.[s[1]] !== false}); };
  for (const p of resets || []) { const s = segsOf(p); if (s[0] in flat && s.length === 1) del(prof, flat[s[0]].split(".")); del(prof, s); }
  for (const [p, v] of Object.entries(updates || {})) {
    const s = segsOf(p); open(s);
    if (s[0] === "plugins" && s.length === 2 && typeof v === "boolean" && isObj(prof.plugins?.[s[1]])) prof.plugins[s[1]].enabled = v;
    else if (v === "" && ["members", "places"].includes(s[0])) delete prof[s[0]];
    else put(prof, s, v);
  }
  if (!Object.keys(prof).length) delete L.chat_profiles[chat];
  touch();
  return {ok: true, detail: copy(detail(chat)), config: configView(), ...synced()};
}
function savePlugin({action, chat, plugin, config, enable_proactive, enabled}) {
  if (action === "remove") return saveChat({chat, resets: ["plugins." + plugin]});
  if (action === "toggle") return saveChat({chat, updates: {["plugins." + plugin]: !!enabled}});
  return saveChat({chat, updates: {["plugins." + plugin]: config && Object.keys(config).length ? {...config, enabled: true} : true, ...(enable_proactive ? {proactive: true} : {})}});
}
function addChat(chat) {
  S.added.add(chat);
  if (S.details[chat]) return;
  const row = F.directory.find(x => x.chat === chat), name = row?.name || chat, is_group = chat.endsWith("@chatroom");
  const like = S.details[is_group ? "45678901@chatroom" : "wxid_demo_xiaohe"];
  S.details[chat] = {...copy(like), chat, name, is_group, members: [], facts: [], episodes: [], reminders: [], watch_items: [], proactive_log: [], plugins0: {}};
  S.logs[chat] = {...copy(S.logs[like.chat]), chat, name, is_group, on: false, items: [], periods: [{from: now(), to: null, on: false}]};
}

// ---- memory, reminders
const one = (chat, list, id) => S.details[chat]?.[list].find(x => x.id === +id) || Object.values(S.details).flatMap(d => d[list]).find(x => x.id === +id) || fail("没有这一条");
const drop = (list, id) => { for (const d of Object.values(S.details)) d[list] = d[list].filter(x => x.id !== +id); return {ok: true}; };
function fact({action, chat, id, status, category = "fact", subject = "", content, valid_until}) {
  if (action === "delete") return drop("facts", id);
  const until = valid_until ? epoch(...valid_until.slice(0, 10).split("-").map(Number), 23) : null;
  if (action === "add") {
    if (!content?.trim()) fail("请填写内容");
    const f = {id: ++S.id, chat, category, subject: subject.trim(), content: content.trim(), valid_until: until, status: "active", source_msg_id: null, created_at: now(), updated_at: now(), updated_local: local(now()), valid_until_local: until ? local(until) : ""};
    S.details[chat].facts.push(f); return {ok: true, id: f.id};
  }
  const f = one(chat, "facts", id);
  if (action === "archive") f.status = "archived"; else if (action === "restore") f.status = "active"; else if (content) {
    Object.assign(f, {content, category, subject, status: status || f.status});
    if (valid_until !== undefined) Object.assign(f, {valid_until: until, valid_until_local: until ? local(until) : ""});
  }
  f.updated_at = now(); f.updated_local = local(f.updated_at);
  return {ok: true};
}

const lunarOf = (() => { let f; return t => { f ||= new Intl.DateTimeFormat("en-u-ca-chinese", {month: "numeric", day: "numeric", timeZone: "Asia/Shanghai"}); const p = Object.fromEntries(f.formatToParts(new RealDate(t * 1000)).map(x => [x.type, x.value])); return {month: parseInt(p.month), day: +p.day, leap: /bis/.test(p.month)}; }; })();
const cronField = (s, lo, hi) => new Set(s.split(",").flatMap(part => {
  const [r, by] = part.split("/"), [a, b] = r === "*" ? [lo, hi] : r.split("-").map(Number);
  const end = b ?? (by ? hi : a), step = Number(by ?? 1);
  if (!(a >= lo && a <= end && end <= hi && Number.isInteger(step) && step > 0)) fail("cron 表达式无效");
  const out = [];
  for (let i = a; i <= end; i += step) out.push(i);
  return out;
}));
function nextTrigger(rule, cal, from = now()) {
  if (rule.type === "cron") {
    const f = rule.expr.trim().split(/\s+/); if (f.length !== 5) fail("cron 表达式无效：要有 5 段");
    const [mi, h, d, mo, w] = f.map((x, i) => cronField(x, [0, 0, 1, 1, 0][i], [59, 23, 31, 12, 7][i]));
    const start = new Date(from * 1000), first = epoch(start.getFullYear(), start.getMonth() + 1, start.getDate());
    const hours = [...h].sort((a, b) => a - b), minutes = [...mi].sort((a, b) => a - b);
    for (let day = first; day <= first + 366 * 86400; day += 86400) {
      const x = new Date(day * 1000);
      if (!d.has(x.getDate()) || !mo.has(x.getMonth() + 1) || !(w.has(x.getDay()) || (x.getDay() === 0 && w.has(7)))) continue;
      for (const hour of hours) for (const minute of minutes) {
        const t = day + hour * 3600 + minute * 60;
        if (t > from) return t;
      }
    }
    return null;
  }
  const s = new Date(from * 1000), day0 = epoch(s.getFullYear(), s.getMonth() + 1, s.getDate(), rule.hour, rule.minute), adv = rule.advance_days || [0];
  for (let i = 0; i < 800; i++) {
    const t = day0 + i * 86400; if (t <= from) continue;
    if (rule.type === "daily") return t;
    if (rule.type === "weekly" && (new Date(t * 1000).getDay() + 6) % 7 === rule.weekday) return t;
    if (rule.type === "monthly" && new Date(t * 1000).getDate() === rule.day) return t;
    if (rule.type === "yearly" && adv.some(a => { const e = t + a * 86400, x = new Date(e * 1000), l = cal === "lunar" ? lunarOf(e) : {month: x.getMonth() + 1, day: x.getDate()}; return l.month === rule.month && l.day === rule.day && !l.leap === !rule.is_leap; })) return t;
  }
  return null;
}
function upcoming(r) {  // as wxbot/core/lunar.py upcoming
  if (!r.repeat_rule) return {days: r.trigger_at ? [local(r.trigger_at).slice(0, 10)] : [], time: r.trigger_at ? local(r.trigger_at).slice(11) : "", often: false};
  const rule = {...r.repeat_rule, advance_days: [0]}, days = [], day_times = {}, end = now() + 371 * 86400;
  let time = "", t = now(), last = 0, often = false;
  while ((t = nextTrigger(rule, r.calendar_type, t)) && t <= end) {
    const [day, hhmm] = local(t).split(" ");
    time ||= hhmm;
    if (time !== hhmm) day_times[day] = hhmm;
    days.push(day);
    if (rule.type === "daily") { often = true; break; }
    const midnight = epoch(...day.split("-").map(Number));
    if (last && midnight - last < 7 * 86400) often = true;
    last = midnight;
    if (rule.type === "cron") t = midnight + 86400 - 1;
  }
  return {days, time, often, day_times};
}
function addReminder({chat, kind = "explicit", title, target_who = "", calendar_type = "solar", repeat_type, trigger_local, hour = 8, minute = 0, weekday = 0, month = 1, day = 1, is_leap, advance_days = "0", cron_expr, trigger_at, pre_check, allow_quiet_hours = false}) {
  if (!title?.trim()) fail("请填写提醒内容");
  const t = repeat_type, at = {hour: +hour, minute: +minute};
  const rule = t === "daily" ? {type: t, ...at} : t === "weekly" ? {type: t, weekday: +weekday, ...at} : t === "monthly" ? {type: t, day: +day, ...at}
    : t === "yearly" ? {type: t, month: +month, day: +day, is_leap: !!is_leap, ...at, advance_days: String(advance_days).split(",").map(Number).filter(x => x >= 0).sort((a, b) => b - a)} : t === "cron" ? {type: t, expr: cron_expr || ""} : null;
  const m = /^(\d+)-(\d+)-(\d+)(?:[T ](\d+):(\d+))?/.exec(trigger_local || "");
  const trig = trigger_at || (rule ? nextTrigger(rule, calendar_type) : calendar_type === "lunar" && !m ? nextTrigger({type: "yearly", month: +month, day: +day, is_leap: !!is_leap, ...at}, "lunar") : m && epoch(+m[1], +m[2], +m[3], +(m[4] ?? 8), +(m[5] ?? 0)));
  if (!trig) fail("请填写有效的触发时间或周期规则");
  if (trig < now() - 60) fail("触发时间已经过了（按该群时区），请填一个将来的时间");
  const r = {id: ++S.id, chat, kind, title: title.trim(), target_who, trigger_at: trig, calendar_type, repeat_rule: rule, pre_check: pre_check ?? kind !== "anniversary", allow_quiet_hours, status: "pending", source_msg_id: null, context_note: "", created_at: now(), updated_at: now(), last_fired_at: null, source_key: null, payload: {}, trigger_local: local(trig), last_fired_local: ""};
  S.details[chat].reminders.push(r); S.details[chat].reminders.sort((a, b) => a.trigger_at - b.trigger_at);
  return {ok: true, id: r.id, trigger_at: trig};
}
const gone = new Map();  // deleted, for 撤销
function reminder(b) {
  if (b.action === "add") return addReminder(b);
  if (b.action === "restore") { const r = gone.get(+b.id) || fail("找不回来了，请重新添加"); gone.delete(+b.id); S.details[r.chat].reminders.push(r); return {ok: true}; }
  const r = one(b.chat, "reminders", b.id);
  if (b.action === "delete") { gone.set(r.id, r); return drop("reminders", b.id); }
  if (b.action === "update") {
    const rule = r.repeat_rule, m = /^(\d+)-(\d+)-(\d+)[T ](\d+):(\d+)/.exec(b.trigger_local || ""), [h, mi] = (b.time || "").split(":").map(Number);
    const next = !rule ? null : rule.type === "cron" ? {...rule, expr: b.cron_expr || [mi, h, ...rule.expr.trim().split(/\s+/).slice(2)].join(" ")} : {...rule, hour: h, minute: mi};
    const t = next ? nextTrigger(next, r.calendar_type) : m && epoch(...m.slice(1).map(Number));
    if (!t) fail("请填写有效的触发时间"); if (t < now() - 60) fail("触发时间已经过了（按该群时区），请填一个将来的时间");
    Object.assign(r, {repeat_rule: next, trigger_at: t, trigger_local: local(t)}); return {ok: true, trigger_at: t};
  }
  if ((b.on ?? r.status !== "pending") === (r.status === "pending")) return {ok: true, status: r.status};
  r.status = r.status === "pending" ? "disabled" : "pending";
  return {ok: true, status: r.status};
}
function watch(b) {
  if (b.action === "delete") return drop("watch_items", b.id);
  if (b.action === "toggle") { one(b.chat, "watch_items", b.id).enabled = !!b.enabled; return {ok: true}; }
  const key = (b.item_key || "").trim(); if (!key) fail("请填写关注的内容");
  const list = S.details[b.chat].watch_items, old = list.find(w => w.id === +b.id || (w.watcher === b.watcher && w.item_key === key));
  const row = Object.assign(old || {id: ++S.id, chat: b.chat, watcher: b.watcher, created_at: now()}, {item_key: key, label: b.label || "", params: b.params || {}, enabled: b.enabled !== false});
  if (!old) list.push(row);
  return {ok: true, id: row.id, item_key: key};
}

function rawMessages(chat) {
  return (S.logs[chat]?.items || []).filter(i => i.kind === "msg" && !i.pending).map(i => ({id: i.time, time: i.time, role: i.bot ? "assistant" : "user", text: i.bot ? i.text : `${i.sender}：${i.type === "voice" ? "[语音] " + (i.mandarin || "") : i.text}`, time_local: local(i.time)}));
}
function episodeMessages(q) {
  const e = S.details[q.c].episodes.find(e => e.id === +q.id);
  const rows = rawMessages(q.c).filter(m => e && m.time >= e.period_start && m.time <= e.period_end);
  const offset = Number(q.offset || 0);
  return {messages: rows.slice(offset, offset + 40), more: rows.length > offset + 40};
}
function search(q) {
  const d = S.details[q.c], terms = (q.q || "").toLowerCase().split(/[\s,，。、;；:：?!？！]+/).filter(Boolean), spk = (q.speaker || "").trim(), since = q.days ? now() - q.days * 86400 : 0;
  const hit = (s, t) => t >= since && (!spk || s.includes(spk)) && (!terms.length || terms.some(x => s.toLowerCase().includes(x)));
  const score = s => terms.filter(x => s.toLowerCase().includes(x)).length, text = e => [e.title, e.summary, e.entities].join("\n");
  return {episodes: d.episodes.filter(e => hit(text(e), e.period_end)).sort((a, b) => score(text(b)) - score(text(a)) || b.period_end - a.period_end).slice(0, 15),
    messages: rawMessages(q.c)
      .filter(m => hit(m.text, m.time)).reverse().sort((a, b) => score(b.text) - score(a.text)).slice(0, 15)};
}

// ---- 用量统计: panel/usage_stats.py summarize, over the recorded rows
const TOK = ["input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"], U = F.usageLabels, sum = (a, f) => a.reduce((n, x) => n + f(x), 0);
const group = (rows, f) => { const m = new Map(); for (const r of rows) { const k = f(r); m.has(k) ? m.get(k).push(r) : m.set(k, [r]); } return [...m]; };
const pct = (a, q) => a.length ? a[Math.max(0, Math.ceil(q * a.length) - 1)] : 0;
const totals = rows => { const lat = rows.map(r => r.latency_ms).filter(x => x > 0).sort((a, b) => a - b), t = Object.fromEntries(TOK.map(k => [k, sum(rows, r => r[k])]));
  return {calls: rows.length, errors: sum(rows, r => +!r.ok), ...t, total_tokens: t.input_tokens + t.output_tokens, timed_calls: lat.length, avg_latency_ms: lat.length ? Math.round(sum(lat, x => x) / lat.length) : 0, p50_latency_ms: pct(lat, .5), p95_latency_ms: pct(lat, .95), max_latency_ms: lat.at(-1) || 0}; };
const ranked = a => a.sort((x, y) => y.total_tokens - x.total_tokens || y.calls - x.calls);
function usage(q) {
  const days = +(q.days ?? 14), DAY = 86400, iso = t => local(t).slice(0, 10), today = iso(now()), n0 = epoch(...today.split("-").map(Number));
  const names = S.config.chat_names, name = c => c ? names[c] || c : "全局 / 后台任务", label = f => U.features[f] || [f.split(":")[1], ""];
  const rows = S.usage.filter(r => !days || r.at >= n0 - (days - 1) * DAY).map(r => ({...r, day: iso(r.at), hour: +local(r.at).slice(11, 13), fkey: `${r.kind}:${r.feature}`})).sort((a, b) => a.at - b.at);
  const match = rows.filter(r => (!q.kind || r.kind === q.kind) && (!q.feature || r.fkey === q.feature) && (!q.model || r.model === q.model) && (!q.chat || r.chat === (q.chat === "__global__" ? "" : q.chat)));
  const first = days ? n0 - (days - 1) * DAY : match.length ? epoch(...match[0].day.split("-").map(Number)) : n0, dates = [];
  for (let t = first; t <= n0; t += DAY) dates.push(iso(t));
  const bucket = (rs, key, lab, weekday = "") => ({key, label: lab, weekday, ...totals(rs), by_model: Object.fromEntries(group(rs, r => r.model).map(([k, v]) => [k, totals(v)])), by_feature: Object.fromEntries(group(rs, r => r.fkey).map(([k, v]) => [k, totals(v)])), by_kind: {plugin: totals(rs.filter(r => r.kind === "plugin")), builtin: totals(rs.filter(r => r.kind === "builtin"))}});
  const daily = dates.map(d => { const [y, m, dd] = d.split("-").map(Number); return bucket(match.filter(r => r.day === d), d, `${m}/${dd}`, "周" + "日一二三四五六"[new Date(epoch(y, m, dd) * 1000).getDay()]); });
  const day = dates.includes(q.day) ? q.day : "", hd = day || (days === 1 ? today : "");
  const hourly = hd ? Array.from({length: 24}, (_, h) => bucket(match.filter(r => r.day === hd && r.hour === h), p2(h), p2(h) + ":00")) : [];
  const inn = day ? match.filter(r => r.day === day) : match, nd = day ? 1 : dates.length, s = totals(inn), api = a => U.apis[a] || a, prov = a => U.providers[a] || a;
  return {range: {days, start_day: dates[0], end_day: today, selected_day: day, granularity: hd ? "hour" : "day", today, tz: "Asia/Shanghai"},
    summary: {...s, range_days: nd, avg_calls_per_day: +(s.calls / nd).toFixed(1), avg_tokens_per_day: Math.round(s.total_tokens / nd)},
    by_kind: {plugin: totals(inn.filter(r => r.kind === "plugin")), builtin: totals(inn.filter(r => r.kind === "builtin"))},
    by_model: ranked(group(inn, r => r.model).map(([m, rs]) => ({model: m, provider_label: prov(rs[0].provider), api_labels: [...new Set(rs.map(r => api(r.api)))].sort(), ...totals(rs), features: ranked(group(rs, r => r.fkey).map(([f, fs]) => ({kind: fs[0].kind, label: label(f)[0], ...totals(fs)})))}))),
    by_feature: ranked(group(inn, r => r.fkey).map(([f, rs]) => ({key: f, kind: rs[0].kind, label: label(f)[0], description: label(f)[1], ...totals(rs), models: ranked(group(rs, r => r.model + "\n" + r.action).map(([k, ms]) => ({model: ms[0].model, action_label: U.actions[ms[0].action] || ms[0].action, ...totals(ms)})))}))),
    by_chat: ranked(group(inn, r => r.chat).map(([c, rs]) => ({chat: c, name: name(c), ...totals(rs)}))), daily, hourly,
    recent: inn.slice(-100).reverse().map(r => ({time_local: local(r.at), kind: r.kind, feature_label: label(r.fkey)[0], action_label: U.actions[r.action] || r.action, model: r.model, api_label: api(r.api), chat_name: name(r.chat), ...Object.fromEntries([...TOK, "latency_ms", "ok", "error"].map(k => [k, r[k]]))})),
    options: {models: group(rows, r => r.model).map(([m, rs]) => ({model: m, provider_label: prov(rs[0].provider)})).sort((a, b) => a.model < b.model ? -1 : 1), features: group(rows, r => r.fkey).map(([f, rs]) => ({key: f, kind: rs[0].kind, label: label(f)[0]})), chats: group(rows, r => r.chat).map(([c]) => ({chat: c, name: name(c)}))}};
}

function setSwitch(chat, on, by = "") {
  const c = S.logs[chat], t = now();
  if (c.on !== on) { c.periods.at(-1).to = t; c.periods.push({from: t, to: null, on}); }
  c.on = on; c.items.push({kind: "switch", time: t, on, by});
  const r = S.recent.find(x => x.chat === chat); if (r) { r.on = on; r.switched_at = t; }
  touch(); window.DEMO.onswitch?.(chat, on);
  return {ok: true, chat, on};
}
function sticker({action, md5, ...upd}) {
  if (action === "delete") { S.stickers = S.stickers.filter(s => s.md5 !== md5); return {ok: true}; }
  const s = S.stickers.find(x => x.md5 === md5) || fail("没有这个表情包");
  for (const k of ["summary", "tags", "sendable"]) if (k in upd) s[k] = upd[k];
  return {ok: true, sticker: s};
}

const no = what => () => fail(`这是网页上的演示，${what}`);
const GET = {
  "/api/chats": () => ({chats: S.recent.filter(r => S.added.has(r.chat)).sort((a, b) => b.last_time - a.last_time)}),
  "/api/chat": q => chatLog(q.c), "/api/chat/stamp": () => ({stamp: String(S.rev)}),
  "/api/agent/chats": () => ({chats: chatRows()}), "/api/agent/chat": q => detail(q.c), "/api/agent/config": configView,
  "/api/agent/directory": () => ({chats: F.directory.map(r => ({...r, watched: S.added.has(r.chat)})), error: null}),
  "/api/agent/episode/messages": episodeMessages,
  "/api/agent/episodes": q => ({episodes: S.details[q.c].episodes.filter(e => e.day === q.day).reverse()}),
  "/api/agent/search": search, "/api/agent/usage": usage, "/api/agent/stickers": () => ({stickers: S.stickers}),
  "/api/agent/skill": q => ({skill: S.skills[q.name] || fail("没有这个技能")}), "/api/agent/skill/file": q => ({text: F.skillFiles[q.name]?.[q.path] ?? fail("没有这个文件")}),
  "/api/agent/wechat/status": () => F.wx,
};
const POST = {
  "/api/agent/config/system": saveSystem, "/api/agent/config/chat": saveChat, "/api/agent/config/chat/plugin": savePlugin,
  "/api/agent/chat_switch": b => setSwitch(b.chat, !!b.on), "/api/agent/fact": fact, "/api/agent/episode": b => drop("episodes", b.id),
  "/api/agent/reminder": reminder, "/api/agent/watch": watch, "/api/agent/sticker": sticker,
  "/api/agent/extract": () => ({ok: true, result: {facts: 0, episodes: 0}}),
  "/api/agent/secret": no("不保存密钥，请别在这里粘贴真实的 Key"), "/api/agent/model/test": no("不会调用模型"), "/api/agent/plugin/test": no("不会联网试运行"),
  "/api/agent/source/check": no("不会联网检查"), "/api/agent/source/logout": no("没有真的登录站点"), "/api/agent/source/qr/start": no("没有真的二维码"),
  "/api/agent/wechat/qr/start": no("没有真的二维码"), "/api/agent/wechat/logout": no("没有真的登录微信"), "/api/agent/skill": no("不能改技能"), "/api/agent/skill/test": no("不会调用模型"),
};
const realFetch = window.fetch.bind(window);
window.fetch = async (url, opt = {}) => {
  if (!String(url).startsWith("/api/")) return realFetch(url, opt);
  const [path, qs] = String(url).split("?"), body = opt.body ? JSON.parse(opt.body) : null;
  await new Promise(r => setTimeout(r, opt.method === "POST" ? 120 : 15));
  let out, status = 200;
  try {
    const fn = (opt.method === "POST" ? POST : GET)[path];
    out = fn ? fn(body || Object.fromEntries(new URLSearchParams(qs))) : path.endsWith("/cancel") ? {ok: true} : fail("演示里没有这一步");
    if (body?.updates?.["group.names"] || body?.resets?.includes("group.names")) window.DEMO.onnames?.();
  } catch (e) { out = {error: e.message}; status = 400; }
  return new Response(JSON.stringify(out), {status, headers: {"Content-Type": "application/json"}});
};

const touch = () => { S.rev++; };
window.DEMO = {S, botNames, now, local, epoch, lunarOf, touch, section, profile, detail, fact, addReminder, setSwitch, chatLog, skip: secs => { shift += secs * 1000; }};
}
