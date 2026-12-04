// 系统设定 → 统计: model calls and tokens (/api/agent/usage).
// ---- 统计 panel: model calls & tokens (/api/agent/usage) ----
const fmtNum = n => n.toLocaleString("en-US");
const _compact = new Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 3 });
const fmtTok = n => _compact.format(n);
const fmtBig = n => n < 1e6 ? fmtNum(Math.round(n)) : fmtTok(n);  // KPI values: exact below a million
function fmtPct(part, whole) {
  if (!whole) return "0%";
  const p = part / whole * 100;
  return p >= 10 ? p.toFixed(0) + "%" : p >= 1 ? p.toFixed(1) + "%" : p > 0 ? "<1%" : "0%";
}
const fmtLat = ms => !ms ? "—" : ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : ms + "ms";
const kindChip = k => `<span class="chip ${k === "plugin" ? "plug" : "built"}">${k === "plugin" ? "插件" : "内置"}</span>`;
const hasStatsFilter = () => ["day", "kind", "feature", "model", "chat"].some(k => state.statsQ[k]);
// A filter button: sets `key` to `val`, or clears it when it is already set to it.
const toggleFilter = (key, val) => ({ [key]: state.statsQ[key] === val ? "" : val });
const patchAttrs = patch => `data-patch="${esc(JSON.stringify(patch))}" onclick="applyStatsPatch(this)"`;
const applyStatsPatch = el => setStatsQuery(JSON.parse(el.dataset.patch));
const pinStatsDay = day => setStatsQuery(toggleFilter("day", day));
// The five columns every breakdown table ends with: calls, input, output, total, average latency.
const latTitle = x => `P50 ${fmtLat(x.p50_latency_ms)} · P95 ${fmtLat(x.p95_latency_ms)} · 最慢 ${fmtLat(x.max_latency_ms)}`;
const NUM_HEAD = '<th class="num">次数</th><th class="num">输入</th><th class="num">输出</th><th class="num">合计</th><th class="num">均耗</th>';
const numCells = x => `<td class="num">${fmtNum(x.calls)} 次</td><td class="num">${fmtTok(x.input_tokens)}</td>`
  + `<td class="num">${fmtTok(x.output_tokens)}</td><td class="num"><b>${fmtTok(x.total_tokens)}</b></td>`
  + `<td class="num muted" title="${latTitle(x)}">${fmtLat(x.avg_latency_ms)}</td>`;

async function loadStats() {
  const q = Object.entries(state.statsQ).filter(([, v]) => v !== "");
  state.stats = await api("/api/agent/usage?" + new URLSearchParams(q));
}

// 系统设定 → 用量统计: the pane (SYS_VIEWS in core.js) holds #statsPane, which renderStatsView fills
function rerenderStats() {
  if (state.view !== "system" || state.sysTab !== "stats") return;
  renderSidebar();
  renderSystemHeader();
  if ($("#statsPane")) renderStatsView();
  else renderSystemTab();
}

// Change what the server is asked for. Picking a kind drops a feature of the other kind.
async function setStatsQuery(patch) {
  const q = Object.assign(state.statsQ, patch);
  if ("kind" in patch && q.kind && !q.feature.startsWith(q.kind + ":")) q.feature = "";
  try { await loadStats(); } catch (e) { toast("加载统计失败: " + e.message); }
  rerenderStats();
}

// Change only how it is shown. Counted in calls, there is no input / output split.
function setStatsUI(patch) {
  const u = Object.assign(state.statsUI, patch);
  if (u.metric === "calls" && u.stack === "io") u.stack = "model";
  renderStatsView();
}

function _niceScale(maxVal) {
  if (maxVal <= 0) return { max: 4, ticks: [0, 1, 2, 3, 4] };
  const rawStep = maxVal / 4;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * mag;
  const top = Math.ceil(maxVal / step) * step;
  const ticks = [];
  for (let v = 0; v <= top + step * 0.01; v += step) ticks.push(Math.round(v * 1000) / 1000);
  return { max: top, ticks };
}

// The chart's stacked series: each bar split by input/output, kind, or the top 7 models / features + 其他.
function chartSeries(d) {
  const { metric, stack } = state.statsUI;
  const isHour = d.range.granularity === "hour";
  const buckets = isHour ? d.hourly : d.daily;
  if (metric === "latency") {  // one bar per bucket: its average; the P95 is drawn as a tick
    const series = [{ id: "avg", label: "平均耗时", color: "var(--u-plug)", total: 0 }];
    const rows = buckets.map(b => ({ bucket: b, total: b.avg_latency_ms, p95: b.p95_latency_ms,
                                     segs: b.avg_latency_ms ? [{ ...series[0], val: b.avg_latency_ms }] : [] }));
    return { isHour, metric, stack, series, rows };
  }
  const field = metric === "calls" ? "calls" : "total_tokens";
  const pick = groups => Object.fromEntries(Object.entries(groups).map(([k, v]) => [k, v[field]]));
  const split = {
    io: b => ({ input: b.input_tokens, output: b.output_tokens }),
    kind: b => pick(b.by_kind),
    model: b => pick(b.by_model),
    feature: b => pick(b.by_feature),
  }[stack];
  const vals = buckets.map(split);
  const totals = {};
  for (const v of vals) for (const [k, x] of Object.entries(v)) totals[k] = (totals[k] || 0) + x;

  const fixed = {
    io: [["input", "输入 Token (Input)", "--u-in"], ["output", "输出 Token (Output)", "--u-out"]],
    kind: [["builtin", "内置功能", "--u-built"], ["plugin", "插件", "--u-plug"]],
  }[stack];
  let series;
  if (fixed) {
    series = fixed.map(([id, label, color]) => ({ id, label, color: `var(${color})`, total: totals[id] || 0 }));
  } else {
    const featLabel = Object.fromEntries(d.options.features.map(f => [f.key, (f.kind === "plugin" ? "插件 · " : "") + f.label]));
    const ranked = Object.entries(totals).filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]);
    series = ranked.slice(0, 7).map(([id, total], i) =>
      ({ id, total, color: `var(--s${i + 1})`, label: stack === "feature" ? featLabel[id] || id : id }));
    const rest = ranked.slice(7);
    if (rest.length) series.push({ id: "__other__", label: `其他 (${rest.length})`, color: "var(--u-other)",
                                   total: rest.reduce((a, [, v]) => a + v, 0), keys: rest.map(([k]) => k) });
  }
  const rows = buckets.map((bucket, i) => {
    const segs = series.map(s => ({ ...s, val: s.keys ? s.keys.reduce((a, k) => a + (vals[i][k] || 0), 0) : vals[i][s.id] || 0 }))
      .filter(s => s.val > 0);
    return { bucket, segs, total: segs.reduce((a, s) => a + s.val, 0) };
  });
  return { isHour, metric, stack, series, rows };
}

