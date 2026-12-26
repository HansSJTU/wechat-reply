// 提醒与纪念日: what comes in the next 7 days, then what repeats, birthdays and what is further off, in one column;
// where the page is wide enough, a calendar on its left. Every day is one of the chat's timezone (d.today, r.days from
// wxbot/core/lunar.py upcoming), never of the browser's clock.

// a cron rule in words when it is one time on some days of the week or the month, as most are; else as it is
function cronText(expr) {
  const m = /^(\d{1,2}) (\d{1,2}) (\*|[\d,]+) \* (\*|[0-7](?:[,-][0-7])*)$/.exec(expr.trim());
  if (!m || m[1] > 59 || m[2] > 23 || (m[3] !== "*" && m[4] !== "*")) return `cron ${expr}`;
  const at = `${_pad(m[2])}:${_pad(m[1])}`;
  if (m[3] !== "*") return `每月 ${m[3].replaceAll(",", "、")} 日 ${at}`;
  if (m[4] === "*") return `每天 ${at}`;
  const days = m[4].split(",").flatMap(part => {
    const [a, b = a] = part.split("-").map(Number);
    return Array.from({ length: Math.max(0, b - a + 1) }, (_, i) => (a + i) % 7 || 7);  // 0 and 7 are both 周日
  });
  return `${fmtWeekdays([...new Set(days)])} ${at}`;
}

function fmtRepeatRule(rule, cal) {
  if (!rule) return `${cal} · 一次性`;
  if (rule.type === "cron") return cronText(rule.expr);
  const hh = String(rule.hour ?? 8).padStart(2, "0");
  const mm = String(rule.minute ?? 0).padStart(2, "0");
  const t = `${hh}:${mm}`;
  if (rule.type === "daily") return `${cal} · 每天 ${t}`;
  if (rule.type === "weekly") {
    const wds = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
    return `${cal} · 每${wds[((Number(rule.weekday) || 0) % 7 + 7) % 7]} ${t}`;
  }
  if (rule.type === "monthly") return `${cal} · 每月 ${rule.day} 日 ${t}`;
  if (rule.type === "yearly") {
    const base = `${cal} · 每年 ${rule.is_leap ? "闰" : ""}${rule.month}月${rule.day}日 ${t}`;
    const adv = Array.isArray(rule.advance_days) ? rule.advance_days.map(Number).filter(n => Number.isFinite(n) && n >= 0) : [];
    return adv.some(d => d > 0) ? `${base}（${adv.map(d => d === 0 ? "当天" : `提前${d}天`).join("、")}）` : base;
  }
  return `${cal} · ${JSON.stringify(rule)}`;
}

// ---- days: "YYYY-MM-DD", as the server sends them
const remDate = s => new Date(`${s}T00:00:00Z`);
const remIso = d => d.toISOString().slice(0, 10);
const remPlus = (s, n) => remIso(new Date(remDate(s).getTime() + n * 864e5));
const remLeft = (s, today) => Math.round((remDate(s) - remDate(today)) / 864e5);
const remWd = s => "周" + "日一二三四五六"[remDate(s).getUTCDay()];
const remMd = s => `${+s.slice(5, 7)}月${+s.slice(8)}日`;
function remRel(s, today) {
  const n = remLeft(s, today);
  return ["今天", "明天", "后天"][n] || (n > 0 && n < 7 ? remWd(s) : `${+s.slice(5, 7)}月`);
}
const LUNAR_MONTHS = ["正", "二", "三", "四", "五", "六", "七", "八", "九", "十", "冬", "腊"];
const lunarDay = n => n === 10 ? "初十" : n === 20 ? "二十" : n === 30 ? "三十" : "初十廿"[Math.floor(n / 10)] + "一二三四五六七八九"[n % 10 - 1];

// ---- the page's own state: another chat starts it over
const rem = { chat: null, open: "", edit: false, sel: "", month: "", ended: false };

