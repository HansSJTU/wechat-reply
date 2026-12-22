#!/bin/bash
# (Re)load background services: LaunchAgents on macOS (the bot and the panel through a small launcher app,
# the agent-wechat daemon directly) or systemd --user units on Linux. scripts/setup.sh runs all three.
#   scripts/install.sh                  install / restart the WeChat monitor (the bot)
#   scripts/install.sh uninstall        stop and remove it
#   scripts/install.sh panel            install / restart the local panel (http://127.0.0.1:8766/agent)
#   scripts/install.sh panel uninstall  stop and remove it
#   scripts/install.sh wx               install / restart the agent-wechat daemon (`wx serve` on WX_LISTEN,
#                                       default 127.0.0.1:6174); rerun after upgrading @agent-wechat/cli
#   scripts/install.sh wx uninstall     stop and remove it (its data and sign-in stay)
# From a checkout the services run it with uv. From the installed package (WXBOT_PYTHON and WECHAT_REPLY_DIR set, see
# setup.sh) they run its `wechat-reply` command, on the files in WECHAT_REPLY_DIR.
set -euo pipefail
SHIPPED="$(cd "$(dirname "$0")/.." && pwd)"
if [ -n "${WXBOT_PYTHON:-}" ]; then
  PROJECT="$WECHAT_REPLY_DIR"
  PROGRAM="$(dirname "$WXBOT_PYTHON")/wechat-reply"
else
  PROJECT="$SHIPPED"
  PROGRAM=""
fi
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"

case "$*" in
  ""|uninstall|panel|"panel uninstall"|wx|"wx uninstall") ;;
  *) echo "usage: scripts/install.sh [panel|wx] [uninstall]" >&2; exit 1 ;;
esac

# Retry `cmd...` once a second until it succeeds, for up to $1 tries.
retry() {
  local n=$1
  shift
  until "$@"; do
    n=$((n - 1))
    [ "$n" -gt 0 ] || return 1
    sleep 1
  done
}