let _chart = null;
// Redraw the chart when its column changes width, so text stays 11px instead of scaling with a viewBox.
const _chartRO = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(entries => {
  for (const e of entries) if (Math.round(e.target.clientWidth) !== Number(e.target.dataset.w)) drawStatsChart();
});

function drawStatsChart() {
  const wrap = $("#statsChartWrap");
  if (!wrap || !_chart) return;
  const W = Math.round(wrap.clientWidth);
  if (!W) return;
  wrap.dataset.w = W;
  wrap.innerHTML = chartSvg(W, wrap.clientHeight) + '<div class="chart-tip" id="statsChartTip"></div>';
}

function chartSvg(W, H) {
  const { isHour, metric, series, rows } = _chart;
  const n = rows.length;
  const padL = 44, padR = 64, padT = 12, padB = 28;
  const plotW = Math.max(1, W - padL - padR), plotH = Math.max(1, H - padT - padB);
  const isLat = metric === "latency";
  const maxRaw = Math.max(0, ...rows.map(r => isLat ? Math.max(r.total, r.p95) : r.total));
  const { max: yMax, ticks } = _niceScale(maxRaw);
  const fmtY = isLat ? (v => !v ? "0" : v >= 1000 ? +(v / 1000).toFixed(1) + "s" : v + "ms")  // ticks: 15s, 2.5s, 500ms
    : metric === "calls" ? fmtNum : fmtTok;
  const colW = plotW / n;
  const barW = Math.max(3, Math.min(34, colW * 0.62));
  const yOf = v => padT + plotH - v / yMax * plotH;

  const gridHtml = ticks.map(t => {
    const y = yOf(t).toFixed(1);
    return `<line class="grid-line" x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" opacity="${t === 0 ? 0.9 : 0.45}"/>`
         + `<text class="axis-txt" x="${padL - 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="end">${esc(fmtY(t))}</text>`;
  }).join("");

  // latency: the mean over every timed call in range (bars weighted by their timed calls); otherwise the per-bucket mean
  const timedCalls = rows.reduce((a, r) => a + r.bucket.timed_calls, 0);
  const avgVal = isLat ? (timedCalls ? rows.reduce((a, r) => a + r.total * r.bucket.timed_calls, 0) / timedCalls : 0)
                       : n > 1 ? rows.reduce((a, r) => a + r.total, 0) / n : 0;
  const avgHtml = avgVal > 0 ? (() => {
    const ay = yOf(avgVal).toFixed(1);
    const val = isLat ? fmtLat(Math.round(avgVal))
      : metric === "calls" ? (avgVal < 10 ? avgVal.toFixed(1) : fmtNum(Math.round(avgVal))) : fmtTok(avgVal);
    const x = W - padR + 8;
    return `<line class="avg-line" x1="${padL}" y1="${ay}" x2="${W - padR}" y2="${ay}"/>`
         + `<text class="avg-txt" x="${x}" y="${(Number(ay) - 2).toFixed(1)}">${isLat ? "平均" : isHour ? "时均" : "日均"}</text>`
         + `<text class="avg-txt" x="${x}" y="${(Number(ay) + 11).toFixed(1)}">${esc(val)}</text>`;
  })() : "";

  const stride = Math.max(1, Math.ceil((isHour ? 26 : 42) / colW));  // x labels never collide
  const selIdx = isHour ? -1 : rows.findIndex(r => r.bucket.key === state.statsQ.day);
  const barsHtml = rows.map((r, i) => {
    const b = r.bucket;
    const cx = padL + i * colW + colW / 2;
    const isSel = !isHour && state.statsQ.day === b.key;
    const isWknd = b.weekday === "周六" || b.weekday === "周日";
    let acc = 0;
    const segRects = r.segs.map((seg, si) => {
      const y1 = yOf(acc);
      acc += seg.val;
      const h = Math.max(1.2, y1 - yOf(acc));
      const x = cx - barW / 2, y = y1 - h;
      const attrs = `class="bar-seg" data-sid="${esc(seg.id)}" style="fill:${seg.color}"`;
      if (si < r.segs.length - 1) {
        return `<rect ${attrs} x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}"/>`;
      }
      // the top segment: only its top two corners are round, so it sits flush on the one below
      const rr = Math.min(3, barW / 3, h), f = v => v.toFixed(1);
      return `<path ${attrs} d="M${f(x)},${f(y + h)}V${f(y + rr)}A${rr},${rr} 0 0 1 ${f(x + rr)},${f(y)}`
           + `H${f(x + barW - rr)}A${rr},${rr} 0 0 1 ${f(x + barW)},${f(y + rr)}V${f(y + h)}Z"/>`;
    }).join("");
    // counted back from the newest bar, which always gets one; the locked day's neighbours give way to it
    const xLbl = isSel || ((n - 1 - i) % stride === 0 && (selIdx < 0 || Math.abs(i - selIdx) >= stride))
      ? `<text class="axis-txt ${isSel ? 'sel' : ''} ${isWknd ? 'wknd' : ''}" x="${cx.toFixed(1)}" y="${H - 8}" text-anchor="middle">${esc(isHour ? b.key : b.label)}</text>`
      : "";
    // the P95 tick; above the bar (the usual case) a dashed stem joins them, inside it (a few very slow calls) it stands alone
    const p95Tick = isLat && r.p95 > 0 && r.p95 !== r.total
      ? `<line class="p95-tick" x1="${(cx - barW / 2).toFixed(1)}" x2="${(cx + barW / 2).toFixed(1)}" y1="${yOf(r.p95).toFixed(1)}" y2="${yOf(r.p95).toFixed(1)}"/>`
        + (r.p95 > r.total ? `<line class="p95-stem" x1="${cx.toFixed(1)}" x2="${cx.toFixed(1)}" y1="${yOf(r.p95).toFixed(1)}" y2="${yOf(r.total).toFixed(1)}"/>` : "") : "";
    return `
      <rect class="col-bg ${isSel ? 'sel' : ''}" x="${(padL + i * colW).toFixed(1)}" y="${padT}" width="${colW.toFixed(1)}" height="${plotH}"
        onmouseenter="showChartTip(event, ${i})" onmousemove="moveChartTip(event)" onmouseleave="hideChartTip()"
        ${isHour ? '' : `onclick="pinStatsDay('${esc(b.key)}')"`}/>
      ${segRects}${p95Tick}${xLbl}`;
  }).join("");

  return `<svg id="statsChartSvg" class="chart-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="模型用量图">
      ${gridHtml}${barsHtml}${avgHtml}
    </svg>`;
}

