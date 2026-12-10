#!/bin/bash
# Install wechat-reply with one command:
#   curl -fsSL https://raw.githubusercontent.com/HansSJTU/wechat-reply/main/install.sh | bash
# Clones the newest release into ~/wechat-reply (or $WECHAT_REPLY_DIR) and runs scripts/setup.sh there.
# Where it is already installed, updates it instead (scripts/setup.sh update).
set -euo pipefail

die() { printf '\n%s\n' "$*" >&2; exit 1; }

main() {
  local repo="${WECHAT_REPLY_REPO:-https://github.com/HansSJTU/wechat-reply.git}"
  local dir="${WECHAT_REPLY_DIR:-$HOME/wechat-reply}"
  local tag
  [ "$(uname -s)-$(uname -m)" = Darwin-arm64 ] || die "wechat-reply 需要 Apple Silicon 芯片的 Mac。"
  if ! xcode-select -p >/dev/null 2>&1; then  # git comes with them
    xcode-select --install 2>/dev/null || true
    die "请在弹出的窗口中安装「命令行开发者工具」，完成后重新运行安装命令。"
  fi
  # Under `curl | bash` stdin is this script: give the steps the terminal instead, when there is one.
  { exec </dev/tty; } 2>/dev/null || true
  if [ -d "$dir/.git" ]; then
    [ -x "$dir/scripts/setup.sh" ] || die "$dir 中的 wechat-reply 版本过旧，请删除该目录后重新安装。"
    printf '\n==> %s 已安装，更新到最新版本\n' "$dir"
    exec "$dir/scripts/setup.sh" update
  fi
  [ ! -e "$dir" ] || die "$dir 已存在但不是 wechat-reply 仓库；请换个位置：WECHAT_REPLY_DIR=/path/to/dir"
  tag="$(git ls-remote --tags --refs --sort=-v:refname "$repo" 'v*' | sed 's#.*refs/tags/##' \
    | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)"
  [ -n "$tag" ] || die "无法从 $repo 获取发行版列表，请检查网络后重试。"
  printf '\n==> 下载 wechat-reply %s 到 %s\n' "$tag" "$dir"
  git -c advice.detachedHead=false clone --branch "$tag" "$repo" "$dir"
  exec "$dir/scripts/setup.sh"
}

main "$@"  # last line: nothing runs if the download stops partway
