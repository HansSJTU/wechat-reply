// A chat's header and its 核心记忆 / 情景日志 / 提醒与纪念日 / 插件 / 推送日志 tabs.
async function selectChat(chat, layer = "menu") {
  const switched = state.view !== "chat" || state.shown !== chat;
  if (switched && !(await confirmLeaveDirty())) return;
  if (switched || $(".app")?.dataset?.layer === "inbox") showPhoneLayer(layer);
  state.view = "chat";
  if (switched) {
    leavePage();
    resetChatSearch(chat);
    state.fortuneEdit = null;
    if (cv.data?.chat !== chat) cv.data = null;
  }
  state.sel = state.shown = chat;
  state.searchRes = null;
  store("chatsSel", chat);
  if (switched) {
    if (state.detail?.chat !== chat) state.detail = null;
    renderHeader();
    if (state.tab === "chat" || !state.detail) renderTab();  // 聊天 doesn't wait for the memory detail
  }
  renderSidebar();
  const [detailRes, cfgRes] = await Promise.allSettled([
    api("/api/agent/chat?c=" + encodeURIComponent(chat)),
    (state.tab === "config" || state.tab === "plugins") ? loadConfig() : Promise.resolve(),
  ]);
  if (state.view !== "chat" || state.sel !== chat) return;  // another view/chat was clicked while loading
  if (detailRes.status === "fulfilled") {
    state.detail = detailRes.value;
  } else {
    toast("加载会话失败：" + detailRes.reason.message);
    if (state.tab !== "config") return;
  }
  if (cfgRes.status === "rejected" && state.tab === "config") {
    state.config = { fetchError: cfgRes.reason.message };
  }
  renderSidebar();
  renderHeader();
  if (state.tab !== "chat" && !((state.tab === "config" || state.tab === "plugins") && hasDirtyConfig())) renderTab();
}

// another chat, tab or 系统设定 opens: no image, sub-page or group stays open, and what was marked new has been seen
function leavePage() {
  if (typeof closeChatImage === "function") closeChatImage({ restoreFocus: false });
  resetNav();
  plugNew.clear();
}

async function setTab(t) {
  if (state.tab !== t && !(await confirmLeaveDirty())) return;
  if (state.tab !== t) leavePage();
  showPhoneLayer(t === "plugins" ? "plugins" : "page");
  state.tab = t;
  store("agentTab", t);
  renderHeader();
  renderTab();
  if ((t === "config" || t === "plugins") && state.sel) {
    const chat = state.sel;
    const [detailRes, cfgRes] = await Promise.allSettled([
      api("/api/agent/chat?c=" + encodeURIComponent(chat)),
      loadConfig(),
    ]);
    if (state.view !== "chat" || state.sel !== chat || state.tab !== t) return;
    if (detailRes.status === "fulfilled") state.detail = detailRes.value;
    if (cfgRes.status === "rejected") state.config = { fetchError: cfgRes.reason.message };
    renderSidebar();
    renderHeader();
    if (!hasDirtyConfig()) renderTab();
  }
}

function renderHeader() {
  if (!state.sel) return;
  const d = state.detail?.chat === state.sel ? state.detail : null;  // the counts wait for it; the tabs don't
  const e = entry(state.sel) || {};
  const n = f => d ? `<span class="tab-count">${f(d)}</span>` : "";
  const loc = d?.weather_place?.name ? ` · ${esc(d.weather_place.name)}` : "";
  const meta = `${esc(state.sel)}${d ? ` · ${esc(d.timezone)}${loc} · 免打扰 ${esc(d.quiet_hours.join("–"))}` : ""}`;
  const tabs = [
    ["chat", "聊天"],
    ["facts", `核心记忆${n(d => d.facts.filter(f => f.status === 'active').length)}`],
    ["episodes", `情景日志${n(d => d.episodes.length)}`],
    ["reminders", `提醒与纪念日${n(d => d.reminders.filter(r => r.status === 'pending').length)}`],
    ["plugins", `插件${n(d => Object.keys(d.plugins || {}).length)}`],
    ["logs", `推送日志${n(d => d.proactive_log.length)}`],
    ["config", "配置"],
  ];
  const isGroup = d ? d.is_group : e.is_group;
  const name = esc(d?.name || e.name || state.sel);
  const symbols = { chat: ["chat", "#23C856"], facts: ["memory", "#5856D6"], episodes: ["book", "#FF891B"],
    reminders: ["proactive", "#FF3559"], plugins: ["plug", "#8354EC"], logs: ["article", "#087DFF"], config: ["gear", "#80828D"] };
  const html = `
    <div class="hrow">
      ${PHONE_BACK}
      <span class="title truncate">${name}</span>
      <span class="phone-tab truncate">${state.tab === "chat" ? name : tabs.find(([id]) => id === state.tab)[1]}</span>
      ${tagHtml(isGroup ? "群聊" : "单聊")}
      <span class="sub" title="${meta}">${meta}</span>
      ${state.tab === "chat" ? `<button type="button" id="cvStatus" class="cv-status" popovertarget="cvHead"
        title="开关机器人 · 查看回复规则与运行记录" hidden>${dotHtml("gray")}<span class="cv-label"></span>${CHEV_SVG}</button>` : ""}
      ${["config", "plugins"].includes(state.tab) ? `<span class="hdr-tools">${headerStatusHtml(state.config)}</span>` : ""}
    </div>
    <div class="tabs-row" data-tab="${esc(state.tab)}">
      <div class="tabs">${tabs.map(([id, label]) =>
        `<button class="${state.tab === id ? 'on' : ''}" onclick="setTab('${id}')">
          <span class="phone-symbol" style="--tint:${symbols[id][1]}" aria-hidden="true">${UI_ICONS[symbols[id][0]]}</span>${label}${CHEV_SVG}
        </button>`).join("")}</div>
      ${chatSearchHtml()}
    </div>`;
  // The same chat's search box stays where it is and the rest is redrawn around it: an input taken out of
  // the page, even for a moment, loses its focus, caret and an IME's unfinished pinyin.
  const hdr = $("#hdr"), keep = $("#cvSearch");
  const row = keep?.dataset?.chat === state.sel ? keep.parentElement : null;
  if (row?.classList?.contains("tabs-row") && hdr.contains?.(row)) {
    const t = document.createElement("template");
    t.innerHTML = html;
    hdr.querySelector(".hrow").replaceWith(t.content.querySelector(".hrow"));
    row.querySelector(".tabs").replaceWith(t.content.querySelector(".tabs"));
    row.dataset.tab = state.tab;
    syncChatSearchUI();
  } else {
    hdr.innerHTML = html;
  }
  if (state.tab === "chat") syncChatStatus();
  showSelectedNav(".tabs .on");
}

