#!/usr/bin/env python3
"""Hermes Agent worker container (designed for Render free web service; any Docker host works).

Runs the full Hermes Agent stack inside the container:
  * Hermes messaging gateway (`hermes gateway run`, Telegram bot, kanban, ...)
  * Hermes MCP server (`hermes mcp-serve`) exposed over MCP Streamable HTTP

Endpoints (port $PORT, default 8000; Render injects PORT=10000):
  GET  /health        -> health JSON (no auth)
  POST /mcp           -> MCP Streamable HTTP JSON-RPC endpoint (Bearer auth)
  POST /mcp/message   -> alias of /mcp (Bearer auth)

Auth: `Authorization: Bearer <HERMES_API_TOKEN>` on all MCP endpoints.
The token is read from the HERMES_API_TOKEN environment variable.

All state lives in ephemeral container storage ($HERMES_HOME) and is seeded
from environment variables at startup; no keys are baked into the image.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOME = os.path.expanduser("~")
HERMES_HOME = os.environ.get("HERMES_HOME") or os.path.join(HOME, ".hermes")
TOKEN = os.environ.get("HERMES_API_TOKEN", "")
MODEL = os.environ.get("HERMES_MODEL", "gemini-3.1-flash-lite")
PROVIDER = os.environ.get("HERMES_PROVIDER", "gemini")
PORT = int(os.environ.get("HERMES_BRIDGE_PORT") or os.environ.get("PORT") or "8000")
MCP_TIMEOUT_S = float(os.environ.get("HERMES_MCP_TIMEOUT", "120"))
MAX_BODY = 1_000_000

HERE = os.path.dirname(os.path.abspath(__file__))


def log(msg: str) -> None:
    sys.stderr.write(f"[hermes-worker] {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")
    sys.stderr.flush()


def find_hermes_bin() -> str:
    candidates = [
        os.path.expanduser("~/.local/bin/hermes"),
        os.path.join(HERMES_HOME, "hermes-agent", ".hermes", "bin", "hermes"),
        "/home/hermes/.local/bin/hermes",
        "/home/hermes/.hermes/hermes-agent/.hermes/bin/hermes",
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return "hermes"


HERMES_BIN = find_hermes_bin()


def hermes_env() -> dict:
    env = os.environ.copy()
    env["HERMES_HOME"] = HERMES_HOME
    env["HERMES_MODEL"] = MODEL
    env["PYTHONUNBUFFERED"] = "1"
    env["HERMES_ACCEPT_HOOKS"] = "1"
    return env


def _write_private(path: str, content: str) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def seed_hermes_home() -> None:
    """Seed $HERMES_HOME/.env and config.yaml from container env vars."""
    for sub in (
        "cron", "sessions", "logs", "pairing", "hooks", "image_cache",
        "audio_cache", "memories", "skills", "kanban",
    ):
        os.makedirs(os.path.join(HERMES_HOME, sub), exist_ok=True)

    env_keys = [
        "GEMINI_API_KEY",
        "GOOGLEAPIS_API_KEY",
        "OPENROUTER_API_KEY",
        "NVIDIA_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USERS",
        "TELEGRAM_HOME_CHANNEL",
        "TELEGRAM_HOME_CHANNEL_THREAD_ID",
    ]
    lines = ["# Generated at container start from environment variables."]
    for key in env_keys:
        value = os.environ.get(key)
        if not value:
            continue
        if re.search(r"[\s#'\"]", value):
            value = json.dumps(value)
        lines.append(f"{key}={value}")
    _write_private(os.path.join(HERMES_HOME, ".env"), "\n".join(lines) + "\n")

    cfg_path = os.path.join(HERE, "config.yaml")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg_text = fh.read()
        out_lines = cfg_text.splitlines()
        in_model = False
        for i, line in enumerate(out_lines):
            if line.startswith("model:"):
                in_model = True
                continue
            if in_model and line and not line[0].isspace():
                in_model = False
            if in_model:
                stripped = line.strip()
                if stripped.startswith("default:"):
                    out_lines[i] = f"  default: {json.dumps(MODEL)}"
                elif stripped.startswith("provider:"):
                    out_lines[i] = f"  provider: {json.dumps(PROVIDER)}"
        desired_cfg = "\n".join(out_lines) + "\n"
        dest_cfg = os.path.join(HERMES_HOME, "config.yaml")
        try:
            with open(dest_cfg, "r", encoding="utf-8") as fh:
                same_cfg = fh.read() == desired_cfg
        except OSError:
            same_cfg = False
        # Leave the image-baked config (and its PM dependency stamp) untouched
        # when the runtime seed matches it byte for byte.
        if not same_cfg:
            _write_private(dest_cfg, desired_cfg)


# ---------------------------------------------------------------------------
# Hermes messaging gateway (Telegram bot, kanban, ...)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Memory diagnostics (RSS/PSS per process, logged periodically to Render logs)
# ---------------------------------------------------------------------------

def _proc_mem_kb(pid: str) -> tuple[int, int, str]:
    rss = pss = 0
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("Pss:"):
                    pss = int(line.split()[1])
                    break
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except Exception:
        cmd = ""
    return rss, pss, cmd


def log_memory(tag: str) -> None:
    try:
        parts = []
        total_rss = total_pss = 0
        pids = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            rss, pss, cmd = _proc_mem_kb(entry)
            if rss > 0:
                pids.append((int(entry), rss, pss, cmd))
        for pid, rss, pss, cmd in sorted(pids):
            total_rss += rss
            total_pss += pss
            short = cmd[:110].replace(" ", "_")
            parts.append(f"{pid}:{rss//1024}M/{pss//1024}M:{short}")
        log(f"MEM[{tag}] total_rss={total_rss//1024}M total_pss={total_pss//1024}M | " + " | ".join(parts))
    except Exception as exc:
        log(f"MEM[{tag}] error: {exc}")


def _memory_monitor(stop: threading.Event) -> None:
    while not stop.wait(float(os.environ.get("HERMES_MEM_LOG_INTERVAL", "15"))):
        log_memory("tick")


class GatewaySupervisor:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        p = self._proc
        return bool(p is not None and p.poll() is None)

    def start(self) -> None:
        if os.environ.get("HERMES_DISABLE_GATEWAY", "").lower() in ("1", "true", "yes"):
            log("gateway disabled via HERMES_DISABLE_GATEWAY")
            return
        if not os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get(
            "HERMES_FORCE_GATEWAY", ""
        ).lower() not in ("1", "true", "yes"):
            log("gateway not started: TELEGRAM_BOT_TOKEN is not configured")
            return
        self._thread = threading.Thread(target=self._run, name="hermes-gateway", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            cmd = [
                HERMES_BIN, "gateway", "run",
                "--no-supervise", "--replace", "--accept-hooks",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    env=hermes_env(),
                    cwd=HERMES_HOME,
                    stdin=subprocess.DEVNULL,
                )
            except OSError as exc:
                log(f"gateway spawn failed: {exc}; retrying in 5s")
                self._stop.wait(5.0)
                continue
            self._proc = proc
            log(f"gateway started pid={proc.pid}")
            while proc.poll() is None and not self._stop.is_set():
                self._stop.wait(1.0)
            if self._stop.is_set():
                self._terminate(proc)
                break
            log(f"gateway exited code={proc.returncode}; restarting in 5s")
            self._stop.wait(5.0)
        self._proc = None

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        p = self._proc
        if p is not None:
            self._terminate(p)
        if self._thread is not None:
            self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# MCP stdio client -> Streamable HTTP bridge
# ---------------------------------------------------------------------------

class MCPError(Exception):
    pass


class MCPTransportError(MCPError):
    pass


class MCPTimeout(MCPError):
    pass


class HermesMCPClient:
    """Serialized client for a persistent `hermes mcp-serve` stdio subprocess."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._q: queue.Queue | None = None
        self._ready = False
        self._init_result: dict | None = None
        self._stderr_tail: list[str] = []

    @property
    def alive(self) -> bool:
        p = self._proc
        return bool(p is not None and p.poll() is None and self._ready)

    def _kill_locked(self) -> None:
        p, self._proc, self._q = self._proc, None, None
        self._ready = False
        self._init_result = None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        if p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                    p.wait(timeout=3)
                except Exception:
                    pass

    def _spawn_locked(self) -> tuple[subprocess.Popen, queue.Queue]:
        self._kill_locked()
        self._stderr_tail = []
        try:
            proc = subprocess.Popen(
                [HERMES_BIN, "mcp-serve"],
                env=hermes_env(),
                cwd=HERMES_HOME,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,  # captured for diagnostics, never mixed into stdout
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise MCPTransportError(f"could not spawn {HERMES_BIN} mcp serve: {exc}") from exc
        q: queue.Queue = queue.Queue()

        def reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        def err_reader() -> None:
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    self._stderr_tail.append(line.rstrip())
                    if len(self._stderr_tail) > 40:
                        del self._stderr_tail[:10]
            except Exception:
                pass

        threading.Thread(target=reader, name="hermes-mcp-stdout", daemon=True).start()
        threading.Thread(target=err_reader, name="hermes-mcp-stderr", daemon=True).start()
        self._proc = proc
        self._q = q
        return proc, q

    def _exchange_locked(
        self,
        proc: subprocess.Popen,
        q: queue.Queue,
        msg: dict,
        timeout: float,
    ) -> dict | None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise MCPTransportError(f"write failed: {exc}") from exc

        if "id" not in msg:
            return None

        msg_id = msg["id"]
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MCPTimeout(f"timeout after {timeout:.0f}s")
            try:
                raw = q.get(timeout=remaining)
            except queue.Empty as exc:
                raise MCPTimeout(f"timeout after {timeout:.0f}s") from exc
            if raw is None:
                tail = " | ".join(self._stderr_tail[-8:]).strip()
                detail = f": {tail[:900]}" if tail else ""
                raise MCPTransportError(f"hermes mcp-serve closed stdout{detail}")
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                log(f"ignoring non-JSON line from hermes mcp-serve: {raw[:160]!r}")
                continue
            if isinstance(obj, dict) and obj.get("id") == msg_id:
                return obj
            if isinstance(obj, dict) and "method" in obj:
                log(f"ignoring server notification: {obj.get('method')}")
                continue
            log(f"ignoring unmatched MCP message id={obj.get('id') if isinstance(obj, dict) else '?'}")

    def _initialize_locked(self, timeout: float, params: dict | None = None) -> None:
        proc, q = self._spawn_locked()
        init_msg = {
            "jsonrpc": "2.0",
            "id": f"bridge-init-{uuid.uuid4().hex}",
            "method": "initialize",
            "params": params or {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "hermes-worker-bridge", "version": "1.0"},
            },
        }
        resp = self._exchange_locked(proc, q, init_msg, timeout)
        if resp is None or "error" in resp:
            raise MCPTransportError(f"initialize failed: {resp}")
        result = resp.get("result")
        if not isinstance(result, dict):
            raise MCPTransportError(f"initialize returned no result: {resp}")
        self._init_result = result
        self._exchange_locked(
            proc, q,
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            timeout,
        )
        self._ready = True

    def _is_ready_locked(self) -> bool:
        return bool(
            self._ready
            and self._init_result is not None
            and self._proc is not None
            and self._proc.poll() is None
        )

    def ensure_ready(self, timeout: float | None = None) -> None:
        """Start and initialize the stdio child once; later clients reuse it."""
        timeout = MCP_TIMEOUT_S if timeout is None else timeout
        with self._lock:
            if self._is_ready_locked():
                return
            try:
                self._initialize_locked(timeout)
            except Exception:
                self._kill_locked()
                raise

    def request(self, msg: dict, timeout: float | None = None) -> dict | None:
        timeout = MCP_TIMEOUT_S if timeout is None else timeout
        method = msg.get("method")

        with self._lock:
            # The stdio child is a single long-lived server. Every HTTP client
            # initialize gets the cached server result instead of killing and
            # respawning a child (~90s cold start on 0.1 vCPU).
            if method == "initialize":
                if not self._is_ready_locked():
                    params = msg.get("params")
                    try:
                        self._initialize_locked(
                            timeout, params=params if isinstance(params, dict) else None
                        )
                    except Exception:
                        self._kill_locked()
                        raise
                return {
                    "jsonrpc": "2.0",
                    "id": msg.get("id"),
                    "result": self._init_result,
                }

            if method == "notifications/initialized":
                # Already sent to the child by _initialize_locked().
                return None

            if method is None and "result" in msg or "error" in msg:
                # Client response to a server request; best effort.
                if self._proc is not None and self._proc.poll() is None and self._q is not None:
                    try:
                        self._exchange_locked(self._proc, self._q, msg, timeout)
                    except MCPError:
                        pass
                return None

            if not self._is_ready_locked():
                try:
                    self._initialize_locked(timeout)
                except Exception:
                    self._kill_locked()
                    raise

            # Notifications only need forwarding; if the subprocess died, drop them.
            if method is not None and "id" not in msg:
                if self._proc is None or self._proc.poll() is not None:
                    self._kill_locked()
                    return None
                try:
                    self._exchange_locked(self._proc, self._q, msg, timeout)
                except MCPTransportError:
                    self._kill_locked()
                return None

            retryable = method != "tools/call"
            attempts = 2 if retryable else 1
            last_exc: Exception | None = None
            for _ in range(attempts):
                try:
                    if self._proc is None or self._proc.poll() is not None or not self._ready:
                        self._initialize_locked(timeout)
                    return self._exchange_locked(self._proc, self._q, msg, timeout)
                except MCPTimeout as exc:
                    self._kill_locked()
                    raise exc
                except MCPError as exc:
                    last_exc = exc
                    self._kill_locked()
            raise MCPTransportError(str(last_exc) if last_exc else "MCP transport error")

    def close(self) -> None:
        with self._lock:
            self._kill_locked()


