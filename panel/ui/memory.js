// 核心记忆 groups facts by their actual subject (including a shared, unnamed one).
const FACT_KINDS = { member: "成员", ongoing: "进行中", preference: "习惯", fact: "事实" };
const LOG_KINDS = { auto: "对话", voice_summary: "语音总结", daily: "当日汇总" };
const memOptions = (kinds, selected) => Object.entries(kinds).map(([key, label]) =>
  `<option value="${esc(key)}" ${key === selected ? "selected" : ""}>${esc(label)}</option>`).join("");
const memEmpty = (icon, title, help, action = "") => `<div class="card mem-empty">
  <span class="rem-bell">${UI_ICONS[icon]}</span><strong>${esc(title)}</strong><span class="muted">${esc(help)}</span>${action}</div>`;

function memActions(facts) {
  return `<div class="form mem-actions">
    ${rowBtn("回复预览", "memPreview()")}
    ${rowBtn("立即提取", "runExtract(this)")}
    ${facts ? rowBtn("新建记忆", "newFact()", "pri") : ""}
  </div>`;
}

function memPreview() {
  const p = state.detail.prompt_preview;
  uiForm({ title: "回复时带给模型的内容", cancelText: "关闭", okText: "知道了",
    html: `<div class="mem-preview">${promptPart("context", "记得的事、提醒和各种清单", p.context, true)}
      ${promptPart("guide", "会做什么、怎么用工具", p.guide)}${promptTools(p.tools)}</div>` });
}