function renderTab() {
  if (state.tab === "chat") return renderChatTab();
  const isCfg = state.tab === "config";
  const b = bodyEl(isCfg ? "formmode" : state.tab === "plugins" ? "sysmode" : "");
  const d = state.detail?.chat === state.sel ? state.detail : null;
  if (!d) { b.innerHTML = '<div class="empty">加载中…</div>'; return; }
  const list = { facts: viewFacts, episodes: viewEpisodes, reminders: viewReminders, logs: viewLogs }[state.tab];
  if (list) b.innerHTML = `<div class="ios-wrap wide">${list(d)}</div>`;
  else if (state.tab === "plugins") return renderPluginsTab(d);
  else if (isCfg) b.innerHTML = `<div class="ios-wrap">${withFolds(() => viewChatConfig(d, state.config), `${d.name || d.chat} · 配置`)}</div>`;
}

// a chat tab with 高级设置 groups: the open group replaces the tab's page
function withFolds(view, back) {
  _folds.clear();
  return foldPane(view(), back);
}

// a row's buttons (.ops): what it can do, its switch, and 删除 last, which asks first (actions.js)
const rowBtn = (label, onclick, cls = "") => `<button type="button" class="ios-btn${cls ? ` ${cls}` : ""}" onclick="${onclick}">${label}</button>`;
const delBtn = onclick => rowBtn("删除", onclick, "danger");

// one part of what a reply carries (panel/api/chats.py _prompt_preview), folded or open as the reader left it
const promptPart = (key, title, text, open = false) => `
  <details class="def" ${panelAttrs(`prompt|${key}`, open)}>
    <summary>${title}（${text.length} 字）</summary><div class="pre tall">${esc(text || "（空）")}</div></details>`;

// the tools' definitions by the plugin that brings them, the longest first: counted as they are sent, shown with
// line breaks. A plugin with one tool is one line.
const promptTools = groups => {
  const size = list => list.reduce((sum, x) => sum + x.n, 0);
  const byLength = (a, b) => b.n - a.n;
  const tool = ({ s, n }, plugin = "") => `<details class="def sub" ${panelAttrs(`prompt|tool|${s.name}`)}>
    <summary>${plugin ? `${esc(plugin)} · ` : ""}${esc(s.name)}（${n} 字）</summary>
    <div class="pre tall">${esc(JSON.stringify(s, null, 2))}</div></details>`;
  const rows = groups.map(g => {
    const tools = g.specs.map(s => ({ s, n: JSON.stringify(s).length })).sort(byLength);
    return { name: g.plugin || "自带功能", tools, n: size(tools) };
  }).sort(byLength);
  return `
  <details class="def" ${panelAttrs("prompt|tools")}>
    <summary>工具定义（${rows.reduce((sum, g) => sum + g.tools.length, 0)} 个，${size(rows)} 字）</summary>
    ${rows.map(g => g.tools.length === 1 ? tool(g.tools[0], g.name)
      : `<details class="def sub" ${panelAttrs(`prompt|tools|${g.name}`)}>
        <summary>${esc(g.name)}（${g.tools.length} 个，${g.n} 字）</summary>${g.tools.map(t => tool(t)).join("")}</details>`).join("")
    || '<div class="pre">（空）</div>'}</details>`;
};

function viewFacts(d) {
  const catName = {member: "成员", ongoing: "进行中", fact: "事实", preference: "习惯"};
  const rows = d.facts.map(f => {
    const active = f.status === "active";
    return `
    <tr class="${active ? "" : "off"}">
      <td>${tagHtml(catName[f.category] || f.category)}</td>
      <td class="who">${esc(f.subject || '全群')}</td>
      <td class="main">${esc(f.content)}${f.valid_until_local ? `<div class="muted">有效期至 ${esc(f.valid_until_local)}</div>` : ''}</td>
      <td class="nowrap">${active ? stateHtml("ok", "生效中") : stateHtml("idle", "已归档")}<div class="muted">${esc(f.updated_local)}</div></td>
      <td class="ops">
        ${rowBtn("编辑", `editFact(${f.id})`)}
        ${active ? rowBtn("归档", `factAct('archive', ${f.id})`) : rowBtn("恢复", `factAct('restore', ${f.id})`)}
        ${delBtn(`delFact(${f.id})`)}
      </td>
    </tr>`;
  }).join("");
  return `
    <div class="card">
      <h3>新增核心记忆
        <button type="button" class="ios-btn" onclick="runExtract(this)">立即提取未处理消息</button>
      </h3>
      <div class="form">
        <select id="fCat"><option value="member">成员</option><option value="ongoing">进行中</option><option value="fact" selected>事实</option><option value="preference">习惯</option></select>
        <input id="fSubj" placeholder="主体（如 妈妈 / 全群）" style="width:140px">
        <input id="fContent" class="grow" placeholder="一句话长期事实，例如：妈妈对海鲜过敏 / 周五去复查">
        <label class="muted" title="可选：按会话时区（${esc(d.timezone)}）到期后自动归档">过期日 <input id="fExp" type="date"></label>
        <button type="button" class="ios-btn pri" onclick="addFact()">添加</button>
      </div>
    </div>
    <div class="card">
      <h3>核心记忆列表 <span class="muted">已提取至消息 #${d.cursor.last_msg_id}</span></h3>
      ${d.facts.length ? `<table><tr><th>分类</th><th>主体</th><th>内容</th><th>状态</th><th class="ops">操作</th></tr>${rows}</table>` : '<div class="muted">暂无核心记忆</div>'}
    </div>
    <div class="card">
      <h3>回复时带给模型的内容 <span class="muted">有人跟机器人说话时，除了人设和聊天记录还带上这些</span></h3>
      ${promptPart("context", "记得的事、提醒和各种清单", d.prompt_preview.context, true)}
      ${promptPart("guide", "会做什么、怎么用工具", d.prompt_preview.guide)}
      ${promptTools(d.prompt_preview.tools)}
    </div>`;
}

function viewEpisodes(d) {
  let sHtml = "";
  const r = state.searchRes;
  if (r) {
    sHtml = `<div style="margin-top:10px">
      <div class="muted">命中情景摘要 ${r.episodes.length} 条 · 原文消息 ${r.messages.length} 条</div>
      ${r.episodes.map(e => `<div style="padding:6px 0;border-bottom:1px solid var(--line)"><b>[${esc(e.day)}] ${esc(e.title)}</b><div>${esc(e.summary)}</div></div>`).join("")}
      ${r.messages.map(m => `<div class="muted" style="padding:4px 0">[${esc(m.time_local)}] ${esc(m.text)}</div>`).join("")}
    </div>`;
  }
  return `
    <div class="card">
      <h3>搜索记忆 <span class="muted">和机器人翻旧账时搜到的一样</span></h3>
      <div class="form">
        <input id="sQ" class="grow" value="${esc(r?.q)}" placeholder="输入关键词（空格分隔），如：医院 复查 / 杭州">
        <input id="sSpk" value="${esc(r?.spk)}" placeholder="发言人（可选）" style="width:130px">
        <input id="sDays" value="${esc(r?.days)}" type="number" placeholder="最近N天" style="width:95px">
        <button type="button" class="ios-btn pri" onclick="runSearch()">搜索</button>
      </div>
      ${sHtml}
    </div>
    <div class="card">
      <h3>情景日志（按日期倒序）</h3>
      ${d.episodes.length ? `<table><tr><th>日期</th><th>标题与摘要</th><th>来源</th><th class="ops">操作</th></tr>
        ${d.episodes.map(e => `<tr>
          <td class="nowrap">${esc(e.day)}</td>
          <td class="main"><b>${esc(e.title)}</b><div>${esc(e.summary)}</div>${e.entities ? `<div class="muted">关键词：${esc(e.entities)}</div>` : ''}</td>
          <td>${tagHtml({auto: "对话", voice_summary: "语音总结", daily: "当日汇总"}[e.source_type] || e.source_type)}</td>
          <td class="ops">${delBtn(`delEpisode(${e.id})`)}</td>
        </tr>`).join("")}</table>` : '<div class="muted">暂无情景日志</div>'}
    </div>`;
}