// what a row is, by the colors of the calendar's dots
const REM_KINDS = { once: "单次提醒", rep: "固定重复", bd: "生日和纪念日", bot: "插件安排" };
const remKind = r => r.source_key ? "bot" : !r.repeat_rule ? "once" : r.kind === "anniversary" && r.repeat_rule.type === "yearly" ? "bd" : "rep";
const remOn = r => r.status === "pending";
// still to come: on, or it can be turned on again. A one-off whose time has passed can't be (panel/api/reminders.py)
const remLive = r => remOn(r) || (r.status === "disabled" && (Boolean(r.repeat_rule) || (r.trigger_at || 0) > Date.now() / 1000));
const remOrder = (a, b) => ((a.days[0] || "9") + a.time).localeCompare((b.days[0] || "9") + b.time);
const remSort = list => [...list].sort(remOrder);
const remTime = r => r.time || r.trigger_local?.slice(11, 16) || "";
const remFind = id => state.detail?.reminders?.find(r => r.id === id);

// one person's 农历生日 and 公历生日 are one row
const remName = r => r.title.replace(/\s*(农历|阴历|旧历|公历|阳历|新历)\s*/g, " ").replace(/([^\x00-\x7f]) (?=[^\x00-\x7f])/g, "$1").trim() || r.title;
function remPeople(list) {
  const by = new Map();
  for (const r of remSort(list)) {
    const k = `${remName(r)}|${r.target_who || ""}`;
    by.set(k, [...(by.get(k) || []), r]);
  }
  return [...by.values()].sort((a, b) => remOrder(remNext(a), remNext(b)));
}
const remNext = rows => rows.find(remOn) || rows[0];  // groups are already in date order

// ---- words
const remDay = r => {  // a birthday's own date
  const { month, day, is_leap } = r.repeat_rule;
  return r.calendar_type === "lunar" ? `农历${is_leap ? "闰" : ""}${LUNAR_MONTHS[month - 1]}月${lunarDay(day)}` : `${month}月${day}日`;
};
const remBirthday = rows => rows.length === 1 ? (rows[0].calendar_type === "lunar" ? "" : "公历") + remDay(rows[0])
  : [...rows].sort((a, b) => (b.calendar_type === "lunar") - (a.calendar_type === "lunar")).map(remDay).join(" · ");
const remCronAt = expr => /^(\d{1,2}) (\d{1,2}) /.exec(expr.trim());  // one time of day: 改时间 changes just that
// a repeating one: what stands in the day's place [big, small], and the rule in words where that is not all of it
function remRule(r) {
  const x = r.repeat_rule, lunar = r.calendar_type === "lunar";
  if (x.type === "daily") return { at: ["每天", ""], text: "每天" };
  if (x.type === "weekly") { const wd = WD_NAMES[((Number(x.weekday) || 0) % 7 + 7) % 7 + 1]; return { at: [wd, "每周"], text: `每${wd}` }; }
  if (x.type === "monthly") return lunar ? { at: [lunarDay(x.day), "农历每月"], text: `农历每月${lunarDay(x.day)}` } : { at: [x.day, "每月"], text: `每月 ${x.day} 日` };
  if (x.type === "yearly") return { at: r.days[0] ? [+r.days[0].slice(8), `${+r.days[0].slice(5, 7)}月`] : ["每年", ""], text: `每年${remDay(r)}` };
  const text = cronText(x.expr), day = text.replace(/ \d\d:\d\d$/, "");
  if (day === "每天") return { at: ["每天", ""], text: day };
  if (day === "周一至周五") return { at: ["工作日", ""], text: day };
  if (WD_NAMES.includes(day)) return { at: [day, "每周"], text: `每${day}` };
  if (/^每月 \d+ 日$/.test(day)) return { at: [parseInt(day.slice(3), 10), "每月"], text: day };
  return { at: [text.startsWith("cron") ? "定时" : day.startsWith("每月") ? "每月" : "每周", ""], text: day, long: true };
}
const REM_PLUGINS = { weather: "天气", watch: "盯消息", market: "股市异动" };
function remAbout(r) {
  const k = remKind(r);
  if (k === "bot") return `${REM_PLUGINS[r.kind] || r.kind}插件安排`;
  if (k === "bd") return remBirthday([r]);
  return [k === "rep" ? remRule(r).text : r.kind === "implicit" ? "从聊天里记下" : r.target_who ? "" : r.kind === "anniversary" ? "纪念日" : "定时提醒",
    r.target_who && `提醒${r.target_who}`, r.payload?.look_up && "到点先查"].filter(Boolean).join(" · ");
}

