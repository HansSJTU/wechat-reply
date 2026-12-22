# wechat-reply

以会话为中心的微信 AI 助手，跑在你自己的 Mac 或 Linux 服务器上。它听得懂语音，看得懂图文与视频，只在恰当时机开口。

## 安装

需要 Apple 芯片的 Mac（已装 [Homebrew](https://brew.sh)）或 Linux（glibc ≥ 2.36，已装 Node.js ≥ 24.16），以及 [uv](https://docs.astral.sh/uv/)：

```bash
uvx wechat-reply setup
```

装好后打开 <http://127.0.0.1:8766/agent>，用备用微信号扫码，填一个模型的 API Key，再选要回复的会话。

```bash
uvx wechat-reply update      # 更新并重启服务
uvx wechat-reply uninstall   # 移除服务和程序，配置和聊天记录会保留
```

配置、密钥和聊天记录都在 `~/wechat-reply`，更新和卸载都不会动它们。

- [在线体验](https://hanssjtu.github.io/wechat-reply/)
- [完整说明、Docker 部署与源码](https://github.com/HansSJTU/wechat-reply)
- [更新说明](https://github.com/HansSJTU/wechat-reply/releases)