// what became of a reminder or a push: [words, tone]
const PUSH_STATES = {
  pending: ["待触发", "ok"], sent: ["已发送", "ok"],
  uncertain: ["状态未确认", "warn"], expired: ["已过期", "warn"],  // it may not have reached anybody
  error: ["出错", "bad"],
  disabled: ["已停用", "idle"], dry_run: ["试运行", "idle"], rescheduled_by_llm: ["核对后改期", "idle"],
  skipped_quiet: ["免打扰跳过", "idle"], skipped_cooldown: ["冷却中跳过", "idle"], skipped_no_seed: ["无内容跳过", "idle"],
  cancelled_by_source: ["来源已取消", "idle"], cancelled_by_check: ["核对后取消", "idle"], cancelled_by_llm: ["核对后取消", "idle"],
};
function pushStateHtml(st) {
  const [text, tone] = PUSH_STATES[st] || [st, "idle"];
  return stateHtml(tone, text, st);
}

// a cron rule in words when it is one time on some days of the week or the month, as most are; else as it is
function cronText(expr) {
  const m = /^(\d{1,2}) (\d{1,2}) (\*|[\d,]+) \* (\*|[0-7](?:[,-][0-7])*)$/.exec(expr.trim());
  if (!m || (m[3] !== "*" && m[4] !== "*")) return `cron ${expr}`;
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

function viewReminders(d) {
  const kindLabel = {explicit: "定时提醒", implicit: "聊天里记下", anniversary: "纪念日 / 生日", weather: "天气", watch: "盯消息", market: "股市异动"};
  // a row without 删除 keeps its room, so the switches stay in one column
  const noDel = d.reminders.some(r => !r.source_key) ? '<span class="ios-btn" style="visibility:hidden" aria-hidden="true">删除</span>' : "";
  const rows = d.reminders.map(r => {
    const on = r.status === "pending", cal = r.calendar_type === "lunar" ? "农历" : "公历";
    // no button that could only fail (panel/api/reminders.py): a one-off whose time has passed can't be turned on
    // again, and a plugin's own row (source_key) would be back at its next check, so it is only ever turned off
    const canSwitch = on || r.repeat_rule || (r.trigger_at || 0) > Date.now() / 1000;
    return `<tr class="${on ? "" : "off"}">
      <td class="nowrap">${tagHtml(kindLabel[r.kind] || r.kind)}${r.calendar_type === "lunar" && !r.repeat_rule ? tagHtml("农历") : ""}${r.payload?.look_up ? tagHtml("到点先查") : ''}</td>
      <td class="main"><b>${esc(r.title)}</b>${r.target_who ? ` <span class="muted">（${esc(r.target_who)}）</span>` : ''}
        ${r.repeat_rule ? `<div class="muted">${esc(fmtRepeatRule(r.repeat_rule, cal))}</div>` : ''}
        ${r.context_note ? `<div class="muted">${esc(r.context_note)}</div>` : ''}</td>
      <td class="nowrap" title="#${r.id}">${esc(r.trigger_local || '—')}</td>
      <td class="nowrap">${pushStateHtml(r.status)}</td>
      <td class="ops">${canSwitch ? switchHtml(on, `onchange="toggleReminder(${r.id}, this)"`, { title: "启用" }) : ""}
        ${r.source_key ? noDel : delBtn(`delReminder(${r.id})`)}</td>
    </tr>`;
  }).join("");
  return `
    <div class="card">
      <h3>新建提醒 / 公历或农历纪念日 <span class="muted">按会话时区 ${esc(d.timezone)}</span></h3>
      <div class="form" style="margin-bottom:8px">
        <select id="rKind" onchange="syncRemForm()">
          <option value="explicit">定时提醒</option>
          <option value="anniversary">纪念日 / 生日</option>
        </select>
        <select id="rCal" onchange="syncRemForm()"><option value="solar">公历</option><option value="lunar">农历</option></select>
        <select id="rRep" onchange="syncRemForm()">
          <option value="none">一次性</option>
          <option value="daily">每天</option>
          <option value="weekly">每周</option>
          <option value="monthly">每月</option>
          <option value="yearly">每年（生日/纪念日）</option>
          <option value="cron">cron 表达式</option>
        </select>
      </div>
      <div class="form" style="margin-bottom:8px">
        <input id="rTitle" class="grow" placeholder="事项内容，例如：妈妈生日 / 带身份证复查">
        <input id="rWho" placeholder="对象（可选）" style="width:120px">
      </div>
      <div class="form">
        <input id="rOnce" type="datetime-local" title="触发时间" placeholder="农历 YYYY-MM-DD HH:MM" style="width:210px">
        <input id="rMonth" type="number" min="1" max="12" placeholder="月(1-12)" style="width:85px;display:none">
        <input id="rDay" type="number" min="1" max="31" placeholder="日(1-31)" style="width:85px;display:none">
        <label id="rLeapWrap" class="muted" style="display:none"><input id="rLeap" type="checkbox"> 闰月</label>
        <select id="rWd" style="display:none">${WD_NAMES.slice(1).map((name, i) => `<option value="${i}">${name}</option>`).join("")}</select>
        <input id="rTime" type="time" value="08:00" style="display:none">
        <input id="rAdv" value="1,0" placeholder="提前天数(如 1,0)" style="width:135px;display:none">
        <input id="rCron" placeholder="分 时 日 月 周，如 0 8 * * 1-5（工作日 8 点）" style="width:300px;display:none"
          title="当地时间；周 0/7=周日 1=周一；支持 * , - /，以及 @daily @weekly 等">
        <label class="muted" id="rLookWrap" title="到点先上网搜索事项里写的内容，把结果发出来；每次触发都要搜一次"><input id="rLook" type="checkbox"> 到点先查</label>
        <label class="muted"><input id="rQuiet" type="checkbox"> 允许突破免打扰</label>
        <button type="button" class="ios-btn pri" onclick="addReminder()">添加</button>
      </div>
    </div>
    <div class="card">
      <h3>提醒与纪念日列表 <span class="muted">按会话时区 ${esc(d.timezone)}</span></h3>
      ${d.reminders.length ? `<table><tr><th>类型</th><th>内容</th><th>触发时间</th><th>状态</th><th class="ops">操作</th></tr>${rows}</table>` : '<div class="muted">暂无提醒</div>'}
    </div>`;
}

function syncRemForm() {
  const kind = $("#rKind")?.value;
  const cal = $("#rCal")?.value || "solar";
  if (kind === "anniversary" && $("#rRep").value === "none") $("#rRep").value = "yearly";
  const rep = $("#rRep")?.value || "none";
  const once = $("#rOnce"), type = cal === "lunar" ? "text" : "datetime-local";  // a picker knows no lunar dates
  if (once.type !== type) Object.assign(once, { value: "", type });
  once.style.display = rep === "none" ? "" : "none";
  $("#rTime").style.display = (rep !== "none" && rep !== "cron") ? "" : "none";
  $("#rCron").style.display = rep === "cron" ? "" : "none";
  $("#rCal").disabled = rep === "cron";
  if (rep === "cron") $("#rCal").value = "solar";
  $("#rMonth").style.display = rep === "yearly" ? "" : "none";
  $("#rDay").style.display = (rep === "yearly" || rep === "monthly") ? "" : "none";
  $("#rLeapWrap").style.display = (cal === "lunar" && (rep === "yearly" || rep === "none")) ? "" : "none";
  $("#rWd").style.display = rep === "weekly" ? "" : "none";
  $("#rAdv").style.display = rep === "yearly" ? "" : "none";
  $("#rLookWrap").style.display = kind === "anniversary" ? "none" : "";
}

const WD_NAMES = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];

