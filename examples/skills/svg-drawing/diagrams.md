# 复杂流程、架构、时序与思维导图模板

画这类图前，依然先在 `<svg>` 前写 `<!-- 算坐标 -->` 算清最底部元素的 `y + 28` 作为 `viewBox` 高度，并复用 `SKILL.md` 中的标准 `<defs>`。

---

## 1. 带条件判断（菱形）与回退回路的流程图（`width="680"`）

核心要点：
- 主干统一居中在 **`cx = 310`**（右侧留出 `x = 460..630` 专门走「否 / 重试」回退折线，绝不撞框！）。
- 普通步骤框：`x="180" width="260" height="60" rx="10"`（中心 `cx=310`，左缘 `180`，右缘 `440`）。
- 菱形判断框（中心 `(310, cy)`，宽 `240`、高 `84`）：
  `<polygon class="amber-box" points="310,cy-42 430,cy 310,cy+42 190,cy"/>`
  `<text class="t amber-t" x="310" y="cy" text-anchor="middle" dominant-baseline="central">判断条件？</text>`
- **「是」主分支向下**：从 `(310, cy+46)` 到下一框顶 `y_next-6`，线上垫背景色胶囊写「是」：
  ```xml
  <line class="line" x1="310" y1="298" x2="310" y2="346" marker-end="url(#arr)"/>
  <rect x="290" y="310" width="40" height="20" rx="5" fill="#f8fafc"/>
  <text class="m green-t" x="310" y="320" text-anchor="middle" dominant-baseline="central" font-weight="700">是</text>
  ```
- **「否」回退或旁路分支向右折回上方步骤**（从菱形右尖 `(434, cy)` 出发，走到 `x=540` 向上折回目标框右缘 `(446, target_cy)`）：
  ```xml
  <path class="line" d="M 434 252 H 540 V 136 H 446" marker-end="url(#arr)"/>
  <rect x="458" y="241" width="60" height="22" rx="5" fill="#fef2f2"/>
  <text class="m red-t" x="488" y="252" text-anchor="middle" dominant-baseline="central" font-weight="700">否·重试</text>
  ```
- 若「否」是去往平行右分支终点框（而非回退）：画布改用 `width="840"`，主干居中在 `cx=260`，右分支框放在 `x="520" width="260"`。

---

## 2. 分层系统架构图（`width="840"`）

核心要点：每层用一个浅色大容器（`x="28" width="784" rx="12"`）+ 左缘 `4px` 竖向强调条，层内放等宽白卡片，层与层之间留 `34px` 画连接箭头和流向标签。

- **层容器高度**：
  - 单排矮芯片层（芯片高 `46`）：层高 `112`（层标题中心 `y = L_y + 27`（强调条 `y = L_y + 16`、高 `22`），芯片 `y = L_y + 50`）。
  - 单排双行卡片层（卡片高 `76`）：层高 `142`（层标题中心 `y = L_y + 27`（强调条 `y = L_y + 16`、高 `22`），卡片 `y = L_y + 50`）。
- **层内白卡片精确列坐标**（层 `x=28..812`，内边距 `16` → 内部 `x=44..796`，总净宽 `752`）：
  - **2 张等宽卡（间距 16）**：`w=368` → `x1=44`, `x2=428`
  - **3 张等宽卡（间距 16）**：`w=240` → `x1=44`, `x2=300`, `x3=556`
  - **4 张等宽卡（间距 12）**：`w=179` → `x1=44`, `x2=235`, `x3=426`, `x4=617`
