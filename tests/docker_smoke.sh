#!/bin/bash
# Checks a built image: tests/docker_smoke.sh IMAGE (docker.yml on every change, image.yml before publishing).
# Starts the docker-compose stack in a throwaway folder; needs ports 6174 and 8766 free.
set -euo pipefail
image="${1:?usage: tests/docker_smoke.sh IMAGE}"
repo="$(cd "$(dirname "$0")/.." && pwd)"

echo "== no secrets, runtime data or Node/npm in the image"
docker run --rm --entrypoint /bin/bash "$image" -c '
  set -euo pipefail
  for p in /app/secrets /app/config /app/data /app/.env /app/config.local.toml /app/agent-wechat; do
    if [ -e "$p" ]; then
      echo "ERROR: unexpected path baked into image: $p" >&2
      exit 1
    fi
  done
  if command -v node >/dev/null 2>&1 || command -v npm >/dev/null 2>&1; then
    echo "ERROR: node/npm should not be present in final image" >&2
    exit 1
  fi
'

echo "== any uid: Python, wx-native, yt-dlp with its JS runtime, sandboxed Chromium"
docker run --rm \
  --init \
  --user 12345:12345 \
  --shm-size=512m \
  --security-opt no-new-privileges:true \
  --security-opt seccomp="$repo/scripts/docker-seccomp.json" \
  -e HOME=/tmp/wxbot \
  "$image" \
  /bin/bash -c '
    set -euo pipefail
    id
    /usr/local/bin/wx-native --version
    /usr/local/bin/yt-dlp --version
    /usr/local/bin/deno --version
    # yt-dlp accepts this deno, and its YouTube challenge solver is installed
    /opt/uv-tools/yt-dlp/bin/python -c "import yt_dlp_ejs; from yt_dlp.utils._jsruntime import DenoJsRuntime; i = DenoJsRuntime().info; print(i); assert i and i.supported"
    /app/.venv/bin/python /app/monitor.py --version
    /app/.venv/bin/python /app/scripts/verify_linux_phase0.py --runs 1
  '

echo "== the three services, set up as in the README"
work="$(mktemp -d)"
cleanup() {
  docker compose down --remove-orphans >/dev/null 2>&1 || true
  cd / && rm -rf "$work"
}
trap cleanup EXIT
cd "$work"
export WXBOT_IMAGE="$image"
init() { docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/out" "$image" init; }
init
cmp docker-compose.yml "$repo/docker-compose.yml"
cmp scripts/docker-seccomp.json "$repo/scripts/docker-seccomp.json"
echo '# mine' >> docker-compose.yml
init  # again: the user's own edits stay
tail -n 1 docker-compose.yml | grep '# mine'

fail() {
  echo "ERROR: $*" >&2
  docker compose ps -a >&2
  docker compose logs --tail=50 >&2
  exit 1
}
state() { docker inspect -f "$2" "$(docker compose ps -aq "$1")" 2>/dev/null || true; }
docker compose up -d --pull never || fail "docker compose up failed"
for _ in $(seq 60); do
  code="$(curl -s -o /dev/null -m 2 -w '%{http_code}' http://127.0.0.1:8766/agent || true)"
  bot="$(curl -s -m 5 http://127.0.0.1:8766/api/agent/config \
    | python3 -c 'import json, sys; print(json.load(sys.stdin).get("bot_running"))' 2>/dev/null || true)"
  [ "$code" = 200 ] && [ "$bot" = True ] && break
  sleep 1
done
[ "$code" = 200 ] || fail "the panel did not answer (HTTP $code)"
[ "$bot" = True ] || fail "the panel does not see the bot running"
[ "$(state agent-wechat '{{.State.Health.Status}}')" = healthy ] || fail "agent-wechat is not healthy"
sleep 5  # a container that keeps dying has been restarted by now
for service in agent-wechat monitor panel; do
  [ "$(state "$service" '{{.State.Status}} {{.RestartCount}}')" = "running 0" ] || fail "$service did not stay up"
done
test -f config/config.local.toml && test -f secrets/keys.toml || fail "the settings files were not created"
docker compose ps