function fmtWeekdays(arr) {
  const nums = (Array.isArray(arr) ? arr : []).map(Number).filter(n => n >= 1 && n <= 7).sort((a, b) => a - b);
  if (!nums.length) return "未设置";
  if (nums.join(",") === "1,2,3,4,5") return "周一至周五";
  if (nums.join(",") === "1,2,3,4,5,6,7") return "每天";
  return nums.map(n => WD_NAMES[n]).join("、");
}

// a watch item's last cell
const watchOps = (x, first = "") => `<td class="ops">${first}
  ${switchHtml(x.enabled, `onchange="toggleWatch(${x.id}, this)"`, { title: "启用" })}
  ${delBtn(`delWatch(${x.id})`)}</td>`;

// 盯消息: whom a task is for (@-ed when it speaks), each with ×, and the members it could still tell
function watchWhoHtml(d, x) {
  if (!d.is_group) return "";
  const who = x.params?.who || [], has = new Set(who.map(p => p.id || p.name));
  const chip = p => `<span class="chip-item"${p.id ? "" : ' title="没对上是哪位成员：只写名字，不会 @"'}>${esc(p.name)}<button type="button" title="去掉"
    data-who="${esc(p.id || p.name)}" onclick="setWatchWho(${x.id}, this.dataset.who, false)">${X_TINY_SVG}</button></span>`;
  const more = (d.members || []).filter(m => !has.has(m.id));
  if (!who.length && !more.length) return "";
  return `<div class="wt-who"><span class="muted">等到了 @</span>${who.map(chip).join("")}${more.length
    ? popupHtml([["", who.length ? "加人" : "选人"], ...more.map(m => [m.id, m.name])], "",
        { attrs: `aria-label="加上要 @ 的人" onchange="setWatchWho(${x.id}, this.value, true)"`, muted: true }) : ""}</div>`;
}

const isMapId = id => id === "amap" || id === "google_maps";

// what the 生辰档案 form shows for profile `x` (null: a new one, bound to the other side of a 1:1 chat once)
function fortuneValues(x, d, items) {
  const p = x?.params || {};
  const peerBound = !d.is_group && items.some(i => i.item_key === `sender:${d.chat}`);
  const cal = p.calendar === "lunar" ? "lunar" : "solar";
  const timeUnknown = Boolean(x) && p.time_known === false;
  return {
    name: p.name || x?.label || "",
    bind: x ? (p.sender_id || (x.item_key?.startsWith("sender:") ? x.item_key.slice(7) : "")) : (d.is_group || peerBound ? "" : d.chat),
    cal, leap: cal === "lunar" && Boolean(p.is_leap),
    date: p.year && p.month && p.day ? `${String(p.year).padStart(4, "0")}-${_pad(p.month)}-${_pad(p.day)}` : "",
    timeUnknown, time: !timeUnknown && p.hour != null && p.minute != null ? `${_pad(p.hour)}:${_pad(p.minute)}` : "",
    gender: ["male", "female", "unknown"].includes(p.gender) ? p.gender : "unknown",
    place: p.birth_place || "", allow: Boolean(p.allow_lookup),
  };
}

// the same, as typed in the form now
const fortuneFormValues = () => ({
  name: formVal("fName"), bind: formVal("fBind"), cal: formVal("fCal") || "solar", leap: Boolean($("#fLeap")?.checked),
  date: formVal("fDate"), timeUnknown: Boolean($("#fTimeUnknown")?.checked), time: formVal("fTime"),
  gender: formVal("fGender") || "unknown", place: formVal("fPlace"), allow: Boolean($("#fAllowLookup")?.checked),
});