// The legend; the chart itself is drawn by drawStatsChart once the wrap has a width.
function renderChartLegend(d) {
  const { metric, stack, series } = _chart = chartSeries(d);
  if (metric === "latency") {
    const s = d.summary;
    return `<div class="chart-legend legend-static" style="margin:8px 0 0">
      <span><i class="sw-dot" style="background:var(--u-plug)"></i>平均耗时 <span class="muted">${fmtLat(s.avg_latency_ms)}</span></span>
      <span><i class="sw-dot" style="background:var(--u-out);height:2px;border-radius:0"></i>P95 <span class="muted">${fmtLat(s.p95_latency_ms)}</span></span>
      <span class="muted">${state.statsQ.day ? `${esc(state.statsQ.day)} · ` : ""}P50 ${fmtLat(s.p50_latency_ms)} · 最慢 ${fmtLat(s.max_latency_ms)}</span>
    </div>`;
  }
  const fmtY = metric === "calls" ? fmtNum : fmtTok;
  const grandTot = series.reduce((a, s) => a + s.total, 0);
  const filterKey = stack === "io" ? null : stack;  // kind / model / feature are also query filters
  const legHtml = series.map(s => `
    <span class="leg-item" data-sid="${esc(s.id)}" onmouseenter="hlChartSeries(this.dataset.sid)" onmouseleave="hlChartSeries('')"
      ${filterKey && !s.keys ? patchAttrs(toggleFilter(filterKey, s.id)) + ' title="点击筛选该项"' : ''}>
      <i class="sw-dot" style="background:${s.color}"></i>
      <span>${esc(s.label)}</span>
      <span class="muted">${esc(fmtY(s.total))} (${fmtPct(s.total, grandTot)})</span>
    </span>`).join("");

  return `<div class="chart-legend">${legHtml}</div>`;
}

function hlChartSeries(sid) {
  const svg = $("#statsChartSvg");
  if (!svg) return;
  svg.classList.toggle("dim-mode", Boolean(sid));
  svg.querySelectorAll(".bar-seg").forEach(el => el.classList.toggle("hl", el.dataset.sid === sid));
}

function showChartTip(ev, idx) {
  const { isHour, metric, rows } = _chart;
  const { bucket: b, segs, total } = rows[idx];
  const tip = $("#statsChartTip");
  const hourDay = state.stats.range.selected_day || state.stats.range.today;
  const title = isHour ? `${hourDay} ${b.label}–${b.key}:59` : `${b.key} ${b.weekday}`;
  const fmtV = metric === "calls" ? fmtNum : fmtTok;
  const segRows = metric === "latency" ? "" : [...segs].reverse().map(s => `
    <div class="t-row">
      <span class="t-lbl"><i class="t-dot" style="background:${s.color}"></i>${esc(s.label)}</span>
      <span><b>${esc(fmtV(s.val))}</b> <span class="muted">${fmtPct(s.val, total)}</span></span>
    </div>`).join("");
  tip.innerHTML = `
    <div class="t-head"><span>${esc(title)}</span><span>${b.calls} 次${b.errors ? ` <span style="color:var(--warn)">(${b.errors}失败)</span>` : ""}</span></div>
    <div class="t-kpis">
      <div>输入：<b>${fmtTok(b.input_tokens)}</b>${b.cached_tokens ? ` <span class="muted">(缓存 ${fmtPct(b.cached_tokens, b.input_tokens)})</span>` : ""}</div>
      <div>输出：<b>${fmtTok(b.output_tokens)}</b></div>
      <div>合计：<b>${fmtTok(b.total_tokens)}</b></div>
      <div>插件/内置：${b.by_kind.plugin.calls} / ${b.by_kind.builtin.calls}</div>
      <div>均耗：<b>${fmtLat(b.avg_latency_ms)}</b></div>
      <div>P95：<b>${fmtLat(b.p95_latency_ms)}</b></div>
      ${metric === "latency" ? `<div>P50：<b>${fmtLat(b.p50_latency_ms)}</b></div><div>最慢：<b>${fmtLat(b.max_latency_ms)}</b></div>` : ""}
    </div>
    ${segRows || (!b.calls ? '<div class="muted">该时段无调用</div>'
      : metric === "latency" && !b.avg_latency_ms ? '<div class="muted">该时段的调用均未计时</div>' : "")}
    ${!isHour && b.calls ? '<div class="muted" style="margin-top:5px;font-size:11px">点击柱子查看当天分时用量</div>' : ''}`;
  tip.style.display = "block";
  moveChartTip(ev);
}