// ---- rows: the day, what it is, its time, its switch. The rest (改时间, 删除) opens under it
function remRow(key, rows, [big, small], sub, more = "") {
  const r = remNext(rows), ids = rows.map(x => x.id), on = rows.some(remOn), live = rows.some(remLive), open = rem.open === key;
  const name = rows.length > 1 || remKind(r) === "bd" ? remName(r) : r.title;
  const expandable = !r.source_key || live || more;
  const details = open && (more + remActs(rows, live));
  const status = !on ? pushStateHtml(r.status) : rows.every(remOn) ? "" : stateHtml("idle", "部分启用");
  return `<div class="rem-it${live && !on ? " off" : ""}">
    <div class="rem-row">
      <button type="button" class="rem-hit" data-k="${key}" ${expandable ? `aria-expanded="${open}" onclick="remOpen('${key}')"` : "disabled"} title="${ids.map(id => `#${id}`).join(" ")}">
        <span class="rem-day"><b${/\d/.test(big) ? "" : ' class="w"'}>${esc(big)}</b><i>${esc(small)}</i></span>
        <span class="rem-tx"><b>${esc(name)}</b><span class="rem-meta">${sub ? `<span>${on ? dotHtml(remKind(r)) : ""}${esc(sub)}</span>` : ""}${live ? status : ""}</span></span>
        <span class="rem-tail"><span class="rem-at">${esc(remTime(r))}</span>${live ? "" : status}</span>${CHEV_SVG}
      </button>
      ${live ? switchHtml(on, `data-k="sw-${key}" onchange="remSwitch([${ids}], this)"`, { title: `启用「${name}」` }) : ""}
    </div>
    ${details ? `<div class="rem-more">${details}</div>` : ""}
  </div>`;
}

function remActs(rows, live) {
  const r = remNext(rows), ids = rows.map(x => x.id);
  if (r.source_key) return live ? '<p class="muted">插件自己排的，不想听就关掉。</p>' : "";
  const del = rowBtn("删除", `remDelete([${ids}])`, "danger");
  if (!live) return `<div class="form">${del}</div>`;
  if (!rem.edit) return `<div class="form">${rowBtn("改时间", "remEdit(true)")}${del}</div>`;
  const cron = r.repeat_rule?.type === "cron" && !remCronAt(r.repeat_rule.expr);
  return `<div class="form rem-edit">
    <input id="remWhen" aria-label="新时间" ${cron ? `value="${esc(r.repeat_rule.expr)}" title="分 时 日 月 周"`
      : r.repeat_rule ? `type="time" value="${esc(remTime(r))}"` : `type="datetime-local" value="${esc((r.trigger_local || "").replace(" ", "T"))}"`}>
    ${rowBtn("取消", "remEdit(false)")}
    <button type="button" class="ios-btn pri" onclick="remSave([${ids}])">保存</button></div>`;
}

const remPs = list => list.filter(Boolean).map(x => `<p>${esc(x)}</p>`).join("");
const remNotes = r => remPs([r.repeat_rule && fmtRepeatRule(r.repeat_rule, r.calendar_type === "lunar" ? "农历" : "公历"), r.context_note,
  r.allow_quiet_hours && !r.source_key && "免打扰时段也发"]);
// a row under the day it comes next
function remDayRow(d, sec, r, day = r.days[0]) {
  // A finished rule's calendar dates can point at its next theoretical occurrence.
  const scheduled = sec === "e" && /^\d{4}-\d\d-\d\d[ T]\d\d:\d\d/.test(r.trigger_local) && r.trigger_local;
  if (scheduled) {
    day = scheduled.slice(0, 10);
    r = { ...r, time: scheduled.slice(11, 16) };
  }
  return remRow(sec + r.id, [r], day ? [+day.slice(8), remRel(day, d.today)] : ["—", ""], remAbout(r),
    remPs([scheduled && `原定时间 ${scheduled}`]) + remNotes(r));
}
function remRepRow(d, r) {
  const { at, text, long } = remRule(r), next = r.days[0], n = next && remLeft(next, d.today);
  const when = next ? `下次${n < 3 ? remRel(next, d.today) : ` ${remMd(next)}`}` : r.trigger_local && `下次 ${r.trigger_local.slice(0, 10)}`;
  return remRow(`r${r.id}`, [r], at, [long && text, remOn(r) && when, r.target_who && `提醒${r.target_who}`,
    r.payload?.look_up && "到点先查"].filter(Boolean).join(" · "), remNotes(r));
}
function remBdRow(d, rows) {
  const next = remNext(rows), day = next.days[0];
  const both = rows.length > 1 ? `<div class="rem-dates">${rows.map(r => `<div><span>${esc(r.calendar_type === "lunar" ? remDay(r) : `公历${remDay(r)}`)}
    <small class="muted">${remOn(r) ? (r.days[0] ? `下次 ${remMd(r.days[0])}` : "") : "已停用"} ${esc(remTime(r))}</small></span>
    ${switchHtml(remOn(r), `data-k="one-${r.id}" onchange="remSwitch([${r.id}], this)"`, { title: `启用「${r.title}」` })}</div>`).join("")}</div>` : "";
  const n = day ? remLeft(day, d.today) : 0, notes = both ? remPs(rows.map(r => r.context_note)) : remNotes(next);
  return remRow(`b${rows[0].id}`, rows, day ? [+day.slice(8), `${+day.slice(5, 7)}月`] : ["—", ""], remBirthday(rows),
    remPs([remOn(next) && n > 0 && `还有 ${n} 天`]) + notes + both);
}

const remSec = (title, rows, note = "") => rows.length ? `<section class="rem-sec">
  <h3>${esc(title)}${note ? `<span class="muted">${esc(note)}</span>` : ""}</h3><div class="card">${rows.join("")}</div></section>` : "";

function remList(d) {
  const live = d.reminders.filter(remLive), of = k => live.filter(r => remKind(r) === k);
  // one that comes most days stays with the repeating ones: it would be in the way here every day
  const soon = r => r.days[0] >= d.today && !r.often && remLeft(r.days[0], d.today) < 7;
  const people = remPeople(of("bd")), once = [...of("once"), ...of("bot")];
  const ended = d.reminders.filter(r => !remLive(r)).sort((a, b) => (b.trigger_at || 0) - (a.trigger_at || 0));
  const empty = `<div class="card rem-empty">
    <span class="rem-bell">${UI_ICONS.proactive}</span>
    <strong>${ended.length ? "暂无待发送的提醒" : "还没有提醒"}</strong>
    <span class="muted">试试在聊天里说「明早 8 点提醒我带伞」</span>
  </div>`;
  const dated = once.filter(r => r.days[0]);
  return (live.length ? "" : empty)
    + remSec("已过提醒时间", remSort(dated.filter(r => r.days[0] < d.today)).map(r => remDayRow(d, "p", r)))
    + remSec("接下来 7 天", remSort(live.filter(soon)).map(r => remDayRow(d, "s", r)), `${remMd(d.today)} – ${remMd(remPlus(d.today, 6))}`)
    + remSec("固定重复", remSort(of("rep")).map(r => remRepRow(d, r)))
    + remSec("生日和纪念日", people.map(p => remBdRow(d, p)))
    + remSec("7 天之外", remSort(dated.filter(r => remLeft(r.days[0], d.today) >= 7)).map(r => remDayRow(d, "f", r)))
    + remSec("时间未定", once.filter(r => !r.days[0]).map(r => remDayRow(d, "u", r)))
    + (ended.length ? `<div class="card rem-ended"><button type="button" class="rem-fold" data-k="ended" aria-expanded="${rem.ended}" onclick="remEnded()">
        <span>已结束 ${ended.length} 条</span><span>${rem.ended ? "收起" : "展开"}</span></button>
        ${rem.ended ? ended.map(r => remDayRow(d, "e", r)).join("") : ""}</div>` : "");
}

// ---- the calendar: a dot per kind on every day something comes; a day opens alone in the column at its right
function remOnDay(d, day) {
  return d.reminders.filter(r => remLive(r) && (r.repeat_rule?.type === "daily" ? day >= r.days[0] : r.days.includes(day)))
    .map(r => ({ ...r, time: r.day_times?.[day] || r.time }))
    .sort((a, b) => a.time.localeCompare(b.time));
}
function remCalendar(d) {
  const marks = day => Object.keys(REM_KINDS).filter(k => d.reminders.some(r =>
    remOn(r) && !r.often && remKind(r) === k && r.days.includes(day)));
  return monthCalendar(d, rem, "rem", marks, REM_KINDS);
}

// The two calendars share their grid, keyboard targets and reset control. Logs look back, reminders ahead.
function monthCalendar(d, page, prefix, marks, legend, history = false) {
  const [y, m] = page.month.split("-").map(Number), first = `${page.month}-01`;
  const lead = (remDate(first).getUTCDay() + 6) % 7, n = new Date(Date.UTC(y, m, 0)).getUTCDate();
  const days = Array.from({ length: n }, (_, i) => {
    const day = remPlus(first, i), disabled = history ? day > d.today : day < d.today;
    const kinds = disabled ? [] : marks(day);
    return `<button type="button" data-k="d${day}" ${day === d.today ? 'aria-current="date"' : ""} ${disabled ? "disabled" : ""} aria-pressed="${page.sel === day}"
      aria-label="${esc([remMd(day), ...kinds.map(k => legend[k])].join("，"))}" onclick="${prefix}Pick('${day}')"><span class="rem-num">${i + 1}</span><span class="rem-dots">${kinds.map(k => dotHtml(k)).join("")}</span></button>`;
  });
  const nav = (step, label, icon, off) => `<button type="button" data-k="m${step}" aria-label="${label}" title="${label}" ${off ? "disabled" : ""} onclick="${prefix}Month(${step})">${icon}</button>`;
  const current = d.today.slice(0, 7);
  return `<div class="card rem-cal">
    <div class="rem-cal-hd">
      ${nav(-1, "上个月", BACK_SVG, history ? page.month <= page.first : page.month <= current)}
      <div class="rem-month"><b>${y} 年 ${m} 月</b>${page.month === current ? "" : rowBtn("回到本月", prefix + "ThisMonth()", "sm tint")}</div>
      ${nav(1, "下个月", CHEV_SVG, history ? page.month >= current : page.month >= remPlus(d.today, 340).slice(0, 7))}
    </div>
    <div class="rem-grid">${[..."一二三四五六日"].map(x => `<em>${x}</em>`).join("")}${"<i></i>".repeat(lead)}${days.join("")}</div>
    <div class="rem-key">${Object.entries(legend).map(([k, text]) => `<span>${dotHtml(k)}${text}</span>`).join("")}</div>
  </div>`;
}
function remDayView(d) {
  const rows = remOnDay(d, rem.sel);
  return `<section class="rem-sec"><h3>${remMd(rem.sel)} ${remWd(rem.sel)}<button type="button" class="ios-btn sm" data-k="all" onclick="remPick('')">看全部</button></h3>
    <div class="card">${rows.length ? rows.map(r => remDayRow(d, "d", r, rem.sel)).join("")
      : `<div class="bar"><span class="muted">这天没有提醒</span>${rowBtn("在这天新建", `newReminder('${rem.sel}')`)}</div>`}</div></section>`;
}

function viewReminders(d) {
  if (rem.chat !== d.chat) Object.assign(rem, { chat: d.chat, open: "", edit: false, sel: "", month: "", ended: false });
  if (rem.month < d.today.slice(0, 7)) rem.month = d.today.slice(0, 7);
  if (rem.sel < d.today) rem.sel = "";
  return `<div class="bar rem-bar"><span class="muted">按会话时区 ${esc(d.timezone)}</span>
      <button type="button" class="ios-btn pri" data-k="new" onclick="newReminder(rem.sel)">新建</button></div>
    <div class="rem-page">${remCalendar(d)}<div class="rem-list">${rem.sel ? remDayView(d) : remList(d)}</div></div>`;
}

// ---- what the page's buttons do
function redrawList() {  // the caret stays on the button that was pressed
  const k = document.activeElement?.dataset?.k;
  renderTab();
  if (k) document.querySelector(`#body [data-k="${k}"]`)?.focus({ preventScroll: true });
}
function remOpen(key) { rem.open = rem.open === key ? "" : key; rem.edit = false; redrawList(); }
function remEdit(on) { rem.edit = on; redrawList(); if (on) $("#remWhen")?.focus(); }
function remEnded() { rem.ended = !rem.ended; redrawList(); }
function remPick(day) {
  Object.assign(rem, { sel: rem.sel === day ? "" : day, open: "", edit: false });
  redrawList();
  $("#body").scrollTop = 0;
}
function remMonth(step) {
  const [y, m] = rem.month.split("-").map(Number);
  Object.assign(rem, { month: remIso(new Date(Date.UTC(y, m - 1 + step, 1))).slice(0, 7), sel: "" });
  redrawList();
}
function remThisMonth() {
  rem.month = state.detail.today.slice(0, 7);
  remPick("");
  $('.rem-grid [aria-current="date"]')?.focus({ preventScroll: true });
}

