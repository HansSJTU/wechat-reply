# 实物结构草图、平面户型与几何原理图模板

用低思考强度画实物草图或空间平面图时，**不要试图一笔画出复杂自由曲线**。核心秘诀是：**「拆成对称基础几何块 + 正反/前后双画板对照 + 工程引出线外置标注」**——哪怕轮廓简洁，只要对称、比例稳、标注线干净，出来的就是专业工程示意图。

---

## 1. 实物 / 服装款式 / 产品结构草图（双画板对照，`width="840" height="500"`）

适合：衣服款式/拉链开口改造、器物/零件结构、医疗护理用品、家具尺寸、包装展开图等。

- **标准双画板分栏**：
  - 暖白或浅灰蓝总底板：`#faf8f5`（工程图纸感）或 `#f8fafc`
  - 左画板（如「正面 / 闭合态」）：`<rect class="card" x="28" y="92" width="382" height="356" rx="12"/>`，**中心对称轴 `cx = 219`**
  - 右画板（如「背面 / 打开态 / 局部放大」）：`<rect class="card" x="430" y="92" width="382" height="356" rx="12"/>`，**中心对称轴 `cx = 621`**
  - 画板小标题：`<text class="t" x="219" y="122" text-anchor="middle" dominant-baseline="central">正面｜闭合状态</text>`
- **主体对称画法（围绕 `cx` 左右镜像，绝不画歪！）**：
  - 任何左右对称的物体（上衣、瓶身、设备外壳），每个左半边点 `(cx - dx, y)` 都严格对应右半边 `(cx + dx, y)`！
  - 右画板若和左画板主体外形相同（仅开口/状态不同），把主体轮廓写进 `<defs><g id="body">...</g></defs>`（以 `x=0` 为对称中心），左右两边直接 `<use href="#body" x="219" y="0"/>` 与 `<use href="#body" x="621" y="0"/>`，再在各自上方叠加开口/细节，省代码且 100% 一致！
  - 主体填柔和浅灰蓝 `fill="#e2e8f0" stroke="#334155" stroke-width="2" stroke-linejoin="round"`；内部缝线/折痕用细灰虚线 `stroke="#64748b" stroke-width="1.2" stroke-dasharray="4 3"`；**关键设计点（开口、拉链、卡扣、接口）用高对比暖橙色** `stroke="#ea580c" stroke-width="2.8"`（隐蔽拉链加 `stroke-dasharray="6 4"`）。
- **工程引出标注线（文字绝不压在图形轮廓上！）**：
  ```xml
  <!-- 锚点小圆落在部件上 (178, 176) → 斜折向左上侧空白区 → 水平托线 → 外侧文字 -->
  <circle cx="178" cy="176" r="3.5" fill="#ea580c"/>
  <polyline points="178,176 138,154 114,154" fill="none" stroke="#ea580c" stroke-width="1.5"/>
  <text class="m amber-t" x="108" y="154" text-anchor="end" dominant-baseline="central" font-weight="600">隐形拉链起点</text>
  ```
- **尺寸标尺线（双头箭头 + 端头界线）**：
  ```xml
  <line x1="154" y1="396" x2="154" y2="412" stroke="#64748b" stroke-width="1.2"/>
  <line x1="284" y1="396" x2="284" y2="412" stroke="#64748b" stroke-width="1.2"/>
  <line x1="158" y1="404" x2="280" y2="404" stroke="#64748b" stroke-width="1.5" marker-start="url(#arr)" marker-end="url(#arr)"/>
  <rect x="194" y="394" width="50" height="20" rx="4" fill="#ffffff"/>
  <text class="num m" x="219" y="404" text-anchor="middle" dominant-baseline="central">52 cm</text>
  ```
- **底部图例条**（`y="464"`）：用一段 `24px` 示范线段 + 说明文字标明实线/橙色虚线分别代表什么。

---

## 2. 房间户型 / 场地动线 / 方位平面图（`width="760" height="520"`）

- **比例换算**：先定统一比例尺（例如 `1 米 = 48px` 或 `1 米 = 60px`），在开头 `<!-- 算坐标 -->` 里把各房间米数乘比例尺换算成整数像素宽高，确保相邻房间共墙坐标严丝合缝！
- **视觉规范**：
  - 外墙 / 承重墙：`stroke="#1e293b" stroke-width="5"`，房间内按功能铺极淡底色（客厅/公区 `#ffffff`，卧室 `#f8fafc`，厨卫 `#eff6ff`，阳台/绿地 `#f0fdf4`）。
  - 隔墙：`stroke="#475569" stroke-width="2.5"`。
  - **门口**：先用与房间同色的 `stroke-width="7"` 短线段盖断墙体留出门口，再画门板直线与 `90°` 浅灰四分之一圆弧 `<path d="M hx hy L dx dy A r r 0 0 1 ex ey" fill="none" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="3 3"/>`。
  - **窗户**：在墙体上叠一段白底窄矩形 `<rect fill="#bae6fd" stroke="#0284c7" stroke-width="1.5"/>`。
  - **动线箭头**：用蓝色或绿色圆角折线 `stroke="#2563eb" stroke-width="2.5" stroke-dasharray="7 5" marker-end="url(#arr-b)"`。
  - **右上角指北针**：`<polygon points="712,108 705,126 712,122 719,126" fill="#0f172a"/><text class="num m" x="712" y="98" text-anchor="middle">N</text>`。

---

## 3. 几何 / 物理受力 / 数学原理示意图（`width="680" height="440"`）

- 左侧或居中放图形画布区，右侧留 `220px` 放已知条件与推导结论小卡片，避免把公式全糊在几何图形上。
- **常用标准图元**：
  - **主图形边**：`stroke="#0f172a" stroke-width="2.2" fill="none"`（填充阴影面积用 `fill="#dbeafe" fill-opacity="0.55"`）。
  - **辅助线**：`stroke="#2563eb" stroke-width="1.6" stroke-dasharray="6 4"`。
  - **直角符号**（设顶点 `(vx, vy)`，沿两边各退 `14px`）：`<polyline points="vx,vy-14 vx+14,vy-14 vx+14,vy" fill="none" stroke="#64748b" stroke-width="1.5"/>`。
  - **顶点字母（A / B / C / O）**：统一沿角平分线反方向**向外偏移 `16px`**，字号 `16px` 加粗，绝不直接写在交点坐标 `(vx, vy)` 上。
  - **物理受力向量**：从质心 `(cx, cy)` 画粗实线箭头 `stroke="#dc2626" stroke-width="2.5" marker-end="url(#arr-r)"`，力符号（`F`、`mg`、`N`）标在箭头尖端旁 `12px` 处。
