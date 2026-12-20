# Hermes Agent Worker (full Hermes Agent on a free Render web service)

Runs the **full Hermes Agent** off the 1 GB GCP e2-micro VM so the VM only hosts OpenClaw:

- `hermes gateway run --no-supervise --replace --accept-hooks` — Hermes messaging
  gateway (Telegram bot, kanban, cron)
- `hermes mcp-serve` — Hermes MCP server (from the official `mcp-serve` plugin), bridged to **MCP Streamable HTTP** so
  OpenClaw on the VM can use it as a remote MCP server

Hosted on **Render Free** web service (Docker runtime): 512 MB RAM / 0.1 vCPU,
750 free instance-hours per month (one always-on service ≈ 744 h), no card required.
Render spins a free service down after ~15 minutes without inbound traffic, so the
VM pings `/health` every 10 minutes via `keepalive.sh`.

> Free containers have **ephemeral disk**: Hermes sessions/kanban state reset when
> Render restarts or redeploys the service. Hourly keepalive keeps it running.

## Container layout

- `Dockerfile` — `python:3.11-slim` + official non-interactive Hermes installer
  (`--skip-browser --skip-computer-use --no-gateway-service`) + MCP/Telegram deps + the
  official `mcp-serve` plugin.
- `app.py` — seeds `$HERMES_HOME/{.env,config.yaml}` from environment variables,
  supervises `hermes gateway run`, and serves the MCP Streamable HTTP bridge on
  `$PORT` (Render injects `PORT=10000`; defaults to 8000 locally).
- `config.yaml` — Hermes config template (model overridden by `HERMES_MODEL`).
- `keepalive.sh` — cron ping for Render (run on the GCP VM every 10 min).
- `deploy_render.py` — one-shot deploy helper (GitHub repo + Render API).
- No secrets are baked into the image; everything comes from Render env vars.

## Endpoints

- `GET /health` → `{"ok": true, "gateway": {...}, "mcp": {...}}` (no auth)
- `POST /mcp` → MCP Streamable HTTP JSON-RPC endpoint (Bearer auth)
- `POST /mcp/message` → alias of `/mcp`
- `Authorization: Bearer <HERMES_API_TOKEN>` required on MCP endpoints.

## Environment variables (Render → Environment)

| Name | Value |
| --- | --- |
| `GEMINI_API_KEY` | Primary Gemini API key (secret) |
| `GOOGLEAPIS_API_KEY` | Google APIs key used by Hermes tools (secret) |
| `OPENROUTER_API_KEY` | Fallback provider (secret) |
| `NVIDIA_API_KEY` | Fallback provider (secret) |
| `TELEGRAM_BOT_TOKEN` | Hermes' own Telegram bot token (secret) |
| `HERMES_API_TOKEN` | Random bearer token for MCP (`openssl rand -hex 24`) |
| `TELEGRAM_ALLOWED_USERS` | numeric Telegram user id(s), comma-separated |
| `TELEGRAM_HOME_CHANNEL` | Telegram chat id for the Hermes home channel |
| `HERMES_MODEL` | `gemini-3.1-flash-lite` |
| `HERMES_PROVIDER` | `gemini` |

Optional: `HERMES_MCP_TIMEOUT=120`, `HERMES_DISABLE_GATEWAY=1` (MCP only),
`HERMES_FORCE_GATEWAY=1`.

## Deploy with the helper

1. Create a Render account (GitHub sign-in is fine) and an API key at
   Render Dashboard → Account Settings → API Keys. Save it to
   `~/.agent-team/keys/render.key` (chmod 600).
2. Ensure `~/.agent-team/cloud-secrets/hermes.env` has the provider keys and
   Telegram variables from the VM.
3. Run:
   ```bash
   python3 ~/agent-team/cloud/render/deploy_render.py
   ```
   The script pushes these files to a public GitHub repo
   (`https://github.com/jose-cisco/hermes-agent-worker`), creates/updates the
   Render web service `hermes-agent-worker` (Docker, plan `free`, region `ohio`,
   health check `/health`), waits for it to go live, and writes
   `~/.agent-team/hermes-render.env` (chmod 600) with `WORKER_URL` and
   `HERMES_API_TOKEN`.

## Verify

```bash
source ~/.agent-team/hermes-render.env   # WORKER_URL=... HERMES_API_TOKEN=...
curl -fsS -m 20 "$WORKER_URL/health"
curl -fsS -m 60 -X POST "$WORKER_URL/mcp" \
  -H "Authorization: Bearer $HERMES_API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"1.0"}}}'
```

## Point OpenClaw at the worker (VM)

In `/home/ptpkjhrt/.openclaw/openclaw.json`:

```json
"mcp": {
  "servers": {
    "hermes": {
      "url": "https://<service-name>.onrender.com/mcp",
      "transport": "streamable-http",
      "headers": { "Authorization": "Bearer <HERMES_API_TOKEN>" },
      "connectTimeout": 120,
      "timeout": 120
    }
  }
}
```

Then `openclaw config validate` and restart `openclaw-gateway.service`.

## Keepalive cron on the VM

Copy `keepalive.sh` to `/home/ptpkjhrt/agent-team/cloud/render/keepalive.sh` and add:

```cron
*/10 * * * * /home/ptpkjhrt/agent-team/cloud/render/keepalive.sh >> /home/ptpkjhrt/.agent-team/render-keepalive.log 2>&1
```

(10 minutes keeps the free instance from spinning down after 15 minutes idle;
each ping is a few hundred bytes.)