function moveChartTip(ev) {
  const wrap = $("#statsChartWrap"), tip = $("#statsChartTip");
  if (tip.style.display !== "block") return;
  const rect = wrap.getBoundingClientRect();
  const tw = tip.offsetWidth, th = tip.offsetHeight;
  let x = ev.clientX - rect.left + 14;
  if (x + tw > rect.width - 6) x = Math.max(4, ev.clientX - rect.left - tw - 14);
  const y = Math.max(4, Math.min(ev.clientY - rect.top - th / 2, rect.height - th - 4));
  tip.style.left = x + "px";
  tip.style.top = y + "px";
}

function hideChartTip() {
  $("#statsChartTip").style.display = "none";
}

// mode: "tokens" (input / output split), "calls" or "latency" (average bar, P95 tick)
function ioBar(x, maxVal, mode) {
  if (mode === "latency") {  // average as the bar, P95 as a tick, both on the slowest P95's scale
    const pc = v => maxVal > 0 ? Math.min(100, v / maxVal * 100) : 0;
    return `<div class="bd-bar lat" title="${latTitle(x)}"><span class="seg-lat" style="width:${pc(x.avg_latency_ms).toFixed(1)}%"></span>
      ${x.p95_latency_ms ? `<i class="p95" style="left:${pc(x.p95_latency_ms).toFixed(1)}%"></i>` : ""}</div>`;
  }
  const byCalls = mode === "calls";
  const v = byCalls ? x.calls : x.total_tokens;
  const w = maxVal > 0 && v > 0 ? Math.max(2, v / maxVal * 100) : 0;
  if (byCalls) return `<div class="bd-bar"><span class="seg-call" style="width:${w.toFixed(1)}%"></span></div>`;
  const wIn = v > 0 ? x.input_tokens / v * w : 0;
  return `<div class="bd-bar" title="输入 ${fmtNum(x.input_tokens)} / 输出 ${fmtNum(x.output_tokens)}">
    <span class="seg-in" style="width:${wIn.toFixed(2)}%"></span><span class="seg-out" style="width:${(w - wIn).toFixed(2)}%"></span>
  </div>`;
}

// The 按模型 / 按功能 cards: sort by tokens or calls, rows with a share, a bar, a meta line and a sub-table.
function sortedRows(list) {
  const byCalls = state.statsUI.sort === "calls";
  if (state.statsUI.sort === "latency") return [...list].sort((a, b) => b.avg_latency_ms - a.avg_latency_ms || b.calls - a.calls);
  return [...list].sort((a, b) => byCalls ? b.calls - a.calls || b.total_tokens - a.total_tokens
                                          : b.total_tokens - a.total_tokens || b.calls - a.calls);
}

function bdRow(x, { name, title = "", filter, active, meta, sub, panel, max }) {
  const byCalls = state.statsUI.sort === "calls";
  const v = byCalls ? x.calls : x.total_tokens;
  const all = byCalls ? state.stats.summary.calls : state.stats.summary.total_tokens;
  return `
    <div class="bd-row ${active ? 'active-filter' : ''}">
      <div class="bd-head">
        <span class="bd-name" title="${esc(title)}">${name}</span>
        <span class="bd-val">${state.statsUI.sort === "latency"
          ? `<b>${fmtLat(x.avg_latency_ms)}</b><span class="muted">P95 ${fmtLat(x.p95_latency_ms)}</span>`
          : `<b>${byCalls ? fmtNum(v) + " 次" : fmtTok(v)}</b><span class="muted">${fmtPct(v, all)}</span>`}
          <button type="button" class="bd-act-btn" ${patchAttrs(filter)}>${active ? '取消筛选' : '筛选'}</button>
        </span>
      </div>
      ${ioBar(x, max, state.statsUI.sort)}
      <div class="bd-meta">${meta}</div>
      ${sub.rows.length ? `
        <details style="margin-top:5px" ${panelAttrs(panel)}>
          <summary class="muted" style="cursor:pointer;font-size:11.5px">${sub.title}（${sub.rows.length} 项）</summary>
          <div class="bd-sub"><table><tr>${sub.head}${NUM_HEAD}</tr>${sub.rows.join("")}</table></div>
        </details>` : ""}
    </div>`;
}

const maxOf = list => Math.max(0, ...list.map(x => ({ calls: x.calls, latency: Math.max(x.avg_latency_ms, x.p95_latency_ms) })[state.statsUI.sort] ?? x.total_tokens));

function uiSeg(key, opts) {
  return `<span class="seg">${opts.map(([v, label]) =>
    `<button class="${state.statsUI[key] === v ? 'on' : ''}" onclick="setStatsUI({${key}: '${v}'})">${label}</button>`).join("")}</span>`;
}

