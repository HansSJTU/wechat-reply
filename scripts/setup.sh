#!/bin/bash
# Set wechat-reply up on this Mac in one go: tools, the agent-wechat daemon, config files and the background
# services (bot, panel, daemon); the bot account then signs in on the panel. Safe to run again at any time.
#   scripts/setup.sh           set up, or repair / restart what is there
#   scripts/setup.sh update    move to the newest release (or pull the current branch), then set up
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT"
AGENT_WECHAT_VERSION=4.11.0  # the @agent-wechat/cli this version of wechat-reply is tested with
PANEL_URL=http://127.0.0.1:8766/agent

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\n%s\n' "$*" >&2; exit 1; }

latest_release() {
  git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true
}

update() {
  say "更新 wechat-reply"
  git diff --quiet HEAD -- || die "wechat-reply 自带的文件有本地改动，请先提交或 stash 后再更新。"
  if git symbolic-ref -q HEAD >/dev/null; then
    git pull --ff-only
  else
    git fetch --tags origin
    local tag
    tag="$(latest_release)"
    [ -n "$tag" ] || die "没有找到任何发行版。"
    git -c advice.detachedHead=false checkout "$tag"
  fi
  exec "$PROJECT/scripts/setup.sh"  # the new version's own setup
}

case "$*" in
  "") ;;
  update) update ;;
  *) die "用法：scripts/setup.sh [update]" ;;
esac

[ "$(uname -s)-$(uname -m)" = Darwin-arm64 ] || die "wechat-reply 需要 Apple Silicon 芯片的 Mac。"

say "检查工具"
if ! xcode-select -p >/dev/null 2>&1; then
  xcode-select --install 2>/dev/null || true
  die "请在弹出的窗口中安装「命令行开发者工具」，完成后重新运行本脚本。"
fi
BREW="$(command -v brew || echo /opt/homebrew/bin/brew)"
[ -x "$BREW" ] || die "需要先安装 Homebrew（见 https://brew.sh），完成后重新运行本脚本。"
eval "$("$BREW" shellenv)"
missing=""
for tool in uv ffmpeg node yt-dlp; do  # yt-dlp: YouTube subtitles, audio of subtitle-less talks
  command -v "$tool" >/dev/null || missing="$missing $tool"
done
if [ -n "$missing" ]; then
  say "安装$missing"
  # shellcheck disable=SC2086  # one word per tool
  brew install $missing
fi

say "准备配置文件"
mkdir -p secrets data
chmod 700 secrets data
if [ ! -e secrets/keys.toml ]; then
  cp examples/keys.toml secrets/keys.toml
  chmod 600 secrets/keys.toml
  echo "已创建 secrets/keys.toml"
fi
if [ ! -e config.local.toml ]; then
  cp examples/config.local.toml config.local.toml
  echo "已创建 config.local.toml"
fi

say "准备 Python 环境（首次运行需下载依赖）"
uv run -q panel/server.py --help >/dev/null
TRANSPORT="$(uv run -q monitor.py transport)"
KIND="${TRANSPORT%% *}"
URL="${TRANSPORT#* }"

bot=yes
if [ "$KIND" = agent-wechat ]; then
  HOSTPORT="${URL#*://}"
  HOSTPORT="${HOSTPORT%%/*}"
  case "$HOSTPORT" in
    127.*|localhost|localhost:*|"[::1]"*)
      [ "$HOSTPORT" = "${HOSTPORT%:*}" ] && HOSTPORT="$HOSTPORT:80"
      say "安装 agent-wechat 守护进程"
      if [ "$(wx --version 2>/dev/null || true)" != "wx $AGENT_WECHAT_VERSION" ]; then
        npm install -g "@agent-wechat/cli@$AGENT_WECHAT_VERSION" \
          || die "@agent-wechat/cli 安装失败。若 npm 报权限错误，见 https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally"
        hash -r
        command -v wx >/dev/null \
          || die "wx 已安装但不在 PATH 中：请把 npm 的全局 bin 目录（$(npm prefix -g)/bin）加入 PATH，然后重新运行。"
      fi
      WX_LISTEN="${HOSTPORT/localhost/127.0.0.1}" scripts/install.sh wx
      ;;
    *) say "使用 config.local.toml 中设置的 agent-wechat 守护进程：$URL" ;;
  esac
else
  say "当前通道为 \"$KIND\"，跳过 agent-wechat 相关步骤"
  if [ ! -s secrets/wechat_keys.json ]; then
    bot=no
    echo "local 通道需要先捕获密钥：按 README「进阶参考 › 使用 local 原生客户端通道」的部署步骤完成后，再运行本脚本。"
  fi
fi

say "安装后台服务"
# A config.local.toml from an older version: move its settings to where this version reads them (idempotent).
# The older bot reloads the file when it changes and would not find them, so it is stopped first; its new
# version starts right after.
if [ "$bot" = yes ]; then
  launchctl bootout "gui/$(id -u)/com.local.wechat-monitor" 2>/dev/null || true
fi
uv run -q scripts/convert_config_tables.py config.local.toml \
  || echo "config.local.toml 没能自动转换，请按上面的提示修改；改好旧写法之前，机器人会先等着（管理面板也会显示）。"
if [ "$bot" = yes ]; then
  scripts/install.sh
fi
scripts/install.sh panel

ready() { curl -s -o /dev/null -m 2 "$PANEL_URL"; }
for _ in $(seq 30); do
  ready && break
  sleep 1
done
if ready; then
  open "$PANEL_URL" 2>/dev/null || true
else
  echo "管理面板暂未响应，请查看 data/panel.log"
fi

VERSION="$(uv run -q monitor.py --version)"
cat <<EOF

${VERSION} 已安装，正在后台运行。接下来在管理面板（$PANEL_URL）中：
  1. 用独立的备用微信号扫码登录助手号（已登录则自动进入面板）；
  2. 系统设定 › 模型与密钥：至少为一家模型厂商填入 API Key；
  3. 点「+」添加助手要回复的会话。
日志：data/monitor.log（机器人）、data/panel.log（面板）。以后更新：scripts/setup.sh update
EOF
