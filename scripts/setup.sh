#!/bin/bash
# Set wechat-reply up on this machine in one go: tools, the agent-wechat daemon, config files and the background
# services (bot, panel, daemon); the bot account then signs in on the panel. Safe to run again at any time.
#   scripts/setup.sh             set up, or repair / restart what is there
#   scripts/setup.sh update      move to the newest release (or pull the current branch), then set up
#   scripts/setup.sh uninstall   stop and remove the services; config, keys, chats and the sign-in stay
# Installed as a package it is `uvx wechat-reply setup | update | uninstall`: wechat_reply.py runs it with
# WXBOT_PYTHON (the Python that has the package) and WECHAT_REPLY_DIR (the user's files) set.
set -euo pipefail
SHIPPED="$(cd "$(dirname "$0")/.." && pwd)"  # config.toml, examples/, scripts/: the checkout, or inside the package
if [ -n "${WXBOT_PYTHON:-}" ]; then
  PROJECT="$WECHAT_REPLY_DIR"
  VENV_PYTHON="$WXBOT_PYTHON"
  SELF="uvx wechat-reply"
  RERUN="$SELF setup"
  mkdir -p "$PROJECT"
else
  PROJECT="$SHIPPED"
  VENV_PYTHON="$PROJECT/.venv/bin/python"
  SELF="scripts/setup.sh"
  RERUN="$SELF"
fi
cd "$PROJECT"
AGENT_WECHAT_VERSION=4.11.0  # the @agent-wechat/cli this version of wechat-reply is tested with
MIN_NODE_VERSION=24.16.0     # @agent-wechat/cli engines requirement on Linux
PANEL_URL=http://127.0.0.1:8766/agent

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\n%s\n' "$*" >&2; exit 1; }

packaged() { [ -n "${WXBOT_PYTHON:-}" ]; }

# Python with the project's packages, and the bot's command line. -P: $PROJECT may still hold an older checkout,
# whose modules must not be imported from the current folder.
py() {
  if packaged; then "$WXBOT_PYTHON" -P "$@"; else uv run --frozen -q python -P "$@"; fi
}
bot() {
  if packaged; then "$(dirname "$WXBOT_PYTHON")/wechat-reply" "$@"; else uv run --frozen -q monitor.py "$@"; fi
}
services() { /bin/bash "$SHIPPED/scripts/install.sh" "$@"; }

# `uvx wechat-reply setup` runs from uv's cache, which uv may clear at any time, and without the packages that need
# a compiler (scripts/build_wheel.py). Install it for good and go on from there, once those can be built.
settle() {
  packaged || return 0
  local tool here
  tool="$(uv tool dir)/wechat-reply"
  here="$(cd "$(dirname "$WXBOT_PYTHON")/.." && pwd -P)"
  if [ -d "$tool" ] && [ "$here" = "$(cd "$tool" && pwd -P)" ] && py -c 'import pilk' 2>/dev/null; then
    return 0
  fi
  [ -z "${WXBOT_SETTLED:-}" ] \
    || die "wechat-reply 没有装完整（${tool}）。请运行 uv tool uninstall wechat-reply，然后重试 ${RERUN}。"
  say "安装 wechat-reply"
  uv tool install --force --upgrade "wechat-reply[full]" || die "wechat-reply 安装失败，请按上面的提示处理后重新运行 ${RERUN}。"
  WXBOT_SETTLED=1 exec "$tool/bin/wechat-reply" setup
}

# The folder whose config and data the installed background services use; nothing when none is installed.
service_home() {
  local name file home=""
  for name in monitor panel; do
    if [ "$(uname -s)" = Darwin ]; then
      file="$HOME/Library/LaunchAgents/com.local.wechat-$name.plist"
      [ ! -f "$file" ] || home="$(sed -n "s#^.*<string>\(.*\)/data/$name\.log</string>.*#\1#p" "$file")"
    else
      file="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/wechat-$name.service"
      [ ! -f "$file" ] || home="$(sed -n "s#^StandardError=append:\(.*\)/data/$name\.log\$#\1#p" "$file" | sed 's/%%/%/g')"
    fi
    if [ -n "$home" ]; then
      printf '%s\n' "$home"
      return 0
    fi
  done
}

