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
