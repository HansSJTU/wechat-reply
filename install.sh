#!/bin/bash
# Install wechat-reply with one command:
#   curl -fsSL https://raw.githubusercontent.com/HansSJTU/wechat-reply/main/install.sh | bash
# Clones the newest release into ~/wechat-reply (or $WECHAT_REPLY_DIR) and runs scripts/setup.sh there.
# Where it is already installed, updates it instead (scripts/setup.sh update).
set -euo pipefail

die() { printf '\n%s\n' "$*" >&2; exit 1; }

check_linux_glibc() {
  local ldd_out first token ver major minor
  if ! command -v ldd >/dev/null 2>&1; then
    die "未找到 ldd，无法确认系统 glibc 版本。Linux 原生部署需要 glibc >= 2.36（Ubuntu 24.04+ / Debian 12+），否则请改用 Docker Compose 部署。"
  fi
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
  if [ -z "$ver" ]; then
    die "无法识别系统 glibc 版本（ldd --version：$first）。请使用 Ubuntu 24.04+ / Debian 12+（glibc >= 2.36），或改用 Docker Compose 部署。"
  fi
  major="${ver%%.*}"
  minor="${ver#*.}"
  if (( 10#$major < 2 || (10#$major == 2 && 10#$minor < 36) )); then
    die "当前系统 glibc 版本为 $ver，低于要求的 2.36（例如 Ubuntu 22.04 为 2.35）。请升级到 Ubuntu 24.04+ / Debian 12+，或改用 Docker Compose 部署。"
  fi
}

main() {
  local repo="${WECHAT_REPLY_REPO:-https://github.com/HansSJTU/wechat-reply.git}"
  local dir="${WECHAT_REPLY_DIR:-$HOME/wechat-reply}"
  local os arch tag
  os="$(uname -s)"
  arch="$(uname -m)"
  case "$os" in
    Darwin)
      [ "$arch" = arm64 ] || die "wechat-reply 需要 Apple Silicon 芯片的 Mac。"
      if ! xcode-select -p >/dev/null 2>&1; then  # git comes with them
        xcode-select --install 2>/dev/null || true
        die "请在弹出的窗口中安装「命令行开发者工具」，完成后重新运行安装命令。"
      fi
      ;;
    Linux)
      case "$arch" in
        x86_64|aarch64) ;;
        *) die "Linux 仅支持 x86_64 或 aarch64 架构（当前：$arch）。" ;;
      esac
      check_linux_glibc
      if ! command -v git >/dev/null 2>&1; then
        die "未检测到 git。请先安装 git（例如：sudo apt-get update && sudo apt-get install -y git），完成后重新运行安装命令。"
      fi
      ;;
    *)
      die "wechat-reply 仅支持 Apple Silicon Mac（Darwin arm64）和 Linux（x86_64 / aarch64，glibc >= 2.36）。"
      ;;
  esac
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
