# 数据图表与对比表格模板

画数据图表的头号翻车点是 **SVG 的 `y` 轴向下增大** 以及 **圆弧三角函数算错**。严格套用下面的算式，不用写任何复杂三角函数。

**统一数据系列配色（最多 5 组，对比清晰且柔和）**：
1. 蓝 `#2563eb`（浅底 `#dbeafe`）
2. 绿 `#16a34a`（浅底 `#dcfce7`）
3. 橙 `#f59e0b`（浅底 `#fef3c7`）
4. 紫 `#7c3aed`（浅底 `#ede9fe`）
5. 红 `#e11d48`（浅底 `#ffe4e6`）

---

## 1. 横向条形排行图（首选！中文长标签不旋转、零错位，`width="680"`）

比纵向柱状图稳得多，适合排行、占比对比、各项得分。
- **坐标固定**：
  - 外层白卡片：`x="28" y="96" width="624" height="条目数 * 48 + 36" rx="12"`
  - 第 `i` 行（`i = 0, 1, 2...`）中心 `cy = 132 + i * 48`，条顶 `y = cy - 11`（条高 `22`，`rx="6"`）
  - 左侧分类名：`x="164" y="cy" text-anchor="end" dominant-baseline="central"`（最多 8 个汉字；更长则把 `164` 推到 `200`，轨道起点顺延）
  - 灰色满幅底槽：`x="178" y="cy-11" width="380" height="22" rx="6" fill="#f1f5f9"`
  - **数据条宽度公式**：`bar_w = max(8, round(数值 / 最大刻度 * 380))`
  - 右侧数值标签：固定对齐在底槽右侧 `x="572" y="cy" dominant-baseline="central"`（或紧跟条末 `x="178 + bar_w + 10"`）

```xml
<!-- 第 0 行示例：数值 82 / 最大 100 → bar_w = round(0.82 * 380) = 312 -->
<text class="b" x="164" y="132" text-anchor="end" dominant-baseline="central">核心业务收入</text>
<rect x="178" y="121" width="380" height="22" rx="6" fill="#f1f5f9"/>
<rect x="178" y="121" width="312" height="22" rx="6" fill="#2563eb"/>
<text class="num" x="572" y="132" dominant-baseline="central" fill="#0f172a">82%</text>
```

---

## 2. 纵向柱状图（`width="760" height="440"`）

- **固定绘图坐标系（直接抄，零心算失误）**：
  - 外层白卡：`x="28" y="92" width="704" height="320" rx="12"`
  - 绘图区：横轴 `x = 96 .. 696`（净宽 **`600`**），纵轴 `y = 128 .. 348`（净高 **`220`**，**底线 `baseline = 348`**！）
  - **5 条水平网格线**（`k = 0..4`，对应 `0%, 25%, 50%, 75%, 100% × Y轴上限`）：
    - `y = 348`（实线底轴 `stroke="#cbd5e1"`）、`293`、`238`、`183`、`128`（后 4 条虚线 `stroke="#e2e8f0" stroke-dasharray="4 4"`）
    - Y 轴刻度文字：`x="84" y="对应y" text-anchor="end" dominant-baseline="central" class="m"`
- **每根柱子的唯一公式（切记 `y = 348 - h`！）**：
  - 设共 `N` 组（`3 ≤ N ≤ 8`），每组槽宽 `slot = 600 / N`，第 `i` 组（`i = 0..N-1`）中心 `cx = 96 + (i + 0.5) * slot`
  - 单系列柱宽 `bw = min(48, round(slot * 0.5))`，`bar_x = round(cx - bw / 2)`
  - **`bar_h = round(数值 / Y轴上限 * 220)`**
  - **`bar_y = 348 - bar_h`**（千万别把 `bar_y` 写成固定顶！）
  - 柱体：`<rect x="bar_x" y="bar_y" width="bw" height="bar_h" rx="5" fill="#2563eb"/>`
  - 柱顶数值：`<text class="num" x="cx" y="bar_y - 10" text-anchor="middle" fill="#0f172a">数值</text>`
  - X 轴标签：`<text class="b" x="cx" y="374" text-anchor="middle">标签</text>`

---

## 3. 趋势折线图（带柔和渐变阴影与白边圆点，`width="760" height="440"`）

复用上面「纵向柱状图」完全一致的绘图区（`x = 96..696`，`y = 128..348`，净高 `220`，底线 `348`）与 5 条网格线：
- 在 `<defs>` 加面积渐变：
  ```xml
  <linearGradient id="area-b" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#2563eb" stop-opacity="0.20"/>
    <stop offset="100%" stop-color="#2563eb" stop-opacity="0.0"/>
  </linearGradient>
  ```
- 共 `N` 个点（`i = 0..N-1`）：
  - `x_i = round(116 + i * (560 / (N - 1)))`（首点 `116`，末点 `676`，左右各留 `20px` 呼吸感）
  - `y_i = 348 - round((数值 - Y下限) / (Y上限 - Y下限) * 220)`
