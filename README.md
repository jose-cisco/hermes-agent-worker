# Hermes Agent Worker on Render (free web service)

Runs a Hermes Agent worker off the 1 GB GCP e2-micro VM so the VM only hosts
OpenClaw:

- `hermes mcp-serve` — Hermes' official `mcp-serve` plugin (stdio) bridged to
  **MCP Streamable HTTP** so OpenClaw on the VM can use it as a remote MCP server
- `hermes gateway run --no-supervise --replace --accept-hooks` — Hermes messaging
  gateway (Telegram bot, kanban, cron). **Currently disabled** on Render via
  `HERMES_DISABLE_GATEWAY=1`; see "Memory budget" below for why.

Live service: `https://hermes-agent-worker-wh0v.onrender.com`
(`srv-dck0m86q1p3s738l59m0`, Docker, plan `free`, region `ohio`, health check
`/health`). Public code repo: `https://github.com/jose-cisco/hermes-agent-worker`
(pushed by the deploy helper; no secrets in the repo).

Render Free gives **512 MB RAM / 0.1 vCPU**, 750 free instance-hours per month
(one always-on service is ~744 h), and speeds down a free service after ~15
minutes without inbound traffic. A tiny VM cron ping keeps it awake (below).
Free containers have **ephemeral disk**: Hermes state resets on every restart or
redeploy.

## What runs