function renderStatsModels(d) {
  const models = sortedRows(d.by_model);
  const rows = models.map(m => bdRow(m, {
    max: maxOf(models),
    name: `<code>${esc(m.model)}</code> <span class="chip">${esc(m.provider_label)}</span>
           ${m.api_labels.map(a => `<span class="muted" style="font-weight:400;font-size:11px">${esc(a)}</span>`).join(" ")}`,
    filter: toggleFilter("model", m.model),
    active: state.statsQ.model === m.model,
    meta: `<span>调用 <b>${fmtNum(m.calls)}</b> 次${m.errors ? ` <span style="color:var(--warn)">(${m.errors} 失败)</span>` : ""}</span>
           <span>输入 ${fmtTok(m.input_tokens)}${m.cached_tokens ? `（缓存 ${fmtPct(m.cached_tokens, m.input_tokens)}）` : ""}</span>
           <span>输出 ${fmtTok(m.output_tokens)}${m.reasoning_tokens ? `（思考 ${fmtTok(m.reasoning_tokens)}）` : ""}</span>
           ${m.avg_latency_ms ? `<span title="${latTitle(m)}">均耗 ${fmtLat(m.avg_latency_ms)}</span>` : ""}`,
    sub: { title: "功能来源拆解", head: "<th>来源</th>",
           rows: m.features.map(f => `<tr><td>${kindChip(f.kind)}${esc(f.label)}</td>${numCells(f)}</tr>`) },
    panel: `stats|m|${m.model}`,
  })).join("");
  return `
    <div class="card">
      <h3><span>按模型分布</span>${uiSeg("sort", [["tokens", "按 Token"], ["calls", "按次数"], ["latency", "按耗时"]])}</h3>
      ${rows && state.statsUI.sort === "tokens" ? `<div class="legend-static">
        <span><i class="sw-dot" style="background:var(--u-in)"></i>输入 Token</span>
        <span><i class="sw-dot" style="background:var(--u-out)"></i>输出 Token</span>
      </div>` : rows && state.statsUI.sort === "latency" ? `<div class="legend-static">
        <span><i class="sw-dot" style="background:var(--u-plug)"></i>平均耗时</span>
        <span><i class="sw-dot" style="background:var(--u-out);width:2px;border-radius:0"></i>P95</span>
        <span>按平均耗时从慢到快排序</span>
      </div>` : ""}
      ${rows || '<div class="muted">暂无模型调用记录</div>'}
    </div>`;
}

function renderStatsFeatures(d) {
  const byCalls = state.statsUI.sort === "calls";
  const scope = state.statsUI.featScope;
  const { plugin: pk, builtin: bk } = d.by_kind;
  const [pVal, bVal] = byCalls ? [pk.calls, bk.calls] : [pk.total_tokens, bk.total_tokens];
  const ratioTot = pVal + bVal;
  const kindLine = (k, x, val, label) => `<span><i class="sw-dot" style="background:var(--u-${k})"></i>${label}
    <b>${fmtPct(val, ratioTot)}</b><span class="muted">${fmtNum(x.calls)} 次 · ${fmtTok(x.total_tokens)} Token</span></span>`;
  const ratioHtml = ratioTot ? `
    <div class="bd-ratio">
      <div class="bd-ratio-bar">
        <span style="width:${(pVal / ratioTot * 100).toFixed(2)}%;background:var(--u-plug)"></span>
        <span style="width:${(bVal / ratioTot * 100).toFixed(2)}%;background:var(--u-built)"></span>
      </div>
      <div class="bd-ratio-meta">${kindLine("plug", pk, pVal, "插件")}${kindLine("built", bk, bVal, "内置")}</div>
    </div>` : "";

  const feats = sortedRows(d.by_feature.filter(f => scope === "all" || f.kind === scope));
  const row = f => bdRow(f, {
    max: maxOf(feats),
    name: `${kindChip(f.kind)}<span>${esc(f.label)}</span>`,
    title: f.description,
    filter: toggleFilter("feature", f.key),
    active: state.statsQ.feature === f.key,
    meta: `<span>调用 <b>${fmtNum(f.calls)}</b> 次</span><span>输入 ${fmtTok(f.input_tokens)}</span><span>输出 ${fmtTok(f.output_tokens)}</span>`
      + (f.avg_latency_ms ? `<span title="${latTitle(f)}">均耗 ${fmtLat(f.avg_latency_ms)}</span>` : ""),
    sub: { title: "模型与子动作拆解", head: "<th>模型</th><th>动作</th>",
           rows: f.models.map(m => `<tr><td><code>${esc(m.model)}</code></td><td class="muted">${esc(m.action_label || "默认")}</td>${numCells(m)}</tr>`) },
    panel: `stats|f|${f.key}`,
  });
  const group = (label, list) => list.length ? `<div class="bd-group">${label} (${list.length})</div>` + list.map(row).join("") : "";
  const body = !feats.length ? '<div class="muted">暂无插件或内置功能调用记录</div>'
    : scope === "all" ? group("插件", feats.filter(f => f.kind === "plugin")) + group("内置功能", feats.filter(f => f.kind !== "plugin"))
    : feats.map(row).join("");
  return `
    <div class="card">
      <h3><span>按插件 / 内置功能分布</span>${uiSeg("featScope", [["all", "全部"], ["plugin", "仅插件"], ["builtin", "仅内置"]])}</h3>
      ${ratioHtml}${body}
    </div>`;
}

