---
name: svg-drawing
title: "SVG 高清画图排版"
description: "需要画图或调用 send_svg 时必用（流程图、架构图、步骤清单、方案对比卡、信息卡、时间线、表格、柱状/折线/环形数据图、服装/实物/户型/几何结构草图，或修改上一张 SVG）：写 <svg> 前先打开本技能，按现成栅格坐标与配色一次画准"
---

## 核心原则：用「先算坐标注释 + 现成栅格」代替临场排版

不要边写 `<svg>` 边猜宽高和坐标。每次调用 `send_svg` 前，严格按下面 **4 步**走：

1. **选画布宽度（手机微信优先竖版，字大不缩水）**
   - **竖版 `width="680"`（默认首选）**：信息卡、步骤清单、3 步以上纵向流程、时间线、双栏对比、横向条形图。
   - **横版 `width="840"`**：横向 3～4 步流程、分层架构图、时序图、数据柱状/折线图、左右双画板结构草图。
   - 严禁画 `1200×300` 这类扁长横条（在微信聊天框里会被缩得字看不清）。

2. **在 `<svg>` 开头前先写 2～3 行 `<!-- 算坐标 -->` 注释（关键！）**
   SVG 不会自动换行，也不会自动撑高容器。**必须先数文字行数 → 算每块高度与起止 `y` → 算出总高 `H`，最后再写 `<svg viewBox="0 0 W H">`**（渲染器会自动剥掉开头的注释）：
   ```xml
   <!-- 算坐标：W=680，边距28(内容x=28..652,宽624)；标题区y=28..82；
        3张卡(2行正文→高102，间距28含箭头)：y1=96..198, y2=226..328, y3=356..458；总高H=458+28=486 -->
   <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 486" width="680" height="486">
   ```

3. **先按字宽折行，再按行数定框高**
   - **字宽铁律（PingFang SC 实测）**：`1 个汉字 = 1.0 × 字号`，`1 个英文字母/数字 ≈ 0.6 × 字号`。
   - **每行最多汉字数** = `floor((框宽 - 左右内边距 36) ÷ 字号)`，超出必须拆成多行 `<text>`（行距 `22px`）。正文一律用 `.b`（14px），下表已按 14px 算好：
     - 宽 `624` 单栏：最多 **42 字/行**（左侧带序号胶囊、文字从 `x=92` 起时 **38 字/行**）
     - 宽 `382` 半栏：最多 **24 字/行**
     - 宽 `304` 半栏：最多 **19 字/行**
     - 宽 `240` 三栏：最多 **14 字/行**
     - 宽 `178` 四栏：最多 **10 字/行**
   - **标准卡片高度公式**：`框高 = 58 + 正文行数 × 22`（标题中心 `Y+30`，第 `k` 行正文基线 `Y+60+k×22`（`k` 从 0 起），末行基线下留 `20`）
     - 1 行正文：`80` ｜ 2 行正文：`102` ｜ 3 行正文：`124` ｜ 4 行正文：`146` ｜ 仅标题无正文：`56`（标题中心改在 `Y+28`）
     - 同一排并列的卡片，高度统一取该排文字最多的那张。

4. **直接套下面的标准 `<defs>` 骨架与语义配色**（禁止手写 `#ff0000` / `#00ff00` / `#0000ff` 高饱和纯色或 `#000` 粗黑框）。

---

