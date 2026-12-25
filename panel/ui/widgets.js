// Settings controls: what a field is (schema.js, else a plugin's / source's param_meta), its editor (EDITORS:
// read and render), and the inset-grouped building blocks the settings pages are made of.

const fmtTime = t => t ? fullTime(t) : "";
const isTable = v => v !== null && typeof v === "object" && !Array.isArray(v);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const blank = v => v == null || v === "" || (typeof v === "object" && !Object.keys(v).length);  // "", [], {}
const getPath = (o, path) => path.split(".").reduce((x, k) => (isTable(x) ? x[k] : undefined), o);
const hasPath = (o, path) => getPath(o, path) !== undefined;

// An input that isn't finished yet (e.g. a provider picked without model ID): wait quietly.
class Incomplete extends Error {}

// ---- What a field is: schema.js (SYS_SCHEMA / CHAT_SCHEMA), else a plugin's / content source's param_meta ----
const ROLE_FIELD_META = {
  use: { label: "模型" },
  effort: { label: "推理强度", enum: EFFORT_LABELS, seg: true },
  thinking: { label: "深度思考" },
};

// a plugin/source timezone param (list: "tzList") gets the same picker as the chat's 时区; "" = the chat's own
const tzPicker = m => m?.list === "tzList" ? { ...m, enum: { "": "跟随会话时区", ...TZ_ENUM } } : m;

function paramMeta(path) {
  const segs = path.split(".");
  if (segs[0] === "plugins" && segs.length === 3) {
    const list = state.detail?.available_plugins || state.config?.available_plugins || [];
    return tzPicker(list.find(x => x.id === segs[1])?.param_meta?.[segs[2]]);
  }
  // a 系统插件 setting: its table is the source's `section` ("links", "links.xhs", "video"), the rest its key
  const src = state.config?.sources?.find(x => path.startsWith(x.section + ".")
    && x.param_meta?.[path.slice(x.section.length + 1)]);
  if (src) return tzPicker(src.param_meta[path.slice(src.section.length + 1)]);
}

// a number's range comes from the server (wxbot/core/schema.py, in stored units: shown ÷ scale); the page
// states only how to show a setting
function withBounds(path, m) {
  const b = state.config?.bounds?.[path];
  if (!b) return m;
  const k = m.scale || 1;
  return { ...(b.min != null ? { min: b.min / k } : {}), ...(b.max != null ? { max: b.max / k } : {}), ...m };
}

const fieldMeta = (path, field) => withBounds(path, field || paramMeta(path) || {});

function fieldMetaOf(f) {
  const { scope, path } = f.dataset;
  if (path.startsWith("models.")) return ROLE_FIELD_META[path.split(".")[2]] || {};
  if (path.startsWith("providers.") && path.endsWith(".base_url")) return { label: "接口地址" };
  if (path.startsWith("providers.") && path.endsWith(".decisions_url")) return { label: "打分接口地址" };
  return withBounds(path, (scope === "chat" ? CHAT_SCHEMA[path] : SYS_SCHEMA[path]) || paramMeta(path) || {});
}

function detectKind(m, val, def) {
  if (m.kind) return m.kind;
  if (m.enum) return "enum";
  const s = val ?? def;
  if (typeof s === "boolean") return "bool";
  if (typeof s === "number") return Number.isInteger(s) && Number.isInteger(def ?? s) && !m.step && !m.scale ? "int" : "float";
  if (Array.isArray(s)) return "strlist";
  if (isTable(s)) return "json";
  if ([s, def].some(x => /^\d{2}:\d{2}$/.test(x))) return "time";
  return typeof s === "string" && (s.includes("\n") || s.length > 80) ? "longstr" : "str";
}

