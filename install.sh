#!/bin/bash
# Install wechat-reply on a machine that may not have uv yet:
#   curl -fsSL https://raw.githubusercontent.com/HansSJTU/wechat-reply/main/install.sh | bash
# Installs uv if it is missing, then runs `uvx wechat-reply setup` (scripts/setup.sh, from the package on PyPI). The
# user's files go to ~/wechat-reply (or $WECHAT_REPLY_DIR); a git checkout already there keeps its config and data.
set -euo pipefail

die() { printf '\n%s\n' "$*" >&2; exit 1; }

main() {
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) ;;
    Darwin-*) die "wechat-reply 需要 Apple Silicon 芯片的 Mac。" ;;
    Linux-x86_64|Linux-aarch64)
      if ldd --version 2>&1 | grep -i musl >/dev/null; then
        die "当前系统使用 musl libc（如 Alpine），暂不支持直接安装（需要 glibc >= 2.36）。请改用 Docker 部署。"
      fi
      ;;
    *) die "wechat-reply 仅支持 Apple Silicon Mac 和 Linux（x86_64 / aarch64，glibc >= 2.36）。" ;;
  esac
  export PATH="$PATH:$HOME/.local/bin"
  if ! command -v uvx >/dev/null 2>&1; then
    printf '\n==> 安装 uv\n'
    curl -LsSf https://astral.sh/uv/install.sh | sh
    hash -r
    command -v uvx >/dev/null 2>&1 || die "uv 安装后未找到 uvx（期望在 ~/.local/bin），请检查后重新运行。"
  fi
  # Under `curl | bash` stdin is this script: give setup the terminal instead, when there is one.
  { exec </dev/tty; } 2>/dev/null || true
  exec uvx wechat-reply setup
}

main "$@"  # last line: nothing runs if the download stops partway
