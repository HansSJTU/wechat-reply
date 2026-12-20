# syntax=docker/dockerfile:1

# Stage 1: resolve and extract only the native wx binary (no Node/npm in final image).
FROM node:24-bookworm-slim AS wx
ARG AGENT_WECHAT_VERSION=4.11.0
RUN npm install -g --allow-scripts=@agent-wechat/cli "@agent-wechat/cli@${AGENT_WECHAT_VERSION}" \
    && mkdir -p /out \
    && LAUNCHER="$(readlink -f "$(command -v wx)")" \
    && RUNTIME="$(dirname "$LAUNCHER")/native-runtime.mjs" \
    && BIN="$(node --input-type=module -e 'const m = await import(process.argv[1]); console.log(await m.resolveNative());' "$RUNTIME")" \
    && test -x "$BIN" \
    && cp "$BIN" /out/wx-native \
    && chmod 0755 /out/wx-native \
    && cp "$(dirname "$LAUNCHER")/../LICENSE" "$(dirname "$LAUNCHER")/../THIRD_PARTY_NOTICES.txt" /out/

# Stage 2: standalone deno JS runtime for yt-dlp (YouTube).
FROM denoland/deno:bin-2.9.9 AS deno

# Stage 3: runtime image (multi-arch: linux/amd64, linux/arm64).
FROM ubuntu:24.04
LABEL org.opencontainers.image.source="https://github.com/HansSJTU/wechat-reply" \
      org.opencontainers.image.description="wechat-reply: bot, panel and the agent-wechat daemon" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
ARG DEBIAN_FRONTEND=noninteractive

COPY --from=ghcr.io/astral-sh/uv:0.6.6 /uv /uvx /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates \
       curl \
       git \
       build-essential \
       python3 \
       python3-dev \
       ffmpeg \
       fonts-noto-cjk \
       fontconfig \
       tzdata \
       antiword \
       unrtf \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

ENV UV_PYTHON_DOWNLOADS=never \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8

RUN UV_NO_CACHE=1 UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin uv tool install "yt-dlp[default]" \
    && chmod -R a+rX /opt/uv-tools \
    && chmod a+rx /usr/local/bin/yt-dlp

COPY --from=deno --chmod=0755 /deno /usr/local/bin/deno
COPY --from=wx --chmod=0755 /out/wx-native /usr/local/bin/wx-native
COPY --from=wx --chmod=0644 /out/LICENSE /out/THIRD_PARTY_NOTICES.txt /usr/share/doc/agent-wechat/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN UV_NO_CACHE=1 uv sync --frozen --no-dev \
    && DEBIAN_FRONTEND=noninteractive /app/.venv/bin/python -m playwright install --with-deps chromium \
    && chmod -R a+rX /app/.venv /ms-playwright \
    && rm -rf /var/lib/apt/lists/* /root/.cache

COPY . /app
RUN /app/.venv/bin/python -m compileall -q /app/wxbot /app/panel /app/ai \
    && chmod 0755 /app/scripts/docker-entrypoint.sh \
    && chmod -R a+rX /app /app/wxbot /app/panel /app/ai \
    && if id -u ubuntu >/dev/null 2>&1; then \
         usermod -l wxbot -d /home/wxbot -m ubuntu && groupmod -n wxbot ubuntu; \
       else \
         groupadd -g 1000 wxbot && useradd -m -u 1000 -g 1000 -s /bin/bash wxbot; \
       fi

USER wxbot
ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
CMD ["/app/.venv/bin/python", "/app/monitor.py"]