// ---- Editors: Apple macOS / iOS borderless right-aligned inputs, pop-ups, token fields ----
const inVal = (f, sel = ".f-val") => f.querySelector(sel).value.trim();
const opt = (v, cur, label) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(label)}</option>`;
const unitHtml = m => m.unit ? `<span class="unit">${esc(m.unit)}</span>` : "";
const shown = (v, m) => v == null || v === "" ? "" : m.scale ? +(v / m.scale).toFixed(3) : v;
const fmtQuiet = pair => Array.isArray(pair) && pair.length === 2 && pair[0] !== pair[1] ? `${pair[0]}–${pair[1]}` : "关闭";

function toNum(raw, m, label) {
  const n = Number(raw);
  if (raw === "" || !Number.isFinite(n)) throw new Error(`${label || "此项"}要填数字`);
  return m.scale ? Math.round(n * m.scale) : n;
}

// Width of a borderless inline text input, for browsers without field-sizing (Safari): a CJK character is ~2ch,
// and the input's own 7px side padding counts inside its width (border-box)
const textCh = v => [...String(v ?? "")].reduce((n, c) => n + (c.codePointAt(0) > 0x2e7f ? 2 : 1), 0);
const inlineW = (text, min = 6, max = 34) => `calc(${Math.min(max, Math.max(min, textCh(text) + 1))}ch + 14px)`;

const popupHtml = (options, cur, { cls = "f-val", attrs = "", muted = false } = {}) =>
  `<span class="ios-popup${muted ? " muted" : ""}"><select class="${cls}" ${attrs}>${options.map(([o, l]) => opt(o, cur, l)).join("")}</select>${POP_SVG}</span>`;

// an inheritable pop-up's 默认（…） entry: a value no enum uses, so an enum's own "" (effort 不指定) stays choosable
const INHERIT = "__inherit__";
const isInheritChoice = v => v === INHERIT || v === "inherit";

const clearBtnHtml = (path, tip, action = "clearToDefault") =>
  `<button type="button" class="clear-x" data-reset="${esc(path)}" title="${esc(tip)}" onclick="event.preventDefault();${action}(this)">${X_CIRCLE_SVG}</button>`;
// 系统设定: a value config.local.toml sets over config.toml's can go back to it (drops the local key)
const sysClear = (canClearSys, path, defText) =>
  canClearSys ? clearBtnHtml(path, `恢复默认（${defText ?? "空"}）`, "resetPath") : "";

function numInput(v, ctx, int) {
  const { m, own, def, inheritable, canClearSys, path } = ctx;
  const valStr = inheritable && !own ? "" : String(shown(v, m));
  const phStr = inheritable ? String(shown(def, m)) : "";
  const ch = Math.min(9, Math.max(2.4, String(valStr || phStr || "0").length + 0.8));
  const clr = inheritable && own ? clearBtnHtml(path, `清空以恢复全局（${shown(def, m)}${m.unit || ""}）`)
    : canClearSys ? clearBtnHtml(path, `恢复默认（${shown(def, m)}${m.unit || ""}）`, "resetPath") : "";
  return `<label class="ios-num-inline">${clr}<input type="number" class="f-val" style="width:${ch}ch"
    step="${m.step ?? (int ? 1 : "any")}" ${m.min != null ? `min="${m.min}"` : ""} ${m.max != null ? `max="${m.max}"` : ""}
    value="${esc(valStr)}" placeholder="${esc(phStr)}">${unitHtml(m)}</label>`;
}

const filled = (f, sels) => Object.fromEntries(Object.entries(sels).map(([k, sel]) => [k, inVal(f, sel)]).filter(([, v]) => v));
const ftRowHtml = (k = "", v = 0.5) => `
  <div class="ft-row">
    <input type="text" class="ios-field ft-k" value="${esc(k)}" placeholder="判断项名称">
    <input type="number" class="ios-field ft-v" step="0.05" min="0" max="1" value="${esc(v)}">
    <button type="button" class="ios-btn" title="删除" onclick="rmFactThRow(this)">×</button>
  </div>`;

const EDITORS = {
  bool: {
    render: (v, { own, def, inheritable, canClearSys, path }) => {
      if (inheritable) {
        const cur = own ? (v ? "true" : "false") : "";
        // def null: set nowhere below, so nothing is sent and the model decides
        const defLabel = def == null ? "由模型决定" : def ? "开启" : "关闭";
        return popupHtml([["", `默认（${defLabel}）`], ["true", "开启"], ["false", "关闭"]], cur, { muted: !own });
      }
      return sysClear(canClearSys, path, def ? "开启" : "关闭") + switchHtml(Boolean(v), 'class="f-val"');
    },
    read: f => {
      const sel = f.querySelector("select.f-val");
      if (sel) return sel.value === "" ? { __inherit: true } : sel.value === "true";
      return f.querySelector("input.f-val").checked;
    },
  },
  enum: {
    render: (v, { m, own, def, inheritable, canClearSys, path }) => {
      const cur = String(v ?? "");
      const opts = cur in m.enum ? m.enum : (cur ? { [cur]: cur, ...m.enum } : m.enum);
      if (inheritable) {
        // 默认（…） inherits; an enum's own "" is a value of its own (effort "": 不指定, no effort sent), listed
        // unless it is what 默认 already gives
        const label = o => o === "" ? "不指定" : (m.enum[o] ?? o);
        const list = [[INHERIT, `默认（${label(def ?? "")}）`],
                      ...Object.entries(opts).filter(([o]) => o !== "" || def !== "").map(([o]) => [o, label(o)])];
        return popupHtml(list, own ? cur : INHERIT, { muted: !own });
      }
      const clr = sysClear(canClearSys, path, m.enum[def] ?? def);
      if (m.seg) {
        return `${clr}<input type="hidden" class="f-val" value="${esc(cur)}"><div class="ios-seg">${
          Object.entries(opts).map(([o, l]) =>
            `<button type="button" class="${o === cur ? "on" : ""}" data-v="${esc(o)}" onclick="pickSeg(this)">${esc(l)}</button>`
          ).join("")}</div>`;
      }
      return clr + popupHtml(Object.entries(opts), cur);
    },
    read: f => {
      const raw = f.querySelector(".f-val").value;
      return f.dataset.inheritable === "1" && raw === INHERIT ? { __inherit: true } : raw;
    },
  },
  int: {
    render: (v, ctx) => numInput(v, ctx, true),
    read: (f, m) => {
      const raw = inVal(f);
      if (f.dataset.inheritable === "1" && raw === "") return { __inherit: true };
      return Math.round(toNum(raw, m, m.label));
    },
  },
  float: {
    render: (v, ctx) => numInput(v, ctx, false),
    read: (f, m) => {
      const raw = inVal(f);
      if (f.dataset.inheritable === "1" && raw === "") return { __inherit: true };
      return toNum(raw, m, m.label);
    },
  },
  str: {
    render: (v, { m, own, def, inheritable, canClearSys, path }) => {
      const valStr = inheritable && !own ? "" : String(v ?? "");
      const phStr = inheritable ? String(def || m.placeholder || "") : String(m.placeholder || "");
      const clr = inheritable && own ? clearBtnHtml(path, `清空以恢复全局（${def || "空"}）`)
        : canClearSys ? clearBtnHtml(path, `恢复默认（${def || "空"}）`, "resetPath") : "";
      return `<span class="ios-inline-wrap">${clr}<input type="text" class="ios-inline-in f-val" style="width:${inlineW(valStr || phStr)}"
        ${m.list ? `list="${m.list}"` : ""} value="${esc(valStr)}" placeholder="${esc(phStr)}"></span>`;
    },
    read: f => {
      const raw = f.querySelector(".f-val").value.trim();
      return f.dataset.inheritable === "1" && raw === "" ? { __inherit: true } : raw;
    },
  },
  time: {
    render: (v, { own, def, inheritable, canClearSys, path }) => {
      const clr = inheritable && own ? clearBtnHtml(path, `恢复全局（${def}）`, "resetPath")
        : canClearSys ? clearBtnHtml(path, `恢复默认（${def}）`, "resetPath") : "";
      return `<span class="ios-inline-wrap">${clr}<input type="time" class="ios-time f-val${inheritable && !own ? " muted" : ""}" value="${esc(v)}"></span>`;
    },
    read: f => f.querySelector(".f-val").value,
  },
  longstr: {
    stack: true,
    render: (v, { m, own, def, inheritable }) => {
      const text = inheritable && !own ? "" : String(v ?? "");
      // as iOS Notes: the box grows with its text (autosizeTextareas) and the page scrolls, never the box
      const ph = inheritable ? "留空使用全局默认" : (m.placeholder || "");
      return `<textarea class="ios-ta grow f-val" rows="3" placeholder="${esc(ph)}">${esc(text)}</textarea>`;
    },
    read: f => {
      const raw = f.querySelector(".f-val").value;
      return f.dataset.inheritable === "1" && raw.trim() === "" ? { __inherit: true } : raw;
    },
  },
  // Full-width macOS NSTokenField (never crushes left label column)
  strlist: {
    stack: true,
    render: (v, { m, own, def, inheritable }) => {
      const items = inheritable && !own ? [] : (v || []);
      // a chat's own list can't be empty: deleting its last entry goes back to the global one, so say so
      const defList = Array.isArray(def) && def.length ? def.join("、") : "";
      const ph = inheritable && !own && defList ? `默认：${defList}（输入后回车单独覆盖）`
        : inheritable && own && defList ? `输入后回车添加；全部删掉就恢复默认（${defList}）`
        : (m.placeholder || "输入后回车添加…");
      return `<div class="ios-tokens" onclick="if(event.target===this)this.querySelector('.chip-add').focus()">${
        items.map(chipHtml).join("")
      }<input type="text" class="chip-add" placeholder="${esc(ph)}" onkeydown="chipKey(event)" onchange="chipCommit(this)"></div>`;
    },
    read: f => {
      const items = [...f.querySelectorAll(".chip-item")].map(c => c.dataset.v);
      const pending = f.querySelector(".chip-add").value.trim();
      const out = pending && !items.includes(pending) ? [...items, pending] : items;
      return f.dataset.inheritable === "1" && !out.length ? { __inherit: true } : out;
    },
  },
  json: {
    stack: true,
    render: v => `<textarea class="ios-ta f-val" rows="3">${esc(JSON.stringify(v, null, 2))}</textarea>`,
    read: (f, m) => {
      try { return JSON.parse(f.querySelector(".f-val").value); }
      catch (e) { throw new Error(`${m.label || f.dataset.path} 格式不对：${e.message}`); }
    },
  },
  weekdays: {
    render: (v, { own, inheritable, canClearSys, path }) => {
      const on = new Set((v || []).map(Number));
      const clr = inheritable && own ? clearBtnHtml(path, "恢复全局默认", "resetPath")
        : canClearSys ? clearBtnHtml(path, "恢复默认", "resetPath") : "";
      return `${clr}<span class="wd-group">${[1, 2, 3, 4, 5, 6, 7].map(d => `<label class="wd" title="${WD_NAMES[d]}">
        <input type="checkbox" value="${d}" ${on.has(d) ? "checked" : ""}><span>${WD_NAMES[d].slice(1)}</span></label>`
      ).join("")}</span>`;
    },
    read: f => [...f.querySelectorAll(".wd input:checked")].map(cb => Number(cb.value)),
  },
  // Global: inline time pair + switch; Per-chat: tri-state pop-up (默认 / 自定义 / 关闭) + inline time pair
  quiet_hours: {
    render: (v, { own, def, inheritable, canClearSys, path }) => {
      const [s, e] = Array.isArray(v) && v.length === 2 ? v : ["23:00", "06:00"];
      if (inheritable) {
        const mode = !own ? "" : s === e ? "off" : "custom";
        const times = `<span class="ios-time-pair qh-times" ${mode === "custom" ? "" : "hidden"}>
          <input type="time" class="ios-time qh-start" value="${esc(s === e ? "23:00" : s)}">
          <span class="muted">–</span>
          <input type="time" class="ios-time qh-end" value="${esc(s === e ? "06:00" : e)}">
        </span>`;
        return times + popupHtml([["", `默认（${fmtQuiet(def)}）`], ["custom", "自定义"], ["off", "关闭"]], mode, {
          cls: "qh-mode", attrs: 'onchange="qhModeChanged(this)"', muted: !own,
        });
      }
      return `${sysClear(canClearSys, path, fmtQuiet(def))}<span class="ios-time-pair qh-times" ${s !== e ? "" : "hidden"}>
        <input type="time" class="ios-time qh-start" value="${esc(s)}">
        <span class="muted">–</span>
        <input type="time" class="ios-time qh-end" value="${esc(e)}">
      </span>${switchHtml(s !== e, 'class="qh-on" onchange="quietSwitched(this)"')}`;
    },
    read: f => {
      const modeSel = f.querySelector(".qh-mode");
      if (modeSel) {
        if (modeSel.value === "") return { __inherit: true };
        if (modeSel.value === "off") return ["00:00", "00:00"];
        return [inVal(f, ".qh-start"), inVal(f, ".qh-end")];
      }
      return f.querySelector(".qh-on").checked ? [inVal(f, ".qh-start"), inVal(f, ".qh-end")] : ["00:00", "00:00"];
    },
  },
  search_location: {
    render: (v, { own, def, scope, canClearSys, path }) => {
      const inherit = scope === "chat";
      const mode = inherit && !own ? "inherit" : blank(v) ? "none" : "custom";
      const c = (mode === "custom" ? v : null) || {};
      const opts = [
        ...(inherit ? [["inherit", `默认（${fmtSearchLoc(def) || "不限定"}）`]] : []),
        ["none", "不限定地区"],
        ["custom", "指定地区"],
      ];
      return `<div class="sl-wrap">${sysClear(canClearSys, path, fmtSearchLoc(def) || "不限定")}
        <div class="sl-fields" ${mode === "custom" ? "" : "hidden"}>
          <input type="text" class="ios-field sl-country" value="${esc(c.country)}" placeholder="国家 CN/US">
          <input type="text" class="ios-field sl-region" value="${esc(c.region)}" placeholder="省 / 州">
          <input type="text" class="ios-field sl-city" value="${esc(c.city)}" placeholder="城市">
        </div>
        ${popupHtml(opts, mode, { cls: "sl-mode", attrs: 'onchange="slModeChanged(this)"', muted: mode === "inherit" })}
      </div>`;
    },
    read: f => {
      const mode = f.querySelector(".sl-mode").value;
      if (mode === "inherit") return { __inherit: true };
      if (mode === "none") return {};
      const out = filled(f, { country: ".sl-country", region: ".sl-region", city: ".sl-city" });
      if (blank(out)) throw new Incomplete("填上地区");
      return out;
    },
  },
  geo: {
    render: (v = {}) => `<div class="geo-wrap">
      <input type="text" class="ios-field geo-name" value="${esc(v.name)}" placeholder="地名，如 北京">
      <input type="number" step="0.0001" class="ios-field geo-lat" value="${esc(v.lat)}" placeholder="纬度">
      <input type="number" step="0.0001" class="ios-field geo-lon" value="${esc(v.lon)}" placeholder="经度">
    </div>`,
    read: f => {
      const orig = JSON.parse(f.dataset.orig || "{}");
      const out = filled(f, { name: ".geo-name", lat: ".geo-lat", lon: ".geo-lon" });
      for (const k of ["lat", "lon"]) if (k in out) out[k] = toNum(out[k], {}, k === "lat" ? "纬度" : "经度");
      if (("lat" in out) !== ("lon" in out)) throw new Incomplete("纬度和经度都要填");
      if (!("lat" in out) && orig?.location_id && Object.keys(out).length) out.location_id = orig.location_id;
      return out;
    },
  },
  fact_thresholds: {
    stack: true,
    render: (v = {}) => `<div class="ft-list">${Object.entries(v).map(([k, x]) => ftRowHtml(k, x)).join("")}
      <div><button type="button" class="ios-btn" onclick="addFactThRow(this)">+ 添加一项</button></div></div>`,
    read: f => {
      const out = {};
      for (const row of f.querySelectorAll(".ft-row")) {
        const k = inVal(row, ".ft-k");
        if (k) out[k] = toNum(inVal(row, ".ft-v"), {}, k);
      }
      return out;
    },
  },
  // Paired rows (供应商 + 模型 ID): a role's page and modelSettingHtml, both by modelPairHtml
  model: {
    read: f => {
      const src = f.querySelector(".mdl-src").value;
      if (src.startsWith("@")) return src.slice(1);
      const name = inVal(f, ".mdl-name");
      if (!name) throw new Incomplete("填上模型 ID");
      return `${src}/${name}`;
    },
  },
};

const chipHtml = x => `<span class="chip-item" data-v="${esc(x)}">${esc(x)}<button type="button" title="删除"
  onclick="event.stopPropagation();rmChip(this)">${X_TINY_SVG}</button></span>`;

function chipCommit(input) {
  const v = input.value.trim();
  input.value = "";
  const have = [...input.parentElement.querySelectorAll(".chip-item")].some(c => c.dataset.v === v);
  if (v && !have) input.insertAdjacentHTML("beforebegin", chipHtml(v));
}

// a token field's add-box: Enter adds the typed chip; Backspace on an empty box first selects the last chip and
// only a second Backspace deletes it (each change saves at once, so one stray key must not drop a saved entry)
function chipKey(e) {
  if (e.isComposing) return;
  const box = e.target.parentElement;
  const armed = box.querySelector(".chip-item.armed");
  if (e.key === "Backspace" && !e.target.value) {
    const chips = box.querySelectorAll(".chip-item");
    const last = chips[chips.length - 1];
    if (!last) return;
    e.preventDefault();
    if (armed === last) {
      last.remove();
      saveFields([e.target.closest(".cfg-field")]);
    } else {
      last.classList.add("armed");
    }
    return;
  }
  armed?.classList.remove("armed");
  if (e.key === "Enter") {
    e.preventDefault();
    chipCommit(e.target);
    saveFields([e.target.closest(".cfg-field")]);
  }
}

// leaving the add-box drops the selection a first Backspace made
document.addEventListener("focusout", e => {
  if (e.target.classList?.contains("chip-add")) e.target.parentElement.querySelector(".chip-item.armed")?.classList.remove("armed");
});

function rmChip(btn) {
  const field = btn.closest(".cfg-field");
  btn.parentElement.remove();
  saveFields([field]);
}

function pickSeg(btn) {
  const seg = btn.parentElement;
  const field = btn.closest(".cfg-field");
  seg.querySelectorAll("button").forEach(b => b.classList.toggle("on", b === btn));
  field.querySelector(".f-val").value = btn.dataset.v;
  saveFields([field]);
}

function clearToDefault(btn) {
  const field = btn.closest(".cfg-field");
  const inp = field.querySelector(".f-val");
  if (inp) inp.value = "";
  saveFields([field]);
}

function modelSrcChanged(sel) {
  const field = sel.closest(".cfg-field");
  const name = field.querySelector(".mdl-name");
  if (!name) return;
  // the provider's usual model for this kind of role (DeepSeek's asr, 豆包语音's bigmodel …) is filled in and saved
  const p = (state.config?.models?.providers || []).find(x => x.id === sel.value);
  const hint = (p?.suggest || {})[field.dataset.needs || "generate"] || "";
  name.value = hint;
  name.placeholder = hint || "填上模型 ID";
  if (hint) saveFields([field]); else name.focus();
}

function slModeChanged(sel) {
  const wrap = sel.closest(".sl-wrap");
  sel.parentElement.classList.toggle("muted", sel.value === "inherit");
  const box = wrap.querySelector(".sl-fields");
  box.hidden = sel.value !== "custom";
  if (sel.value === "custom") box.querySelector("input").focus();
}

function qhModeChanged(sel) {
  const f = sel.closest(".cfg-field");
  sel.parentElement.classList.toggle("muted", sel.value === "");
  f.querySelector(".qh-times").hidden = sel.value !== "custom";
}

function quietSwitched(cb) {
  const f = cb.closest(".cfg-field");
  const [s, e] = [f.querySelector(".qh-start"), f.querySelector(".qh-end")];
  if (cb.checked && s.value === e.value) [s.value, e.value] = ["23:00", "06:00"];
  f.querySelector(".qh-times").hidden = !cb.checked;
}

function addFactThRow(btn) {
  btn.parentElement.insertAdjacentHTML("beforebegin", ftRowHtml());
}

function rmFactThRow(btn) {
  const field = btn.closest(".cfg-field");
  btn.closest(".ft-row").remove();
  saveFields([field]);
}

const readFieldValue = f => EDITORS[f.dataset.type].read(f, fieldMetaOf(f));

// ---- Apple Inset Grouped Building Blocks ----
const pageHead = (title, desc = "", right = "") =>
  `<div class="pg-head"><div class="min-w-0"><h2>${esc(title)}</h2>${desc ? `<p>${esc(desc)}</p>` : ""}</div>${right}</div>`;

const rowHtml = (lbl, ctl, cls = "", attrs = "", icon = "") =>
  `<div class="set-row ${icon ? "has-icon " : ""}${cls}" ${attrs}><div class="set-l">${icon}<div class="set-lbl">${lbl}</div></div>${ctl ? `<div class="set-ctl">${ctl}</div>` : ""}</div>`;

const helpHtml = html => html ? `<div class="set-help">${html}</div>` : "";
const keyHtml = key => key ? `<code class="set-key" title="配置项名">${esc(key)}</code>` : "";

const infoRow = (title, ctl, help = "", { icon = "", cls = "" } = {}) =>
  rowHtml(`<div class="set-title-row"><span class="set-title">${esc(title)}</span></div>${helpHtml(esc(help))}`, ctl, cls, "", icon);

const navRowHtml = (key, titleHtml, subHtml = "", value = "", { icon = "", cls = "" } = {}) =>
  rowHtml(`<div class="set-title-row"><span class="set-title">${titleHtml}</span></div>${helpHtml(subHtml)}`,
    `${value}${CHEV_SVG}`, `nav-row ${cls}`,
    `role="button" tabindex="0" data-sub="${esc(key)}" onclick="openSub(this.dataset.sub)"`, icon);

// desc: what the section is for, between its header and its card (html)
const secHtml = (title, rowsHtml, footer = "", cls = "", desc = "") => `
  <section class="ios-sec">
    ${title ? `<div class="ios-sec-hd">${esc(title)}</div>` : ""}
    ${desc ? `<div class="ios-sec-desc">${desc}</div>` : ""}
    <div class="ios-card ${cls}">${rowsHtml}</div>
    ${footer ? `<div class="ios-sec-ft">${footer}</div>` : ""}
  </section>`;

// "高级设置"-style groups: a row that drills into a page of their own (state.fold), not an in-place fold.
// Each render registers the groups it shows; foldPane() swaps the page for the open one's.
const _folds = new Map();
const foldNavHtml = (key, title, summary, cls = "") =>
  rowHtml(`<div class="set-title-row"><span class="set-title">${esc(title)}</span></div>${helpHtml(esc(summary))}`,
    CHEV_SVG, `nav-row fold-nav ${cls}`,
    `role="button" tabindex="0" data-fold="${esc(key)}" onclick="openFold(this.dataset.fold)"`);

const foldSecHtml = (key, title, summary, rowsHtml) => {
  _folds.set(key, { title, body: rowsHtml });
  return secHtml("", foldNavHtml(key, title, summary));
};

// the same, as the last row of a card that has rows of its own above it; pageTitle names the page it opens
const moreHtml = (key, title, body, pageTitle = title) => {
  _folds.set(key, { title: pageTitle, body });
  return foldNavHtml(key, title, "", "more");
};

// The pane for the open group (back goes to `back`), or `html` itself when none is open
function foldPane(html, back) {
  const f = state.fold && _folds.get(state.fold);
  if (!f) { state.fold = null; return html; }
  state.foldTitle = f.title;
  return notice() + subPageHtml(back, f.title, secHtml("", f.body), "closeFold()");
}

// a sub-page opened from inside a group goes back to that group
const subPageHtml = (back, title, body, go = "closeSub()") => {
  if (go === "closeSub()" && state.subParent) back = state.subParent.foldTitle;
  return `<div class="subnav"><button type="button" class="link" onclick="${go}">${BACK_SVG}<span>${esc(back)}</span></button><span class="subnav-title">${esc(title)}</span></div>${body}`;
};

// One setting row. Zero "跟随全局" pills and zero inline "恢复默认" links!
function settingRow(scope, path, item, field = null, opts = {}) {
  const m = fieldMeta(path, field);
  const kind = detectKind(m, item.value, item.default);
  if (kind === "model") return modelSettingHtml(path, item, m);
  const own = item.source === "chat" || item.source === "local";
  const hasDef = item.default !== undefined;
  // a chat's row inherits the global value; opts.inheritable makes a 系统设定 row do the same (a role's params)
  const inheritable = (scope === "chat" || Boolean(opts.inheritable)) && hasDef;
  const canClearSys = scope === "sys" && !inheritable && own && hasDef && !same(item.value, item.default);
  const stackClear = EDITORS[kind].stack && canClearSys
    ? clearBtnHtml(path, "恢复出厂默认", "resetPath") : "";
  // `when`: hidden only for a control drawn on this same page (opts.here); one elsewhere leaves a note instead
  const here = opts.here || new Set();
  const hide = Boolean(m.when) && !whenShown(scope, m.when, false, here);
  const off = m.when && !hide ? whenOffNote(scope, m.when) : "";
  // opts.bare: the field alone, on a page that is titled with it (a long prompt's editor)
  const lbl = opts.bare ? "" : `<div class="set-title-row"><span class="set-title">${esc(m.label || path)}</span>${keyHtml(opts.key ?? path)}${stackClear}</div>`
    + helpHtml(esc(m.help || "")) + (off ? `<div class="set-help when-off">${esc(off)}</div>` : "");
  const ctl = EDITORS[kind].render(item.value, { m, own, def: item.default, scope, ...opts, inheritable, canClearSys, path });
  const inheritSent = inheritable && !own && kind !== "time" && kind !== "weekdays";
  const orig = (inheritSent ? { __inherit: true } : item.value) ?? null;
  const when = m.when ? ` data-when="${esc(whenPaths(m.when).filter(p => here.has(p)).join(","))}"${hide ? " hidden" : ""}` : "";
  return rowHtml(lbl, ctl, `cfg-field${EDITORS[kind].stack ? " stack" : ""}${own ? " ov" : ""}${off ? " idle" : ""}`,
    `data-scope="${scope}" data-path="${esc(path)}" data-type="${kind}"${inheritable ? ' data-inheritable="1"' : ""} data-orig="${esc(JSON.stringify(orig))}"${when}`);
}
