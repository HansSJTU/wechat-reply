#!/bin/bash
# (Re)load a LaunchAgent: the bot and the panel through a small launcher app, the agent-wechat daemon
# directly. scripts/setup.sh runs all three.
#   scripts/install.sh                  install / restart the WeChat monitor (the bot)
#   scripts/install.sh uninstall        stop and remove it
#   scripts/install.sh panel            install / restart the local panel (http://127.0.0.1:8766/agent)
#   scripts/install.sh panel uninstall  stop and remove it
#   scripts/install.sh wx               install / restart the agent-wechat daemon (`wx serve` on WX_LISTEN,
#                                       default 127.0.0.1:6174); rerun after upgrading @agent-wechat/cli
#   scripts/install.sh wx uninstall     stop and remove it (its data and sign-in stay)
set -euo pipefail
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
DOMAIN="gui/$(id -u)"
APPS="$HOME/Library/Application Support/wechat-monitor"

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
  SRC="$PROJECT/scripts/panel_launcher.c"
  LOG=panel
  # needs only the project folder, not Full Disk Access
  GRANT="allow its 'access files in your Documents folder' prompt if the project is there"
else
  LABEL=com.local.wechat-monitor
  NAME="WeChat Monitor"
  EXE=wechat-monitor
  SRC="$PROJECT/scripts/launcher.c"
  LOG=monitor
  # agent-wechat needs only the project folder; the local transport reads WeChat's own files
  GRANT="allow its 'access files in your Documents folder' prompt if the project is there; with transport = \"local\", also grant it Full Disk Access and allow its 'access data from other apps' prompt"
fi
APP="$APPS/$NAME.app"
BIN="$APP/Contents/MacOS/$EXE"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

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
# are tied to the code signature.
if [ ! -x "$BIN" ] || [ "$SRC" -nt "$BIN" ]; then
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
  clang -O2 -o "$BIN" "$SRC" \
    -DPROJECT_DIR="\"$PROJECT\"" -DUV_PATH="\"$UV\""
  codesign --force --sign - "$APP"
  echo "built $APP"
  echo "  -> $GRANT"
fi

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