// a row may stand for two reminders (农历 and 公历): each is asked in turn, and the page shows what came of it
async function remCall(ids, body) {
  const chat = state.detail.chat;
  try { for (const id of ids) await api("/api/agent/reminder", { ...body, id, chat }); }
  finally { await refresh(); }
}
const remSwitch = (ids, input) => flip(input, async on => {
  await remCall(ids, { action: "toggle", on });
  toast(on ? "已启用提醒" : "已停用提醒");
});
async function remSave(ids) {
  const v = $("#remWhen").value.trim(), rule = remFind(ids[0])?.repeat_rule;
  if (!v) return missing("#remWhen", "请填写时间");
  const what = !rule ? { trigger_local: v } : rule.type === "cron" && !remCronAt(rule.expr) ? { cron_expr: v } : { time: v };
  try {
    rem.edit = false;
    await remCall(ids, { action: "update", ...what });
    toast("时间改好了");
  } catch (e) { rem.edit = true; redrawList(); toast("没改成：" + e.message, { ms: 4000 }); }
}
// it is gone at once, and 撤销 brings it back: nothing to answer first
async function remDelete(ids) {
  const r = remFind(ids[0]), name = !r ? "" : ids.length > 1 ? remName(r) : r.title;
  rem.open = "";
  try { await remCall(ids, { action: "delete" }); }
  catch (e) { return toast("删除失败：" + e.message); }
  toast(`已删除${name ? `「${name}」` : ""}`, { ms: 8000, act: ["撤销", async () => {
    try { await remCall(ids, { action: "restore" }); toast("已恢复"); }
    catch (e) { toast("恢复失败：" + e.message, { ms: 4000 }); }
  }] });
}