install_darwin() {
  DOMAIN="gui/$(id -u)"
  APPS="$HOME/Library/Application Support/wechat-monitor"

  mkdir -p "$HOME/Library/LaunchAgents"  # not there yet on a new account

  # (Re)load $PLIST. bootout returns before the old job is gone; bootstrap fails (error 5) until it is.
  load() {
    retry 10 launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null || true
    launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || { echo "failed to load $LABEL" >&2; exit 1; }
  }

  if [ "${1:-}" = wx ]; then
    LABEL=com.local.agent-wechat
    PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
    WX_DATA="${AGENT_WECHAT_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/agent-wechat}"
    LISTEN="${WX_LISTEN:-127.0.0.1:6174}"
    # shellcheck disable=SC2329  # both are called through retry
    answers() { curl -s -o /dev/null -m 2 "http://$LISTEN/v1/status"; }  # any HTTP reply, 401 included
    # shellcheck disable=SC2329
    silent() { ! answers; }
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    if [ "${2:-}" = uninstall ]; then
      rm -f "$PLIST"
      echo "uninstalled $LABEL (its data stays in $WX_DATA)"
      exit 0
    fi
    WX="$(command -v wx)" || { echo "wx not found: npm install -g @agent-wechat/cli" >&2; exit 1; }
    # Run the release executable itself rather than the npm launcher, so no Node process sits in between.
    # The package's own resolver verifies it and gives its path.
    LAUNCHER="$(readlink -f "$WX")"
    RUNTIME="$(dirname "$LAUNCHER")/native-runtime.mjs"
    BIN="$(node --input-type=module -e 'const m = await import(process.argv[1]); console.log(await m.resolveNative());' "$RUNTIME")"
    [ -x "$BIN" ] || { echo "could not find the native wx executable ($BIN)" >&2; exit 1; }
    # A daemon from `wx daemon start` holds the same data and port: stop it (it stays signed in).
    if ! retry 10 silent; then
      "$WX" daemon stop --data-dir "$WX_DATA" >/dev/null 2>&1 || true
      retry 15 silent || { echo "something else is listening on $LISTEN: stop it and rerun" >&2; exit 1; }
    fi
    # wx refuses a data dir others can read; on first start it creates its API token there (api-token),
    # where the bot looks for it
    mkdir -p "$WX_DATA/daemon"
    chmod 700 "$WX_DATA" "$WX_DATA/daemon"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- agent-wechat daemon for wechat-reply, written by scripts/install.sh wx. Rerun that after upgrading
     @agent-wechat/cli or switching Node versions: the executable's path changes. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$BIN</string><string>serve</string>
    <string>--data-dir</string><string>$WX_DATA</string>
    <string>--listen</string><string>$LISTEN</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>LANG</key><string>en_US.UTF-8</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$WX_DATA/daemon/launchd.log</string>
  <key>StandardErrorPath</key><string>$WX_DATA/daemon/launchd.log</string>
</dict>
</plist>
EOF
    load
    retry 60 answers || { echo "$LABEL is loaded but not answering on $LISTEN; log: $WX_DATA/daemon/launchd.log" >&2; exit 1; }
    echo "loaded $LABEL on $LISTEN; log: $WX_DATA/daemon/launchd.log"
    exit 0
  fi

  if [ "${1:-}" = panel ]; then
    shift
    LABEL=com.local.wechat-panel
    NAME="WeChat Panel"
    EXE=wechat-panel
    SRC="$SHIPPED/scripts/panel_launcher.c"
    COMMAND=panel
    LOG=panel
    # needs only the project folder, not Full Disk Access
    GRANT="allow its 'access files in your Documents folder' prompt if the project is there"
  else
    LABEL=com.local.wechat-monitor
    NAME="WeChat Monitor"
    EXE=wechat-monitor
    SRC="$SHIPPED/scripts/launcher.c"
    COMMAND=run
    LOG=monitor
    # agent-wechat needs only the project folder; the local transport reads WeChat's own files
    GRANT="allow its 'access files in your Documents folder' prompt if the project is there; with transport = \"local\", also grant it Full Disk Access and allow its 'access data from other apps' prompt"
  fi
  APP="$APPS/$NAME.app"
  BIN="$APP/Contents/MacOS/$EXE"
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  BUILT="$APP/Contents/Resources/built-from"  # only in an app that runs the package: what it was built from
  [ -z "$PROGRAM" ] || SRC="$SHIPPED/scripts/service_launcher.c"

  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  if [ "${1:-}" = uninstall ]; then
    rm -rf "$PLIST" "$APP"
    echo "uninstalled $LABEL"
    exit 0
  fi

  mkdir -p "$APP/Contents/MacOS" "$PROJECT/data"
  chmod 700 "$PROJECT/data"

  # A real .app bundle: macOS only shows the "access data from other apps" prompt
  # for app bundles. Rebuild only when the source changed, since privacy grants
  # are tied to the code signature. An update rewrites every file of the package,
  # so there the contents count, not the dates.
  local want="" stale=no
  if [ -n "$PROGRAM" ]; then
    want="$(shasum -a 256 < "$SRC") $PROGRAM $COMMAND $PROJECT"
    [ "$(cat "$BUILT" 2>/dev/null || true)" = "$want" ] || stale=yes
  elif [ -e "$BUILT" ] || [ "$SRC" -nt "$BIN" ]; then
    stale=yes
  fi
  if [ ! -x "$BIN" ] || [ "$stale" = yes ]; then
    rm -rf "$APP/Contents/Resources"
    cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>$LABEL</string>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>$NAME</string>
  <key>CFBundleExecutable</key><string>$EXE</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
  <key>LSBackgroundOnly</key><true/>
</dict>
</plist>
EOF
    if [ -n "$PROGRAM" ]; then
      clang -O2 -o "$BIN" "$SRC" \
        -DPROJECT_DIR="\"$PROJECT\"" -DEXE_PATH="\"$PROGRAM\"" -DCOMMAND="\"$COMMAND\""
      mkdir -p "$APP/Contents/Resources"
      printf '%s\n' "$want" > "$BUILT"
    else
      clang -O2 -o "$BIN" "$SRC" \
        -DPROJECT_DIR="\"$PROJECT\"" -DUV_PATH="\"$UV\""
    fi
    codesign --force --sign - "$APP"
    echo "built $APP"
    echo "  -> $GRANT"
  fi

  local home_env=""
  [ -z "$PROGRAM" ] || home_env="<key>WECHAT_REPLY_DIR</key><string>$PROJECT</string>"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$BIN</string></array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$(dirname "$UV"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
    $home_env
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$PROJECT/data/$LOG.out</string>
  <key>StandardErrorPath</key><string>$PROJECT/data/$LOG.log</string>
</dict>
</plist>
EOF
  load
  echo "loaded $LABEL; log: $PROJECT/data/$LOG.log"
}

check_systemd_user() {
  [ "$(id -u)" -ne 0 ] || {
    echo "请不要以 root 运行 scripts/install.sh；请使用普通用户配合 systemd --user 管理服务。" >&2
    exit 1
  }
  command -v systemctl >/dev/null 2>&1 || {
    echo "未找到 systemctl，当前系统无法使用 systemd --user（可改用 Docker Compose 部署）。" >&2
    exit 1
  }
  local uid
  uid="$(id -u)"
  if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$uid" ]; then
    export XDG_RUNTIME_DIR="/run/user/$uid"
  fi
  if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$uid/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus"
  fi
  if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ ! -d "$XDG_RUNTIME_DIR" ] \
     || ! systemctl --user show-environment >/dev/null 2>&1; then
    cat >&2 <<EOF
错误：无法连接到当前用户的 systemd --user（XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-未设置}）。
常见原因：通过 sudo su / su - 切换用户时没有创建完整的用户登录会话。
请直接以该普通用户 SSH 登录服务器（或使用 sudo machinectl shell $(id -un)@），再重新运行 scripts/install.sh。
EOF
    exit 1
  fi
}