const factPage = { chat: null };
function resetFacts(chat) {
  Object.assign(factPage, { chat, q: "", category: "", archive: false, open: null });
}
function viewFacts(d) {
  if (d.chat !== factPage.chat) resetFacts(d.chat);
  const archived = d.facts.filter(f => f.status === "archived").length;
  return `<div class="bar mem-top"><span class="muted">${d.cursor?.last_msg_id ? `已提取至消息 #${d.cursor.last_msg_id}` : "尚未提取聊天消息"}</span>${memActions(true)}</div>
    <div class="form mem-filters">
      <input type="search" class="grow" placeholder="搜索成员或记忆内容" aria-label="搜索记忆" value="${esc(factPage.q)}" oninput="filterFacts('q', this.value)">
      <select aria-label="记忆分类" onchange="filterFacts('category',this.value)">${memOptions({"": "全部分类", ...FACT_KINDS}, factPage.category)}</select>
      <select aria-label="记忆状态" onchange="filterFacts('archive',this.value==='archived')">${memOptions(
        {active: "生效中", archived: `已归档 (${archived})`}, factPage.archive ? "archived" : "active")}</select>
    </div><div id="factCards">${factCards(d)}</div>`;
}
function filterFacts(key, value) {
  factPage[key] = value;
  factPage.open = null;
  $("#factCards").innerHTML = factCards(state.detail); // keep the input through IME composition
}
function factCards(d) {
  const { archive, category, q } = factPage, terms = chatSearchTerms(q);
  const groups = new Map();
  for (const f of d.facts) {
    if ((f.status === "archived") !== archive || (category && category !== f.category)) continue;
    const name = f.subject || (d.is_group ? "全群" : "本会话");
    const hay = [name, f.content, FACT_KINDS[f.category]].join(" ").toLowerCase();
    if (!terms.every(t => hay.includes(t))) continue;
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(f);
  }
  if (!groups.size) {
    if (terms.length || category) return memEmpty("memory", "没有匹配的记忆", "换个关键词或分类试试。", rowBtn("清除筛选", "resetFacts(state.sel);renderTab()"));
    if (archive) return memEmpty("memory", "没有已归档的记忆", "归档的记忆不会带进回复。", rowBtn("查看生效中", "resetFacts(state.sel);renderTab()"));
    if (d.facts.length) return memEmpty("memory", "暂无生效的记忆", "已归档的记忆可以恢复。", rowBtn("查看已归档", "factPage.archive=true;renderTab()"));
    return memEmpty("memory", "还没有核心记忆", "可以手动添加，也可以从聊天中提取。", rowBtn("新建记忆", "newFact()", "tint"));
  }
  const cards = [...groups].map(([name, rows]) => {
    const hue = Array.from(name).reduce((h, ch) => (h * 31 + ch.codePointAt(0)) % 360, 0);
    const shared = !rows[0].subject || name === "全群";
    return `<section class="card mem-person" style="--hue:${hue}">
      <div class="mem-cover"><span class="mem-face" aria-hidden="true">${shared ? UI_ICONS.memory : esc(chatInitials(name)) || CONTACT_SILHOUETTE}</span>
        <div><b>${hlEsc(name, terms)}</b><div class="muted">${rows.length} 条${archive ? "已归档" : ""}记忆</div></div>
        <button class="ios-btn" type="button" aria-label="为${esc(name)}添加记忆" onclick="newFact(${rows[0].id})">${UI_ICONS.plus}</button>
      </div>${rows.map(f => factItem(f, terms)).join("")}</section>`;
  });
  return `<div class="mem-people">${cards.join("")}</div>`;
}

function factItem(f, terms) {
  const open = factPage.open === f.id, active = f.status === "active";
  const expires = f.valid_until_local;
  const label = FACT_KINDS[f.category] || f.category;
  const tone = {member:"once", ongoing:"orange", preference:"rep", fact:"green"}[f.category] || "gray";
  return `<div class="mem-item">
    <button type="button" class="mem-hit" aria-expanded="${open}" data-k="fact${f.id}" onclick="factPage.open=${open ? 'null' : f.id};redrawList()">
      <span class="mem-copy"><span class="mem-meta">${dotHtml(tone)}${esc(label)}
      ${active && expires ? `<span class="mem-exp">${esc(expires.slice(0,10))} 到期</span>` : ""}</span>
      <span class="${open ? '' : 'mem-clamp'}">${hlEsc(f.content, terms)}</span></span>${CHEV_SVG}
    </button>
    ${open ? `<div class="mem-more"><div class="muted">${esc(f.updated_local)} 更新${expires ? `<br>有效期至 ${esc(expires)}` : ""}</div>
      <div class="form">${rowBtn("编辑", `editFact(${f.id})`)}
      ${rowBtn(active ? "归档" : "恢复", `factAct('${active ? "archive" : "restore"}',${f.id})`)}${delBtn(`delFact(${f.id})`)}</div></div>` : ""}
  </div>`;
}

function factFields(d, f) {
  const shared = d.is_group ? "全群" : "本会话";
  return `<div class="mem-fields">
    <label>关于谁<input id="fSubj" class="ios-field" list="fNames" placeholder="${shared}" value="${esc(f.subject)}"></label>
    <datalist id="fNames">${[...new Set([...(d.members || []).map(m => m.name), ...d.facts.map(x => x.subject)])]
      .filter(Boolean).map(name => `<option value="${esc(name)}"></option>`).join("")}</datalist>
    <label>分类<select class="ios-field" id="fCat">${memOptions(FACT_KINDS, f.category || "fact")}</select></label>
    <label>有效期至（可选）<input id="fExp" type="date" class="ios-field" value="${esc(f.valid_until_local?.slice(0,10))}"></label>
    <span class="muted">留空则长期保留，按会话时区 ${esc(d.timezone)} 到期后自动归档。</span></div>`;
}
async function newFact(subjectId, content = "") {
  const d = state.detail, subject = d.facts.find(f => f.id === subjectId)?.subject;
  await uiForm({ title:"新建核心记忆", okText:"保存记忆",
    html: `<div class="dlg-in-wrap"><textarea id="fContent" aria-label="记忆内容" class="ios-ta" rows="3" placeholder="记住什么？">${esc(content)}</textarea></div>
      ${factFields(d, { subject, category: factPage.chat === d.chat && state.tab === "facts" ? factPage.category : "" })}`,
    ready: () => $("#fContent").focus(), submit: () => addFact(d.chat) });
}

// 情景日志. The initial detail contains the newest 80 rows. A partially loaded day
// uses its own request, including when it straddles the 80-row boundary.
const journal = { detail: null, seq: 0, searchSeq: 0 };
// `keep`: the same chat was loaded again (a row deleted, a memory added), so the reader stays where they were
function resetJournal(d, keep = false) {
  const counts = d.episode_days || {};
  if (!d.episode_days) for (const e of d.episodes) counts[e.day] = (counts[e.day] || 0) + 1;
  const month = d.today?.slice(0, 7);
  Object.assign(journal, { detail: d, counts, first: Object.keys(counts).sort()[0]?.slice(0, 7) || month },
    keep ? {} : { month, sel: "", source: "", expanded: false, draft: null });
  loadJournalDay(d);
}

function viewEpisodes(d) {
  if (journal.detail !== d) resetJournal(d, journal.detail?.chat === d.chat);
  const r = state.searchRes, asked = journal.draft || r;
  const bar = `<div class="bar mem-top"><span class="muted">按会话时区 ${esc(d.timezone)}</span>${memActions(false)}</div>
    <form class="form mem-filters" onsubmit="runSearch();return false"
      oninput="journal.draft={q:$('#sQ').value,spk:$('#sSpk').value,days:$('#sDays').value}">
      <input id="sQ" class="grow" value="${esc(asked?.q)}" type="search" placeholder="搜索摘要和聊天原文" aria-label="关键词">
      <input id="sSpk" value="${esc(asked?.spk)}" placeholder="发言人" aria-label="发言人">
      <input id="sDays" value="${esc(asked?.days)}" type="number" min="1" placeholder="最近 N 天" aria-label="最近天数">
      <button type="submit" class="ios-btn pri">搜索</button>
    </form>`;
  if (r) {
    const { episodes, messages } = r;
    return bar + `<div class="bar mem-top"><b>摘要 ${episodes.length} 条 · 原文 ${messages.length} 条</b>
      ${rowBtn("清除搜索", "journal.searchSeq++;state.searchRes=null;resetJournal(state.detail);renderTab()")}</div>
      ${episodes.length || messages.length ? `<div class="mem-results">
        ${episodes.length ? `<section><h3>相关摘要</h3>${episodes.map(e => logCard(e, true)).join("")}</section>` : ""}
        ${messages.length ? `<section class="card"><h3>聊天原文</h3>${logMessages(messages)}</section>` : ""}</div>`
        : memEmpty("book", "没有匹配的记录", "试试其他关键词，或扩大时间范围。")}`;
  }
  const cal = d.today ? monthCalendar(d, journal, "journal", day => journal.counts[day] ? ["once"] : [], {once: "有日志的日期"}, true) : "";
  return bar + `<div class="mem-journal">
    <div class="mem-left ${journal.expanded ? "expanded" : ""}">
      <button type="button" class="ios-btn mem-dates" data-k="dates" aria-expanded="${journal.expanded}" onclick="journal.expanded=!journal.expanded;redrawList()">
        ${journal.expanded ? "收起日历" : "按日期查看"}${journal.expanded ? UP_CHEV_SVG : DOWN_CHEV_SVG}</button>
      ${cal}
      <div class="card mem-sources">${Object.entries({"": "全部来源", ...LOG_KINDS}).map(([key, title]) =>
        `<button type="button" data-k="src${key}" aria-pressed="${journal.source === key}" onclick="journal.source='${key}';redrawList()">${key ? logIcon(key) : UI_ICONS.book}${title}</button>`).join("")}</div>
    </div><div class="mem-feed">${journalFeed(d)}</div></div>`;
}

function journalFeed(d) {
  const { sel, source, rows } = journal;
  const top = sel ? `<div class="bar mem-top"><b>${esc(sel)} · ${remWd(sel)}</b>${rowBtn("看全部", "journalPick('')", "sm tint")}</div>`
    : d.episode_days ? '<p class="muted">显示最近 80 段日志，可按日期查看。</p>' : "";
  if (sel && !rows) return top + '<div class="muted">正在加载日志…</div>';
  const byDay = new Map();
  for (const e of rows || d.episodes) {
    if (source && e.source_type !== source) continue;
    if (!byDay.has(e.day)) byDay.set(e.day, []);
    byDay.get(e.day).push(e);
  }
  if (!byDay.size) return top + (source ? memEmpty("book", "没有匹配的日志", "试试其他来源。", rowBtn("查看全部来源", "journal.source='';renderTab()"))
    : sel ? memEmpty("book", "这一天没有情景日志", "可以选择日历上带圆点的日期。")
    : memEmpty("book", "还没有情景日志", "从聊天中提取的摘要会按日期显示在这里。", rowBtn("立即提取", "runExtract(this)", "tint")));
  return top + `<div class="mem-line">${[...byDay].map(([day, list]) => {
    const when = day === d.today ? "今天" : day === remPlus(d.today, -1) ? "昨天" : "";
    const date = day.slice(0,4) === d.today.slice(0,4) ? remMd(day) : day;
    return `<section><h3>${dotHtml("once")}${esc(when || date)} · ${remWd(day)}${when ? `<span class="muted">${date}</span>` : ""}</h3>
      ${list.map(e => logCard(e)).join("")}</section>`;
  }).join("")}</div>`;
}

function journalMonth(step) {
  const [y, m] = journal.month.split("-").map(Number);
  journal.month = remIso(new Date(Date.UTC(y, m - 1 + step, 1))).slice(0, 7);
  journalPick("");
}
function journalThisMonth() {
  journal.month = state.detail.today.slice(0,7);
  journalPick("");
}
async function journalPick(day) {
  journal.sel = journal.sel === day ? "" : day;
  if (journal.sel) journal.expanded = false;
  const loaded = loadJournalDay(state.detail);
  redrawList();
  $("#body").scrollTop = 0;
  await loaded;
}
// the chosen day's rows: at once when all of them came with the detail, else from the server
async function loadJournalDay(d) {
  const seq = ++journal.seq, { sel, counts } = journal;
  const rows = sel ? d.episodes.filter(e => e.day === sel) : null;
  const partial = sel && rows.length < counts[sel];
  journal.rows = partial ? null : rows;
  if (!partial) return;
  const current = () => seq === journal.seq && d === state.detail && state.sel === d.chat && journal.detail === d;
  try {
    const res = await api(`/api/agent/episodes?c=${encodeURIComponent(d.chat)}&day=${sel}`);
    if (!current()) return;
    journal.rows = res.episodes.reverse();
    const feed = $(".mem-feed");  // only the list: a search being typed keeps its caret
    if (feed) feed.innerHTML = journalFeed(d);
  } catch (e) {
    if (!current()) return;
    journal.sel = "";
    toast("读取日志失败：" + e.message);
    if (state.tab === "episodes") redrawList();
  }
}

const logIcon = src => UI_ICONS[{auto:"chat",voice_summary:"group",daily:"sun"}[src] || "book"];
const logSource = e => `<span class="mem-meta">${logIcon(e.source_type)}${esc(LOG_KINDS[e.source_type] || e.source_type)}</span>`;
function logTime(t, date = false) {
  if (!t) return "";
  return new Intl.DateTimeFormat("zh-CN", {timeZone: state.detail.timezone, hourCycle:"h23", hour:"2-digit", minute:"2-digit",
    ...(date ? {year:"numeric",month:"2-digit",day:"2-digit"} : {})}).format(new Date(t * 1000));
}
// split as the server splits a query (store.py _QUERY_SPLIT), so every hit is marked
const logTerms = () => chatSearchTerms((state.searchRes?.q || "").replace(/[\s,，。、;；:：?!？！/()（）\[\]【】"'“”‘’]+/g, " "));
function logCard(e, showDate = false) {
  const terms = logTerms();
  return `<article class="card mem-story"><button type="button" class="mem-hit" onclick="compareEpisode(${e.id})" aria-haspopup="dialog" aria-label="对照原文 · ${esc(e.title)}">
    <span class="mem-copy"><span class="bar"><b>${hlEsc(e.title, terms)}</b><span class="muted">${showDate ? esc(e.day) : logTime(e.period_end)}</span></span>
      <span class="mem-clamp">${hlEsc(e.summary, terms)}</span>
      <span class="mem-tags">${logSource(e)}<span class="truncate">${hlEsc(e.entities, terms)}</span></span>
    </span>${CHEV_SVG}</button></article>`;
}
function logMessages(messages) {
  const terms = logTerms();
  return messages.map(m => `<div class="mem-message"><div class="muted">${m.role === "assistant" ? "机器人 · " : ""}${logTime(m.time, true)}</div>
    <div>${hlEsc(m.text, terms)}</div></div>`).join("");
}
function findEpisode(id) {
  const dayRows = journal.detail === state.detail && journal.rows;
  return (state.searchRes?.episodes || dayRows || state.detail.episodes).find(e => e.id === id);
}

async function compareEpisode(id) {
  const e = findEpisode(id), d = state.detail;
  if (!e) return;
  const start = logTime(e.period_start, true), end = logTime(e.period_end, true);
  const range = start === end ? start : start + " – " + (start.slice(0,10) === end.slice(0,10) ? logTime(e.period_end) : end);
  const save = await uiForm({title: "日志详情", cancelText:"关闭", okText:"记为核心记忆",
    html: `<div class="mem-compare"><div class="mem-summary">
      ${logSource(e)}<p class="muted">${range} · ${esc(d.timezone)}</p><h3>${hlEsc(e.title, logTerms())}</h3>
      <p>${hlEsc(e.summary, logTerms())}</p><p class="muted">${esc(e.entities)}</p>
      ${rowBtn("删除摘要", `dropEpisode(${id})`, "danger sm")}</div>
      <div class="mem-original"><b>同时段聊天原文</b><div id="memText"></div>
        <button type="button" class="ios-btn" id="memNext" onclick="loadEpisodeText(${id}, this)">加载原文</button></div></div>`,
    ready: () => loadEpisodeText(id, $("#memNext")) });
  if (save && state.detail?.chat === d.chat) newFact(null, e.summary);
}
// 删除摘要 asks in the same dialog: 取消 goes back to the summary
async function dropEpisode(id) {
  if (!(await delEpisode(id))) compareEpisode(id);
}
async function loadEpisodeText(id, btn) {
  const box = $("#memText"), offset = box.childElementCount;
  btn.disabled = true;
  btn.textContent = "读取中…";
  try {
    const r = await api(`/api/agent/episode/messages?c=${encodeURIComponent(state.detail.chat)}&id=${id}&offset=${offset}`);
    if (box !== $("#memText")) return;
    if (!offset && !r.messages.length) box.innerHTML = '<p class="muted">这段时间没有可查看的聊天原文。</p>';
    else box.insertAdjacentHTML("beforeend", logMessages(r.messages));
    btn.hidden = !r.more;
    btn.textContent = "加载更多";
  } catch {
    btn.textContent = "读取失败，点击重试";
  } finally { btn.disabled = false; }
}