function fortunePluginBody(d, p) {
  const fItems = (d.watch_items || []).filter(x => x.watcher === "fortune");
  const members = Array.isArray(d.members) ? d.members : [];
  const editing = state.fortuneEdit?.chat === d.chat
    ? (fItems.find(x => x.id === state.fortuneEdit.id) || null) : null;
  // typing not saved yet is drawn again by a redraw, as the skill form does (typedIn)
  const typed = typedIn("fForm")?.dataset.chat === d.chat && typedIn("fForm").dataset.edit === String(editing?.id ?? "");
  const v = typed ? fortuneFormValues() : fortuneValues(editing, d, fItems);
  const curBind = v.bind;

  const nameCounts = new Map();
  for (const m of members) nameCounts.set(m.name, (nameCounts.get(m.name) || 0) + 1);
  const bindOpts = d.is_group
    ? [
        ["", "不绑定成员", false],
        ...members.map(m => [
          m.id,
          nameCounts.get(m.name) > 1 && m.name !== m.id ? `${m.name} (${m.id})` : (m.name || m.id),
          false,
        ]),
      ]
    : [
        [d.chat, "绑定对方（本人）", false],
        ["", "不绑定成员", false],
      ];
  if (curBind && !bindOpts.some(([v]) => v === curBind)) {
    bindOpts.push([curBind, `已绑定成员 (${curBind})`, true]);
  }
  const bindOptsHtml = bindOpts.map(([val, lbl, extra]) =>
    `<option value="${esc(val)}"${val === curBind ? " selected" : ""}${extra ? ' data-extra="1"' : ""}>${esc(lbl)}</option>`
  ).join("");

  const genderMap = { male: "男", female: "女", unknown: "性别未知" };
  const memberMap = new Map(members.map(m => [m.id, m.name]));
  const rows = fItems.map(x => {
    const pr = x.params || {};
    const name = pr.name || x.label || x.item_key;
    const sid = pr.sender_id || (x.item_key?.startsWith("sender:") ? x.item_key.slice(7) : "");
    const bound = Boolean(sid);
    const boundName = !d.is_group && sid === d.chat ? (d.name || "对方") : (memberMap.get(sid) || sid);
    const calLabel = pr.calendar === "lunar" ? "农历" : "公历";
    const datePart = pr.year && pr.month && pr.day
      ? `${String(pr.year).padStart(4, "0")}-${_pad(pr.month)}-${_pad(pr.day)}${pr.calendar === "lunar" && pr.is_leap ? "（闰月）" : ""}`
      : "—";
    const timePart = pr.time_known !== false && pr.hour != null && pr.minute != null
      ? `${_pad(pr.hour)}:${_pad(pr.minute)}` : "时辰未知";
    const metaParts = [genderMap[pr.gender] || "性别未知"];
    if (pr.birth_place) metaParts.push(pr.birth_place);
    return `<tr class="${x.enabled ? "" : "off"}">
      <td>
        <div><b>${esc(name)}</b>${bound && boundName && boundName !== name ? ` <span class="muted">(${esc(boundName)})</span>` : ""}</div>
        <div style="margin-top:3px">
          ${bound ? stateHtml("ok", "已绑定成员", boundName) : stateHtml("idle", "未绑定")}
          ${pr.allow_lookup ? tagHtml("允许查询") : ""}
        </div>
      </td>
      <td>
        <div>${esc(calLabel)} ${esc(datePart)} ${esc(timePart)}</div>
        <div class="muted">${esc(metaParts.join(" · "))}</div>
      </td>
      ${watchOps(x, rowBtn("编辑", `editFortuneProfile(${x.id})`))}
    </tr>`;
  }).join("");

  return `
    ${p.description ? `<div class="muted" style="margin-bottom:10px">${esc(p.description)}</div>` : ""}
    <div class="sk-form" id="fForm" data-chat="${esc(d.chat)}" data-edit="${editing ? editing.id : ""}" data-dirty="${typed ? 1 : 0}"
      oninput="this.dataset.dirty='1'" style="padding:11px 12px;border:0.5px solid var(--line);border-radius:10px;background:var(--wash);margin-bottom:12px">
      <input type="hidden" id="fEditId" value="${editing ? editing.id : ""}">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
        <b id="fFormTitle" style="font-size:13px">${editing ? `编辑生辰档案：${esc(editing.params?.name || editing.label || "")}` : "新增生辰档案"}</b>
        <button type="button" id="fCancelBtn" class="ios-btn" onclick="cancelFortuneEdit()"${editing ? "" : " hidden"}>取消编辑</button>
      </div>
      <div class="form" style="margin-bottom:8px">
        <input id="fName" value="${esc(v.name)}" placeholder="姓名（如 小明）" maxlength="32" style="width:130px">
        <select id="fBind" title="成员绑定" style="max-width:210px">${bindOptsHtml}</select>
        <select id="fGender" title="性别">
          <option value="unknown"${v.gender === "unknown" ? " selected" : ""}>性别未知</option>
          <option value="male"${v.gender === "male" ? " selected" : ""}>男</option>
          <option value="female"${v.gender === "female" ? " selected" : ""}>女</option>
        </select>
        <input id="fPlace" class="grow" value="${esc(v.place)}" placeholder="如 浙江杭州 / 香港 / 美国纽约（可选）" style="min-width:165px">
      </div>
      <div class="form" style="margin-bottom:8px">
        <select id="fCal" onchange="syncFortuneForm()" title="历法">
          <option value="solar"${v.cal === "solar" ? " selected" : ""}>公历</option>
          <option value="lunar"${v.cal === "lunar" ? " selected" : ""}>农历</option>
        </select>
        <label id="fLeapWrap" class="muted" style="display:${v.cal === "lunar" ? "inline-flex" : "none"};align-items:center;gap:4px;cursor:pointer;white-space:nowrap">
          <input id="fLeap" type="checkbox"${v.leap ? " checked" : ""}> 闰月
        </label>
        <input id="fDate" value="${esc(v.date)}" placeholder="如 1995-08-15" title="出生日期 YYYY-MM-DD" style="width:132px">
        <input id="fTime" value="${esc(v.time)}" placeholder="如 14:30" title="出生时间 HH:MM（24小时制）" style="width:92px"${v.timeUnknown ? " disabled" : ""}>
        <label class="muted" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer;white-space:nowrap">
          <input id="fTimeUnknown" type="checkbox" onchange="syncFortuneForm()"${v.timeUnknown ? " checked" : ""}> 时辰未知
        </label>
      </div>
      <div class="form" style="justify-content:space-between">
        <label class="muted" title="开启后本会话可通过名字查此档案；默认关闭仅本人可查" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer">
          <input id="fAllowLookup" type="checkbox"${v.allow ? " checked" : ""}>
          <span>允许本会话查询</span>
          <span style="opacity:.8">（默认关闭，仅本人可查）</span>
        </label>
        <button type="button" id="fSaveBtn" class="ios-btn pri" onclick="saveFortuneProfile()">保存档案</button>
      </div>
    </div>
    ${fItems.length ? `<table>
      <tr><th>姓名与绑定状态</th><th>生辰</th><th class="ops">操作</th></tr>
      ${rows}
    </table>` : '<div class="muted">暂无生辰档案（也可让成员在聊天中直接告诉机器人保存自己的生辰）</div>'}`;
}