// ---- 新建
const REM_REPEATS = [["none", "不重复"], ["daily", "每天"], ["weekly", "每周"], ["monthly", "每月"], ["yearly", "每年"], ["birthday", "生日 / 纪念日"]];
function newReminder(day = "") {
  const today = state.detail.today, start = day || remPlus(today, 1);
  const opts = (list, on) => list.map(([v, t]) => `<option value="${v}"${v === on ? " selected" : ""}>${t}</option>`).join("");
  uiForm({
    title: "新建提醒", okText: "添加", submit: addReminder, ready: syncRemForm,
    html: `<div class="rem-form" oninput="syncRemForm()">
      <input id="rTitle" class="ios-field" aria-label="事项" placeholder="要提醒什么，如：带身份证复查">
      <div class="bar rem-mode"><span id="rModeLabel">重复</span><button type="button" id="rMode" aria-controls="rModes rCron" onclick="remAdvanced()">高级重复</button></div>
      <div id="rModes" class="rem-picks" role="radiogroup" aria-label="重复">${REM_REPEATS.map(([v, t], i) => `<label><input type="radio" name="rRep" value="${v}"${i ? "" : " checked"}><span>${t}</span></label>`).join("")}</div>
      <div class="rem-picks" id="rQuick">${[0, 1, 2].map(i => `<button type="button" data-day="${remPlus(today, i)}" onclick="remQuick(this.dataset.day)">${["今天", "明天", "后天"][i]}</button>`).join("")}</div>
      <div class="rem-line">
        <input id="rDate" class="ios-field" type="date" aria-label="日期" value="${start}">
        <select id="rMonth" class="ios-field" aria-label="农历月份">${opts(LUNAR_MONTHS.map((t, i) => [i + 1, `${t}月`]))}</select>
        <select id="rDay" class="ios-field" aria-label="农历日子">${opts(Array.from({ length: 30 }, (_, i) => [i + 1, lunarDay(i + 1)]))}</select>
        <input id="rTime" class="ios-field" type="time" aria-label="时间" value="08:00">
        <input id="rCron" class="ios-field" aria-label="cron 表达式" placeholder="分 时 日 月 周，如 0 8 * * 1-5" title="当地时间；周 0/7=周日 1=周一；支持 * , - /，以及 @daily @weekly 等">
      </div>
      <div class="rem-checks">
        <label id="rLunarWrap"><input id="rLunar" type="checkbox"> 按农历</label>
        <label id="rLeapWrap"><input id="rLeap" type="checkbox"> 闰月</label>
      </div>
      <select id="rAdv" class="ios-field" aria-label="提前几天说">${opts([["0", "只在当天说"], ["1,0", "提前 1 天和当天说"], ["3,1,0", "提前 3 天、1 天和当天说"], ["7,1,0", "提前 7 天、1 天和当天说"], ["30,7,1,0", "提前 30 天、7 天、1 天和当天说"]], "1,0")}</select>
      <p class="muted" id="rSays" aria-live="polite"></p>
      <details class="def"><summary>更多：提醒谁、免打扰、先查再说</summary>
        <input id="rWho" class="ios-field" aria-label="提醒谁" placeholder="提醒谁（可不填）">
        <div class="rem-checks">
          <label><input id="rQuiet" type="checkbox"> 免打扰时段也发</label>
          <label id="rLookWrap" title="到点先上网搜索事项里写的内容，把结果发出来；每次触发都要搜一次"><input id="rLook" type="checkbox"> 到点先查</label>
        </div></details>
    </div>`,
  });
}
function remQuick(day) { $("#rDate").value = day; syncRemForm(); }
function remAdvanced() {
  const advanced = !$("#rModes").hidden;
  $("#rModes").hidden = advanced;
  $("#rModeLabel").textContent = advanced ? "高级重复 · Cron" : "重复";
  $("#rMode").textContent = advanced ? "常规重复" : "高级重复";
  syncRemForm();
  if (advanced) $("#rCron").focus();
}
const remRep = () => $("#rModes")?.hidden ? "cron" : document.querySelector('input[name="rRep"]:checked')?.value || "none";
const remYearly = rep => rep === "yearly" || rep === "birthday";
const remLunar = rep => ["none", "monthly", "yearly", "birthday"].includes(rep) && $("#rLunar").checked;