# Services moved to another folder would lose sight of their config, keys and chats: say so instead.
check_service_home() {
  packaged || return 0
  local old
  old="$(service_home)"
  { [ -n "$old" ] && [ -d "$old" ]; } || return 0
  [ "$(cd "$old" && pwd -P)" != "$(pwd -P)" ] || return 0
  rmdir "$PROJECT" 2>/dev/null || true  # made just now, when it is empty
  die "这台电脑上的后台服务用的是 $old 里的配置和聊天记录，不是 ${PROJECT}。
  继续用原来的：WECHAT_REPLY_DIR=\"$old\" $SELF $1
  换到新的位置：先运行 WECHAT_REPLY_DIR=\"$old\" $SELF uninstall，再重新安装"
}

latest_release() {
  git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true
}

update() {
  if packaged; then
    check_service_home update
    settle
    say "更新 wechat-reply"
    uv tool upgrade wechat-reply || die "更新失败，请检查网络后重试。"
    exec "$(dirname "$WXBOT_PYTHON")/wechat-reply" setup  # the new version's own setup
  fi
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

uninstall() {
  check_service_home uninstall
  say "移除后台服务"
  services uninstall
  services panel uninstall
  services wx uninstall
  if packaged && command -v uv >/dev/null 2>&1 && [ -d "$(uv tool dir)/wechat-reply" ]; then
    say "移除程序"
    uv tool uninstall wechat-reply
  fi
  printf '\n已卸载。配置、密钥和聊天记录还在 %s，不需要了可以自己删除。\n' "$PROJECT"
  exit 0
}

case "$*" in
  "") check_service_home setup ;;
  update) update ;;
  uninstall) uninstall ;;
  *) die "用法：${RERUN}，或 $SELF update、$SELF uninstall" ;;
esac

setup_darwin() {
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
  settle

  say "准备配置文件"
  mkdir -p secrets data
  chmod 700 secrets data
  if [ ! -e secrets/keys.toml ]; then
    cp "$SHIPPED/examples/keys.toml" secrets/keys.toml
    chmod 600 secrets/keys.toml
    echo "已创建 secrets/keys.toml"
  fi
  if [ ! -e config.local.toml ]; then
    cp "$SHIPPED/examples/config.local.toml" config.local.toml
    echo "已创建 config.local.toml"
  fi

  packaged || say "准备 Python 环境（首次运行需下载依赖）"
  bot --version
  TRANSPORT="$(bot transport)"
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
        WX_LISTEN="${HOSTPORT/localhost/127.0.0.1}" services wx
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
  py "$SHIPPED/scripts/convert_config_tables.py" \
    || echo "config.local.toml 没能自动转换，请按上面的提示修改；改好旧写法之前，机器人会先等着（管理面板也会显示）。"
  if [ "$bot" = yes ]; then
    services
  fi
  services panel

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

  VERSION="$(bot --version)"
  cat <<EOF

${VERSION} 已安装，正在后台运行。接下来在管理面板（${PANEL_URL}）中：
  1. 用独立的备用微信号扫码登录助手号（已登录则自动进入面板）；
  2. 系统设定 › 模型与密钥：至少为一家模型厂商填入 API Key；
  3. 点「+」添加助手要回复的会话。
配置和聊天记录：$PROJECT
日志：data/monitor.log（机器人）、data/panel.log（面板）。以后更新：$SELF update
EOF
}