function renderPluginBody(d, pid, p) {
  if (isSkillId(pid)) return skillPluginBody(d, pid, p);
  if (isMapId(pid)) {  // 高德地图 / Google 地图: what it does, and the chat's 常用地点 (one list for both)
    const places = d.profile?.places || "";
    // the other map counts only when this chat could really use it: not paused here, on in 系统设定, has a Key
    const usable = (id, x) => x.raw_enabled && state.config?.sources?.find(s => s.id === id)?.enabled !== false
      && state.config?.available_plugins?.find(a => a.id === id)?.secrets_ready !== false;
    const both = Object.entries(d.plugins || {}).some(([id, x]) => id !== pid && isMapId(id) && usable(id, x));
    return `<div class="muted">${esc(p.description || "")}${both ? "。两个地图都加了：国内的地点查高德，国外的查 Google" : ""}</div>
      <div class="set-list">${settingRow("chat", "places", { value: places, source: places ? "chat" : "none" },
        CHAT_SCHEMA.places)}</div>`;
  }
  if (pid === "fortune") return fortunePluginBody(d, p);
  if (p.reply_tool) {
    return `<div class="muted">${esc(p.description || "")}</div>`;
  }
  if (pid === "weather") {
    const ws = p.snapshot;
    const loc = d.weather_place || {};  // the profile's location, or the place somebody set in the chat since
    const said = JSON.stringify(loc) !== JSON.stringify(d.profile?.location || {});
    const hasLoc = loc.lat != null && loc.lon != null || loc.location_id;
    const locRow = `<div class="set-list">${settingRow("chat", "location", { value: loc, source: blank(loc) ? "none" : "chat" },
      said ? { ...CHAT_SCHEMA.location, help: "这个地点是在聊天里改的；在这里改了，就以这里的为准" } : CHAT_SCHEMA.location)}</div>`;
    const wHtml = ws ? `
      <div class="muted">地点：${esc(ws.location)} (${esc(ws.coord)}) · 最近更新：${ws.fetched_at ? fullTime(ws.fetched_at) : "—"}</div>
      <div style="margin-top:6px">临近降雨：${esc(ws.minutely_summary || '无数据')}</div>
      <div>当前预警：${(ws.warnings || []).length ? ws.warnings.map(w => stateHtml("bad", w.title)).join(" ") : '<span class="muted">无预警</span>'}</div>
      <div style="margin-top:6px">${(ws.daily || []).map(x => tagHtml(`${x.fxDate} ${x.tempMin}~${x.tempMax}°C ${x.textDay}`)).join(" ")}</div>
    ` : `<div class="muted">${hasLoc ? "还没拉取过天气，可以点右上角「试运行」" : "先填上地点"}</div>`;
    return wHtml + locRow;
  }

  if (pid === "market") {
    const mItems = (d.watch_items || []).filter(x => x.watcher === "market");
    const mSnap = p.snapshot || {};
    return `
      <div class="form" style="margin-bottom:10px">
        <input id="mSym" class="grow" style="min-width:140px" placeholder="代码如 sh600519 / hk00700 / NVDA / GC=F">
        <input id="mLbl" placeholder="简称（可选）" style="width:95px">
        <input id="mPct" type="number" min="0" max="100" step="0.5" placeholder="阈值%" style="width:75px">
        <input id="mAbove" type="number" min="0" step="0.1" placeholder="涨破价" style="width:80px">
        <input id="mBelow" type="number" min="0" step="0.1" placeholder="跌破价" style="width:80px">
        <button type="button" class="ios-btn" id="mCancel" onclick="renderTab()" hidden>取消</button>
        <button type="button" class="ios-btn pri" id="mSave" onclick="saveMarket()">添加</button>
      </div>
      <div class="muted" style="margin-bottom:10px">只填价格就只在到价时提醒；阈值和价格都不填，按默认阈值提醒。黄金填 GC=F，美元兑人民币填 CNY=X，比特币填 BTC-USD。</div>
      ${mItems.length ? `<table><tr><th>标的</th><th>规则</th><th>最新行情</th><th class="ops">操作</th></tr>
        ${mItems.map(x => {
          const q = mSnap[x.item_key];
          const pr = x.params || {};
          const rule = [pr.change_pct ? `±${pr.change_pct}%` : pr.target_above || pr.target_below ? '' : '默认阈值', pr.target_above ? `≥${pr.target_above}` : '', pr.target_below ? `≤${pr.target_below}` : ''].filter(Boolean).join(" / ");
          return `<tr class="${x.enabled ? "" : "off"}">
            <td><b>${esc(x.label || x.item_key)}</b><div class="muted">${esc(x.item_key)}</div></td>
            <td class="muted">${esc(rule)}</td>
            <td class="muted">${q ? `${q.price} (${q.change_pct > 0 ? '+' : ''}${q.change_pct}%)` : '—'}</td>
            ${watchOps(x, rowBtn("编辑", `editMarket(${x.id})`))}
          </tr>`;
        }).join("")}</table>` : '<div class="muted">暂无自选标的（支持 A股/港股/美股、金价、汇率、加密货币）</div>'}`;
  }

  if (pid === "news") {
    const nItems = (d.watch_items || []).filter(x => x.watcher === "news");
    return `
      <div class="form" style="margin-bottom:10px">
        <input id="nKey" class="grow" placeholder="关键词（如 AI / 降息 / 英伟达）或 https:// RSS 链接">
        <button type="button" class="ios-btn pri" onclick="addNews()">添加</button>
      </div>
      ${nItems.length ? `<table><tr><th>关键词 / RSS 源</th><th>类型</th><th class="ops">操作</th></tr>
        ${nItems.map(x => `<tr class="${x.enabled ? "" : "off"}">
          <td class="main">${esc(x.item_key)}</td>
          <td>${tagHtml(x.item_key.startsWith("http") ? "RSS" : "关键词")}</td>
          ${watchOps(x)}
        </tr>`).join("")}</table>` : '<div class="muted">留空则仅靠高门槛财经/科技突发自动筛选，或在此添加关注主题词 / RSS</div>'}`;
  }

  if (pid === "watch") {
    const items = (d.watch_items || []).filter(x => x.watcher === "watch");
    const now = Date.now() / 1000;
    return `<div class="muted" style="margin-bottom:10px">在聊天里说一声就能加，如「名单公布了告诉我」；等到了、到期了会说一声，然后自己从这里去掉。</div>
      ${items.length ? `<table><tr><th>在等什么</th><th>最近检查</th><th class="ops">操作</th></tr>
        ${items.map(x => {
          const pr = x.params || {}, s = p.snapshot?.[x.id] || {};
          return `<tr class="${x.enabled ? "" : "off"}">
            <td class="main"><b>${esc(x.label)}</b>
              <div class="muted"><a href="${esc(safeHttpUrl(pr.url))}" target="_blank" rel="noopener noreferrer" title="${esc(pr.url)}" style="color:inherit">${esc(_remoteHostLabel(pr.url))}</a>
                · ${pr.until > now ? `盯到 ${esc(fullTime(pr.until).split(" ")[0])}` : "已到期，下次检查后结束"}${s.jina ? " · Jina 代读" : ""}</div>
              ${watchWhoHtml(d, x)}</td>
            <td class="nowrap">${s.error ? stateHtml("warn", "读不到", s.error) : ""}
              <span class="muted">${s.checked_at ? `${esc(when(s.checked_at))} 看过` : "还没看过"}</span></td>
            ${watchOps(x)}
          </tr>`;
        }).join("")}</table>` : '<div class="muted">现在没有在盯的</div>'}`;
  }

  if (pid === "path") {
    const snap = p.snapshot || {};
    const status = snap.status || "normal";
    const statusTone = status === "suspended" || status === "significant_delay" ? "bad"
                     : status === "minor_delay" ? "warn"
                     : snap.fetched_at ? "ok" : "idle";
    const winState = snap.in_window
      ? stateHtml("ok", `当前在通勤监控时段${snap.active_direction_zh ? `（${snap.active_direction_zh}）` : ""}`)
      : stateHtml("idle", snap.holiday ? `法定假日静默（${snap.holiday}）` : "非通勤时段（静默待机）");
    const wds = fmtWeekdays(snap.weekdays);
    const wins = (snap.windows_zh || []).join(" · ") || "未设置";
    const stationsTxt = (snap.stations_zh || []).join(" / ") || "不限";
    const lines = snap.lines_filter || [];
    const linesTxt = lines.length ? lines.join(" / ") : "全部线路 (NWK-WTC / JSQ-33 / HOB-WTC / HOB-33)";
    const minSevMap = { minor_delay: "轻微延误及以上", significant_delay: "严重延误 (significant delay) 及以上", suspended: "仅停运" };
    const minSev = p.params?.min_severity?.value || "significant_delay";
    const alerts = snap.active_alerts || [];
    const alertsHtml = alerts.length
      ? alerts.map(a => `
          <div class="path-alert-item">
            <div>
              ${stateHtml(a.rank >= 2 ? "bad" : "warn", a.severity_zh || a.severity)}
              ${(a.lines || []).map(ln => tagHtml(ln)).join("")}
              <b>${esc(a.subject || 'PATH Alert')}</b>
            </div>
            <div style="margin-top:4px;font-size:12.5px">${esc(a.message || '')}</div>
          </div>`).join("")
      : `<div class="muted" style="margin-top:6px">${snap.fetched_at ? '最近检查无活跃列车故障（正常时不发群消息）' : '尚未拉取 PATH 状态，可点右上角「试运行」实时查看官方警报'}</div>`;
    return `
      <div style="display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline;margin-bottom:6px">
        ${stateHtml(statusTone, snap.status_zh || "正常运行")}
        ${winState}
        ${snap.fetched_at ? `<span class="muted">最近检查：${fullTime(snap.fetched_at)}</span>` : ''}
      </div>
      <div class="muted">
        监控时段：${esc(wds)} ${esc(wins)}（${esc(snap.timezone || p.params?.timezone?.value || d.timezone)}）· 法定假日：${snap.exclude_holidays ? '自动排除' : '不排除'}<br>
        起点站：${esc(stationsTxt)} · 监控线路：${esc(linesTxt)} · 提醒门槛：${esc(minSevMap[minSev] || minSev)}
      </div>
      ${alertsHtml}`;
  }

  // Generic renderer for any future plugin
  let out = "";
  if (p.snapshot && Object.keys(p.snapshot).length) {
    out += `<div class="pre" style="margin-bottom:8px">${esc(JSON.stringify(p.snapshot, null, 2))}</div>`;
  }
  if (p.supports_watch_items) {
    const items = (d.watch_items || []).filter(x => x.watcher === pid);
    out += `
      <div class="form" style="margin-bottom:10px">
        <input id="wKey_${esc(pid)}" class="grow" placeholder="监控项 Key">
        <input id="wLbl_${esc(pid)}" placeholder="备注（可选）" style="width:120px">
        <button type="button" class="ios-btn pri" onclick="addGenericWatch('${esc(pid)}')">添加</button>
      </div>
      ${items.length ? `<table><tr><th>监控项</th><th>备注</th><th class="ops">操作</th></tr>
        ${items.map(x => `<tr class="${x.enabled ? "" : "off"}">
          <td>${esc(x.item_key)}</td><td class="muted">${esc(x.label || '')}</td>
          ${watchOps(x)}
        </tr>`).join("")}</table>` : '<div class="muted">暂无监控项</div>'}`;
  }
  return out || `<div class="muted">${esc(p.description || '插件运行中')}</div>`;
}