function syncRemForm() {
  const rep = remRep(), lunar = remLunar(rep), dated = !["daily", "cron"].includes(rep), date = $("#rDate").value;
  const show = (sel, on) => { $(sel).hidden = !on; };
  show("#rDate", dated && !lunar);
  show("#rQuick", rep === "none" && !lunar);
  show("#rMonth", lunar && rep !== "monthly");
  show("#rDay", lunar);
  show("#rTime", rep !== "cron");
  show("#rCron", rep === "cron");
  show("#rLunarWrap", ["none", "monthly", "yearly", "birthday"].includes(rep));
  show("#rLeapWrap", lunar && rep !== "monthly");
  show("#rAdv", remYearly(rep));
  show("#rLookWrap", rep !== "birthday");
  for (const b of document.querySelectorAll("#rQuick button")) b.setAttribute("aria-pressed", String(b.dataset.day === date));
  // what will be saved, in words: a date also gives the weekday or the day of the month
  const lunarText = `${$("#rLeap").checked ? "闰" : ""}${LUNAR_MONTHS[$("#rMonth").value - 1]}月${lunarDay(+$("#rDay").value)}`;
  const on = lunar ? (rep === "monthly" ? lunarDay(+$("#rDay").value) : lunarText) : date && (rep === "monthly" ? ` ${+date.slice(8)} 日` : remMd(date));
  const when = { none: lunar ? `下一个农历${on}` : date && `${on} ${remWd(date)}`, daily: "每天", weekly: date && `每${remWd(date)}`,
                 monthly: on && `${lunar ? "农历" : ""}每月${on}` }[rep] ?? (on && `每年${lunar ? "农历" : ""}${on}`);
  const expr = $("#rCron").value.trim();
  $("#rSays").textContent = rep === "cron" ? (expr ? cronText(expr) : "例：0 8 * * 1-5 表示周一至周五 08:00")
    : when ? `${when} ${$("#rTime").value}` : "";
}