- `app.py`:
  - seeds `$HERMES_HOME/.env` and `config.yaml` from environment variables
    (writes `config.yaml` only if the content actually differs from the
    image-baked file, so PM's dependency stamp stays valid)
  - serves `GET /health` and `POST /mcp` (Bearer `HERMES_API_TOKEN`)
  - supervises `hermes gateway run` when `HERMES_DISABLE_GATEWAY` is not set
  - manages a single persistent `hermes mcp-serve` stdio child, warmed up in the
    background at boot; HTTP `initialize` responses are cached and reused, so
    clients do not trigger respawns or a 75–90 s cold start
  - logs per-process RSS/PSS every 15 s (`MEM[...]`) for Render memory debugging
- `config.yaml` — slim Hermes config (`plugins.enabled: [mcp-serve]`, model
  routing, `kanban.dispatch_in_gateway: false`, etc.). `HERMES_MODEL` /
  `HERMES_PROVIDER` override `model.default` / `model.provider`.
- `Dockerfile` — `python:3.11-slim` + official non-interactive Hermes installer
  (`--skip-browser --skip-computer-use --no-gateway-service`), pinned
  MCP/Telegram deps, the official `mcp-serve` plugin, then copies `config.yaml`
  into `$HERMES_HOME/config.yaml` and runs `hermes pm install` at build time so
  the first runtime launch does not rebuild the dependency graph (5 min, >500 MB
  spike, killed the 512 MB instance).
- `keepalive.sh` — `/health` ping run from the VM's crontab every 10 minutes.
- `deploy_render.py` — one-shot deploy helper (GitHub push + Render API env
  update + deploy wait + writes `~/.agent-team/hermes-render.env`).

## Memory budget (measured on Render Free)

| State | Total RSS | Total PSS |
|---|---|---|
| Worker (app.py + Render `portdetectorv2`), no MCP child | 60 MB | 20 MB |
| MCP warm-up peak (child importing modules) | 312 MB | 261 MB |
| Steady MCP-only worker (after warm-up) | 251 MB | 214 MB |
| Full Hermes gateway alone (when enabled) | 519 MB | 479 MB |
| Full gateway + MCP child | OOM (> 555 MB vs 512 MB limit) | OOM |

Cold spawn + initialize of `hermes mcp-serve` takes ~75–90 s on 0.1 vCPU, then
the child holds ~190 MB RSS. OpenClaw's `openclaw-mcp` client waits ~0.4 s for
`initialize` and `tools/list` once the worker is warm.

Because the full gateway alone leaves almost no headroom under 512 MB and cannot
coexist with the ~190 MB MCP child, the live service runs **MCP-only**
(`HERMES_DISABLE_GATEWAY=1`). The slim config + build-time PM sync removed the
runtime dependency-rebuild OOM loop; the remaining 512 MB limit is the full
gateway's ~455 MB private footprint.

> **Current limitation:** in MCP-only mode the `mcp-serve` plugin exposes its
> default 10-tool messaging bridge (`conversations_list`, `conversation_get`,
> `messages_read`, `attachments_fetch`, `events_poll`, `events_wait`,
> `messages_send`, `channels_list`, `permissions_list_open`,
> `permissions_respond`). With the Hermes gateway disabled there are no live
> platform connections (`messages_send` needs the gateway) and Hermes' own
> Telegram bot / kanban daemon / cron are not running — OpenClaw owns Telegram.
> The worker also exposes `resources`/`prompts` capabilities as empty lists.
> Restoring Hermes' planner/verifier Telegram bot needs a host with ≥1 GB RAM
> (or substantially smaller gateway memory) and is tracked in the top-level
> README pending actions.

## Endpoints

- `GET /health` → `200 {"ok": true, "service": "hermes-worker", "model": ...,
  "token_configured": true, "gateway": {"running": false}, "mcp": {"running": true}}`
  (no auth; unauthenticated HEAD is also 200)
- `POST /mcp` → MCP Streamable HTTP JSON-RPC (Bearer auth)
- `POST /mcp/message` → alias of `/mcp`
- `DELETE /mcp` → 200 no-op (stateless)
- `Authorization: Bearer <HERMES_API_TOKEN>` required on MCP endpoints.

## Environment variables (Render → Environment)

| Name | Value |
| --- | --- |
| `GEMINI_API_KEY` | Primary Gemini API key (secret) |
| `GOOGLEAPIS_API_KEY` | Google APIs key used by Hermes tools (secret) |
| `OPENROUTER_API_KEY` | Fallback provider (secret) |
| `NVIDIA_API_KEY` | Fallback provider (secret) |
| `TELEGRAM_BOT_TOKEN` | Hermes' own Telegram bot token (secret; unused while gateway disabled) |
| `HERMES_API_TOKEN` | Random bearer token for MCP (`secrets.token_hex(24)`) |
| `TELEGRAM_ALLOWED_USERS` | numeric Telegram user id(s), comma-separated |
| `TELEGRAM_HOME_CHANNEL` | Telegram chat id for the Hermes home channel |
| `TELEGRAM_HOME_CHANNEL_THREAD_ID` | optional thread id |
| `HERMES_DISABLE_GATEWAY` | `1` on Render free while the worker is MCP-only |
| `HERMES_MODEL` | `gemini-3.1-flash-lite` |
| `HERMES_PROVIDER` | `gemini` |

Optional: `HERMES_MCP_TIMEOUT=120`, `HERMES_MCP_WARMUP=0` (disable startup
warm-up; default on), `HERMES_MEM_LOG_INTERVAL=15`.

## Deploy with the helper

1. Render API key in `~/.agent-team/keys/render.key` (chmod 600).
2. Provider + Telegram values in `~/.agent-team/cloud-secrets/hermes.env`
   (chmod 600). Add `HERMES_DISABLE_GATEWAY=1` there to keep the worker MCP-only.
3. Run:
   ```bash
   python3 ~/agent-team/cloud/render/deploy_render.py
   ```
   It pushes the public files to `jose-cisco/hermes-agent-worker`, updates the
   Render env vars, triggers/waits for a deploy, verifies `/health`, and writes
   `~/.agent-team/hermes-render.env` (chmod 600) with `WORKER_URL` and
   `HERMES_API_TOKEN`.

Application code commit: `301b19f` (live 2026-12-20T18:15:21Z). A docs-only
commit (`5ace3e7`) triggered an automatic cached redeploy (live
2026-12-20T18:25:05Z, warm again 73 s later); later docs pushes may similarly
redeploy the same image.

## Verify

```bash
source ~/.agent-team/hermes-render.env   # WORKER_URL=... HERMES_API_TOKEN=...
curl -fsS -m 20 "$WORKER_URL/health"
curl -fsS -m 60 -X POST "$WORKER_URL/mcp" \
  -H "Authorization: Bearer $HERMES_API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"1.0"}}}'
# -> ~0.4 s warm; then notifications/initialized (202) and tools/list (200, 10 tools)
```

From the VM (OpenClaw 2026.6.10):

```bash
export PATH="$HOME/.local/bin:$PATH"
openclaw mcp status                 # hermes: streamable-http
openclaw mcp doctor                 # ok (warns about literal Authorization header in config)
openclaw mcp probe hermes --json    # ~25 s; 10 bridge tools + hermes__resources_*/prompts_*
```

Never print the bearer token or paste `openclaw mcp show` output unredacted.

## Point OpenClaw at the worker (VM)

In `/home/ptpkjhrt/.openclaw/openclaw.json`:

```json
"mcp": {
  "servers": {
    "hermes": {
      "url": "https://hermes-agent-worker-wh0v.onrender.com/mcp",
      "transport": "streamable-http",
      "headers": { "Authorization": "Bearer <HERMES_API_TOKEN>" },
      "connectTimeout": 120,
      "timeout": 120
    }
  }
}
```

Then `openclaw config validate` and `systemctl --user restart openclaw-gateway.service`.
The VM's real config lives at `~/.openclaw/openclaw.json` (chmod 600, token not
committed); the public template is `~/agent-team/cloud/openclaw.cloud.template.json`
with a placeholder token.

## Keepalive cron on the VM

`keepalive.sh` is installed at
`/home/ptpkjhrt/agent-team/cloud/render/keepalive.sh` and reads
`~/.agent-team/hermes-render.env` (chmod 600). VM crontab line:

```cron
*/10 * * * * /home/ptpkjhrt/agent-team/cloud/render/keepalive.sh >> /home/ptpkjhrt/.agent-team/render-keepalive.log 2>&1
```

Observed log: `2026-12-20T18:00:02Z keepalive /health -> HTTP 200`,
`18:10:01Z -> HTTP 200`, `18:20:01Z -> HTTP 200`. Render spins down after ~15
minutes idle; the 10-minute ping keeps one free instance awake (≈744 h/month of
the 750 h free allowance).