// 插件: a list on the left as 系统设定 has (添加插件, then each plugin this chat has) and the picked one's page
const PLUG_ADD = "+add";
// added since this tab was opened, until that plugin or another page opens
const plugNew = new Set();
// how one stands, in words, as a dot alone says nothing on a phone; "" while it simply works
const plugNote = p => !p.raw_enabled ? '<span class="sb-n">已暂停</span>'
  : p.secrets_ready === false ? `<span class="sb-n warn">${p.reply_tool ? "缺 Key" : "缺凭据"}</span>` : "";

function plugSel(d) {
  const ids = Object.keys(d.plugins || {});
  const want = state.plugSel?.chat === d.chat ? state.plugSel.id : null;
  return want === PLUG_ADD || ids.includes(want) ? want : (ids[0] || PLUG_ADD);
}

function plugNavClick(id) {
  const d = state.detail;
  if (!d) return;
  if (plugSel(d) === id) return state.fold ? closeFold() : showPhoneLayer("page");
  return afterConfirm(confirmLeaveDirty(), () => {
    showPhoneLayer("page");
    resetNav();
    plugNew.delete(id);
    state.plugSel = { chat: d.chat, id };
    renderTab();
    return true;
  });
}

function plugNavHtml(d, sel) {
  const attached = d.plugins || {};
  const nAvail = (d.available_plugins || []).filter(p => !(p.id in attached)).length;
  const row = (id, label, icon, trail, dot) => sideRowHtml({
    on: sel === id, label, icon, trail, dot, attrs: `data-plug="${esc(id)}" onclick="plugNavClick(this.dataset.plug)"`,
  });
  return sideGroupHtml([row(PLUG_ADD, "添加插件", sqIcon(UI_ICONS.plus, "#34C759"), nAvail ? `<span class="sb-n">${nAvail}</span>` : "")])
    + sideGroupHtml(Object.entries(attached).map(([pid, p]) => row(pid, p.name || pid,
        iconBadge(PLUGIN_STYLE, pid, UI_ICONS.plug, "#5856D6", !p.raw_enabled), plugNote(p),
        plugNew.has(pid) ? dotHtml("new", "刚添加") : "")));
}

// after a change made in place (a plugin's switch): the list on the left follows
function redrawPlugNav() {
  const d = state.detail, nav = $("#body .sys-nav");
  if (d && nav && state.tab === "plugins") nav.innerHTML = plugNavHtml(d, plugSel(d));
  showSelectedNav(".sys-nav-item.on");
}

function renderPluginsTab(d) {
  const b = bodyEl("sysmode");
  const sel = plugSel(d);
  const attached = d.plugins || {};
  const nav = plugNavHtml(d, sel);
  _folds.clear();
  const name = sel === PLUG_ADD ? "添加插件" : (attached[sel]?.name || sel);
  const pane = foldPane(sel === PLUG_ADD ? viewPluginCatalog(d) : viewPluginPage(d, sel), name);
  // a redraw of the same page (after a save) keeps where the reader was; another plugin starts at the top
  const page = `${d.chat}|${sel}|${state.fold || ""}`;
  const prev = $("#sysScroll");
  const top = prev && prev.dataset.page === page ? prev.scrollTop : 0;
  b.innerHTML = `<div class="sys-shell">
    <nav class="sys-nav" aria-label="插件">${nav}</nav>
    <div class="sys-scroll" id="sysScroll" data-page="${esc(page)}"><div class="ios-wrap">${pane}</div></div>
  </div>`;
  showSelectedNav(".sys-nav-item.on");
  if (top) $("#sysScroll").scrollTop = top;
  const prevSel = prev?.dataset.page.split("|").slice(0, 2).join("|");
  if (prev && prevSel !== page.split("|").slice(0, 2).join("|") && !reduceMotion()) {
    $("#sysScroll .ios-wrap")?.animate?.([{ transform: "translateY(6px)" }, { transform: "none" }],
                                         { duration: 220, easing: "cubic-bezier(0.25, 0.1, 0.25, 1)" });
  }
}