// true once it is saved: the form closes then, and stays as it is on anything missing or refused
async function addReminder() {
  const rep = remRep(), lunar = remLunar(rep), date = $("#rDate").value;
  if (!$("#rTitle").value.trim()) return missing("#rTitle", "请填写提醒的事项");
  if (rep === "cron" && !$("#rCron").value.trim()) return missing("#rCron", "请填写 cron 表达式");
  if (!["daily", "cron"].includes(rep) && !lunar && !date) return missing("#rDate", "请选好日期");
  if (rep !== "cron" && !$("#rTime").value) return missing("#rTime", "请选好时间");
  const [hour, minute] = ($("#rTime").value || "08:00").split(":").map(Number);
  try {
    await api("/api/agent/reminder", {
      action: "add", chat: state.detail.chat, kind: rep === "birthday" ? "anniversary" : "explicit", calendar_type: lunar ? "lunar" : "solar",
      repeat_type: rep === "birthday" ? "yearly" : rep, title: $("#rTitle").value, target_who: $("#rWho").value,
      trigger_local: rep === "none" && !lunar ? `${date} ${$("#rTime").value}` : "",
      month: lunar ? +$("#rMonth").value : +date.slice(5, 7) || 1, day: lunar ? +$("#rDay").value : +date.slice(8) || 1, is_leap: lunar && $("#rLeap").checked,
      weekday: date ? (remDate(date).getUTCDay() + 6) % 7 : 0, hour, minute, advance_days: $("#rAdv").value, cron_expr: $("#rCron").value,
      allow_quiet_hours: $("#rQuiet").checked, look_up: rep !== "birthday" && $("#rLook").checked,
    });
  } catch (e) { toast("添加失败：" + e.message, { ms: 4000 }); return false; }
  rem.sel = "";
  toast("已添加提醒");
  await refresh();
  return true;
}