function renderStatsDetailCard(d) {
  const tab = state.statsUI.detailTab;
  let inner;
  if (tab === "daily") {
    const days = [...d.daily].reverse().filter(x => state.statsUI.zeroDays || x.calls);
    const top2 = groups => Object.entries(groups).sort((a, b) => b[1].total_tokens - a[1].total_tokens || b[1].calls - a[1].calls).slice(0, 2);
    const featLabel = Object.fromEntries(d.options.features.map(f => [f.key, f.label]));
    const rows = days.map(x => {
      const sel = state.statsQ.day === x.key;
      return `
        <tr class="day-row ${sel ? 'sel' : ''}" onclick="pinStatsDay('${esc(x.key)}')" title="点击锁定 / 取消锁定当天明细">
          <td style="white-space:nowrap"><b>${esc(x.key)}</b><div class="cell-sub">${esc(x.weekday)}${sel ? ' · <span style="color:var(--accent)">已锁定</span>' : ''}</div></td>
          <td class="num"><b>${fmtNum(x.calls)}</b>${x.errors ? ` <span style="color:var(--warn)">(${x.errors}错)</span>` : ''}<div class="cell-sub">插件 ${x.by_kind.plugin.calls} · 内置 ${x.by_kind.builtin.calls}</div></td>
          <td class="num">${fmtTok(x.input_tokens)}${x.cached_tokens ? `<div class="muted" style="font-size:11px">缓存 ${fmtPct(x.cached_tokens, x.input_tokens)}</div>` : ""}</td>
          <td class="num">${fmtTok(x.output_tokens)}${x.reasoning_tokens ? `<div class="muted" style="font-size:11px">思考 ${fmtTok(x.reasoning_tokens)}</div>` : ""}</td>
          <td class="num"><b>${fmtTok(x.total_tokens)}</b></td>
          <td><div class="top-list">${top2(x.by_feature).map(([k, v]) =>
            `<span class="ti">${kindChip(k.split(":")[0])}<span>${esc(featLabel[k] || k)}</span><span class="v">${fmtTok(v.total_tokens)}</span></span>`).join("")}</div></td>
          <td><div class="top-list">${top2(x.by_model).map(([m, v]) =>
            `<span class="ti"><code>${esc(m)}</code><span class="v">${fmtTok(v.total_tokens)}</span></span>`).join("")}</div></td>
        </tr>`;
    }).join("");
    inner = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <span class="muted">按日期倒序 · 点击任意日期行可锁定查看当天各模型与功能分布</span>
        ${switchHtml(state.statsUI.zeroDays, 'onchange="setStatsUI({zeroDays: this.checked})"', { text: "显示无调用日期" })}
      </div>
      ${rows ? `<div class="tbl-scroll"><table class="day-tbl"><tr><th>日期</th><th class="num">调用次数</th><th class="num">输入</th><th class="num">输出</th><th class="num">合计</th><th>主要功能</th><th>主要模型</th></tr>${rows}</table></div>`
             : '<div class="muted">该范围内暂无按日数据</div>'}`;
  } else if (tab === "chat") {
    const max = Math.max(0, ...d.by_chat.map(c => c.total_tokens));
    const rows = d.by_chat.map(c => {
      const val = c.chat || "__global__";
      const active = state.statsQ.chat === val;
      return `
        <tr class="${active ? 'sel' : ''}">
          <td><b>${esc(c.name)}</b>${c.chat ? `<div class="muted" style="font-size:11px">${esc(c.chat)}</div>` : ''}</td>
          <td style="width:28%">${ioBar(c, max, "tokens")}</td>
          ${numCells(c)}
          <td style="white-space:nowrap"><button type="button" class="bd-act-btn" ${patchAttrs(toggleFilter("chat", val))}>${active ? '取消筛选' : '只看此会话'}</button></td>
        </tr>`;
    }).join("");
    inner = rows ? `<div class="tbl-scroll"><table><tr><th>会话</th><th>输入 / 输出占比</th>${NUM_HEAD}<th></th></tr>${rows}</table></div>`
                 : '<div class="muted">暂无会话分布数据</div>';
  } else {
    // a list, not a table, so it always fits its card: 7 columns when there is room, else 时间 and 会话 down the
    // left and two lines (功能 · 输入/输出, then 模型 · 耗时); long names end in … with the full text as the tooltip.
    // Today's calls show only the time; the API is the model's tooltip; a failed call is tinted and has a red dot
    // whose tooltip is the error.
    const sameDay = d.range.selected_day || d.range.today;
    const callTime = t => t.slice(0, 10) === sameDay ? t.slice(11) : t.slice(5, 16);
    const tokTip = r => `输入 ${fmtNum(r.input_tokens)}${r.cached_tokens ? `（缓存命中 ${fmtNum(r.cached_tokens)}）` : ""}`
      + ` · 输出 ${fmtNum(r.output_tokens)}${r.reasoning_tokens ? `（思考 ${fmtNum(r.reasoning_tokens)}）` : ""}`;
    const rows = d.recent.map(r => {
      const feat = `${r.feature_label}${r.action_label ? ` ${r.action_label}` : ""}`;
      return `
      <div class="call${r.ok ? "" : " err"}">
        <span class="c-time muted" title="${esc(r.time_local)}">${esc(callTime(r.time_local))}</span>
        <span class="c-chat" title="${esc(r.chat_name)}">${esc(r.chat_name)}</span>
        <span class="c-feat" title="${esc(feat)}">${kindChip(r.kind)}${esc(r.feature_label)}${r.action_label ? ` <span class="muted">${esc(r.action_label)}</span>` : ""}</span>
        <span class="c-model" title="${esc(`${r.model} · ${r.api_label}`)}"><code>${esc(r.model)}</code></span>
        <span class="c-tok num" title="${esc(tokTip(r))}">${fmtTok(r.input_tokens)} <span class="muted">/</span> ${fmtTok(r.output_tokens)}</span>
        <span class="c-lat num muted">${fmtLat(r.latency_ms)}</span>
        <span class="c-st" title="${esc(r.ok ? "成功" : r.error ? `失败：${r.error}` : "失败")}"><span class="dot ${r.ok ? "green" : "red"}"></span></span>
      </div>`;
    }).join("");
    inner = rows
      ? `<div class="calls${d.recent.some(r => r.time_local.slice(0, 10) !== sameDay) ? " dated" : ""}"><div class="call calls-head"><span class="c-time">时间</span><span class="c-chat">会话</span><span class="c-feat">功能 / 插件</span><span class="c-model">模型</span><span class="c-tok num">输入 / 输出</span><span class="c-lat num">耗时</span><span class="c-st"></span></div>${rows}</div>`
      : '<div class="muted">暂无最近调用记录</div>';
  }
  return `
    <div class="card">
      <h3><span>明细与下钻</span>${uiSeg("detailTab", [["daily", "按日期明细"], ["chat", "按会话分布"], ["recent", `最近调用 (${d.recent.length})`]])}</h3>
      ${inner}
    </div>`;
}

// 系统设定 → 用量统计's title, with 重置筛选 / 刷新 on its right
const statsHead = () => pageHead("用量统计", "每次模型调用的次数、Token 用量与耗时", `<span class="sf-actions">
    ${hasStatsFilter() ? `<button type="button" class="sf-link" onclick="setStatsQuery({day: '', kind: '', feature: '', model: '', chat: ''})">× 重置筛选</button>` : ''}
    <button type="button" class="sf-link" onclick="selectStats()" title="重新读取统计">↻ 刷新</button></span>`);

function renderStatsView() {
  const b = $("#statsPane") || bodyEl();
  const d = state.stats;
  _chartRO?.disconnect();
  if (!d) { b.innerHTML = statsHead() + '<div class="empty">加载统计数据…</div>'; return; }
  if (d.fetchError) { b.innerHTML = statsHead() + `<div class="empty">读取统计失败：${esc(d.fetchError)}</div>`; return; }
  const q = state.statsQ;

  const option = (val, label, cur) => `<option value="${esc(val)}" ${cur === val ? 'selected' : ''}>${esc(label)}</option>`;
  const featGroup = (label, plugin) => {
    const opts = d.options.features.filter(f => (f.kind === "plugin") === plugin);
    return opts.length ? `<optgroup label="${label}">${opts.map(f => option(f.key, f.label, q.feature)).join("")}</optgroup>` : "";
  };
  const ranges = [[1, "今天"], [7, "近 7 天"], [14, "近 14 天"], [30, "近 30 天"], [0, "全部"]];
  // two rows: the time range and the source, then function, model and chat in equal widths (重置 / 刷新: statsHead)
  const filterBar = `
    <div class="stats-filters">
      <div class="sf-row">
        <span class="seg">${ranges.map(([dd, label]) =>
          `<button class="${q.days === dd && !q.day ? 'on' : ''}" onclick="setStatsQuery({days: ${dd}, day: ''})">${label}</button>`).join("")}</span>
        <span class="seg">${[["", "全部来源"], ["plugin", "插件"], ["builtin", "内置功能"]].map(([k, label]) =>
          `<button class="${q.kind === k ? 'on' : ''}" onclick="setStatsQuery({kind: '${k}'})">${label}</button>`).join("")}</span>
        ${q.day ? `<span class="pin-chip">仅看 ${esc(q.day)} <button type="button" onclick="pinStatsDay('${esc(q.day)}')" title="取消锁定日期">×</button></span>` : ''}
      </div>
      <div class="sf-row sf-pick">
        <select onchange="setStatsQuery({feature: this.value})" title="按插件或内置功能筛选">
          <option value="">全部功能 / 插件</option>
          ${featGroup("插件", true)}${featGroup("内置功能", false)}
        </select>
        <select onchange="setStatsQuery({model: this.value})" title="按模型筛选">
          <option value="">全部模型</option>
          ${d.options.models.map(m => option(m.model, `${m.model} (${m.provider_label})`, q.model)).join("")}
        </select>
        <select onchange="setStatsQuery({chat: this.value})" title="按会话筛选">
          <option value="">全部会话</option>
          ${d.options.chats.map(c => option(c.chat || "__global__", c.name, q.chat)).join("")}
        </select>
      </div>
    </div>`;

  const s = d.summary;
  const { plugin: pk, builtin: bk } = d.by_kind;
  const inPct = s.total_tokens ? s.input_tokens / s.total_tokens * 100 : 0;
  const scopeLbl = q.day || (q.days === 1 ? "今日" : q.days === 0 ? "累计" : `近 ${q.days} 天`);
  const kpi = (label, dot, val, foot, aside = "", exact = 0) => `
    <div class="kpi">
      <div class="k-lbl">${dot ? `<i class="sw-dot" style="background:var(${dot})"></i>` : ""}<span>${label}</span></div>
      <div class="k-val"${exact >= 1e6 ? ` title="${fmtNum(exact)}"` : ""}>${val}${aside ? `<small>${aside}</small>` : ""}</div>
      <div class="k-foot">${foot}</div>
    </div>`;
  const perDay = s.range_days > 1;
  const top = list => [...list].sort((a, b) => b.total_tokens - a.total_tokens)[0];  // the biggest token user
  const topFeat = s.total_tokens ? top(d.by_feature) : null, topModel = s.total_tokens ? top(d.by_model) : null;
  const kpiHtml = `
    <div class="kpi-grid">
      ${kpi(`模型调用次数 · ${esc(scopeLbl)}`, "", fmtNum(s.calls), `<div class="k-sub">
        插件 ${fmtNum(pk.calls)} / 内置 ${fmtNum(bk.calls)}${s.errors ? ` · <span style="color:var(--warn)">失败 ${s.errors}</span>` : ''}</div>`,
        perDay ? `日均 ${s.avg_calls_per_day} 次` : "")}
      ${kpi("总 Token", "", fmtBig(s.total_tokens), `
        <div class="mini-split" title="输入 / 输出占比"><span style="width:${inPct.toFixed(1)}%;background:var(--u-in)"></span><span style="width:${s.total_tokens ? (100 - inPct).toFixed(1) : 0}%;background:var(--u-out)"></span></div>
        <div class="k-sub" title="输入 ${fmtNum(s.input_tokens)}${s.cached_tokens ? `（缓存命中 ${fmtPct(s.cached_tokens, s.input_tokens)}）` : ''} / 输出 ${fmtNum(s.output_tokens)}${s.reasoning_tokens ? `（含思考 ${fmtNum(s.reasoning_tokens)}）` : ''}${s.calls ? ` · 平均每次 ${fmtTok(Math.round(s.total_tokens / s.calls))}` : ''}">
          <i class="sw-dot" style="background:var(--u-in)"></i> 输入 ${fmtTok(s.input_tokens)} · <i class="sw-dot" style="background:var(--u-out)"></i> 输出 ${fmtTok(s.output_tokens)}</div>`,
        perDay ? `日均 ${fmtTok(s.avg_tokens_per_day)}` : "", s.total_tokens)}
      ${kpi("平均响应耗时", "", s.avg_latency_ms ? fmtLat(s.avg_latency_ms) : "—",
        `<div class="k-sub">${s.avg_latency_ms ? `P50 ${fmtLat(s.p50_latency_ms)} · 最慢 ${fmtLat(s.max_latency_ms)}` : "—"}</div>`,
        s.avg_latency_ms ? `P95 ${fmtLat(s.p95_latency_ms)}` : "")}
      ${kpi("主要消耗", "", topFeat ? `<span class="k-name" title="${esc(topFeat.label)}">${esc(topFeat.label)}</span>` : "—",
        `<div class="k-sub">${topModel ? `模型 <code>${esc(topModel.model)}</code> ${fmtPct(topModel.total_tokens, s.total_tokens)}` : "—"}</div>`,
        topFeat ? fmtPct(topFeat.total_tokens, s.total_tokens) : "")}
    </div>`;

  if (!s.calls && !hasStatsFilter()) {
    b.innerHTML = statsHead() + filterBar + kpiHtml + `
      <div class="card stats-empty-box">
        <h4>当前时间范围内暂无模型调用记录</h4>
        <p>机器人与管理面板的每次模型调用（OpenAI、火山方舟、OpenRouter、DeepSeek、Gemini 等）都会记下次数与 Input / Output Token，保存在本机。</p>
      </div>`;
    return;
  }

  const u = state.statsUI;
  const isHour = d.range.granularity === "hour";
  const hourDay = d.range.selected_day || d.range.today;
  const isTodayHour = hourDay === d.range.today;
  const hourWd = d.daily.find(x => x.key === hourDay)?.weekday || "";
  const stacks = [...(u.metric === "tokens" ? [["io", "输入/输出"]] : []), ["model", "模型"], ["feature", "功能"], ["kind", "插件/内置"]];
  const tzLbl = d.range.tz ? ` · ${esc(d.range.tz)}` : "";
  const chartTitle = u.metric === "latency"
    ? (isHour ? (isTodayHour ? "今日分时耗时" : `${esc(hourDay)} 分时耗时`) : "每日耗时趋势")
    : (isHour ? (isTodayHour ? "今日分时用量" : `${esc(hourDay)} 分时用量`) : "每日用量趋势");
  const chartSub = isHour
    ? `${esc(hourDay)}${hourWd ? ` ${esc(hourWd)}` : ""} · 按小时${tzLbl}`
    : `${esc(d.range.start_day)} 至 ${esc(d.range.end_day)}${tzLbl} · 点击柱子查看当天分时用量`;
  const chartCard = `
    <div class="card">
      <div class="chart-head">
        <h3>
          <span>${chartTitle}</span>
          ${d.range.selected_day ? `<button type="button" class="sf-link" onclick="pinStatsDay('${esc(d.range.selected_day)}')">← 返回每日趋势</button>` : ""}
        </h3>
        <div class="ch-sub">${chartSub}</div>
      </div>
      <!-- one toolbar under the title: what the bars measure, then how they are split -->
      <div class="chart-toolbar">
        ${uiSeg("metric", [["tokens", "Token"], ["calls", "次数"], ["latency", "耗时"]])}
        ${u.metric === "latency"
          ? '<span class="lbl">柱高为平均耗时，橙色横线为 P95 · 只统计有计时的调用</span>'
          : `<span class="ct-split"><span class="lbl">拆分</span>${uiSeg("stack", stacks)}</span>`}
      </div>
      <div class="chart-wrap" id="statsChartWrap"></div>
      ${renderChartLegend(d)}
    </div>`;

  b.innerHTML = statsHead() + filterBar + kpiHtml + chartCard
    + `<div class="grid2">${renderStatsModels(d)}${renderStatsFeatures(d)}</div>`
    + renderStatsDetailCard(d);
  drawStatsChart();
  _chartRO?.observe($("#statsChartWrap"));
  markScrollFades(b);
}

// A table wider than its card fades out on the side it goes on past (macOS hides the scrollbar), until scrolled there
function markScrollFades(root) {
  for (const el of root.querySelectorAll?.(".tbl-scroll") || []) {
    const update = () => {
      el.classList.toggle("more-r", el.scrollLeft + el.clientWidth < el.scrollWidth - 1);
      el.classList.toggle("more-l", el.scrollLeft > 1);
    };
    if (!el._fades) { el.addEventListener("scroll", update, { passive: true }); el._fades = true; }
    update();
  }
}
window.addEventListener?.("resize", () => { const p = $("#statsPane"); if (p) markScrollFades(p); });