- **绘制顺序（先面 → 后线 → 再圆点 → 最后数值）**：
  ```xml
  <!-- 1. 渐变闭合面积：首尾垂直落回底线 y=348 -->
  <path d="M 116 348 L 116 y0 L x1 y1 L x2 y2 ... L 676 yn L 676 348 Z" fill="url(#area-b)"/>
  <!-- 2. 折线 -->
  <polyline points="116,y0 x1,y1 x2,y2 ... 676,yn" fill="none" stroke="#2563eb" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>
  <!-- 3. 数据点与上方数值（每个点一组） -->
  <circle cx="116" cy="y0" r="4.5" fill="#ffffff" stroke="#2563eb" stroke-width="2.5"/>
  <text class="num" x="116" y="y0 - 13" text-anchor="middle" fill="#1e40af">数值</text>
  ```

---

## 4. 零三角函数精准环形占比图（Donut Chart，`width="680" height="360"`）

**严禁手算 `<path A ...>` 圆弧坐标，也不要在 `<circle>` 上用 `pathLength`（`resvg` 会忽略 `<circle pathLength>`）！**
一律锁死半径 **`r="63.66"`**（此时圆周长 `2πr = 400.0px`，**每 `1%` 恰好等于 `4px`**，只需乘以 4！）：

- 圆心固定 `(180, 212)`，线宽 `stroke-width="28"`，外包 `<g transform="rotate(-90 180 212)">` 从 12 点钟顺时针起画。
- 设各段百分比为 `p1%, p2%, p3%...`（合计 100%）：
  - 段长：`L1 = p1 * 4`，`L2 = p2 * 4`，`L3 = p3 * 4`（合计 `400`）
  - 偏移：第 1 段 `0`，第 2 段 `-L1`，第 3 段 `-(L1 + L2)`，第 4 段 `-(L1 + L2 + L3)`

```xml
<rect class="card" x="28" y="92" width="624" height="240" rx="12" filter="url(#sh)"/>
<!-- 左：环形图 (45%->180, 35%->140, 20%->80) -->
<g transform="rotate(-90 180 212)" fill="none" stroke-width="28">
  <circle cx="180" cy="212" r="63.66" stroke="#f1f5f9"/>
  <circle cx="180" cy="212" r="63.66" stroke="#2563eb" stroke-dasharray="180 400" stroke-dashoffset="0"/>
  <circle cx="180" cy="212" r="63.66" stroke="#16a34a" stroke-dasharray="140 400" stroke-dashoffset="-180"/>
  <circle cx="180" cy="212" r="63.66" stroke="#f59e0b" stroke-dasharray="80 400" stroke-dashoffset="-320"/>
</g>
<!-- 环心汇总文字 -->
<text x="180" y="204" text-anchor="middle" dominant-baseline="central" font-size="20" font-weight="700" fill="#0f172a">总计</text>
<text class="m" x="180" y="228" text-anchor="middle" dominant-baseline="central">100%</text>

<!-- 右：对齐图例（x=320 起，每行高 40，右侧百分比固定右对齐在 x=612） -->
<rect x="320" y="148" width="14" height="14" rx="4" fill="#2563eb"/>
<text class="b dark-t" x="344" y="155" dominant-baseline="central">类别一名称</text>
<text class="num dark-t" x="612" y="155" text-anchor="end" dominant-baseline="central">45%</text>

<rect x="320" y="192" width="14" height="14" rx="4" fill="#16a34a"/>
<text class="b dark-t" x="344" y="199" dominant-baseline="central">类别二名称</text>
<text class="num dark-t" x="612" y="199" text-anchor="end" dominant-baseline="central">35%</text>

<rect x="320" y="236" width="14" height="14" rx="4" fill="#f59e0b"/>
<text class="b dark-t" x="344" y="243" dominant-baseline="central">类别三名称</text>
<text class="num dark-t" x="612" y="243" text-anchor="end" dominant-baseline="central">20%</text>
```

---

## 5. 斑马纹对比表格卡（`width="760"`，3～5 列参数/方案横评）

- 设表格总高 `th = 46 + 行数 * 44`：
  1. `<defs>` 里放圆角裁剪框：`<clipPath id="tbl"><rect x="28" y="92" width="704" height="th" rx="12"/></clipPath>`
  2. 先铺不带描边的白底投影：`<rect x="28" y="92" width="704" height="th" rx="12" fill="#ffffff" filter="url(#sh)"/>`
  3. 在 `<g clip-path="url(#tbl)">...</g>` 里直接画直角色块与分割线（四角自动裁成圆角，不会溢出）：
     - 表头底条：`<rect x="28" y="92" width="704" height="46" fill="#f1f5f9"/>`（表头文字中心 `y="115"`）
     - 第 `r` 数据行（`r = 0, 1, 2...`）顶 `ry = 138 + r * 44`，高 `44`，文字中心 `cy = ry + 22`：奇数行铺 `<rect x="28" y="ry" width="704" height="44" fill="#f8fafc"/>`，每行顶画分割线 `<line x1="28" y1="ry" x2="732" y2="ry" stroke="#e2e8f0" stroke-width="1"/>`
  4. 最后在 `<g>` 外面盖一层完整圆角描边（不被色块遮挡）：`<rect x="28" y="92" width="704" height="th" rx="12" fill="none" stroke="#e2e8f0" stroke-width="1.5"/>`
- 列对齐：首列（维度名）左对齐 `x="48"` 加粗；中间数据列左对齐或居中；纯数字/价格列右对齐；状态项可加小胶囊徽标（如 `green-pill` + `✓ 支持`、`red-pill` + `✗ 无`）。