ensure_linger() {
  local user
  user="$(id -un)"
  if ! command -v loginctl >/dev/null 2>&1; then
    echo "错误：未找到 loginctl，无法确认用户 linger 状态；退出 SSH 后后台服务可能会被终止。" >&2
    return 1
  fi
  if [ "$(loginctl show-user "$user" -p Linger 2>/dev/null || true)" != "Linger=yes" ]; then
    loginctl enable-linger "$user" >/dev/null 2>&1 || true
  fi
  if [ "$(loginctl show-user "$user" -p Linger 2>/dev/null || true)" != "Linger=yes" ]; then
    cat >&2 <<EOF
错误：未能为用户 $user 开启 systemd linger（loginctl show-user "$user" -p Linger 不是 Linger=yes），退出 SSH 后后台服务会被终止！
请执行以下命令开启 linger：
  sudo loginctl enable-linger "$user"
EOF
    return 1
  fi
}

resolve_abs_path() {
  local p="$1" out=""
  if command -v realpath >/dev/null 2>&1; then
    out="$(realpath -m "$p" 2>/dev/null || realpath "$p" 2>/dev/null || true)"
  fi
  if [ -z "$out" ] && command -v readlink >/dev/null 2>&1; then
    out="$(readlink -f "$p" 2>/dev/null || true)"
  fi
  if [ -n "$out" ]; then
    printf '%s\n' "$out"
    return 0
  fi
  case "$p" in
    /*) printf '%s\n' "$p" ;;
    *)  printf '%s/%s\n' "$PWD" "${p#./}" ;;
  esac
}

systemd_escape_specifier() {
  printf '%s\n' "$1" | sed -e 's/%/%%/g'
}

systemd_escape_env() {
  printf '%s\n' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/%/%%/g'
}

systemd_env_line() {
  local key="$1" val="$2"
  printf 'Environment="%s=%s"\n' "$key" "$(systemd_escape_env "$val")"
}

build_linux_path() {
  local out="" d node_dir="" deno_dir=""
  command -v node >/dev/null 2>&1 && node_dir="$(dirname "$(command -v node)")"
  if command -v deno >/dev/null 2>&1; then
    deno_dir="$(dirname "$(command -v deno)")"
  elif [ -d "$HOME/.deno/bin" ]; then
    deno_dir="$HOME/.deno/bin"
  fi
  for d in "$(dirname "$UV")" "$HOME/.local/bin" "$node_dir" "$deno_dir" /usr/local/bin /usr/bin /bin; do
    [ -n "$d" ] || continue
    case ":$out:" in
      *":$d:"*) ;;
      *) out="${out:+$out:}$d" ;;
    esac
  done
  printf '%s\n' "$out"
}

# The unit's Environment= lines for the settings of linux_env.sh; `daemon`: only those agent-wechat needs.
linux_extra_env() {
  local key paths="$LINUX_ENV_PATHS" values="$LINUX_ENV_VALUES"
  if [ "${1:-}" = daemon ]; then
    paths="$LINUX_ENV_DAEMON"
    values=""
  fi
  for key in $paths; do
    [ -z "${!key:-}" ] || systemd_env_line "$key" "$(resolve_abs_path "${!key}")"
  done
  for key in $values; do
    [ -z "${!key:-}" ] || systemd_env_line "$key" "${!key}"
  done
}

install_linux() {
  export PATH="$HOME/.local/bin:$PATH"
  [ -d "$HOME/.deno/bin" ] && export PATH="$HOME/.deno/bin:$PATH"
  UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
  # shellcheck source=scripts/linux_env.sh
  . "$SHIPPED/scripts/linux_env.sh"
  load_saved_linux_env

  check_systemd_user

  local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$unit_dir"
  local unit_path unit_lang extra_env
  unit_path="$(build_linux_path)"
  unit_lang="${LANG:-C.UTF-8}"
  case "$unit_lang" in
    ""|C|POSIX) unit_lang="C.UTF-8" ;;
  esac
  extra_env="$(linux_extra_env)"

  if [ "${1:-}" = wx ]; then
    local unit="agent-wechat.service"
    local unit_file="$unit_dir/$unit"
    local wx_data="${AGENT_WECHAT_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/agent-wechat}"
    wx_data="$(resolve_abs_path "$wx_data")"
    local listen="${WX_LISTEN:-127.0.0.1:6174}"
    # shellcheck disable=SC2329  # both are called through retry
    answers() { curl -s -o /dev/null -m 2 "http://$listen/v1/status"; }  # any HTTP reply, 401 included
    # shellcheck disable=SC2329
    silent() { ! answers; }

    if [ "${2:-}" = uninstall ]; then
      systemctl --user disable --now "$unit" 2>/dev/null || true
      rm -f "$unit_file"
      systemctl --user daemon-reload
      echo "uninstalled $unit (its data stays in $wx_data)"
      exit 0
    fi

    ensure_linger

    local wx_cmd launcher runtime bin bin_q wx_data_q listen_q wx_data_spec
    wx_cmd="$(command -v wx || true)"
    [ -n "$wx_cmd" ] || { echo "wx not found: npm install -g --prefix \"\$HOME/.local\" --allow-scripts=@agent-wechat/cli @agent-wechat/cli" >&2; exit 1; }
    command -v node >/dev/null 2>&1 || { echo "node not found: required to resolve native wx executable" >&2; exit 1; }
    launcher="$(readlink -f "$wx_cmd")"
    runtime="$(dirname "$launcher")/native-runtime.mjs"
    bin="$(node --input-type=module -e 'const m = await import(process.argv[1]); console.log(await m.resolveNative());' "$runtime")"
    [ -x "$bin" ] || { echo "could not find the native wx executable ($bin)" >&2; exit 1; }

    systemctl --user stop "$unit" 2>/dev/null || true
    if ! retry 10 silent; then
      "$wx_cmd" daemon stop --data-dir "$wx_data" >/dev/null 2>&1 || true
      retry 15 silent || { echo "something else is listening on $listen: stop it and rerun" >&2; exit 1; }
    fi

    mkdir -p "$wx_data/daemon"
    chmod 700 "$wx_data" "$wx_data/daemon"
    bin_q="$(systemd_escape_env "$bin")"
    wx_data_q="$(systemd_escape_env "$wx_data")"
    listen_q="$(systemd_escape_env "$listen")"
    wx_data_spec="$(systemd_escape_specifier "$wx_data")"
    extra_env="$(linux_extra_env daemon)"
    {
      cat <<EOF
[Unit]
Description=agent-wechat daemon for wechat-reply
After=network-online.target

[Service]
Type=simple
ExecStart="${bin_q}" serve --data-dir "${wx_data_q}" --listen "${listen_q}"
Restart=always
RestartSec=10
KillMode=control-group
$(systemd_env_line PATH "$unit_path")
$(systemd_env_line LANG "$unit_lang")
Environment=PYTHONUNBUFFERED=1
EOF
      [ -n "$extra_env" ] && printf '%s\n' "$extra_env"
      cat <<EOF
StandardOutput=append:${wx_data_spec}/daemon/daemon.log
StandardError=append:${wx_data_spec}/daemon/daemon.log

[Install]
WantedBy=default.target
EOF
    } > "$unit_file"

    systemctl --user daemon-reload
    systemctl --user enable "$unit" >/dev/null
    systemctl --user restart "$unit"
    retry 60 answers || { echo "$unit is loaded but not answering on $listen; log: $wx_data/daemon/daemon.log" >&2; exit 1; }
    echo "loaded $unit on $listen; log: $wx_data/daemon/daemon.log"
    exit 0
  fi

  local unit desc after_line exec_args log_name
  if [ "${1:-}" = panel ]; then
    shift
    unit="wechat-panel.service"
    desc="wechat-reply local management panel"
    after_line="After=network-online.target"
    exec_args="run panel/server.py serve"
    [ -z "$PROGRAM" ] || exec_args=panel
    log_name="panel"
  else
    unit="wechat-monitor.service"
    desc="wechat-reply bot (monitor)"
    after_line="After=network-online.target agent-wechat.service"
    exec_args="run monitor.py"
    [ -z "$PROGRAM" ] || exec_args=run
    log_name="monitor"
  fi
  local unit_file="$unit_dir/$unit"

  if [ "${1:-}" = uninstall ]; then
    systemctl --user disable --now "$unit" 2>/dev/null || true
    rm -f "$unit_file"
    systemctl --user daemon-reload
    echo "uninstalled $unit"
    exit 0
  fi

  ensure_linger

  [ -x "$UV" ] || { echo "uv not found ($UV): install uv first" >&2; exit 1; }
  mkdir -p "$PROJECT/data"
  chmod 700 "$PROJECT/data"
  local project_spec program_q
  project_spec="$(systemd_escape_specifier "$PROJECT")"
  program_q="$(systemd_escape_env "${PROGRAM:-$UV}")"
  {
    cat <<EOF
[Unit]
Description=$desc
$after_line

[Service]
Type=simple
WorkingDirectory=${project_spec}
ExecStart="${program_q}" $exec_args
Restart=always
RestartSec=10
KillMode=control-group
$(systemd_env_line PATH "$unit_path")
$(systemd_env_line LANG "$unit_lang")
Environment=PYTHONUNBUFFERED=1
EOF
    [ -z "$PROGRAM" ] || systemd_env_line WECHAT_REPLY_DIR "$PROJECT"
    [ -n "$extra_env" ] && printf '%s\n' "$extra_env"
    cat <<EOF
StandardOutput=append:${project_spec}/data/$log_name.out
StandardError=append:${project_spec}/data/$log_name.log

[Install]
WantedBy=default.target
EOF
  } > "$unit_file"

  systemctl --user daemon-reload
  systemctl --user enable "$unit" >/dev/null
  systemctl --user restart "$unit"
  echo "loaded $unit; log: $PROJECT/data/$log_name.log"
}

case "$(uname -s)" in
  Darwin) install_darwin "$@" ;;
  Linux)  install_linux "$@" ;;
  *) echo "unsupported OS: $(uname -s)" >&2; exit 1 ;;
esac
