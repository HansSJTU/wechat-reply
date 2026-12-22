#!/bin/bash
set -euo pipefail

export HOME="${HOME:-/tmp/wxbot}"
mkdir -p "$HOME" 2>/dev/null || true

seed_file() {
  local src="$1" dst="$2" mode="${3:-}"
  local dir tmp
  dir="$(dirname "$dst")"
  if [ -d "$dir" ] && [ -w "$dir" ] && [ ! -e "$dst" ] && [ -f "$src" ]; then
    tmp="$dst.seed.$$"
    if cp "$src" "$tmp" 2>/dev/null; then
      [ -n "$mode" ] && chmod "$mode" "$tmp" 2>/dev/null || true
      mv -n "$tmp" "$dst" 2>/dev/null || true
      rm -f "$tmp" 2>/dev/null || true
    fi
  fi
}

require_writable_dir() {
  local dir="$1" host_hint="$2"
  if [ -d "$dir" ] && [ ! -w "$dir" ]; then
    local uid gid
    uid="$(id -u)"
    gid="$(id -g)"
    cat >&2 <<EOF
error: $dir exists but is not writable by uid=${uid} gid=${gid}.
This usually happens when Docker created the host bind-mount directory as root or with another UID.
Fix on the host, then restart:
  sudo chown -R ${uid}:${gid} ${host_hint}
  chmod 700 ${host_hint}
EOF
    exit 1
  fi
}

# `docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/out" IMAGE init`: put what `docker compose up -d` needs into the
# folder mounted at /out. Files that are there already stay as they are.
init_folder() {
  local out=/out file target
  if [ ! -d "$out" ] || [ ! -w "$out" ]; then
    cat >&2 <<'EOF'
请在一个新建的文件夹里运行，并把它挂载到 /out：
  docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/out" ghcr.io/hanssjtu/wechat-reply init
EOF
    exit 1
  fi
  mkdir -p "$out/scripts" "$out/config"
  for file in docker-compose.yml scripts/docker-seccomp.json; do
    target="$out/$file"
    if [ ! -e "$target" ]; then
      cp "/app/$file" "$target"
      chmod 644 "$target"
      echo "已创建 $file"
    elif ! cmp -s "/app/$file" "$target"; then
      echo "已保留你的 ${file}（与这个版本自带的不同；要换成自带的，先删掉它再运行一次）"
    fi
  done
  if [ ! -e "$out/.env" ]; then
    printf 'WXBOT_UID=%s\nWXBOT_GID=%s\n' "$(id -u)" "$(id -g)" > "$out/.env"
    echo "已创建 .env"
  fi
  for file in data secrets agent-wechat; do
    mkdir -p "$out/$file"
    chmod 700 "$out/$file"
  done
  printf '\n准备好了。启动：docker compose up -d\n'
}

if [ "${1:-}" = init ]; then
  init_folder
  exit 0
fi

if [ "${WXBOT_ROLE:-}" = "agent-wechat" ]; then
  wx_dir="${AGENT_WECHAT_DATA_DIR:-/var/lib/agent-wechat}"
  require_writable_dir "$wx_dir" ./agent-wechat
  if [ -d "$wx_dir" ] || mkdir -p "$wx_dir" 2>/dev/null; then
    if [ -w "$wx_dir" ]; then
      mkdir -p "$wx_dir/daemon" 2>/dev/null || true
      chmod 700 "$wx_dir" 2>/dev/null || true
      require_writable_dir "$wx_dir/daemon" ./agent-wechat
      if [ -d "$wx_dir/daemon" ] && [ -w "$wx_dir/daemon" ]; then
        chmod 700 "$wx_dir/daemon" 2>/dev/null || true
      fi
    fi
  fi
else
  # Never chmod /var/lib/agent-wechat here: monitor/panel mount it read-only (:ro).
  if [ "${WXBOT_ROLE:-}" = "monitor" ] || [ "${WXBOT_ROLE:-}" = "panel" ]; then
    require_writable_dir /app/data ./data
    require_writable_dir /app/secrets ./secrets
    require_writable_dir /app/config ./config
  fi
  for d in /app/data /app/secrets; do
    if [ -d "$d" ] && [ -w "$d" ]; then
      chmod 700 "$d" 2>/dev/null || true
    fi
  done

  cfg_file="${WECHAT_REPLY_LOCAL_CONFIG:-/app/config/config.local.toml}"
  seed_file /app/examples/config.local.toml "$cfg_file"
  seed_file /app/examples/keys.toml /app/secrets/keys.toml 600

  if [ "${WXBOT_ROLE:-}" = "monitor" ] && [ -f "$cfg_file" ] && [ -w "$(dirname "$cfg_file")" ]; then
    /app/.venv/bin/python /app/scripts/convert_config_tables.py "$cfg_file" \
      || echo "warning: convert_config_tables.py failed for $cfg_file; continuing" >&2
  fi
fi

exec "$@"
