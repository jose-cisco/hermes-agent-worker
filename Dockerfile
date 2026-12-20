# Hermes Agent worker container (Render free web service or any Docker host).
# Listens on $PORT (Render injects PORT=10000; default 8000):
#   GET  /health  (no auth)
#   POST /mcp     (MCP Streamable HTTP, Bearer HERMES_API_TOKEN)
#   POST /mcp/message (alias)
FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git procps xz-utils build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -s /bin/bash hermes

USER hermes
ENV HOME=/home/hermes \
    HERMES_HOME=/home/hermes/.hermes \
    PATH=/home/hermes/.local/bin:/home/hermes/.hermes/hermes-agent/.hermes/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    TOKENIZERS_PARALLELISM=false \
    HERMES_MODEL=gemini-3.1-flash-lite \
    HERMES_PROVIDER=gemini

# Install Hermes Agent via its official non-interactive installer.
# Skip browser/computer-use tooling and interactive gateway-service setup.
RUN curl -fsSL https://hermes-agent.nousresearch.com/install.sh \
    | bash -s -- --non-interactive --skip-browser --skip-computer-use --no-gateway-service

# Make sure every Hermes runtime environment has the MCP server and Telegram
# gateway dependencies (versions Hermes declares at the time of writing).
RUN UV_BIN="$(find "$HOME/.hermes/tools" -maxdepth 3 -type f -name uv | head -n 1)" \
 && ENVS="$(find "$HOME/.hermes/installs" -path '*/venv/bin/python' 2>/dev/null)" \
 && test -x "$UV_BIN" && test -n "$ENVS" \
 && for PY_BIN in $ENVS; do \
      "$UV_BIN" pip install --python "$PY_BIN" --no-cache \
        "mcp==2.3.0" \
        "starlette==1.9.0" \
        "aiohttp==3.14.5" \
        "python-telegram-bot[webhooks]==22.8" || exit 1; \
    done

# Hermes v1.0.8 moved the MCP server out of core into the official `mcp-serve`
# plugin (`hermes mcp serve` -> `hermes plugins install mcp-serve` + `hermes mcp-serve`).
RUN hermes plugins install mcp-serve --yes-deps --enable

WORKDIR /app
COPY --chown=hermes:hermes app.py config.yaml /app/

# Install the worker's slim config BEFORE the last dependency sync and then
# sync PM's venv against it. PM stamps the enabled-plugin set into the venv
# state; without this the first launch in the container sees a stale stamp and
# rebuilds the whole dependency graph (5+ minutes, >500 MB) at runtime, which
# OOM-kills a Render free 512 MB instance on every fresh boot / redeploy.
RUN cp /app/config.yaml "$HERMES_HOME/config.yaml" \
 && hermes pm install

EXPOSE 10000
CMD ["python3", "/app/app.py"]