const proactiveOffBanner = d => d.proactive_enabled ? "" : `
    <div class="card bar">
      <span><b>这个会话的「主动消息」关着</b> <span class="muted">· 打开后插件才会发消息</span></span>
      <button type="button" class="ios-btn pri" onclick="enableProactiveForChat(this)">打开主动消息</button>
    </div>`;

// where a plugin's global settings and key are in 插件: its own page, or (the maps) its provider's
const plugHome = p => p.settings_page ? p.settings_page.split("|") : ["plugins", `plugin:${p.id}`];
const plugHomeName = p => isSkillId(p.id) ? "系统设定 → 插件 → 技能"
  : p.reply_tool ? "系统设定 → 插件 → 回复工具" : "系统设定 → 插件";
const plugHomeLink = (p, text) => {
  const [tab, sub] = plugHome(p);
  return `<a href="#" onclick="goSub('${esc(tab)}', '${esc(sub)}');return false">${text}</a>`;
};

function viewPluginCatalog(d) {
  const attached = d.plugins || {};
  const avail = (d.available_plugins || []).filter(p => !(p.id in attached));
  const row = p => rowHtml(
      `<div class="set-title-row"><span class="set-title">${esc(p.name)}</span>`
        + `${p.category ? tagHtml(p.category) : ""}</div>${helpHtml(esc(p.description || p.id))}`,
      `<button type="button" class="ios-btn tint" onclick="addChatPlugin('${esc(p.id)}', this)">添加</button>`,
      "", "", iconBadge(PLUGIN_STYLE, p.id, UI_ICONS.plug, "#5856D6"));
  const sysLink = text => `<a href="#" onclick="selectSystem('plugins');return false">${text}</a>`;
  const groups = [
    ["推送插件", avail.filter(p => !p.reply_tool), `全局默认参数和凭据在 ${sysLink("系统设定 → 插件")}`],
    ["回复工具", avail.filter(p => p.reply_tool && !isSkillId(p.id)),
      `全局设置与地图 Key 在 ${sysLink("系统设定 → 插件")} 的「回复工具」里，回复工具不用开主动消息`],
    ["技能", avail.filter(p => isSkillId(p.id)),
      `技能不用开主动消息，也不会让机器人更爱说话：只在它决定回复之后，影响怎么回答。新建和编辑技能在 ${sysLink("系统设定 → 插件 → 技能")}`],
  ].filter(g => g[1].length);
  return pageHead("添加插件", "给这个会话加上要主动推送的内容、回复时能用的工具，或回复时参考的技能；加完在左边调它自己的设置")
    + (avail.some(p => !p.reply_tool) ? proactiveOffBanner(d) : "")
    + (groups.length ? groups.map(([title, list, ft]) => secHtml(title, list.map(row).join(""), ft)).join("")
      : secHtml("", rowHtml('<span class="set-title muted-title">所有插件都已经加到这个会话了</span>', "")));
}

function viewPluginPage(d, pid) {
  const p = d.plugins[pid];
  const meta = (d.available_plugins || []).find(x => x.id === pid) || { param_meta: {} };
  const keys = pluginKeys(meta, p.params);
  const rowOf = k => settingRow("chat", `plugins.${pid}.${k}`, p.params[k]);
  const advKeys = keys.filter(k => meta.param_meta[k]?.advanced);
  const params = keys.filter(k => !advKeys.includes(k)).map(rowOf).join("");
  const advParams = advKeys.map(rowOf).join("");
  const push = !p.reply_tool;  // a reply tool needs no 主动消息
  const skill = isSkillId(pid) && p.category === "技能";  // a skill that is still in data/skills
  return (push ? proactiveOffBanner(d) : "") + `
    <div class="card${p.raw_enabled ? "" : " off"}">
      <h3>
        <span class="plug-head-title">
          <span>${esc(p.name || pid)}</span>
          ${p.category ? tagHtml(p.category) : ''}
          ${push && p.raw_enabled && !d.proactive_enabled ? stateHtml("warn", "主动消息没开，暂不会发") : ''}
        </span>
        <span class="card-actions">
          ${p.supports_test ? `<button type="button" class="ios-btn" onclick="testPlugin('${esc(pid)}', this)" title="立刻检查一次，结果显示在下面，不会发到微信">试运行</button>` : ''}
          <button type="button" class="ios-btn danger" onclick="removeChatPlugin('${esc(pid)}', this)">移除</button>
          ${switchHtml(p.raw_enabled, `onchange="toggleChatPlugin('${esc(pid)}', this)"`, { title: "启用" })}
        </span>
      </h3>
      ${!push && state.config?.sources?.find(s => s.id === pid)?.enabled === false
        ? `<div class="warnbox">「${esc(p.name || pid)}」在系统设定里关着，这个会话暂时用不了，${plugHomeLink(p, "去打开")}。</div>` : ""}
      ${p.secrets_ready === false ? `<div class="warnbox">还没${push ? "配置" : "填"}「${esc(p.name || pid)}」的${push ? "凭据" : " Key"}，${plugHomeLink(p, `去${plugHomeName(p)}填写`)}。</div>` : ""}
      ${renderPluginBody(d, pid, p)}
      <div id="pTestOut_${esc(pid)}" class="pre test-out" hidden></div>
      ${params ? `<div class="set-list">${params}</div>` : ""}
      ${skill ? skillTestHtml(pid) : ""}
      ${advParams ? moreHtml(`${state.sel}|plugins|${pid}`, "高级设置", advParams, `${p.name || pid} · 高级设置`) : ''}
    </div>
    <div class="ios-sec-ft plug-ft">${skill ? "正文和附带文件在" : push ? "没单独改过的参数跟着全局默认；全局默认和凭据在" : isMapId(pid) ? "Key、结果条数和搜索半径这些通用设置在" : "全局开关和默认参数在"}
      ${plugHomeLink(p, `${plugHomeName(p)} → ${esc(p.name || pid)}`)}${skill ? " 编辑，改了所有用它的会话都跟着变" : ""}</div>`;
}

function viewLogs(d) {
  const srcName = { reminder: "提醒", anniversary: "纪念日",
    ...Object.fromEntries((d.available_plugins || []).map(p => [p.id, p.name])),
    ...Object.fromEntries(Object.entries(d.plugins || {}).map(([id, p]) => [id, p.name || id])) };
  return `<div class="card">
    <h3>推送日志 <span class="muted">最近 120 条</span></h3>
    ${d.proactive_log.length ? `<table><tr><th>时间</th><th>来源</th><th>状态</th><th>内容 / 原因</th></tr>
      ${d.proactive_log.map(l => `<tr>
        <td class="muted nowrap">${esc(l.time_local)}</td>
        <td>${tagHtml(srcName[l.source] || l.source, "", l.source)}</td>
        <td class="nowrap">${pushStateHtml(l.status)}</td>
        <td class="main"><div>${esc(l.summary)}</div>${l.reason ? `<div class="muted">${esc(l.reason)}</div>` : ''}</td>
      </tr>`).join("")}</table>` : '<div class="muted">暂无推送记录</div>'}
  </div>`;
}
