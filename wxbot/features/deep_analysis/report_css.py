"""Editorial stylesheet for deep-analysis long-image reports (inlined by report.py)."""

CSS = """
:root {
  --paper: #FAF9F6;
  --surface: #FFFFFF;
  --tint: #F3EFE6;
  --ink: #181A1F;
  --ink-2: #343840;
  --muted: #6C707A;
  --navy: #1B3B5A;
  --terracotta: #B84A39;
  --sage: #2F6652;
  --rule: #DDD7CA;
  --rule-strong: #181A1F;
  --serif: "Songti SC", "STSong", "Noto Serif CJK SC", "Noto Serif SC", "Source Han Serif SC", Georgia, serif;
  --sans: "PingFang SC", -apple-system, "Hiragino Sans GB", "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", "Helvetica Neue", sans-serif;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--paper);
  color: var(--ink);
  font-family: var(--sans);
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}
#report-root {
  width: 100%;
  background: var(--paper);
  padding: 0 22px 28px 22px;
  overflow-wrap: break-word;
  word-break: break-word;
}
.top-bar {
  height: 4px;
  margin: 0 -22px 18px -22px;
  background: var(--navy);
}
.masthead {
  padding-bottom: 15px;
  border-bottom: 1.5px solid var(--rule-strong);
}
.eyebrow-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 9px;
}
.eyebrow {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  color: var(--navy);
  text-transform: uppercase;
}
.brand-mark {
  font-size: 10px;
  letter-spacing: 0.1em;
  color: var(--muted);
  font-weight: 500;
}
h1.title {
  margin: 0 0 9px 0;
  font-family: var(--serif);
  font-size: 23.5px;
  font-weight: 700;
  line-height: 1.32;
  letter-spacing: -0.01em;
  color: var(--ink);
}
.subtitle {
  margin: 0 0 10px 0;
  font-size: 13.8px;
  line-height: 1.62;
  color: var(--ink-2);
}
.source-meta {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

/* Executive Summary */
.summary-box {
  margin-top: 16px;
  padding: 14px 15px 13px 15px;
  background: var(--tint);
  border-left: 3px solid var(--navy);
  border-radius: 0 3px 3px 0;
}
.box-kicker {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--navy);
  margin-bottom: 7px;
}
.summary-lead {
  margin: 0;
  font-size: 14px;
  line-height: 1.72;
  color: var(--ink);
}
.takeaway-list {
  margin: 11px 0 0 0;
  padding: 10px 0 0 0;
  list-style: none;
  border-top: 1px solid #DFD9CB;
}
.takeaway-list li {
  position: relative;
  padding-left: 16px;
  margin-bottom: 6px;
  font-size: 13.4px;
  line-height: 1.62;
  color: var(--ink-2);
}
.takeaway-list li:last-child { margin-bottom: 0; }
.summary-box .viz-card {
  margin: 13px 0 2px 0;
}
.takeaway-list li::before {
  content: "";
  position: absolute;
  left: 2px;
  top: 8.5px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--navy);
}
strong { color: var(--ink); font-weight: 600; }
code {
  font-family: Menlo, monospace;
  font-size: 0.9em;
  background: rgba(27, 59, 90, 0.07);
  padding: 1px 4px;
  border-radius: 2px;
}

/* Editorial Sections */
.ed-section {
  margin-top: 22px;
}
.sec-header {
  padding-bottom: 7px;
  margin-bottom: 11px;
  border-bottom: 1px solid var(--rule);
}
.sec-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 3px;
}
.sec-num {
  font-family: var(--serif);
  font-size: 12px;
  font-weight: 700;
  color: var(--terracotta);
  font-variant-numeric: tabular-nums;
}
.sec-kicker {
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--muted);
}
h2.sec-heading {
  margin: 0;
  font-family: var(--serif);
  font-size: 17.5px;
  font-weight: 700;
  line-height: 1.35;
  color: var(--ink);
}
.ed-p {
  margin: 0 0 9px 0;
  font-size: 14.2px;
  line-height: 1.74;
  color: var(--ink-2);
  text-align: left;
}
.ed-p:last-child { margin-bottom: 0; }
.ed-bullets {
  margin: 7px 0 11px 0;
  padding: 0;
  list-style: none;
}
.ed-bullets li {
  position: relative;
  padding-left: 14px;
  margin-bottom: 5.5px;
  font-size: 13.8px;
  line-height: 1.66;
  color: var(--ink-2);
}
.ed-bullets li::before {
  content: "–";
  position: absolute;
  left: 0;
  top: 0;
  color: var(--navy);
  font-weight: 700;
}

.ed-bullets li.ol { padding-left: 20px; }
.ed-bullets li.ol::before { content: none; }
.li-num {
  position: absolute;
  left: 0;
  top: 0;
  color: var(--navy);
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.ed-bullets li.sub { margin-left: 16px; font-size: 13.4px; }
.ed-bullets li.sub::before { content: "·"; }
.takeaway-list li.sub { margin-left: 14px; font-size: 12.8px; }
.takeaway-list li.sub::before { background: #9AA6B2; }
.summary-lead + .summary-lead { margin-top: 8px; }
.summary-box .ed-h3 { margin-top: 12px; }
.ed-h3 {
  margin: 14px 0 6px 0;
  font-size: 14.6px;
  font-weight: 700;
  line-height: 1.45;
  color: var(--ink);
}
.ed-quote {
  margin: 10px 0 12px 0;
  padding: 2px 0 2px 11px;
  border-left: 2.5px solid var(--terracotta);
  font-family: var(--serif);
  font-size: 14.6px;
  line-height: 1.66;
  color: var(--ink);
}
.closing-box .ed-bullets li, .closing-box .ed-h3 { font-size: 13.6px; }

/* Visualization, Flow & Table Cards */
.viz-card {
  margin: 13px 0;
  padding: 12px 12px 11px 12px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 3px;
  min-width: 0;
}
.viz-title {
  font-size: 12.8px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.38;
  margin-bottom: 4px;
}
.viz-sub {
  font-size: 11px;
  color: var(--muted);
  line-height: 1.4;
  margin-bottom: 7px;
}
.chart-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin: 4px 0 8px 0;
}
.chart-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--ink-2);
}
.chart-swatch {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 1.5px;
}
.viz-body { margin-top: 4px; }
.viz-foot {
  margin-top: 7px;
  padding-top: 6px;
  border-top: 1px solid #EFECE4;
  font-size: 10.5px;
  line-height: 1.42;
  color: var(--muted);
}

/* Flow / Logic Diagram */
.flow-stack {
  margin-top: 7px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
}
.flow-node {
  padding: 8px 11px;
  border-radius: 2px;
  background: #FAF9F6;
  border: 1px solid #E2DDD1;
  border-left: 3px solid #969084;
}
.flow-node.tone-accent {
  background: #F0F4F8;
  border-color: #C7D4E0;
  border-left-color: var(--navy);
}
.flow-node.tone-up {
  background: #EFF5F2;
  border-color: #C7DCD3;
  border-left-color: var(--sage);
}
.flow-node.tone-down {
  background: #FAF0EE;
  border-color: #E6CFCB;
  border-left-color: var(--terracotta);
}
.flow-node-title {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.38;
}
.flow-node-detail {
  margin-top: 2px;
  font-size: 11.8px;
  line-height: 1.5;
  color: var(--ink-2);
}
.flow-arrow {
  text-align: center;
  font-size: 12px;
  line-height: 1.3;
  color: #8E897E;
  font-weight: 700;
  margin: 2px 0;
}
.flow-split {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 8px;
}
.flow-branch {
  padding: 8px 9px;
  border-radius: 2px;
  background: #FAF9F6;
  border: 1px solid #E2DDD1;
  border-top: 2.5px solid var(--navy);
  min-width: 0;
}
.flow-branch.branch-up { border-top-color: var(--sage); background: #F3F8F5; }
.flow-branch.branch-down { border-top-color: var(--terracotta); background: #FBF3F1; }
.branch-head {
  font-size: 11.8px;
  font-weight: 700;
  margin-bottom: 6px;
  color: var(--ink);
}
.branch-up .branch-head { color: var(--sage); }
.branch-down .branch-head { color: var(--terracotta); }
.branch-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.branch-tags span {
  font-size: 11px;
  line-height: 1.35;
  padding: 2px 6px;
  background: #FFFFFF;
  border: 1px solid #E2DDD1;
  border-radius: 2px;
  color: var(--ink-2);
}

/* Academic Three-Line Table */
.ed-table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.48;
  border-top: 1.5px solid var(--rule-strong);
  border-bottom: 1.5px solid var(--rule-strong);
  table-layout: auto;
}
.ed-table th {
  padding: 7px 6px;
  font-weight: 600;
  font-size: 11.4px;
  color: var(--ink);
  border-bottom: 1px solid #969084;
  background: #F8F6F0;
  vertical-align: bottom;
}
.ed-table td {
  padding: 6.5px 6px;
  color: var(--ink-2);
  border-bottom: 1px solid #ECE7DC;
  vertical-align: top;
  word-break: break-word;
}
.ed-table tbody tr:last-child td { border-bottom: none; }
.ed-table tr.row-total td {
  font-weight: 600;
  color: var(--ink);
  background: #F4F1EA;
  border-top: 1px solid #BDB7AA;
}
.al-left { text-align: left; }
.al-right { text-align: right; }
.al-center { text-align: center; }
.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
/* short row labels (地方政府 / 产业路径) stay on one line instead of being squeezed by long cells */
.ed-table.lead-nowrap th:first-child, .ed-table.lead-nowrap td:first-child { white-space: nowrap; }
.ed-table.wide { font-size: 10.8px; }
.ed-table.wide th { font-size: 10.4px; padding: 6px 4px; }
.ed-table.wide td { padding: 5.5px 4px; }
.ed-table.wide .num { white-space: normal; }

/* Pagination (long reports sent as a set of images) */
.run-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 8px;
  border-bottom: 1.5px solid var(--rule-strong);
  font-size: 11px;
  color: var(--muted);
  letter-spacing: 0.04em;
}
.run-title {
  font-family: var(--serif);
  font-weight: 700;
  color: var(--ink-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.run-page { flex: none; font-variant-numeric: tabular-nums; }
.run-head + .ed-section { margin-top: 16px; }
.page-next {
  margin-top: 22px;
  padding-top: 9px;
  border-top: 1px solid var(--rule);
  text-align: center;
  font-size: 11px;
  letter-spacing: 0.08em;
  color: var(--muted);
}

/* Closing Editorial Perspective */
.closing-box {
  margin-top: 22px;
  padding: 15px 15px 14px 15px;
  background: #F2EFE7;
  border-top: 2px solid var(--rule-strong);
  border-bottom: 1px solid var(--rule);
}
.closing-heading {
  margin: 0 0 10px 0;
  font-family: var(--serif);
  font-size: 17px;
  font-weight: 700;
  color: var(--ink);
}
.closing-box .ed-p {
  font-size: 13.6px;
  line-height: 1.7;
}

/* Sources Footer */
.doc-footer {
  margin-top: 20px;
  padding-top: 12px;
  border-top: 1.5px solid var(--rule-strong);
}
.src-heading {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.1em;
  color: var(--muted);
  margin-bottom: 6px;
}
.src-list {
  margin: 0;
  padding: 0 0 0 16px;
  font-size: 11px;
  line-height: 1.56;
  color: var(--muted);
}
.src-list li { margin-bottom: 3px; }
.src-label { color: var(--ink-2); font-weight: 500; }
.colophon {
  margin-top: 11px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  color: #8E9199;
  letter-spacing: 0.04em;
}
"""