- **层模板片段**：
  ```xml
  <!-- 第 1 层：y=96, 高 142 (底 238) -->
  <rect class="blue-box" x="28" y="96" width="784" height="142" rx="12"/>
  <rect class="blue-acc" x="28" y="112" width="4" height="22" rx="2"/>
  <text class="t" x="44" y="123" dominant-baseline="central">接入与网关层</text>
  <text class="m" x="796" y="123" text-anchor="end" dominant-baseline="central">HTTPS / WebSocket</text>

  <rect class="card" x="44" y="146" width="368" height="76" rx="10"/>
  <text class="t" x="62" y="172" dominant-baseline="central">客户端接入</text>
  <text class="b" x="62" y="200">小程序 · Web · 移动端统一鉴权</text>

  <rect class="card" x="428" y="146" width="368" height="76" rx="10"/>
  <text class="t" x="446" y="172" dominant-baseline="central">流量调度与限流</text>
  <text class="b" x="446" y="200">按租户配额令牌桶 · 异常熔断降级</text>

  <!-- 层间双向通道（y=238 到下一层 y=272，间距 34） -->
  <line class="line" x1="396" y1="242" x2="396" y2="266" marker-end="url(#arr)"/>
  <text class="m" x="386" y="255" text-anchor="end" dominant-baseline="central">请求下发</text>
  <line class="line" x1="444" y1="268" x2="444" y2="244" marker-end="url(#arr)"/>
  <text class="m" x="454" y="255" dominant-baseline="central">结果回传</text>
  ```

---

## 3. 多角色时序交互图（Sequence Diagram，`width="840"`）

核心要点：
- **顶部角色卡（`y="96" height="48" rx="10"`）中心横坐标固定**：
  - **3 个角色**：`cx = 150, 420, 690`（卡宽 `160`，`x = cx - 80`）
  - **4 个角色**：`cx = 124, 321, 519, 716`（卡宽 `148`，`x = cx - 74`）
- **生命线**：从 `y="144"` 垂直画虚线到 `y_bottom`：`<line class="dash" x1="150" y1="144" x2="150" y2="430"/>`
- **每条交互消息占固定步高 `52px`**（第 `k` 条消息 `y = 186 + k * 52`）：
  - 同步请求用实线 `class="line" marker-end="url(#arr-b)"`（或 `#arr`），异步/返回用虚线 `class="dash" marker-end="url(#arr)"`。
  - 消息文字写在箭头**上方 `10px`**，并在底下垫一块透明感背景色条防止生命线穿过文字：
    ```xml
    <line stroke="#2563eb" stroke-width="2" x1="154" y1="186" x2="414" y2="186" marker-end="url(#arr-b)"/>
    <rect x="204" y="162" width="160" height="19" rx="4" fill="#f8fafc"/>
    <text class="m blue-t" x="284" y="172" text-anchor="middle" dominant-baseline="central" font-weight="600">1. 提交订单请求</text>
    ```
  - 自调用（同一角色自己调自己）：`<path class="line" d="M 424 238 H 464 V 262 H 426" marker-end="url(#arr)"/>`，说明字放在 `x="474" y="250"` 左对齐。

---

## 4. 树状思维导图（左→右单向展开，比放射状更整齐，`width="840"`）

核心要点：放射性四周发散极易撞字，**一律采用「左根 → 中一级分支 → 右二级叶子」三列水平树**，坐标100%可控！
- **列横坐标固定**：
  - 根节点（第 1 列）：`x="36" width="164" height="56" rx="12"`（右缘 `200`，垂直居中于整张图 `cy_root`）
  - 一级分支（第 2 列）：`x="276" width="180" height="44" rx="10"`（左缘 `276`，右缘 `456`）
  - 二级叶子（第 3 列）：`x="532" width="272" height="38" rx="8"`（左缘 `532`，每张叶子纵向间距 `12px`，即步进 `50px`）
- **先从右往左算 `y`（零重叠秘诀）**：
  1. 先把第 3 列所有二级叶子从 `y=96` 往下排（每行 `+50px`，组与组之间额外 `+16px`）；
  2. 每个一级分支的中心 `cy_branch` = **它名下第一片叶子与最后一片叶子中心的平均值**；
  3. 根节点中心 `cy_root` = **第一个与最后一个一级分支中心的平均值**！
- **平滑贝塞尔连线**（左框右缘 `(x1, y1)` 连到右框左缘 `(x2, y2)`，中点 `mx = (x1 + x2) / 2`）：
  - 根 → 一级（`x1=200, x2=276, mx=238`）：`<path d="M 200 y1 C 238 y1, 238 y2, 276 y2" stroke="#2563eb" stroke-width="2" fill="none"/>`
  - 一级 → 二级（`x1=456, x2=532, mx=494`）：`<path d="M 456 y1 C 494 y1, 494 y2, 532 y2" stroke="#94a3b8" stroke-width="1.8" fill="none"/>`
