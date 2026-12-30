<div align="center">

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="panel/ui/wechat-reply.png">
  <source type="image/webp" srcset="panel/ui/wechat-jump.webp">
  <img src="docs/assets/wechat-reply.gif" width="128" height="128" alt="小机器人摇了摇微信图标，从上沿跳进右下角的气泡，变成 wechat-reply 标志">
</picture>

# wechat-reply

**以会话为中心的微信 AI 助手**

跑在你自己的 Mac 或 Linux 服务器上，听得懂语音、看得懂图文与视频，只在恰当时机开口。<br/>
点开一个群，就能顺着聊天看懂它为什么接话、为什么沉默，也能随时改掉它记错的事。

**[在线体验 →](https://hanssjtu.github.io/wechat-reply/)** 不用安装，在网页里和助手聊两句，旁边就是真实的管理面板。

[![Release](https://img.shields.io/github/v/release/HansSJTU/wechat-reply?style=flat-square)](https://github.com/HansSJTU/wechat-reply/releases)
[![Python](https://img.shields.io/badge/Python-3.11%2B-1E293B?style=flat-square)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-1E293B?style=flat-square)](#快速开始)
[![Providers](https://img.shields.io/badge/模型厂商-14_国内外主流-059669?style=flat-square)](#模型推荐)
[![License](https://img.shields.io/badge/License-GPL--3.0--or--later-2563EB?style=flat-square)](LICENSE)

[在线体验](https://hanssjtu.github.io/wechat-reply/) · [设计理念](#设计理念) · [快速开始](#快速开始) · [核心功能](#核心功能) · [模型推荐](#模型推荐) · [系统架构](#系统架构) · [进阶参考](#进阶参考) · [仓库结构](#仓库结构)

</div>

https://github.com/user-attachments/assets/00425c0c-0069-4ba0-b0e5-473a80d71c48

<p align="center">
  <sub>
    4 分 31 秒 · 中文配音，建议打开声音 · 录自真实运行的 <code>/agent</code> 管理面板，群聊与数据均为虚构<br/>
    看高清版：<a href="https://www.bilibili.com/video/BV1CQk4z6ErK"><b>B站</b></a> · <a href="https://youtu.be/ymXeptGB1w8"><b>YouTube</b></a>
  </sub>
</p>

---

## 设计理念

大多数 Agent 后台围绕模型、插件、日志等系统模块组织界面。那种设计是给工程师看的，不是给普通用户用的。

我们的 `/agent` 管理面板像日常聊天和系统设置一样工作。**看懂助手的判断，应该像翻聊天记录一样自然。调整它的行为，应该像改手机设置一样顺手。**

### 以会话为中心

像在微信里一样，先选一个人或一个群。点开家庭群，这个群的聊天、记忆、提醒、插件和设置都在一起。共用的模型和密钥只需在「系统设定」里配一次。

比如，给家庭群添加高德地图插件，在「常用地点」里填好「外婆家」的地址，家人就能直接问「从南站到外婆家要多久」。换到徒步群，同一个助手可以有另一份地点表。

**助手能做什么、什么时候开口，由你分开决定。** 即使关掉家庭群的「主动发言」，家人依然可以在语音里点名问路。

### 顺着聊天记录看懂助手的判断

<picture>
  <source media="(max-width: 560px) and (prefers-color-scheme: dark)" srcset="docs/assets/panel-chat-mobile-dark.jpg">
  <source media="(max-width: 560px)" srcset="docs/assets/panel-chat-mobile.jpg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/panel-chat-dark.jpg">
  <img src="docs/assets/panel-chat.jpg" width="100%" alt="家庭群管理面板。妈妈问大家几点到，助手判断自己答不准，没有接话。小雨在语音里点名问路，助手调用高德地图后回复。">
</picture>

<sub><code>/agent</code> 管理面板截图，使用虚构数据。转写、发言判断和工具调用显示在面板里，群里只收到助手的回复。</sub>

图里的助手叫「小满」。妈妈问「你们几点到？」时，小满没替家人回答。**原消息下方就能看到它为什么「不开口」**：「没人接」得分很高，「能答准」却没过线。如果它本来能答，只是还在发言冷却期，卡片上会写「想开口，没说」。

下一条语音里，小雨直接叫了「小满」。语音气泡下直接给出转写和「点名 → 直接回复」，回复下方则标出它用高德查了驾车路线及耗时。有人发表情包、视频、文件或分享链接时，助手读出的简介同样附在原消息下方。

启用长期记忆后，点进这个群的「核心记忆」，还能预览助手回复时会参考的内容。记错的可以直接改，过时的可以归档。

### 让设置容易找到，也容易改回来

设置页借鉴了 iOS 和 macOS 的分层导航。常用项放在手边，高级选项点进去再看。**只有开关就在同一页时，受它控制的选项才会隐藏。**

比如关掉「主动发言」，同页的「发言阈值」随即收起，下一层「高级群聊与总结设置」里的「发言冷却时间」则留在原处变灰，注明「主动发言」没开。你仍能找到它，也知道怎样让它生效。

<picture>
  <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="docs/assets/panel-settings-dark.jpg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/panel-settings.jpg">
  <source media="(prefers-color-scheme: dark)" type="image/webp" srcset="docs/assets/panel-settings-dark.webp">
  <source type="image/webp" srcset="docs/assets/panel-settings.webp">
  <img src="docs/assets/panel-settings.gif" width="100%" alt="在系统设定的「群聊与语音」里关掉「主动发言」，判断模式、发言阈值、语音消息阈值和发言延迟随即收起。再点进下一层「高级群聊与总结设置」，发言冷却时间等选项仍在，标题变灰，下方注明「当前不生效：『主动发言』没开」。">
</picture>

<sub>系统设定 › 群聊与语音，使用虚构数据。关掉「主动发言」后同页的相关选项收起；点进下一层，相关选项留在原处并注明原因。</sub>

- **看得出改过什么。** 会话里的灰字和「默认（…）」表示沿用全局设置。清空自定义值或选回「默认」就能恢复，不用满屏放重置按钮。
- **分得清保存和生效。** 设置改完自动保存。右上角先显示「已保存」，再显示「同步中…」「已生效」或「加载失败」等状态。
- **回得去刚才的位置。** 手机端采用独立的层级页面，不是简单缩放。无论在桌面还是手机上从子页面返回，列表都停在离开时的位置。往上翻聊天记录时，新消息只提示条数，不会把你拉回底部。

---

## 快速开始

> [!NOTE]
> 建议准备一个**独立的备用微信号**。密钥、配置和聊天记录都存在本机的 `~/wechat-reply` 里，更新和卸载都不会动它们。

支持 Apple Silicon 芯片的 Mac（需 [Homebrew](https://brew.sh)）与 **Linux 服务器**（见下方 [Linux 服务器部署](#linux-服务器部署)）。默认通过 [`agent-wechat`](https://github.com/thisnick/agent-wechat) 扫码接入微信。

### 1. 安装

不用下载源码。用 [uv](https://docs.astral.sh/uv/) 运行 [PyPI 上的安装包](https://pypi.org/project/wechat-reply/)：

```bash
brew install uv            # 已经有 uv 就跳过
uvx wechat-reply setup
```

`setup` 会依次：

- 用 Homebrew 补装缺少的 `ffmpeg`、`node`、`yt-dlp`，并安装经过测试的 `@agent-wechat/cli`。
- 在 `~/wechat-reply` 创建 `secrets/keys.toml` 与 `config.local.toml`（已有则不动）。想放在别处，先设好环境变量 `WECHAT_REPLY_DIR`，以后运行 `uvx wechat-reply` 时也要带上它。
- 把 `agent-wechat` 守护进程、机器人和管理面板装成开机自启的后台服务，最后打开管理面板。

中途出错时，按提示处理后再运行一次即可接着装，重复运行不会覆盖已有配置。

### 2. 开启第一个会话

打开本机的[管理面板](http://127.0.0.1:8766/agent)。

1. 用备用微信号在面板登录页扫码，已登录可跳过。
2. 在 **系统设定 › 模型与密钥** 填入 API Key 并保存。[默认方案](#模型推荐)用 DeepSeek 处理对话、语音转写和发言判断，用火山方舟理解视频。
3. 点会话列表右上角的 **「+」**，选一个好友或群聊。首次添加时默认只在本机记录消息。
4. 面板会自动进入该会话的「配置」。在「基本开关」里打开 **「启用机器人」**，再到「聊天」里点右上角的「机器人已开启」，即可查看回复规则和开关记录。

在微信里也能随时暂停或恢复回复。单聊直接发 `关闭` 或 `开启`，群聊先 @ 助手再发指令。

> **关闭回复后，助手仍在本机记录这个会话。** 关闭期间的语音不会送到云端转写，这段时间的消息也不会在重新开启后交给模型补读。要停止记录，在该会话的「配置」底部选「停止监听此会话」。

### 3. 更新与卸载

```bash
uvx wechat-reply update      # 更新到最新版本并重启服务
uvx wechat-reply uninstall   # 移除后台服务和程序，配置、聊天记录与助手号登录状态都会保留
```

更新或重启时还没处理完的消息会先存在本机，机器人起来后接着处理。超过 10 分钟的只记录，不再回复。

**以前用一键脚本装在 `~/wechat-reply` 的**，直接运行 `uvx wechat-reply setup` 就会换成安装包，并接着用原来的配置和聊天记录。装在其他目录的，运行 `WECHAT_REPLY_DIR=原来的目录 uvx wechat-reply setup`。换好以后，那个目录里只有 `config.local.toml`、`secrets/` 和 `data/` 还在使用。

### Linux 服务器部署

> [!NOTE]
> Linux 版目前是**测试版**。站点扫码登录在家用网络上测试通过，云服务器的 IP 可能会被站点拦下；遇到问题欢迎[反馈](https://github.com/HansSJTU/wechat-reply/issues)。服务器在海外时，建议把视频模型换成 OpenRouter 的 `bytedance-seed/seed-2.0-lite`，默认的火山方舟在北京，跨洋访问很慢。

- **环境要求**：`x86_64` 或 `aarch64` 架构、glibc ≥ 2.36（如 **Ubuntu 24.04+** / **Debian 12+**；Ubuntu 22.04 或 Alpine 等旧版/musl 系统请改用下方 Docker Compose）。Linux 仅支持 **`agent-wechat`** 通道（`local` 原生客户端通道仅支持 macOS）。
- **无桌面通知**：Linux 服务器没有系统桌面弹窗通知，助手号掉登录、配置报错等提醒请查看 `/agent` 管理面板或日志（`data/monitor.log` / `docker compose logs -f`）。

#### 方式 A：原生部署（`systemd --user`，推荐）

以**普通用户**登录服务器（不要以 `root` 或 `sudo su` 直接执行），先装好两样东西：

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)**：`curl -LsSf https://astral.sh/uv/install.sh | sh`，装完重新登录一次。
- **Node.js ≥ 24.16.0**：本机运行 `agent-wechat` 守护进程需要。不要用 Ubuntu 24.04 apt 默认的 Node 18.19，可用 [NodeSource 24.x](https://github.com/nodesource/distributions) / `nvm` / `fnm`。若连接远端或 Docker 中的 `agent-wechat`，则不用装。

然后运行：

```bash
uvx wechat-reply setup
```

它会自动检查系统依赖、安装 `yt-dlp` / Playwright Chromium（Ubuntu 23.10+ 会仅为当前用户的 Playwright Chromium 添加精确的 AppArmor `userns` 规则，不改动全局内核参数）和 `@agent-wechat/cli`，并注册 `agent-wechat.service`、`wechat-monitor.service`、`wechat-panel.service` 三个 `systemd --user` 服务（同时开启 `loginctl enable-linger`，防止退出 SSH 后服务被终止）。更新与卸载命令同 macOS。

#### 方式 B：Docker Compose 部署

每次发版都会发布现成的镜像（`ghcr.io/hanssjtu/wechat-reply`，x86-64 与 ARM64）。新建一个文件夹，让镜像写好部署文件，再启动：

```bash
mkdir wechat-reply && cd wechat-reply
docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/hanssjtu/wechat-reply init
docker compose up -d
```

`init` 会创建 `docker-compose.yml`、`scripts/docker-seccomp.json`、`.env` 和几个数据目录，已有的文件不会改动。

镜像内置 `wx-native`、`uv`、`yt-dlp`、`deno` 与沙箱模式 Playwright Chromium，以非 root 用户配合自定义 seccomp（`scripts/docker-seccomp.json`）运行，不含密钥和运行数据。配置、密钥、数据与助手号登录状态都在当前目录的 `config/`、`secrets/`、`data/`、`agent-wechat/` 里。

常用运维：`docker compose ps`、`docker compose logs -f monitor panel`；更新：`docker compose pull && docker compose up -d`。要固定版本或换用镜像站，在 `.env` 里加一行 `WXBOT_IMAGE=ghcr.io/hanssjtu/wechat-reply:<版本号>`。自己改了代码，就在仓库目录里 `docker build -t wechat-reply:local .`，再设 `WXBOT_IMAGE=wechat-reply:local`。部署前如需验证当前 VPS 的 Chromium 沙箱、卡片渲染速度与站点可达性，可在仓库目录运行 `uv run scripts/verify_linux_phase0.py`（可选 `--douyin-url`、`--check-login zhihu|weibo|douyin`）。

> [!NOTE]
> **Ubuntu 23.10+ / 24.04 容器 AppArmor 沙箱说明**：宿主机开启 `kernel.apparmor_restrict_unprivileged_userns=1` 时，若容器默认的 `docker-default`（或 Rootless Docker / Podman 的 `unconfined`）拦截容器内 Chromium 的 `userns` 沙箱，请在宿主机加载允许 `userns,` 的自定义 AppArmor profile，并在 `docker-compose.yml` 的 `monitor`/`panel` 下增加 `security_opt: ["apparmor=<profile>"]`（切勿全局关闭 `apparmor_restrict_unprivileged_userns`）。

#### 通过 SSH 隧道访问管理面板

管理面板始终只监听服务器本机 `127.0.0.1:8766`（切勿直接暴露公网）。在你的本地电脑执行：

```bash
ssh -L 8766:127.0.0.1:8766 <user>@<server-ip>
```

保持该终端连接，然后在本地浏览器打开 `http://127.0.0.1:8766/agent`，即可按上方「2. 开启第一个会话」扫码登录助手号并配置模型与会话。

> [!IMPORTANT]
> **单用户 / 专用服务器假设**：管理面板（`127.0.0.1:8766`）无内置登录鉴权，面向个人独享的专用 VPS；在多用户共享的 Linux 宿主机（或同机运行不信任的 `network_mode: host` 容器）上，其他本机用户可直接访问 `127.0.0.1:8766` 修改配置或操作远程登录会话。

<details>
<summary><b>从源码安装（开发，或使用 <code>local</code> 通道）</b></summary>

```bash
git clone https://github.com/HansSJTU/wechat-reply.git && cd wechat-reply
scripts/setup.sh                  # 和 uvx wechat-reply setup 做同样的事，但直接运行这个目录里的代码
```

配置、密钥和聊天记录也存在这个目录里（`.gitignore` 已忽略）。更新用 `scripts/setup.sh update`，卸载用 `scripts/setup.sh uninstall`。后台服务也可以分开装：

```bash
brew install uv ffmpeg node yt-dlp
npm install -g @agent-wechat/cli@4.11.0
scripts/install.sh wx             # agent-wechat 守护进程（127.0.0.1:6174），开机自启
mkdir -p -m 700 secrets && cp examples/keys.toml secrets/keys.toml && chmod 600 secrets/keys.toml
cp examples/config.local.toml config.local.toml
scripts/install.sh panel          # 管理面板后台服务（日志：data/panel.log）；打开 http://127.0.0.1:8766/agent 扫码登录助手号
uv run monitor.py run --dry-run   # 试运行：只打日志不发送
scripts/install.sh                # 机器人后台服务（日志：data/monitor.log）
```

也可以不装后台服务，在前台运行 `uv run monitor.py run` 与 `uv run panel/server.py serve`。`agent-wechat` 跨机或 Docker 部署见 [`agent-wechat` 文档](https://thisnick.github.io/agent-wechat/)，并在 `secrets/keys.toml` 填 `agent_wechat_token`、`config.local.toml` 设 `[wechat] agent_wechat_url`；此时 `setup` 不会在本机安装守护进程。

</details>

<details>
<summary><b>常用命令行速查</b></summary>

从源码运行时，把 `uvx wechat-reply` 换成 `uv run monitor.py`。

| 命令 | 说明 |
| :--- | :--- |
| `uvx wechat-reply run [--dry-run]` | 前台运行（`--dry-run` 仅记录日志、不发送）；先停掉后台的机器人 |
| `uvx wechat-reply login [--qr]` | 在终端登录助手号：扫描它保存的二维码图片（一般直接在面板扫码即可） |
| `uvx wechat-reply chats [关键词]` | 列出或搜索会话 ID |
| `uvx wechat-reply send --to <id> --text '你好'` | 发送测试文本 |
| `uvx wechat-reply sync-emoji` | 同步并标注收藏表情包 |
| `uvx wechat-reply send-emoji --to <id> --md5 <前缀>` | 发送指定表情包 |
| `touch ~/wechat-reply/data/STOP` / `rm ~/wechat-reply/data/STOP` | 全局暂停 / 恢复回复 |
| `uv run tests/run.py` | 运行全套离线单元测试（源码目录里） |

</details>

---

## 核心功能

聊天记录、记忆和密钥均保存在本机。**只有开启机器人的会话才会调用云端模型或抓取链接**，将完成任务所需的聊天内容、媒体或记忆发给相应的服务商。

助手累计回复 10 条后，管理面板会邀请你给本项目点星，关掉后最多再邀请一次。显示邀请前，它会用本机已登录的 GitHub CLI（`gh`）查询你是否点过星，查询不带聊天内容和用量，没装 `gh` 就不查。只有你点了「一键 Star」，它才会用这个账号点星。

| 在一个会话里，你想做什么？ | 打开哪里 |
| --- | --- |
| 回听语音、核对转写，查看链接、文件和视频的简介，或追溯一次发言判断 | 聊天 |
| 核对助手记住的称呼和偏好，按日期回顾往事或搜索原话 | 核心记忆、情景日志 |
| 给家人设农历生日提醒，检查从聊天里记下的待办 | 提醒与纪念日 |
| 让助手能查地图、画图、使用技能，或订阅天气、行情、资讯和 PATH 通勤提醒 | 插件 |
| 查一条提醒有没有发出、为什么跳过 | 推送日志 |
| 调整回复风格、主动发言、语音总结和免打扰时段 | 配置 |

- **全模态与 10 大平台解析**：能处理图片、表情包、PDF、Office 文件、聊天视频与视频号，也能读取公众号、小红书、B 站、知乎、微博、抖音等平台的分享（支持范围见[进阶参考](#进阶参考)）。
- **克制的群聊规则与语音总结**：单聊默认逐条回复。群聊里 @ 助手、引用它的消息或在语音里点名都会直接回复。开启「主动发言」后，没人点名时它会先等一等，结合上下文、发言判断和冷却时间决定是否接话。连续多条语音还可以自动总结。用 `agent-wechat` 时，单聊里写回复会显示「正在输入…」，群里被别人插了话的回复会引用原消息（都可关）。
- **自动抢红包**（默认关闭，仅支持 `agent-wechat`）：可按会话开启，设置随机延迟、夜间休眠、排除的祝福语或发送人、冷却时间与每日上限，也可以让助手抢到后道谢。

---

## 模型推荐

在 **系统设定 › 模型与密钥** 选择模型并用内置样例测试。大多数文本和看图任务默认跟随主力对话。想给某个群单独换回复模型，在这个群的 **配置 › 回复模型** 里改即可。日常群聊与语音转写的 API 花销通常在每月 **¥5–15** 左右。

<details>
<summary><b>对话、转写、发言判断与视频理解的模型对比和费用估算</b></summary>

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

建议设置 `thinking = false`。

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

</details>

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

## 系统架构

主程序运行在 macOS（`launchd` 与 `kqueue`）或 Linux 服务器（`systemd --user` / Docker Compose），经 `wxbot/transport/` 接入微信，上层能力完全共享。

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

开启状态的会话会自动在后台并发预读分享链接、文件与视频，将生成的 `简介` 写入历史与记忆库，并为回复模型提供 `read_link` / `read_file` 按需深读。图文笔记的细节在图里，回复模型可以带着问题调用 `read_link`（`question`），让识图模型按这个问题重新看一遍所有图片。转发的聊天记录也一样（需 `agent-wechat` 通道）：里面的图片会取回来写成简介，要细节时用 `read_record_images` 带着问题再看；每条最多看几张由 `[media] record_max_images` 设置（0 = 不看）。

> **安全边界**：仅访问当前聊天中真实出现过的公网 URL（重定向与媒体下载均严格拦截 `localhost` 及内网地址，防 SSRF），站点 Cookie 严格限定在所属域名发送；关闭会话不发起任何抓取。

| 平台 / 类型 | 解析能力与策略 | 会话登录方式 |
| :--- | :--- | :--- |
| **微信公众号** | 提取文章标题、公众号名、发布时间与完整正文 | 无需登录 |
| **小红书** | 提取笔记正文；图文结合配图做视觉摘要，视频下载紧凑 MP4 交由视频模型总结 | 无需登录 |
| **哔哩哔哩** | 优先拉取人工/AI 字幕总结，长视频从不下载；无字幕短视频可选走视频模型；支持专栏与动态 | `/agent` 内联扫码登录，每日自动续期 |
| **YouTube** | 读取标题、频道、时长、简介章节与字幕（人工字幕优先，中文优先于英文）；网页拿不到字幕时改用本机 `yt-dlp`；平时从不下载音视频，无字幕的演讲只在「深度分析」时抽音轨转写 | 无需登录 |
| **微博** | 读取正文、转发、长微博、头条文章；带图走视觉摘要，短视频走视频模型 | 游客可用；支持 `/agent` 浏览器扫码（macOS WebKit / Linux 内联 Chromium） |
| **知乎** | 读取回答、专栏、想法及问题（自动汇总前 N 条高赞回答）；带图结合视觉理解 | `/agent` 浏览器扫码（macOS WebKit / Linux 内联 Chromium；支持 `z_c0` 备用） |
| **豆瓣** | 读取书影音条目、影评/书评/日记及小组热帖与精选回复 | 无需登录 |
| **今日头条** | 解析短链、文章、微头条与视频简介；多图帖自动结合视觉模型 | 无需登录 |
| **腾讯新闻** | 解析新闻正文、热点专题与视频简介；纯图报道自动结合视觉模型 | 无需登录 |
| **抖音** | 解析短链与分享页（遇 Argus 空壳自动走本地无界面浏览器：macOS WebKit / Linux Headless Chromium）；图文结合配图做视觉摘要，短视频下载紧凑 MP4 交由视频模型总结 | 游客可用；支持 `/agent` 浏览器扫码 |
| **视频号 & 聊天视频** | 时长与体积上限控制、`ffmpeg` 智能压缩后交由 `[models.video]` 概括画面与口播 | 视频号原生下载需 `local` 通道 |
| **聊天文件（`docs.py`）** | PDF（自动识别扫描件）、`.docx`/`.pptx`/`.xlsx`（防 Zip 炸弹与 DTD）、`.doc`/`.rtf`、`.txt`/`.md`/`.csv` | 直接读取本地文件，不额外拷贝落盘 |

**地图（`features/maps/`，按会话选用）**：回复时可调用 `map_search`（城市内关键词搜索、某地附近按距离排序）与 `map_route`（开车、公交地铁最多 3 个方案含线路站点和车次、步行）。两家地图：**高德**（`features/maps/amap.py`，国内，带评分/人均/电话、打车费与过路费）和 **Google 地图**（`features/maps/google.py`，国外；Google Cloud 项目要绑结算账号并启用 Places API (New) 与 Routes API，默认只取免费额度较多的字段档；国内网络要给机器人开代理）。两家各是一个插件（`features/maps/__init__.py` 的 `MapPlugin`，回复工具类，不用开主动消息），在会话的「插件」页添加（两个都加时模型按地点在不在中国大陆挑一家）；同一页的「常用地点」每行写一个「名字 = 地址」（如 `家（爸妈）= XX市…`、`外婆家 = …`），说「回外婆家」就直接按地址查、不用再问，地址只在这个会话加了地图插件时才交给模型。两家都只请求固定主机，Key 存 `secrets/keys.toml`（`amap_key` / `google_maps_key`）且不进日志；在 `/agent` 系统设定 → 插件 → 回复工具 填 Key、点「检测 Key」。

**深度分析（`features/deep_analysis/`，按会话选用）**：对方发来长文章、PDF/文档或 B站/YouTube 演讲视频，要求「深度分析」「详细总结」时，回复模型调用 `deep_analyze`，先回一句收到，后台再由高推理强度的模型（默认 `openai/gpt-6.2-sol`）读完整原文，写一份忠于原文主线、标明观点归属的详细 Markdown 总结。`features/deep_analysis/report.py` 把它直接排成杂志风长图：表格画成三线表，`A → B → C` 画成流程图，有确凿数值序列时画 SVG 图表；本机 WKWebView（macOS）或无头 Chromium（Linux）离线渲染。报告较长时按段落切成每张约三屏的几张图，经 agent-wechat 一次发出、三张起合并成一组（每组最多 9 张）；聊天记录里留一份摘要，方便接着追问。长文和字幕默认不联网，只有原文太短、调研开放主题或明确要求核实时才搜索。没有字幕的视频会用 `yt-dlp` + `ffmpeg` 抽音轨，按静音点分段交给 `[stt]` 转写（`media/long_audio.py`，结果缓存在 `data/transcripts/`）。分析对象按引用来定：请求里引用了哪条就分析哪条，模型不能换成别的；引用的是图片或已找不到的消息时先问；没引用也没点名时，只取一分钟内刚分享的、或十分钟内唯一的一条，否则先问。确认语会带上标题；读到的内容和标题、简介明显不是一回事时不发报告（视频改按简介写）。在 `/agent` 系统设定 → 插件 → 回复工具 → 深度分析 设模型和推理强度（`[deep_analysis]`），在会话的「插件」页添加（需 `agent-wechat` 通道）。

**赛博算命（`features/fortune/`，按会话选用）**：提供**今日运势、八字排盘、周易三铜钱起卦、78 张韦特塔罗与老黄历**五项能力（回复工具类，不用开主动消息，群聊里没 @ 但判断为在跟机器人说话的也能用；机器人主动插话时不注入工具，只提醒模型不许自编牌、卦、盘）。所有干支四柱、历史夏令时与海外分柱换算、64 卦 384 爻原文、真随机铜钱/抽牌与每日配额均由本地 Python 计算，模型只按设定风格（`赛博玄学` / `古风先生` / `温柔塔罗` / `死党毒舌`）解盘；八字、周易、塔罗与老黄历会出一张高清卡片，上面是盘面，下面是模型写的解读：工具先算出结果，模型看过后用 `fortune_card` 写解读，再由本机 WKWebView（macOS）或无头 Chromium（Linux）离线渲染（总预算默认 8 秒；渲染繁忙、通道不支持发图或图片没发出去时，解读改用文字发送，补发卡片不扣次数）。生辰档案按会话独立存放，默认仅提问人本人可查（开启「允许本会话查询」后才可按姓名查），未授权与不存在统一返回「没有可用的生辰」防探测；替他人算命只走临时参数：生辰不写进数据库和日志，卡片图片也不留在本机（对方在聊天里发过的原话仍在聊天记录里）。聊一句「忘掉我的八字」或在面板里删除档案，会连同排盘记录、发过的命盘卡片及其历史文字、长期记忆里的出生日期一起删掉（对方自己发过的消息和已设的生日提醒除外）。出生地写「省 + 市」或「国家 + 城市」最准；没收录的国内地名按大陆时间排盘并注明。全局默认在 `/agent` 系统设定 → 插件 → 回复工具 → 赛博算命（`[fortune]`）调整，每个会话可在「插件」页覆盖风格、每日次数上限并管理生辰档案。

**海龟汤（`features/turtle_soup/`，按会话选用）**：在群里或单聊说「来一局海龟汤」，助手给出一个离奇的开头，大家提问，它只答「是」「不是」「没有关系」，卡住了说「提示」，忘了题目说「题目」，说清楚来龙去脉就揭晓，并评出最佳侦探。题库收了 57 道网上流传的经典题（39 道轻松的，18 道红汤），文字重新写过，默认出轻松的，点名要「红汤」才出悬疑题；同一个会话全出过一遍才会重复。开局后群里直接问就行，不用 @；20 分钟没人猜就暂停，@ 它再猜就接着玩。游戏期间没 @ 的闲聊它不插话，猜得太快时会几条一起答，不超过每分钟的回复上限。每批新消息调用一次 `reply` 模型来判断对错，发出的话由程序拼成，汤底不会提前说漏；猜测不进长期记忆。

**技能（`features/skills.py`，按会话选用）**：写给回复模型的做法和资料，每个技能一个文件夹 `data/skills/<name>/`，格式同 Agent Skills（`SKILL.md` 开头写 `name`、`description`，可选 `title`，下面是正文；旁边放 `.md`/`.txt`/`.csv` 等参考文件）。每个技能自动成为一个插件 `skill-<name>`（`features/skills.py`，回复工具类，不用开主动消息），在会话的「插件」页添加。回复时模型只看到挂着的技能的名字和「什么时候用」，对得上才调用 `use_skill` 打开正文、用 `read_skill_file` 读参考文件；很短、每次都用的技能可设「加载方式 = 总是」直接放进提示词。技能只影响怎么回答，不改变机器人什么时候开口；只读文本，脚本等文件一律不执行。在 `/agent` 系统设定 → 插件 → 技能 新建、粘贴 SKILL.md 或导入 zip / 文件夹，编辑正文和附带文件；删除时移到 `data/skills/.trash/` 并从各会话摘掉。会话的插件页能「试一句话」，看模型打开了哪个技能、读了什么。`examples/skills/` 自带两个示例：`svg-drawing`（SVG 画图排版：固定栅格、先算坐标的注释与图表/草图模板，配合 `svg` 插件使用）和 `writing-help`（帮忙写祝福、通知、请假条等），在面板「新建或导入技能」页直接点「添加」，或拷到 `data/skills/` 下即可。

</details>

<details>
<summary><b>长期记忆、智能提醒与 5 款主动推送插件</b></summary>

在 `config.local.toml`（或 `/agent` 会话配置页）开启 `memory = true` 与 `proactive = true` 即可启用：

- **分层长期记忆（`wxbot/features/memory.py`）**：开启状态的消息实时进入子串检索索引（精准命中 1–2 字中文短词）；空闲或累计到阈值后自动提取情景摘要、更新核心事实、捕捉隐式待办，每日凌晨归档过期事实并按日合并情景日志。
- **多形态智能提醒（`wxbot/core/lunar.py` · `wxbot/core/cron.py`）**：支持显式设定、聊天隐式捕捉、**公历 / 农历**年度纪念日（内置 1900–2100 历表与提前提醒）、日/周/月重复及 5 位 Cron（按会话时区触发）。触发前自动核对近期聊天记录，办完自动取消、改期自动顺延。也可以**到点先查**：「每天早上八点报一下美元汇率」，到点先上网搜索再发结果，每条一天最多两次。
- **可插拔主动插件（`wxbot/features/`）**：新插件是 `features/` 下的一个模块，继承 `ChatAttachable` 与 `Pusher`（`features/__init__.py`），在模块末尾登记这两个切片，再把模块名加进 `wxbot/app/bootstrap.py` 的 `BUILTIN`，调度线程与 `/agent` 面板就都能看到它。内置 5 款插件：
  - **和风天气（`weather`）**：官方气象预警、分钟级临近降雨与次日大幅降温/大风监测；内置**智能择时秘书**，结合群作息时间安排最佳发送时刻（解除自动撤回，临近 90 分钟内的提醒自动合并）。查哪里可以在面板里填，也可以在聊天里说一声就改（「天气提醒改成杭州的」）。
  - **股市异动（`market`）**：A 股 / 港股 / 美股实时行情（腾讯财经为主、Yahoo 兜底，免 API Key），仅交易时段轮询，支持涨跌幅阶梯与目标价；也能盯黄金等期货（`GC=F`）、汇率（`CNY=X`）和加密货币（`BTC-USD`）。目标价到了只说一次，重新设过才会再说；夜里到的价留到早上说。自选股可以在面板里加减，也可以在聊天里说（「帮我盯着茅台，跌 5% 告诉我」）。
  - **重要资讯（`news`）**：华尔街见闻快讯、财联社加红电报及自定义 RSS/关键词，经 Decisions API 高阈值筛选（判断模型默认跟随 `decide`，可以在系统设定里单独换），仅推送重磅突发。
  - **盯消息（`watch`）**：在聊天里说「名单公布了告诉我」「补货了说一声」，机器人自己找公开网页（或用对方发的链接），当场试读一次，读不到、看不出现状就直说盯不了，已经有结果就直接告诉对方。之后默认每小时看一次：网页没变化不调用模型，变了先由判断模型粗看（默认跟随 `decide`，可以在系统设定里单独换），像是等到了再由 `proactive` 模型核对，并要求引用的原句确实在网页上。核对最费 token，所以每件事默认每天最多 1 次（`looks_per_day`，插件设置里可以改）：次数用完后的变化留到第二天再看，通知可能晚一天。每件事只说一次就结束，在群里会 @ 要它盯的人（可以是好几个人，说「也告诉我」就能加上，面板里也能改）；默认最多盯 30 天，到期或网页连着几天读不到也会说一声。要登录的页面盯不了；拒绝程序访问的网站会请 Jina 代读（默认开启，可以在插件设置里关掉）：只把网址发给 [Jina Reader](https://jina.ai/reader)，不发聊天内容，像是带登录信息或个人信息的网址不发，不用 Key。
  - **PATH 通勤监控（`path`）**：接入官方 PANYNJ 警报（免 API Key），仅在工作日定向通勤时段轮询（自动跳过美国联邦假日），仅严重延误/停运时通知并在恢复后补发解除播报。
  - 另有六款**回复工具插件**，不推送、不用开主动消息：**高德地图（`amap`）** 与 **Google 地图（`google_maps`）**，加上后回复时能查地点和路线（见上文「地图」）；**SVG 画图（`svg`）**，回复时能画示意图、流程图，渲染成图片发出（需 `agent-wechat` 通道）；**深度分析（`deep_analysis`）**，把长文、文档和演讲视频整理成研报长图（见上文「深度分析」）；**赛博算命（`fortune`）**，本地计算八字、周易、塔罗、今日运势与老黄历并可附带离线视觉卡片（见上文「赛博算命」）；**海龟汤（`turtle_soup`）**，出题并主持猜谜（见上文「海龟汤」）；`data/skills/` 里的每个**技能**也是一个回复工具插件（见上文「技能」）。
- **防打扰与并发**：提醒检查（每 30 秒）与插件/记忆维护（每 60 秒）独立线程运行，互不阻塞；遵循会话本地免打扰时段（默认 `23:00–06:00`，仅显式夜间提醒与当夜生效的橙/红预警可突破）、每日上限与最小间隔，每次决策均留痕于推送日志。

</details>

<details>
<summary><b>10 个内置模型角色与 14 家厂商一览</b></summary>

`ai/` 模块统一管理模型路由、密钥读取、工具调用循环与 Token/延迟埋点（可在 `[chat_profiles.<会话>.models.<角色>]` 按群独立覆盖）：

- **通用文本与视觉（默认跟随 `reply`）**：`reply`（回复）、`vision`（表情包识别）、`link_summary`（链接/文件/字幕摘要）、`judge`（群聊模型判断模式）、`summary`（群语音总结）、`memory`（记忆提取与压缩）、`proactive`（插件撰稿）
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
| `wechat_reply.py` | 安装包的 `wechat-reply` 命令：安装、更新、卸载、前台运行面板，其余交给机器人的命令行 |
| `monitor.py` · `wxbot/app/` | 从源码运行的机器人入口与核心管线：收消息 → 多模态理解 → 门控与回复 → 记忆与主动服务；`bootstrap.py` 统一加载内置的读取器和功能 |
| `wxbot/core/` · `infra/` · `media/` · `readers/` | 下面几层：配置、存储、日程计算；联网、通用模型调用、运行状态；语音、图片、视频、文档的理解；各站点的链接读取。上层可以 import 下层，反过来不行（`tests/test_layers.py` 检查） |
| `wxbot/transport/` | 微信传输层：`agent_wechat/`（默认守护进程）与 `local/`（原生解密、Frida 发送与 `setup/` 工具） |
| `wxbot/features/` | 按会话挂载的功能：读链接、文件、表情、记忆，主动推送插件（天气、行情、资讯、PATH 通勤、盯消息）、回复工具（高德地图、Google 地图、SVG 画图、深度分析、赛博算命、海龟汤）和技能（`data/skills/` 里每个技能一个）；分层见 [`docs/architecture-refactor.md`](docs/architecture-refactor.md) |
| `ai/` | 模型调度层（`responses` / `chat` / `decisions` / `audio` / `gemini`）、密钥读取与用量统计 |
| `panel/` | `/agent` 免构建原生管理面板（聊天、记忆、提醒、插件、系统设定、表情包、用量），详见 [`panel/README.md`](panel/README.md) |
| `install.sh` · `scripts/` | 没有 uv 时用的一键脚本、`setup.sh`、macOS LaunchAgent / Linux `systemd --user` 服务安装脚本、打安装包的 `build_wheel.py`、Docker 入口与 seccomp 配置、`verify_linux_phase0.py` 校验脚本 |
| `Dockerfile` · `docker-compose.yml` | Linux 多阶段容器构建（含 `wx-native`、`deno`、`yt-dlp` 与沙箱 Chromium）及三服务编排 |
| `examples/` | 个人配置模板 `config.local.toml`、密钥模板 `keys.toml` 与示例技能 `skills/svg-drawing/`、`skills/writing-help/` |
| `tests/` | 离线单元测试，运行 `uv run tests/run.py` |
| `pyproject.toml` · `uv.lock` | 机器人、面板、测试和脚本共用的依赖清单与锁定版本；在项目目录里 `uv run` 时都用同一个 `.venv`。改了依赖要运行 `uv lock` 并一起提交 `uv.lock` |

---

## 版本与发布

[GitHub Releases](https://github.com/HansSJTU/wechat-reply/releases) 提供各版本的中文更新说明和源码下载。运行 `uvx wechat-reply --version` 可查看本地 wechat-reply 的版本。上面安装的 `@agent-wechat/cli` 有独立的版本号。

维护者发布新版时，把 [`wxbot/__init__.py`](wxbot/__init__.py) 的 `__version__` 和 `pyproject.toml` 的 `version` 改成新版本号，运行 `uv lock` 让 `uv.lock` 跟上，在 `docs/releases/v主版本.次版本.修订号.md` 写好更新说明，再一起提交。推送对应的 Git 标签（如 `v0.1.0`）后，GitHub Actions 会核对这三处版本号，用该说明创建 Release，再发布 PyPI 安装包和 Docker 镜像。PyPI 用可信发布（trusted publishing），不存密钥；同一个版本号只能发布一次。

## 开源协议

本项目基于 **GPL-3.0-or-later** 协议开源，详见 [LICENSE](LICENSE)。其中 `local` 通道原生发送模块改编自 GPL-3.0 开源代码，来源声明见 [`wxbot/transport/local/setup/NATIVE_SEND_NOTICE.md`](wxbot/transport/local/setup/NATIVE_SEND_NOTICE.md)。