MCP = HermesMCPClient()


def warm_mcp() -> None:
    """Spawn/initialize the stdio child right after boot so clients are fast."""
    if os.environ.get("HERMES_MCP_WARMUP", "1").lower() in ("0", "false", "no", "off"):
        return
    time.sleep(2.0)
    started = time.monotonic()
    try:
        MCP.ensure_ready()
        log(f"MCP warmup ready in {time.monotonic() - started:.1f}s")
    except Exception as exc:  # noqa: BLE001
        log(f"MCP warmup failed after {time.monotonic() - started:.1f}s: {exc}")


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

def _authorized(handler: BaseHTTPRequestHandler) -> bool:
    if not TOKEN:
        handler.close_connection = True
        handler._json(503, {"ok": False, "error": "HERMES_API_TOKEN not configured"})
        return False
    header = handler.headers.get("Authorization", "")
    expected = f"Bearer {TOKEN}"
    if not hmac.compare_digest(header.encode("utf-8"), expected.encode("utf-8")):
        handler.close_connection = True
        handler._json(
            401,
            {"ok": False, "error": "unauthorized"},
            headers={"WWW-Authenticate": 'Bearer realm="hermes-worker"'},
        )
        return False
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "HermesWorker/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        # Don't echo query strings/headers; keep a compact access log.
        sys.stderr.write(f"[http] {self.address_string()} {fmt % args}\n")

    def _json(self, code: int, payload, headers: dict | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _path(self) -> str:
        return urlsplit(self.path).path.rstrip("/") or "/"

    def do_HEAD(self) -> None:  # noqa: N802
        path = self._path()
        if path in ("/health", "/healthz", "/"):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = self._path()
        if path in ("/health", "/healthz", "/"):
            self._json(200, {
                "ok": True,
                "service": "hermes-worker",
                "model": MODEL,
                "token_configured": bool(TOKEN),
                "gateway": {"running": SUPERVISOR.running},
                "mcp": {"running": MCP.alive},
            })
            return
        if path == "/mcp":
            self._json(
                405,
                {"ok": False, "error": "method not allowed; use POST"},
                headers={"Allow": "POST, DELETE"},
            )
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        if self._path() != "/mcp":
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not _authorized(self):
            return
        # Stateless session: nothing to terminate, confirm success.
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self._path() not in ("/mcp", "/mcp/message"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not _authorized(self):
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(400, {"ok": False, "error": "bad content length"})
            return
        try:
            raw = self.rfile.read(length)
            msg = json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": f"invalid JSON: {exc}"})
            return
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self._json(400, {"ok": False, "error": "expected a JSON-RPC 2.0 object"})
            return

        is_notification = "id" not in msg
        try:
            resp = MCP.request(msg, timeout=MCP_TIMEOUT_S)
        except MCPTimeout as exc:
            self._json(504, {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32000, "message": str(exc)},
            })
            return
        except MCPError as exc:
            log(f"MCP error on {msg.get('method')}: {exc}")
            self._json(502, {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32001, "message": str(exc)},
            })
            return

        if is_notification or resp is None:
            # JSON-RPC notifications get 202 Accepted with no body.
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(200, resp)


SUPERVISOR = GatewaySupervisor()


def main() -> None:
    if not TOKEN:
        log("WARNING: HERMES_API_TOKEN is not set; MCP endpoints will return 503")
    seed_hermes_home()
    log(f"hermes bin={HERMES_BIN} home={HERMES_HOME} model={MODEL} provider={PROVIDER} port={PORT}")
    SUPERVISOR.start()
    mem_stop = threading.Event()
    threading.Thread(target=_memory_monitor, args=(mem_stop,), name="mem-monitor", daemon=True).start()
    log_memory("startup")
    threading.Timer(5.0, lambda: log_memory("after5s")).start()

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    log(f"listening on 0.0.0.0:{PORT}")
    threading.Thread(target=warm_mcp, name="mcp-warmup", daemon=True).start()

    def _shutdown(signum, _frame):
        log(f"received signal {signum}; shutting down")
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        mem_stop.set()
        srv.server_close()
        SUPERVISOR.stop()
        MCP.close()
        log("stopped")


if __name__ == "__main__":
    main()
