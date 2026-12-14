<div align="center">

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="panel/ui/wechat-reply.png">
  <source type="image/webp" srcset="panel/ui/wechat-jump.webp">
  <img src="docs/assets/wechat-reply.gif" width="168" height="168" alt="小机器人摇了摇微信图标，从上沿跳进右下角的气泡，变成 wechat-reply 标志">
</picture>

# wechat-reply

**跑在你自己电脑上的微信 AI 助手 —— 听懂语音、看懂图文与视频、记住每段对话，只在恰当时机自然开口**

[![Release](https://img.shields.io/github/v/release/HansSJTU/wechat-reply?style=flat-square)](https://github.com/HansSJTU/wechat-reply/releases)
[![Python](https://img.shields.io/badge/Python-3.11%2B-1E293B?style=flat-square)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-macOS-1E293B?style=flat-square)](https://www.apple.com/macos/)
[![Providers](https://img.shields.io/badge/模型厂商-14_国内外主流-059669?style=flat-square)](#模型推荐)
[![License](https://img.shields.io/badge/License-GPL--3.0--or--later-2563EB?style=flat-square)](LICENSE)

[核心功能](#核心功能) · [模型推荐](#模型推荐) · [快速开始](#快速开始) · [系统架构](#系统架构) · [进阶参考](#进阶参考) · [仓库结构](#仓库结构)

</div>

https://github.com/user-attachments/assets/00425c0c-0069-4ba0-b0e5-473a80d71c48

<p align="center">
  <sub>
    4 分 31 秒 · 中文配音，建议打开声音 · 录自真实运行的 <code>/agent</code> 管理面板，群聊与数据均为虚构<br/>
    看高清版：<a href="https://www.bilibili.com/video/BV1CQk4z6ErK"><b>B站</b></a> · <a href="https://youtu.be/ymXeptGB1w8"><b>YouTube</b></a>
  </sub>
</p>

---

## 核心功能

数据、记忆、密钥和管理面板全部留在本地；**仅开启的会话调用云端模型**，关闭的会话只记录不上传。

- 🎧 **全模态理解**：语音转文字；图片、表情包、PDF / Office 文件、视频号与聊天视频全看懂；自动解析公众号、小红书、B站、知乎、微博等 **10 个平台**链接。
- 🤫 **群聊不刷屏**：单聊必回，群里 @ / 引用 / 语音点名必回；没人叫时过**五层门控**（初筛 → 等待 → 概率打分 → 冷却 → 不确定不回），多条语音自动总结。
- 🧠 **分群长期记忆**：各群独立核心事实 + 情景日志，每日凌晨自动整理，需要时回溯历史。
- ⏰ **提醒与主动推送**：支持公历 / 农历纪念日、Cron 与聊天隐式待办（触发前核对，办完取消、改期顺延）；内置天气预警、股市异动、重要资讯、PATH 通勤插件。
- 🧧 **自动抢红包**（默认关闭，仅 `agent-wechat`）：普通与拼手气红包按拟人随机延迟拆开，可按群开关，支持夜间休眠、祝福语 / 发送人排除、冷却与每日上限，可选抢到后按人设道谢。
- 🔀 **多模型混搭**：内置 **14 家**国内外厂商，回复、转写、打分、看视频各配各的模型，支持按群覆盖。
- 🛠️ **开箱管理**：默认 [`agent-wechat`](https://github.com/thisnick/agent-wechat) 扫码接入（支持 Docker / 远端），可选 macOS 原生通道；内置 `/agent` 面板改完即生效。

---

## 模型推荐

未单独配置的文本 / 视觉角色默认跟随主力对话；视频理解建议 `thinking = false`。所有模型均可在 `/agent` → **「系统设定 → 模型与密钥」** 切换并用内置样例测试。

**主力对话** `reply`

| 供应商 | 模型 ID | 每 100 次回复 | 说明 |
|---|---|---|---|
| DeepSeek | `deepseek-flash` | ¥0.75–1.5 | 国内首选，看图、联网 |
| Gemini | `gemini-3.5-flash-lite` | ¥1.7 | 海外轻量，看图、快 |

**语音转写** `stt`

| 供应商 | 模型 ID | 每 100 条语音 | 说明 |
|---|---|---|---|
| DeepSeek | `asr` | ¥0.07–0.13 | 国内首选，共用 DeepSeek Key |
| 火山豆包语音 | `bigmodel` | ¥0.75 | 录音文件识别极速版，中文、方言准 |
| Gemini | `gemini-3.5-transcribe` | ¥0.34 | 多语种 |
| OpenAI | `gpt-transcribe` | ¥0.30 | 支持群词表 `stt_terms` |

**发言判断** `decide`

| 供应商 | 模型 ID | 每 100 次打分 | 说明 |
|---|---|---|---|
| OpenAI | `gpt-6-luna` | ¥0.22 | 原生 Decisions API |
| Gemini | `gemini-decision-1` | ¥0.22 | 原生 Decisions API |
| DeepSeek 等 | `deepseek-flash` | ¥0.42–0.84 | 模拟打分（没有 Decisions API 时自动启用） |

**视频理解** `video`

| 供应商 | 模型 ID | 每 100 条视频 | 说明 |
|---|---|---|---|
| 火山方舟 | `doubao-seed-2-1-lite-260915` | ¥0.5–1.7 | 国内机器首选，支持大文件、直拉 CDN |
| OpenRouter | `bytedance-seed/seed-2.0-lite` | ¥1.3 | 海外机器首选（余额需 ≥ 1 美元） |
| Gemini | `gemini-3.8-flash` | ¥5.7 | 海外备选，2027 年起价格翻倍 |

> **费用估算方式**（每 100 次 ¥1 即每次约 1 分；按 2026 年 12 月各家公开 API 标价、1 USD ≈ ¥6.7 折算；token 用量取自本项目真实运行的统计，不同模型的分词不同，只作量级参考）：
> - **主力对话**：1 次模型调用 ≈ 输入 12,000 tokens（群上下文、记忆和联网结果，其中约 5,000 命中缓存）+ 输出 100 tokens；回复里用了工具（查链接、记提醒）还会多调一两次。DeepSeek 区间为闲时半价至高峰价；DeepSeek 联网自 2026-11-18 起不再单独收费，搜到的内容按输入 token 计。
> - **语音转写**：微信语音平均约 6 秒（100 条 ≈ 10 分钟）；DeepSeek 单条限 120 秒 / 8 MiB。DeepSeek 区间为限时五折价至原价；豆包是「录音文件识别极速版」按量 ¥4.5/小时（本项目接的这一款），资源包更低。
> - **发言判断**：1 次群聊静默评估（30 条近期消息，可能带图）≈ 输入 3,300 tokens；原生 Decisions API 只计输入，模拟打分另加约 400 tokens 的题目和约 120 tokens 的 JSON 回答。
> - **视频理解**：1 条 30 秒短视频（1 fps、480p 压缩）；Gemini 超过 14 MB 的视频自动走 Files API，思考关不掉。Seed 系列实测约输入 6,000 + 输出 200 tokens，方舟区间对应不含 / 含音轨计费（音频输入 ¥12/百万 tokens）；Gemini 按约 9,000 输入 + 450 输出（含思考）估算，`gemini-3.8-flash` 2027-01-01 起价格翻倍。
> - **日常月花销参考**（每月 300 次回复 + 200 条语音 + 1,000 次群打分 + 30 条 30 秒视频 + 约 100 次长期记忆提取；没算新闻插件的打分、链接摘要和表情包识别）：
>   - 默认国内方案（全用 DeepSeek，视频用方舟）约 **¥7–14 / 月**，其中一大半是模拟打分；发言判断换 OpenAI `gpt-6-luna` 约 **¥5–8 / 月**，语音换豆包约 **¥8.4–15.5 / 月**。
>   - 北美 / 海外方案（回复、转写、打分用 Gemini，视频用 OpenRouter）约 **¥8.9 / 月**；视频也用 Gemini 约 ¥10.2，2027 年起约 ¥11.9。

<details>
<summary><b>常用搭配（可直接复制到 <code>config.local.toml</code>）</b></summary>

**国内方案（默认内置，只需填 `deepseek_api_key` 和 `ark_api_key`）**：

```toml
[models.reply]
use = "deepseek/deepseek-flash"

[models.stt]
use = "deepseek/asr"                     # 或 "volcspeech/bigmodel"

[models.decide]
use = "deepseek/deepseek-flash"          # 自动模拟打分
thinking = false

[models.video]
use = "ark/doubao-seed-2-1-lite-260915"
thinking = false
```

**北美 / 海外方案**（Gemini + OpenRouter）：

```toml
[models.reply]
use = "gemini/gemini-3.5-flash-lite"

[models.stt]
use = "gemini/gemini-3.5-transcribe"

[models.decide]
use = "gemini/gemini-decision-1"

[models.video]
use = "openrouter/bytedance-seed/seed-2.0-lite"   # 或 "gemini/gemini-3.8-flash"
thinking = false
```

</details>

---

## 快速开始

> [!NOTE]
> 建议准备一个**独立的备用微信号**。密钥、配置和聊天记录均存在 `.gitignore` 忽略的 `secrets/`、`config.local.toml` 和 `data/` 中。

需要 Apple Silicon 芯片的 Mac 和 [Homebrew](https://brew.sh)。

### 1. 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/HansSJTU/wechat-reply/main/install.sh | bash
```

脚本把最新发行版下载到 `~/wechat-reply`（可用 `WECHAT_REPLY_DIR` 指定其他位置），然后：

- 用 Homebrew 补装缺少的 `uv`、`ffmpeg`、`node`，并安装经过测试的 `@agent-wechat/cli`；
- 创建 `secrets/keys.toml` 与 `config.local.toml`（已有则不动）；
- 把 `agent-wechat` 守护进程、机器人和管理面板装成开机自启的后台服务，最后打开管理面板。

中途出错时，按提示处理后在 `~/wechat-reply` 中运行 `scripts/setup.sh` 即可接着装；重复运行不会覆盖已有配置。

### 2. 在管理面板中完成配置

打开 <http://127.0.0.1:8766/agent>：

1. 用**独立的备用微信号**在面板登录页扫码接入（已登录则自动进入面板）；
2. 在 **系统设定 › 模型与密钥** 中至少为一家模型厂商填入 API Key；
3. 点 **「+」** 添加助手要回复的会话。

保存后立即生效，无需重启。

### 3. 更新与卸载

```bash
~/wechat-reply/scripts/setup.sh update   # 更新到最新发行版并重启服务
```

从 v0.1.x 升级也是这一条，旧配置会自动转换；手动升级、退回旧版等见 [v0.2.0 更新说明](docs/releases/v0.2.0.md)。

卸载后台服务：依次运行 `scripts/install.sh uninstall`、`scripts/install.sh panel uninstall`、`scripts/install.sh wx uninstall`。配置、聊天记录与助手号登录状态都会保留。

<details>
<summary><b>手动安装</b></summary>

```bash
brew install uv ffmpeg node
git clone https://github.com/HansSJTU/wechat-reply.git && cd wechat-reply
npm install -g @agent-wechat/cli@4.7.1
scripts/install.sh wx             # agent-wechat 守护进程（127.0.0.1:6174），开机自启
mkdir -p -m 700 secrets && cp examples/keys.toml secrets/keys.toml && chmod 600 secrets/keys.toml
cp examples/config.local.toml config.local.toml
scripts/install.sh panel          # 管理面板后台服务（日志：data/panel.log）；打开 http://127.0.0.1:8766/agent 扫码登录助手号
uv run monitor.py run --dry-run   # 试运行：只打日志不发送
scripts/install.sh                # 机器人后台服务（日志：data/monitor.log）
```

也可以不装后台服务，在前台运行 `uv run monitor.py run` 与 `uv run panel/server.py serve`。`agent-wechat` 跨机或 Docker 部署见 [`agent-wechat` 文档](https://thisnick.github.io/agent-wechat/)，并在 `secrets/keys.toml` 填 `agent_wechat_token`、`config.local.toml` 设 `[wechat] agent_wechat_url`；此时 `scripts/setup.sh` 不会在本机安装守护进程。

</details>

<details>
<summary><b>常用命令行速查</b></summary>

| 命令 | 说明 |
| :--- | :--- |
| `uv run monitor.py run [--dry-run]` | 前台运行（`--dry-run` 仅记录日志、不发送） |
| `uv run monitor.py login [--qr]` | 在终端登录助手号：扫描它保存的二维码图片（一般直接在面板扫码即可） |
| `uv run monitor.py chats [关键词]` | 列出或搜索会话 ID |
| `uv run monitor.py send --to <id> --text '你好'` | 发送测试文本 |
| `uv run monitor.py sync-emoji` | 同步并标注收藏表情包 |
| `uv run monitor.py send-emoji --to <id> --md5 <前缀>` | 发送指定表情包 |
| `touch data/STOP` / `rm data/STOP` | 全局暂停 / 恢复回复 |
| `uv run tests/run.py` | 运行全套离线单元测试 |

</details>

---

## 系统架构

主程序运行在 macOS（依托 `launchd` 与 `kqueue`），经 `wxbot/transport/` 接入微信，上层能力完全共享。

<p align="center">
  <img src="docs/assets/architecture.svg" alt="wechat-reply 系统组件架构图" width="100%" />
</p>

| 通道（`[wechat] transport`） | 接入方式 | 特点 |
| :--- | :--- | :--- |
| **`agent-wechat`（默认）** | 扫码登录守护进程，SSE 实时推送 | 部署最轻，支持 Docker / 远端，发送幂等 |
| **`local`（macOS 原生）** | 官方微信 `4.2.0.12`（Apple Silicon），内存解密 + Frida 发送 | 走官方客户端风控更低，明文不落盘；额外支持小程序卡片与**视频号原生下载** |

<p align="center">
  <img src="docs/assets/flow.svg" alt="消息响应与主动服务双链路图" width="100%" />
</p>

---

## 进阶参考

<details>
<summary><b>十大内容平台、文档与视频解析能力</b></summary>

开启状态的会话会自动在后台并发预读分享链接、文件与视频，将生成的 `简介` 写入历史与记忆库，并为回复模型提供 `read_link` / `read_file` 按需深读。

> **安全边界**：仅访问当前聊天中真实出现过的公网 URL（重定向与媒体下载均严格拦截 `localhost` 及内网地址，防 SSRF），站点 Cookie 严格限定在所属域名发送；关闭会话不发起任何抓取。

| 平台 / 类型 | 解析能力与策略 | 会话登录方式 |
| :--- | :--- | :--- |
| **微信公众号** | 提取文章标题、公众号名、发布时间与完整正文 | 无需登录 |
| **小红书** | 提取笔记正文；图文结合配图做视觉摘要，视频下载紧凑 MP4 交由视频模型总结 | 无需登录 |
| **哔哩哔哩** | 优先拉取人工/AI 字幕总结，长视频从不下载；无字幕短视频可选走视频模型；支持专栏与动态 | `/agent` 内联扫码登录，每日自动续期 |
| **微博** | 读取正文、转发、长微博、头条文章；带图走视觉摘要，短视频走视频模型 | 游客可用；支持 `/agent` 独立 WebKit 扫码 |
| **知乎** | 读取回答、专栏、想法及问题（自动汇总前 N 条高赞回答）；带图结合视觉理解 | `/agent` 独立 WebKit 扫码（支持 `z_c0` 备用） |
| **豆瓣** | 读取书影音条目、影评/书评/日记及小组热帖与精选回复 | 无需登录 |
| **今日头条** | 解析短链、文章、微头条与视频简介；多图帖自动结合视觉模型 | 无需登录 |
| **腾讯新闻** | 解析新闻正文、热点专题与视频简介；纯图报道自动结合视觉模型 | 无需登录 |
| **抖音** | 解析短链与分享页（遇 Argus 空壳自动走本地无界面 WebKit）；图文结合配图做视觉摘要，短视频下载紧凑 MP4 交由视频模型总结 | 游客可用；支持 `/agent` 独立 WebKit 扫码 |
| **视频号 & 聊天视频** | 时长与体积上限控制、`ffmpeg` 智能压缩后交由 `[models.video]` 概括画面与口播 | 视频号原生下载需 `local` 通道 |
| **聊天文件（`docs.py`）** | PDF（自动识别扫描件）、`.docx`/`.pptx`/`.xlsx`（防 Zip 炸弹与 DTD）、`.doc`/`.rtf`、`.txt`/`.md`/`.csv` | 直接读取本地文件，不额外拷贝落盘 |

**地图（`features/maps/`，按会话选用）**：回复时可调用 `map_search`（城市内关键词搜索、某地附近按距离排序）与 `map_route`（开车、公交地铁最多 3 个方案含线路站点和车次、步行）。两家地图：**高德**（`features/maps/amap.py`，国内，带评分/人均/电话、打车费与过路费）和 **Google 地图**（`features/maps/google.py`，国外；Google Cloud 项目要绑结算账号并启用 Places API (New) 与 Routes API，默认只取免费额度较多的字段档；国内网络要给机器人开代理）。两家各是一个插件（`features/maps/__init__.py` 的 `MapPlugin`，回复工具类，不用开主动消息），在会话的「插件」页添加（两个都加时模型按地点在不在中国大陆挑一家）；同一页的「常用地点」每行写一个「名字 = 地址」（如 `家（爸妈）= XX市…`、`外婆家 = …`），说「回外婆家」就直接按地址查、不用再问，地址只在这个会话加了地图插件时才交给模型。两家都只请求固定主机，Key 存 `secrets/keys.toml`（`amap_key` / `google_maps_key`）且不进日志；在 `/agent` 系统设定 → 提醒与插件 → 回复工具 填 Key、点「检测 Key」。

**技能（`features/skills.py`，按会话选用）**：写给回复模型的做法和资料，每个技能一个文件夹 `data/skills/<name>/`，格式同 Agent Skills（`SKILL.md` 开头写 `name`、`description`，可选 `title`，下面是正文；旁边放 `.md`/`.txt`/`.csv` 等参考文件）。每个技能自动成为一个插件 `skill-<name>`（`features/skills.py`，回复工具类，不用开主动消息），在会话的「插件」页添加。回复时模型只看到挂着的技能的名字和「什么时候用」，对得上才调用 `use_skill` 打开正文、用 `read_skill_file` 读参考文件；很短、每次都用的技能可设「加载方式 = 总是」直接放进提示词。技能只影响怎么回答，不改变机器人什么时候开口；只读文本，脚本等文件一律不执行。在 `/agent` 系统设定 → 提醒与插件 → 技能 新建、粘贴 SKILL.md 或导入 zip / 文件夹，编辑正文和附带文件；删除时移到 `data/skills/.trash/` 并从各会话摘掉。会话的插件页能「试一句话」，看模型打开了哪个技能、读了什么。`examples/skills/` 自带两个示例：`svg-drawing`（SVG 画图排版：固定栅格、先算坐标的注释与图表/草图模板，配合 `svg` 插件使用）和 `writing-help`（帮忙写祝福、通知、请假条等），在面板「新建或导入技能」页直接点「添加」，或拷到 `data/skills/` 下即可。

</details>

<details>
<summary><b>长期记忆、智能提醒与 4 款主动推送插件</b></summary>

在 `config.local.toml`（或 `/agent` 会话配置页）开启 `memory = true` 与 `proactive = true` 即可启用：

- **分层长期记忆（`wxbot/features/memory.py`）**：开启状态的消息实时进入子串检索索引（精准命中 1–2 字中文短词）；空闲或累计到阈值后自动提取情景摘要、更新核心事实、捕捉隐式待办，每日凌晨归档过期事实并按日合并情景日志。
- **多形态智能提醒（`wxbot/core/lunar.py` · `wxbot/core/cron.py`）**：支持显式设定、聊天隐式捕捉、**公历 / 农历**年度纪念日（内置 1900–2100 历表与提前提醒）、日/周/月重复及 5 位 Cron（按会话时区触发）。触发前自动核对近期聊天记录，办完自动取消、改期自动顺延。
- **可插拔主动插件（`wxbot/features/`）**：新插件是 `features/` 下的一个模块，继承 `ChatAttachable` 与 `Pusher`（`features/__init__.py`），在模块末尾登记这两个切片，再把模块名加进 `wxbot/app/bootstrap.py` 的 `BUILTIN`，调度线程与 `/agent` 面板就都能看到它。内置 4 款插件：
  - **和风天气（`weather`）**：官方气象预警、分钟级临近降雨与次日大幅降温/大风监测；内置**智能择时秘书**，结合群作息时间安排最佳发送时刻（解除自动撤回，临近 90 分钟内的提醒自动合并）。
  - **股市异动（`market`）**：A 股 / 港股 / 美股实时行情（腾讯财经为主、Yahoo 兜底，免 API Key），仅交易时段轮询，支持涨跌幅阶梯与目标价。
  - **重要资讯（`news`）**：华尔街见闻快讯、财联社加红电报及自定义 RSS/关键词，经 Decisions API 高阈值筛选，仅推送重磅突发。
  - **PATH 通勤监控（`path`）**：接入官方 PANYNJ 警报（免 API Key），仅在工作日定向通勤时段轮询（自动跳过美国联邦假日），仅严重延误/停运时通知并在恢复后补发解除播报。
  - 另有三款**回复工具插件**，不推送、不用开主动消息：**高德地图（`amap`）** 与 **Google 地图（`google_maps`）**，加上后回复时能查地点和路线（见上文「地图」）；**SVG 画图（`svg`）**，回复时能画示意图、流程图，渲染成图片发出（需 `agent-wechat` 通道）；`data/skills/` 里的每个**技能**也是一个回复工具插件（见上文「技能」）。
- **防打扰与并发**：提醒检查（每 30 秒）与插件/记忆维护（每 60 秒）独立线程运行，互不阻塞；遵循会话本地免打扰时段（默认 `23:00–06:00`，仅显式夜间提醒与当夜生效的橙/红预警可突破）、每日上限与最小间隔，每次决策均留痕于推送日志。

</details>

<details>
<summary><b>10 个内置模型角色与 14 家厂商一览</b></summary>

`ai/` 模块统一管理模型路由、密钥读取、工具调用循环与 Token/延迟埋点（可在 `[chat_profiles.<会话>.models.<角色>]` 按群独立覆盖）：

- **通用文本与视觉（默认跟随 `reply`）**：`reply`（回复）、`vision`（表情包识别）、`link_summary`（链接/文件/字幕摘要）、`judge`（群聊模型判断模式）、`summary`（群语音总结）、`memory`（记忆提取与压缩）、`proactive`（提醒与插件撰稿）
- **专用能力**：`video`（视频理解：火山方舟、OpenRouter、Gemini）、`decide`（概率打分：OpenAI / Gemini 原生 Decisions API，其余厂商自动模拟打分）、`stt`（语音转写：OpenAI、火山豆包语音、Gemini、DeepSeek、智谱、硅基流动）
- **内置 14 家厂商**：
  - **国内**：DeepSeek、智谱 GLM、月之暗面（Kimi）、阿里云百炼、火山方舟、火山豆包语音、MiniMax、阶跃星辰、腾讯混元、百度千帆、硅基流动
  - **海外与聚合**：OpenAI、Gemini、OpenRouter
- 也可通过 `[providers.<id>]` 接入任意 OpenAI 兼容或本地推理服务（设置 `api = "chat" | "responses"`、`base_url` 与 `key`）。

</details>

<details>
<summary><b>接入外部 HTTP 语音转写服务（本地 Whisper / FunASR / 方言识别）</b></summary>

若希望接入自建的本地或方言语音识别服务，在 `config.local.toml` 中配置：

```toml
[stt]
provider = "http"
url = "http://127.0.0.1:8767/transcribe"
offline = true        # 可选（仅限本机服务）：关闭会话也离线听语音，响应口头「开启」
fallback = "openai"   # 服务不可用或未听清时，自动回退至云端 [models.stt]
```

请求以 `multipart/form-data` 发送 `file`（WAV）与元数据 `meta`，服务返回 JSON `{"text": "...", "steps": [...], "candidates": {...}, "meta": {...}, "usage": [...]}`（仅 `text` 必填），并支持流式 NDJSON 实时回报步骤；完整协议见 [`wxbot/media/stt.py`](wxbot/media/stt.py)。

</details>

<details>
<summary><b>使用 <code>local</code> 原生客户端通道（macOS Apple Silicon · 官方微信 4.2.0.12）</b></summary>

> [!NOTE]
> **为什么还要提供 `local` 原生通道？**
> - **官方客户端登录，风控风险更低**：直接运行官方 macOS 微信桌面端，不走第三方协议登录，也无需担心第三方协议失效。
> - **独享视频号原生下载与小程序卡片**：支持下载视频号原片交给视频模型理解（如帮家人看视频号辟谣）并读取小程序分享卡片，`agent-wechat` 目前不支持这两项。
> - **与桌面端同屏共存**：本机照常开微信查看和手动插话，收发都走官方客户端链路，本地加密库仅在内存中增量解密、明文不落盘。

### 运行原理

macOS 官方微信不提供机器人 API，`local` 通道从桌面客户端两端直接协同工作：

0. **一次性捕获密钥**：微信本地数据库采用 SQLCipher 4 加密（AES-256-CBC + 每 4 KB 页 HMAC-SHA512）。启动阶段通过 `lldb` 在重签名的调试副本上拦截 CommonCrypto 调用，校验第 1 页 HMAC 后存入 `secrets/`（重登前长期有效）。
1. **零轮询内存解密**：`kqueue` 监听 `-wal` 写入事件，`livedb.py` 仅将变更页增量解密到私有内存 SQLite，明文永不落盘。
2. **多模态读取**：语音从 `media_0.db` 提取 SILK 解码为 WAV；原图由 Frida 触发微信 CDN 下载（或离线解密 `.dat` 并将 HEVC `wxgf` 经 `ffmpeg` 转为 JPEG）。
3. **原生发送链路**：注入调试副本的 Frida Agent 监听客户端自身发送函数。每次重启微信后在桌面端手动给任意人发一条文字作为*种子（seed）*，此后所有回复与表情包即可复用该上下文经官方链路发出。

### 环境要求

- Apple Silicon Mac + 官方安装包微信 4.x（`/Applications/WeChat.app`）。
- 读取兼容 4.x 各版本；**发送严格限定微信 `4.2.0` build `270348`（`4.2.0.12`，arm64）**，发送前会自动校验 `wechat.dylib` UUID。

### 部署步骤

1. **安装工具**：
   ```bash
   xcode-select --install
   brew install uv ffmpeg
   git clone https://github.com/HansSJTU/wechat-reply.git && cd wechat-reply
   ```
2. **登录官方微信同步消息**：打开 `/Applications/WeChat.app` 完成同步，在任意聊天点开至少一张收到的图片（供推导图片密钥），然后**彻底退出微信（⌘Q）**。
3. **生成可调试微信副本**：运行 `wxbot/transport/local/setup/make_debug_wechat.sh`，生成 `~/Applications/WeChat-debug.app`（与原版共享登录态与数据目录；此后始终运行该副本，每次微信升级后重跑）。
4. **捕获数据库密钥**：先在终端 1 启动监听，再在终端 2 启动调试副本：
   ```bash
   # 终端 1
   mkdir -p -m 700 secrets
   lldb -o "command script import wxbot/transport/local/setup/hook_cc.py" -o "hookwait 180 $PWD/secrets/captures.tsv" -o quit
   ```
   ```bash
   # 终端 2
   open ~/Applications/WeChat-debug.app
   ```
   微信启动后点开几个聊天窗口，捕获 256000 轮 PBKDF 口令后脚本自动退出（无需 `sudo`）。
5. **校验并保存密钥（随后删除抓包文件）**：
   ```bash
   ACC=$(ls -d ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_*/ | head -1)
   uv run wxbot/transport/local/setup/verify_keys.py --account-dir "$ACC" --captures secrets/captures.tsv --out secrets/wechat_keys.json
   rm secrets/captures.tsv
   uv run wxbot/transport/local/setup/derive_image_key.py
   ```
   确认输出 `raw key: found`（未找到则退出微信重做第 4 步）。
6. **切换配置**：复制 `examples/keys.toml` 与 `examples/config.local.toml`，在 `config.local.toml` 中设置 `[wechat] transport = "local"`，运行 `uv run monitor.py chats`。
7. **试运行**：保持 `WeChat-debug.app` 运行，执行 `uv run monitor.py run --dry-run`，并在桌面端手动发一条任意文字激活发送种子；确认无误后去掉 `--dry-run`。
8. **后台服务授权**：运行 `scripts/install.sh` 后，在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」中添加 `~/Library/Application Support/wechat-monitor/WeChat Monitor.app`（`⌘⇧G` 输入路径），随后再次运行 `scripts/install.sh` 重启生效。

### 微信升级说明

- 微信升级或重登录后，重做第 3–5 步重新获取密钥。
- 若微信升级导致发送停用（`wechat.dylib` UUID 不符），读取、转写与回复生成仍可用；适配新版本发送可参考 [WeChat-ChatBot-Mac](https://github.com/Gusion1017/WeChat-ChatBot-Mac) `hook/versions/` 更新 `wxbot/transport/local/agent.js` 中的 `offsets` 与 `EXPECTED_UUID`（建议关闭微信自动更新）。

</details>

<details>
<summary><b>底层密钥结构与本地数据格式参考（<code>local</code> 通道）</b></summary>

### 密钥文件（`secrets/wechat_keys.json`，权限 `600`，严禁提交或外泄）

- `raw_key`：账号级 SQLCipher 口令（PBKDF2-SHA512，256000 轮，`kdf` 保存派生参数），可派生并打开包括新建库在内的所有数据库。
- `databases`：经第 1 页 HMAC 校验的各分库页密钥缓存。
- `image`：V2 `.dat` 离线推导图片密钥（`aes = md5(uin + wxid)[:16]`，`xor = uin & 0xff`）。

### 微信 4.x 本地格式笔记

- **数据库**：SQLCipher 4，AES-256-CBC，4096 字节页，页尾 80 字节保留区（16B IV + 64B HMAC-SHA512）。`livedb.LiveDB` 实时合并已提交的 `-wal` 帧（`wxcrypto.wal_pages`）。
- **消息表**：`message_0.db` → `Msg_<md5(username)>`，`message_content` 可能经 zstd 压缩（`WCDB_CT_message_content = 4`）。常见类型：`1` 文本、`3` 图片、`34` 语音、`43` 视频、`47` 表情、`49` 应用/链接/文件。
- **语音**：`media_0.db` → `VoiceInfo.voice_data`，格式为 `0x02` + SILK v3（去首字节后由 `pilk` 解码为 24 kHz WAV）。
- **图片**：`msg/attach/<md5(chat)>/<YYYY-MM>/Img/<md5>[_t|_h].dat`。解密后的原图多为 `wxgf` 封装（第 4 字节为头长度，后接单/双路 HEVC 码流），由 `ffmpeg` 转为标准 JPEG。
- **文件**：`msg/file/<YYYY-MM>/<文件名>`（明文存放，重名追加 `(1)` 后缀，按大小与 MD5 匹配）。

</details>

---

## 仓库结构

| 目录 / 文件 | 职责 |
| :--- | :--- |
| `monitor.py` · `wxbot/app/` | 机器人入口与核心管线：收消息 → 多模态理解 → 门控与回复 → 记忆与主动服务；`bootstrap.py` 统一加载内置的读取器和功能 |
| `wxbot/core/` · `infra/` · `media/` · `readers/` | 下面几层：配置、存储、日程计算；联网、通用模型调用、运行状态；语音、图片、视频、文档的理解；各站点的链接读取。上层可以 import 下层，反过来不行（`tests/test_layers.py` 检查） |
| `wxbot/transport/` | 微信传输层：`agent_wechat/`（默认守护进程）与 `local/`（原生解密、Frida 发送与 `setup/` 工具） |
| `wxbot/features/` | 按会话挂载的功能：读链接、文件、表情、记忆，主动推送插件（天气、行情、资讯、PATH 通勤）、回复工具（高德地图、Google 地图、SVG 画图）和技能（`data/skills/` 里每个技能一个）；分层见 [`docs/architecture-refactor.md`](docs/architecture-refactor.md) |
| `ai/` | 模型调度层（`responses` / `chat` / `decisions` / `audio` / `gemini`）、密钥读取与用量统计 |
| `panel/` | `/agent` 免构建原生管理面板（聊天、记忆、提醒、插件、系统设定、表情包、用量），详见 [`panel/README.md`](panel/README.md) |
| `install.sh` · `scripts/` | 一键安装入口与 `setup.sh`、macOS LaunchAgent 安装脚本（机器人、面板、`agent-wechat`）与原生启动器 |
| `examples/` | 个人配置模板 `config.local.toml`、密钥模板 `keys.toml` 与示例技能 `skills/svg-drawing/`、`skills/writing-help/` |
| `tests/` | 离线单元测试，运行 `uv run tests/run.py` |
| `pyproject.toml` · `uv.lock` | 机器人、面板、测试和脚本共用的依赖清单与锁定版本；在项目目录里 `uv run` 时都用同一个 `.venv`。改了依赖要运行 `uv lock` 并一起提交 `uv.lock` |

---

## 版本与发布

[GitHub Releases](https://github.com/HansSJTU/wechat-reply/releases) 提供各版本的中文更新说明和源码下载。运行 `uv run monitor.py --version` 可查看本地 wechat-reply 的版本。上面安装的 `@agent-wechat/cli` 有独立的版本号。

维护者发布新版时，把 [`wxbot/__init__.py`](wxbot/__init__.py) 的 `__version__` 和 `pyproject.toml` 的 `version` 改成新版本号，运行 `uv lock` 让 `uv.lock` 跟上，在 `docs/releases/v主版本.次版本.修订号.md` 写好更新说明，再一起提交。推送对应的 Git 标签（如 `v0.1.0`）后，GitHub Actions 会核对这三处版本号并用该说明创建 Release。

## 开源协议

本项目基于 **GPL-3.0-or-later** 协议开源，详见 [LICENSE](LICENSE)。其中 `local` 通道原生发送模块改编自 GPL-3.0 开源代码，来源声明见 [`wxbot/transport/local/setup/NATIVE_SEND_NOTICE.md`](wxbot/transport/local/setup/NATIVE_SEND_NOTICE.md)。