## 标准 `<defs>` 骨架与五套语义配色（直接复制按需增删）

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 486" width="680" height="486">
  <defs>
    <style>
      text { font-family: "PingFang SC", -apple-system, sans-serif; }
      .bg { fill: #f8fafc; }
      .card { fill: #ffffff; stroke: #e2e8f0; stroke-width: 1.5; }
      .h1 { font-size: 22px; font-weight: 700; fill: #0f172a; }
      .sub { font-size: 13.5px; fill: #64748b; }
      .t { font-size: 16px; font-weight: 700; fill: #0f172a; }
      .b { font-size: 14px; fill: #475569; }
      .m { font-size: 12.5px; fill: #64748b; }
      .num { font-family: Menlo, monospace; font-size: 13px; font-weight: 700; }
      .line { stroke: #64748b; stroke-width: 2; fill: none; }
      .dash { stroke: #94a3b8; stroke-width: 1.8; stroke-dasharray: 6 4; fill: none; }
      /* 五套语义色：蓝(主线/步骤) 绿(优势/完成) 橙(重点/注意) 红(风险/禁止) 紫(汇总/扩展) */
      .blue-box { fill: #eff6ff; stroke: #bfdbfe; stroke-width: 1.5; }
      .blue-pill { fill: #dbeafe; } .blue-t { fill: #1d4ed8; } .blue-acc { fill: #2563eb; }
      .green-box { fill: #f0fdf4; stroke: #bbf7d0; stroke-width: 1.5; }
      .green-pill { fill: #dcfce7; } .green-t { fill: #15803d; } .green-acc { fill: #16a34a; }
      .amber-box { fill: #fffbeb; stroke: #fde68a; stroke-width: 1.5; }
      .amber-pill { fill: #fef3c7; } .amber-t { fill: #b45309; } .amber-acc { fill: #d97706; }
      .red-box { fill: #fef2f2; stroke: #fecaca; stroke-width: 1.5; }
      .red-pill { fill: #fee2e2; } .red-t { fill: #b91c1c; } .red-acc { fill: #dc2626; }
      .purple-box { fill: #f5f3ff; stroke: #ddd6fe; stroke-width: 1.5; }
      .purple-pill { fill: #ede9fe; } .purple-t { fill: #6d28d9; } .purple-acc { fill: #7c3aed; }
      .dark-t { fill: #0f172a; }
    </style>
    <filter id="sh" x="-6%" y="-6%" width="112%" height="118%">
      <feDropShadow dx="0" dy="3" stdDeviation="5" flood-color="#0f172a" flood-opacity="0.05"/>
    </filter>
    <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#64748b"/>
    </marker>
    <marker id="arr-b" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#2563eb"/>
    </marker>
    <marker id="arr-r" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#dc2626"/>
    </marker>
  </defs>
  <rect class="bg" width="680" height="486" rx="16"/>
  <!-- 顶部标题区 -->
  <text class="h1" x="28" y="50">主标题</text>
  <text class="sub" x="28" y="74">一句话副标题或关键前提说明</text>
  <!-- 正文内容从 y=96 开始 -->
</svg>
```

---

## 三大常用栅格（无需读附带文件即可直接套用）

### 栅格 1：竖版步骤流 / 信息清单卡（`width="680"`，内容区 `x=28, width=624`）
每张卡片在 `y=Y` 处（以下以 2 行正文、`height="102"` 为例）：
```xml
<rect class="card" x="28" y="96" width="624" height="102" rx="12" filter="url(#sh)"/>
<rect class="blue-pill" x="46" y="114" width="34" height="24" rx="7"/>
<text class="num blue-t" x="63" y="126" text-anchor="middle" dominant-baseline="central">01</text>
<text class="t" x="92" y="126" dominant-baseline="central">第一步标题</text>
<text class="b" x="92" y="156">第一行说明文字（不超过 38 个汉字，语义清晰简短）</text>
<text class="b" x="92" y="178">第二行说明文字（关键数字或注意事项）</text>
<!-- 若是流程图，两卡间距留 28，中间画垂直箭头（下一张卡 y = 96 + 102 + 28 = 226）： -->
<line class="line" x1="340" y1="202" x2="340" y2="220" marker-end="url(#arr)"/>
<!-- 若只是并列清单无需箭头，两卡间距留 14（下一张卡 y = 96 + 102 + 14 = 212） -->
```

### 栅格 2：左右双栏对比卡（`width="680"`，左栏 `x=28, w=304`，右栏 `x=348, w=304`）
- 左栏文字起始 `x="46"`，右栏文字起始 `x="366"`（每行上限 **19 个汉字**）。
- 每栏顶部铺一条 `height="44"` 的色块头或左上角放语义胶囊（如左栏绿/蓝 vs 右栏橙/红；胶囊宽取 `字数 × 13 + 24`，留足左右余量不贴边），内部条目每条占 `1`～`2` 行，条目间额外空 `10px`，两栏 `height` 取相同值。
- 底部可加一条全宽总结栏：`<rect class="blue-box" x="28" y="Y_end+16" width="624" height="54" rx="10"/>`，配单行居中或左对齐结论。

### 栅格 3：横版 3 列 / 4 列卡片与流程（`width="840"`，内容区 `x=28..812, 宽 784`）
直接查表取整坐标，不用自己做除法：
- **3 列带箭头（间距 32，每列宽 `240`，每行最多 14 字）**：
  - 列 1：`x="28" width="240"` → 箭头 `x1="272" x2="294"`
  - 列 2：`x="300" width="240"` → 箭头 `x1="544" x2="566"`
  - 列 3：`x="572" width="240"`
- **4 列带箭头（间距 24，每列宽 `178`，每行最多 10 字）**：
  - 列 1：`x="28" width="178"` → 箭头 `x1="210" x2="224"`
  - 列 2：`x="230" width="178"` → 箭头 `x1="412" x2="426"`
  - 列 3：`x="432" width="178"` → 箭头 `x1="614" x2="628"`
  - 列 4：`x="634" width="178"`
- **超过 4 步**：改用「栅格 1 竖版纵向流」或「3 列 × 2 行蛇形流」，严禁把 5 列以上硬挤在一横排。

---

## 对齐、连线与 `resvg` 避坑铁律（每次出图必查）

1. **禁止任何彩色 Emoji 与微信表情码**：`✅ ❌ ⚠️ 💡 🔥 📌 🎯 1️⃣` 等彩色 Emoji 在 `resvg` 里渲染不稳定：有的变成空白，有的缩成小图标还会把整行字体换掉；也严禁在 `<svg>` 里写 `[微笑]`。图标一律用：
   - 胶囊/圆底徽标（`<circle cx="..." cy="..." r="10" fill="#dcfce7"/><text x="..." y="..." text-anchor="middle" dominant-baseline="central" font-size="12" font-weight="700" fill="#15803d">✓</text>`）
   - 或安全矢量字符：`✓  ✗  ●  ◆  ▲  →  ★  ①  ②  ③  ④  ⑤`。
2. **框内单行居中公式**：框 `<rect x="X" y="Y" width="W" height="H"/>` 里的居中文字一律写 `<text x="X+W/2" y="Y+H/2" text-anchor="middle" dominant-baseline="central">`，水平垂直一次对齐。
3. **箭头不穿框、文字不压线**：
   - 连线一律从框边缘中点外 `4px` 出发，到目标框边缘外 `6px` 结束，只走横平竖直折线（`M x1 y1 H x2` 或 `M x1 y1 V ym H x2 V y2`），禁止斜线穿过任何卡片。
   - 连线上要写「是 / 否 / 条件」时，**必须**在文字同一中心先垫一块白底或背景色小矩形 `<rect x="cx-22" y="cy-11" width="44" height="22" rx="5" fill="#f8fafc"/>`，再写居中 `<text>`，绝不让线条劈开文字。
4. **XML 与 CSS 优先级安全**：不支持 `<foreignObject>`、`<script>`、`<!DOCTYPE>` 和外部图片链接；`<text>` 中出现 `<`、`>` 必须写 `&lt;`、`&gt;`（或 `≤`、`≥`、`＜`、`＞`）；所有标签严格闭合。注意 CSS 类（如 `.b`、`.m`）优先级高于 XML 的 `fill="..."` 属性——带了 `.b` / `.m` 的文字要改颜色，必须叠加颜色类（如 `class="m amber-t"`、`class="b dark-t"`）或写 `style="fill:..."`。
5. **修改上一张图时**：先看背景资料里的最近 SVG 源码，保留原有的配色、字号体系与正确部分，按增删内容**重新在开头 `<!-- 算坐标 -->` 核算受影响的 `y` 与 `viewBox` 总高**，不要只塞元素不改画布高度。

---

## 专类精细模板（遇到下面三类图时，先用 `read_skill_file` 读对应文件再画）

- **`diagrams.md`**：复杂判断分支流程图（菱形判断 + 是/否回退环）、分层架构图、多角色时序图、树状思维导图。
- **`charts.md`**：数据可视化（横向条形图、纵向柱状图、带渐变面积折线图、`r="63.66"` 零三角函数精准环形占比图、斑马纹对比表格）。
- **`sketches.md`**：实物 / 服装款式开口 / 产品结构草图（正反双画板 + 中心对称 + 工程引出线标注）、房间户型/场地平面图、几何与物理原理示意图。
