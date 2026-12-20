# shellcheck shell=bash
# Sourced by scripts/setup.sh and scripts/install.sh on Linux: the optional settings the systemd --user units
# carry. A rerun (`scripts/setup.sh update` from a new SSH session) no longer has them in its shell, so they are
# read back from the installed units. The shell's own value wins; an empty one drops the setting:
#   VAR=value scripts/setup.sh    set it, in every unit
#   VAR= scripts/setup.sh         drop it, from every unit
LINUX_ENV_DAEMON="AGENT_WECHAT_DATA_DIR XDG_DATA_HOME"  # all the agent-wechat daemon needs
LINUX_ENV_PATHS="$LINUX_ENV_DAEMON WECHAT_REPLY_LOCAL_CONFIG PLAYWRIGHT_BROWSERS_PATH WXBOT_CHROMIUM_PATH"
LINUX_ENV_VALUES="WXBOT_BROWSER_CONCURRENCY WXBOT_REMOTE_LOGIN_SITES"

# The value of $2 in unit file $1, with the escaping of install.sh's systemd_env_line undone.
systemd_unit_env() {
  sed -n "s/^Environment=\"$2=\\(.*\\)\"\$/\\1/p" "$1" | tail -n 1 \
    | sed -e 's/%%/%/g' -e 's/\\\(["\\]\)/\1/g'
}

# One unit answers for every setting: the bot's, else the panel's, else the daemon's. Asking the next unit for each
# setting the first one lacks would bring back one that was just dropped.
load_saved_linux_env() {
  local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" unit key val
  for unit in wechat-monitor wechat-panel agent-wechat; do
    [ ! -f "$unit_dir/$unit.service" ] || break
  done
  [ -f "$unit_dir/$unit.service" ] || return 0
  for key in $LINUX_ENV_PATHS $LINUX_ENV_VALUES; do
    [ -z "${!key+set}" ] || continue
    val="$(systemd_unit_env "$unit_dir/$unit.service" "$key")"
    [ -z "$val" ] || export "$key=$val"
  done
}