check_linux_glibc() {
  local ldd_out first token ver major minor
  command -v ldd >/dev/null 2>&1 \
    || die "未找到 ldd，无法确认系统 glibc 版本。Linux 原生部署需要 glibc >= 2.36（Ubuntu 24.04+ / Debian 12+），或改用 Docker Compose 部署。"
  ldd_out="$(ldd --version 2>&1 || true)"
  first="$(printf '%s\n' "$ldd_out" | head -n 1)"
  if printf '%s\n' "$ldd_out" | grep -qi 'musl'; then
    die "当前系统使用 musl libc（如 Alpine），暂不支持原生部署（需要 glibc >= 2.36）。请改用 Ubuntu 24.04+ / Debian 12+，或改用 Docker Compose 部署。"
  fi
  token="$(printf '%s\n' "$first" | awk '{print $NF}')"
  ver="$(printf '%s\n' "$token" | grep -oE '^[0-9]+\.[0-9]+' || true)"
  if [ -z "$ver" ]; then
    ver="$(printf '%s\n' "$first" | grep -oE '(^|[^0-9.])[0-9]+\.[0-9]+' | tail -n 1 | grep -oE '[0-9]+\.[0-9]+' || true)"
  fi
  [ -n "$ver" ] \
    || die "无法识别系统 glibc 版本（ldd --version：${first}）。请使用 Ubuntu 24.04+ / Debian 12+（glibc >= 2.36），或改用 Docker Compose 部署。"
  major="${ver%%.*}"
  minor="${ver#*.}"
  if (( 10#$major < 2 || (10#$major == 2 && 10#$minor < 36) )); then
    die "当前系统 glibc 版本为 ${ver}，低于要求的 2.36（例如 Ubuntu 22.04 为 2.35）。请升级到 Ubuntu 24.04+ / Debian 12+，或改用 Docker Compose 部署。"
  fi
}

version_ge() {
  local c="${1#v}" r="${2#v}"
  local c1 c2 c3 r1 r2 r3
  IFS=. read -r c1 c2 c3 _ <<< "$c"
  IFS=. read -r r1 r2 r3 _ <<< "$r"
  c1="${c1%%[^0-9]*}"; c2="${c2%%[^0-9]*}"; c3="${c3%%[^0-9]*}"
  r1="${r1%%[^0-9]*}"; r2="${r2%%[^0-9]*}"; r3="${r3%%[^0-9]*}"
  (( 10#${c1:-0} > 10#${r1:-0} )) && return 0
  (( 10#${c1:-0} < 10#${r1:-0} )) && return 1
  (( 10#${c2:-0} > 10#${r2:-0} )) && return 0
  (( 10#${c2:-0} < 10#${r2:-0} )) && return 1
  (( 10#${c3:-0} >= 10#${r3:-0} ))
}

has_python_dev() {
  local inc
  if command -v python3-config >/dev/null 2>&1; then
    inc="$(python3-config --includes 2>/dev/null | sed -n 's/.*-I\([^ ]*\).*/\1/p' | head -n 1)"
    [ -n "$inc" ] && [ -f "$inc/Python.h" ] && return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    inc="$(python3 -c 'import sysconfig; print(sysconfig.get_path("include") or "")' 2>/dev/null || true)"
    [ -n "$inc" ] && [ -f "$inc/Python.h" ] && return 0
  fi
  return 1
}

has_cjk_font() {
  command -v fc-list >/dev/null 2>&1 \
    && fc-list : family 2>/dev/null | grep -q 'Noto Sans CJK SC'
}

confirm_or_auto() {
  local prompt="$1"
  if [ -t 0 ]; then
    local ans
    printf '%s [Y/n] ' "$prompt"
    read -r ans || true
    case "${ans:-Y}" in
      [Yy]*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  sudo -n true >/dev/null 2>&1
}

collect_missing_linux_pkgs() {
  MISSING_APT=()
  MISSING_DESC=()
  packaged || command -v git >/dev/null 2>&1 || { MISSING_APT+=(git); MISSING_DESC+=("git"); }
  command -v curl >/dev/null 2>&1 || { MISSING_APT+=(curl); MISSING_DESC+=("curl"); }
  if ! command -v gcc >/dev/null 2>&1 || ! command -v g++ >/dev/null 2>&1; then
    MISSING_APT+=(build-essential)
    MISSING_DESC+=("gcc/g++ (build-essential)")
  fi
  command -v python3 >/dev/null 2>&1 || { MISSING_APT+=(python3); MISSING_DESC+=("python3"); }
  has_python_dev || { MISSING_APT+=(python3-dev); MISSING_DESC+=("python3-dev (Python.h)"); }
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    MISSING_APT+=(ffmpeg)
    MISSING_DESC+=("ffmpeg / ffprobe")
  fi
  command -v fc-match >/dev/null 2>&1 || { MISSING_APT+=(fontconfig); MISSING_DESC+=("fontconfig (fc-match)"); }
  has_cjk_font || { MISSING_APT+=(fonts-noto-cjk); MISSING_DESC+=("Noto Sans CJK SC (fonts-noto-cjk)"); }
  [ -f /usr/share/zoneinfo/Asia/Shanghai ] || { MISSING_APT+=(tzdata); MISSING_DESC+=("tzdata"); }
}

playwright_chromium_bins() {
  py -c '
import glob, os, pathlib
from playwright.sync_api import sync_playwright

bins = []
def add(path):
    if path and os.path.isfile(path) and os.access(path, os.X_OK) and path not in bins:
        bins.append(path)

exec_path = (os.environ.get("WXBOT_CHROMIUM_PATH") or "").strip()
if exec_path:
    add(exec_path)
else:
    with sync_playwright() as p:
        exe = p.chromium.executable_path
    add(exe)
    roots = []
    if exe:
        parents = pathlib.Path(exe).resolve().parents
        if len(parents) >= 3:
            roots.append(str(parents[2]))
    env_cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
    if env_cache and env_cache not in roots:
        roots.append(env_cache)
    rev = ""
    if exe:
        for part in pathlib.Path(exe).parts:
            if part.startswith(("chromium-", "chromium_headless_shell-")):
                rev = part.rsplit("-", 1)[-1]
                break
    for pat_rev, pat_any in (
        (f"chromium-{rev}/chrome-linux*/chrome", "chromium-*/chrome-linux*/chrome"),
        (f"chromium_headless_shell-{rev}/chrome-*/chrome-headless-shell", "chromium_headless_shell-*/chrome-*/chrome-headless-shell"),
        (f"chromium_headless_shell-{rev}/chrome-*/headless_shell", "chromium_headless_shell-*/chrome-*/headless_shell"),
    ):
        for root in roots:
            found = sorted(glob.glob(os.path.join(root, pat_rev))) if rev else []
            if not found:
                found = sorted(glob.glob(os.path.join(root, pat_any)))
            if found:
                add(found[-1])
                break
for b in bins:
    print(b)
' 2>/dev/null || true
}

chromium_sandbox_check() {
  py -c '
import os
from playwright.sync_api import sync_playwright

exec_path = (os.environ.get("WXBOT_CHROMIUM_PATH") or "").strip()
launch_sets = (
    [{"executable_path": exec_path}]
    if exec_path
    else [{}, {"channel": "chromium"}]
)
with sync_playwright() as p:
    for extra in launch_sets:
        b = p.chromium.launch(
            headless=True,
            chromium_sandbox=True,
            args=["--disable-dev-shm-usage"],
            **extra,
        )
        try:
            page = b.new_page()
            page.set_content("<h1>ok</h1>")
            assert page.locator("h1").inner_text() == "ok"
        finally:
            b.close()
'
}

apparmor_escape_path() {
  printf '%s\n' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

apparmor_profile_name() {
  local safe_user
  safe_user="$(printf '%s' "$(id -un)" | tr -c 'A-Za-z0-9_-' '-' | sed 's/^-*//;s/-*$//')"
  [ -n "$safe_user" ] || safe_user="uid$(id -u)"
  printf 'wechat-reply-playwright-chromium-%s\n' "$safe_user"
}

configure_ubuntu_apparmor_chromium() {
  local flag_file="/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
  [ -f "$flag_file" ] || return 0
  [ "$(cat "$flag_file" 2>/dev/null || true)" = "1" ] || return 0

  local pw_cache pw_cache_esc profile_name profile_path profile_body custom_bin custom_esc
  pw_cache="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
  [ -d "$pw_cache" ] && pw_cache="$(readlink -f "$pw_cache")"
  pw_cache_esc="$(apparmor_escape_path "$pw_cache")"
  profile_name="$(apparmor_profile_name)"
  profile_path="/etc/apparmor.d/${profile_name}"
  profile_body=$(cat <<EOF
abi <abi/4.0>,
include <tunables/global>

profile ${profile_name} "${pw_cache_esc}/{chromium-*/chrome-linux*/chrome,chromium_headless_shell-*/chrome-*/chrome-headless-shell,chromium_headless_shell-*/chrome-*/headless_shell}" flags=(unconfined) {
  userns,
}
EOF
)
  if [ -n "${WXBOT_CHROMIUM_PATH:-}" ]; then
    custom_bin="$WXBOT_CHROMIUM_PATH"
    [ -e "$custom_bin" ] && custom_bin="$(readlink -f "$custom_bin")"
    custom_esc="$(apparmor_escape_path "$custom_bin")"
    profile_body="${profile_body}

profile ${profile_name}-custom \"${custom_esc}\" flags=(unconfined) {
  userns,
}"
  fi

  if [ -f "$profile_path" ] && [ "$(cat "$profile_path" 2>/dev/null || true)" = "$profile_body" ]; then
    return 0
  fi

  say "配置 Ubuntu AppArmor 精细规则（仅允许 Playwright Chromium 使用 userns 沙箱，不改动全局内核参数）"
  if command -v sudo >/dev/null 2>&1 && command -v apparmor_parser >/dev/null 2>&1 \
     && confirm_or_auto "写入 $profile_path 并加载 AppArmor 规则？"; then
    printf '%s\n' "$profile_body" | sudo tee "$profile_path" >/dev/null
    sudo apparmor_parser -r "$profile_path"
  else
    cat <<EOF
提示：当前系统开启了 AppArmor unprivileged userns 限制，需要为 Playwright Chromium 添加精确规则（不要修改全局 kernel.apparmor_restrict_unprivileged_userns）。
请手动执行：
  sudo tee $profile_path >/dev/null <<'APPARMOR'
$profile_body
APPARMOR
  sudo apparmor_parser -r $profile_path
EOF
  fi
}

check_linux_node_for_local_wx() {
  say "检查 Node.js 版本（本机 agent-wechat 守护进程需要 >= ${MIN_NODE_VERSION}）"
  local node_ver=""
  if command -v node >/dev/null 2>&1; then
    node_ver="$(node --version 2>/dev/null || true)"
  fi
  if [ -z "$node_ver" ] || ! command -v npm >/dev/null 2>&1 || ! version_ge "$node_ver" "$MIN_NODE_VERSION"; then
    cat >&2 <<EOF

@agent-wechat/cli@${AGENT_WECHAT_VERSION} 需要 Node.js >= ${MIN_NODE_VERSION}（当前：${node_ver:-未安装}）。
注意：Ubuntu 24.04 默认 apt 源里的 nodejs 为 18.19，版本过低，请勿使用 apt 默认 nodejs。
（如果 agent-wechat 运行在远端或 Docker 中，可在 config.local.toml 中把 [wechat] agent_wechat_url 指向远端地址，无需在本机安装 Node.js。）

请通过以下任一方式安装 Node.js 24 后重新运行 ${RERUN}：
  1. NodeSource（推荐，全局可用）：
       curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
       sudo apt-get install -y nodejs
  2. nvm：
       curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
       nvm install 24 && nvm use 24
  3. fnm：
       curl -fsSL https://fnm.vercel.app/install | bash
       fnm install 24 && fnm use 24
EOF
    exit 1
  fi
}

# [default] brings yt-dlp-ejs, which YouTube needs along with deno. uv refuses to replace a yt-dlp it did not
# install (pipx, pip --user); that one, or an older one while PyPI is unreachable, still works for most sites.
install_ytdlp() {
  if uv tool install --upgrade "yt-dlp[default]"; then
    hash -r
    return 0
  fi
  hash -r
  command -v yt-dlp >/dev/null 2>&1 || die "yt-dlp 安装失败，请检查网络后重新运行本脚本。"
  cat >&2 <<EOF
警告：yt-dlp 未能安装或更新，继续使用现有的 $(command -v yt-dlp)。
它可能较旧或缺少 yt-dlp-ejs，部分 YouTube 视频会读取失败。如需改由 uv 管理：
  uv tool install --force "yt-dlp[default]"
EOF
}

setup_linux() {
  [ "$(id -u)" -ne 0 ] || die "请使用普通用户运行 ${RERUN}，不要直接以 root 执行（需要管理员权限的步骤会自动调用 sudo）。"

  local arch
  arch="$(uname -m)"
  case "$arch" in
    x86_64|aarch64) ;;
    *) die "Linux 仅支持 x86_64 或 aarch64 架构（当前：${arch}）。" ;;
  esac
  check_linux_glibc
  # shellcheck source=scripts/linux_env.sh
  . "$SHIPPED/scripts/linux_env.sh"
  load_saved_linux_env

  export PATH="$HOME/.local/bin:$PATH"
  [ -d "$HOME/.deno/bin" ] && export PATH="$HOME/.deno/bin:$PATH"

  say "检查系统依赖"
  collect_missing_linux_pkgs
  if [ "${#MISSING_APT[@]}" -gt 0 ]; then
    echo "缺少系统依赖：${MISSING_DESC[*]}"
    if command -v apt-get >/dev/null 2>&1 && command -v sudo >/dev/null 2>&1; then
      if confirm_or_auto "是否立即执行 sudo apt-get update && sudo apt-get install -y ca-certificates ${MISSING_APT[*]}？"; then
        sudo apt-get update
        sudo apt-get install -y ca-certificates "${MISSING_APT[@]}"
        command -v fc-cache >/dev/null 2>&1 && fc-cache -f >/dev/null 2>&1 || true
      else
        die "请先安装缺少的系统依赖：sudo apt-get update && sudo apt-get install -y ca-certificates ${MISSING_APT[*]}，完成后重新运行本脚本。"
      fi
      collect_missing_linux_pkgs
      if [ "${#MISSING_APT[@]}" -gt 0 ]; then
        die "仍有系统依赖未就绪：${MISSING_DESC[*]}。请安装后重新运行本脚本。"
      fi
    else
      cat >&2 <<EOF

缺少以下系统依赖：
  ${MISSING_DESC[*]}

请使用当前发行版的包管理器安装后再运行 ${RERUN}：
  - Debian / Ubuntu：sudo apt-get update && sudo apt-get install -y ca-certificates ${MISSING_APT[*]}
  - Fedora / RHEL：  sudo dnf install -y git curl gcc gcc-c++ python3 python3-devel ffmpeg fontconfig google-noto-sans-cjk-sc-fonts tzdata
  - Arch Linux：     sudo pacman -S --needed git curl base-devel python ffmpeg fontconfig noto-fonts-cjk tzdata
EOF
      exit 1
    fi
  fi

  say "检查 uv、yt-dlp 与 deno"
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    hash -r
    command -v uv >/dev/null 2>&1 || die "uv 安装后未在 PATH 中找到（期望 ~/.local/bin/uv），请检查后重新运行。"
  fi
  settle
  install_ytdlp
  if ! command -v deno >/dev/null 2>&1; then
    echo "未检测到 deno（yt-dlp 解析 YouTube 字幕/音轨需要 deno 作为 JS 运行时）。"
    if [ -t 0 ] && confirm_or_auto "是否现在安装 deno 到 ~/.deno/bin？"; then
      if curl -fsSL https://deno.land/install.sh | sh -s -- --yes; then
        export PATH="$HOME/.deno/bin:$PATH"
        hash -r
      else
        echo "deno 自动安装未成功，可稍后手动安装：curl -fsSL https://deno.land/install.sh | sh（并把 ~/.deno/bin 加入 PATH）。"
      fi
    else
      echo "提示：如需 YouTube 字幕/视频解析，请安装 deno：curl -fsSL https://deno.land/install.sh | sh（并把 ~/.deno/bin 加入 PATH）。"
    fi
  fi

  say "准备配置文件"
  local local_cfg="${WECHAT_REPLY_LOCAL_CONFIG:-config.local.toml}"
  mkdir -p secrets data "$(dirname "$local_cfg")"
  chmod 700 secrets data
  if [ ! -e secrets/keys.toml ]; then
    cp "$SHIPPED/examples/keys.toml" secrets/keys.toml
    chmod 600 secrets/keys.toml
    echo "已创建 secrets/keys.toml"
  fi
  if [ ! -e "$local_cfg" ]; then
    cp "$SHIPPED/examples/config.local.toml" "$local_cfg"
    echo "已创建 $local_cfg"
  fi

  packaged || say "准备 Python 环境（首次运行需下载依赖）"
  packaged || uv sync --frozen
  TRANSPORT="$(bot transport)"
  KIND="${TRANSPORT%% *}"
  URL="${TRANSPORT#* }"
  if [ "$KIND" = local ]; then
    die 'local 原生客户端通道仅支持 macOS，Linux 请在 config.local.toml 中设置 [wechat] transport = "agent-wechat"。'
  fi

  local need_local_wx=no HOSTPORT=""
  if [ "$KIND" = agent-wechat ]; then
    HOSTPORT="${URL#*://}"
    HOSTPORT="${HOSTPORT%%/*}"
    case "$HOSTPORT" in
      127.*|localhost|localhost:*|"[::1]"*)
        need_local_wx=yes
        ;;
    esac
  fi
  if [ "$need_local_wx" = yes ]; then
    check_linux_node_for_local_wx
  fi

  say "安装 Playwright Chromium 浏览器与沙箱配置"
  py -m playwright install chromium
  local missing_deps=no deps_installed=no chromium_bin=""
  local install_deps_hint="sudo PYTHONDONTWRITEBYTECODE=1 \"$VENV_PYTHON\" -P -B -m playwright install-deps chromium"
  local aa_profile_path="/etc/apparmor.d/$(apparmor_profile_name)"
  while IFS= read -r chromium_bin; do
    if [ -n "$chromium_bin" ] && [ -x "$chromium_bin" ] && ldd "$chromium_bin" 2>/dev/null | grep -q 'not found'; then
      echo "检测到 Chromium 缺少系统动态库（${chromium_bin}）。"
      missing_deps=yes
    fi
  done < <(playwright_chromium_bins)
  if [ "$missing_deps" = yes ]; then
    if command -v sudo >/dev/null 2>&1 && confirm_or_auto "是否运行 ${install_deps_hint}？"; then
      sudo PYTHONDONTWRITEBYTECODE=1 "$VENV_PYTHON" -P -B -m playwright install-deps chromium
      deps_installed=yes
    else
      echo "请手动安装 Chromium 系统依赖：${install_deps_hint}"
    fi
  fi

  configure_ubuntu_apparmor_chromium

  say "自检沙箱模式 Chromium"
  if chromium_sandbox_check 2>/dev/null; then
    echo "Chromium 沙箱自检通过。"
  else
    if [ "$deps_installed" = no ] && command -v sudo >/dev/null 2>&1 \
       && confirm_or_auto "Chromium 沙箱自检未通过，是否尝试安装系统共享库（${install_deps_hint}）并重试？"; then
      sudo PYTHONDONTWRITEBYTECODE=1 "$VENV_PYTHON" -P -B -m playwright install-deps chromium
      deps_installed=yes
    fi
    if chromium_sandbox_check; then
      echo "Chromium 沙箱自检通过。"
    else
      cat >&2 <<EOF
警告：Chromium 沙箱自检未通过（深度分析长图、算命卡片、抖音抓取和站点扫码登录依赖沙箱 Chromium）。
请检查：
  1. 系统共享库：${install_deps_hint}
  2. Ubuntu 23.10+ AppArmor 规则：${aa_profile_path}（不要关闭全局 userns 限制）
  3. 详细诊断："$VENV_PYTHON" "$SHIPPED/scripts/verify_linux_phase0.py"
EOF
    fi
  fi

  # Verify/enable user lingering BEFORE installing agent-wechat or stopping wechat-monitor.service,
  # so a linger failure never leaves existing services stopped mid-install.
  local cur_user
  cur_user="$(id -un)"
  say "检查 systemd --user linger 状态"
  if ! command -v loginctl >/dev/null 2>&1; then
    die "未找到 loginctl，无法确认用户 linger 状态；退出 SSH 后后台服务会被终止（可改用 Docker Compose 部署）。"
  fi
  if [ "$(loginctl show-user "$cur_user" -p Linger 2>/dev/null || true)" != "Linger=yes" ]; then
    loginctl enable-linger "$cur_user" >/dev/null 2>&1 || true
    if [ "$(loginctl show-user "$cur_user" -p Linger 2>/dev/null || true)" != "Linger=yes" ] \
       && command -v sudo >/dev/null 2>&1 \
       && confirm_or_auto "开启 systemd user linger（sudo loginctl enable-linger \"$cur_user\"），避免退出 SSH 后服务被终止？"; then
      sudo loginctl enable-linger "$cur_user"
    fi
  fi
  if [ "$(loginctl show-user "$cur_user" -p Linger 2>/dev/null || true)" != "Linger=yes" ]; then
    die "未能为用户 $cur_user 开启 systemd linger（loginctl show-user \"$cur_user\" -p Linger 不是 Linger=yes），退出 SSH 后后台服务会被终止。请先执行：sudo loginctl enable-linger \"$cur_user\"，然后重新运行 ${RERUN}。"
  fi

  if [ "$KIND" = agent-wechat ]; then
    if [ "$need_local_wx" = yes ]; then
      [ "$HOSTPORT" = "${HOSTPORT%:*}" ] && HOSTPORT="$HOSTPORT:80"
      say "安装 agent-wechat 守护进程"
      if [ "$(wx --version 2>/dev/null || true)" != "wx $AGENT_WECHAT_VERSION" ]; then
        npm install -g --prefix "$HOME/.local" --allow-scripts=@agent-wechat/cli "@agent-wechat/cli@$AGENT_WECHAT_VERSION" \
          || die "@agent-wechat/cli 安装失败。"
        export PATH="$HOME/.local/bin:$PATH"
        hash -r
        command -v wx >/dev/null 2>&1 \
          || die "wx 已安装但不在 PATH 中：请把 $HOME/.local/bin 加入 PATH，然后重新运行。"
      fi
      WX_LISTEN="${HOSTPORT/localhost/127.0.0.1}" services wx
    else
      say "使用 config.local.toml 中设置的 agent-wechat 守护进程：$URL"
    fi
  fi

  say "安装后台服务（systemd --user）"
  if systemctl --user is-active --quiet wechat-monitor.service 2>/dev/null; then
    systemctl --user stop wechat-monitor.service || true
  fi
  py "$SHIPPED/scripts/convert_config_tables.py" \
    || echo "config.local.toml 没能自动转换，请按上面的提示修改；改好旧写法之前，机器人会先等着（管理面板也会显示）。"
  services
  services panel

  ready() { curl -s -o /dev/null -m 2 "$PANEL_URL"; }
  for _ in $(seq 30); do
    ready && break
    sleep 1
  done
  if ! ready; then
    echo "管理面板暂未响应，请查看 data/panel.log 或运行：journalctl --user -u wechat-panel.service -n 50"
  fi

  VERSION="$(bot --version)"
  cat <<EOF

${VERSION} 已安装，正在后台运行（systemd --user）。
管理面板仅监听服务器本机 127.0.0.1:8766，请在你的电脑上建立 SSH 隧道访问：
  ssh -L 8766:127.0.0.1:8766 ${cur_user}@<server-ip>
然后在本地浏览器打开：
  $PANEL_URL

接下来在管理面板中：
  1. 用独立的备用微信号扫码登录助手号（已登录则自动进入面板）；
  2. 系统设定 › 模型与密钥：至少为一家模型厂商填入 API Key；
  3. 点「+」添加助手要回复的会话。

说明：Linux 服务器无桌面通知，助手号掉线等状态请看管理面板或日志。
配置和聊天记录：$PROJECT
日志：data/monitor.log（机器人）、data/panel.log（面板）。以后更新：$SELF update
EOF
}

case "$(uname -s)" in
  Darwin) setup_darwin ;;
  Linux)  setup_linux ;;
  *) die "wechat-reply 仅支持 Apple Silicon Mac（Darwin arm64）和 Linux（x86_64 / aarch64，glibc >= 2.36）。" ;;
esac
