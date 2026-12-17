#!/usr/bin/env python3
"""
Claude Usage Monitor - a tiny local server that receives Claude usage events,
logs them to SQLite, and shows a live-updating dashboard with pie charts.

Standard library only (Python 3.9+). Settings come from .env (see .env.example). No pip install needed.

    python usage_monitor.py                 # start server on http://127.0.0.1:8765
    python usage_monitor.py --port 9000     # different port
    python usage_monitor.py send --model claude-opus-5-5 --input 1200 --output 340
    python usage_monitor.py demo            # post a few fake events to try it out

Anything that can make an HTTP POST can report usage:

    POST http://127.0.0.1:8765/usage
    {
      "model": "claude-opus-5-5",
      "usage": {"input_tokens": 1200, "output_tokens": 340,
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 5000},
      "message_id": "msg_...",      # optional, used to de-duplicate
      "session_id": "...",          # optional
      "source": "claude-code"       # optional free-text label
    }

The token fields may also sit at the top level instead of inside "usage",
and you can POST a JSON list of events in one request.
"""

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import env  # noqa: F401  (loads .env settings into os.environ)
import estimator
import limits

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage.db")

# ---------------------------------------------------------------------------
# Pricing (USD per million tokens), Anthropic first-party API list prices as of
# Nov 2026. Cost shown in the dashboard is an ESTIMATE. If you are on a Claude
# subscription (Pro/Max) via Claude Code, you are not billed per token; treat
# the number as "API-equivalent cost". Edit freely.
#   input, output, cache_read  (cache writes are estimated at 1.25x input)
# ---------------------------------------------------------------------------
PRICING = {
    "claude-fable-5-2":  (8.00, 40.00, 0.20),
    "claude-mythos-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1":  (10.00, 50.00, 1.00),
    "claude-fable-5":    (10.00, 50.00, 1.00),
    "claude-opus-5-5":   (4.00, 20.00, 0.20),
    "claude-opus-5":     (5.00, 25.00, 0.50),
    "claude-opus-4-8":   (5.00, 25.00, 0.50),
    "claude-opus-4-7":   (5.00, 25.00, 0.50),
    "claude-opus-4-6":   (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5":   (2.00, 10.00, 0.20),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30),
    "claude-haiku-5-5":  (0.10, 0.50, 0.01),
    "claude-haiku-4-5":  (1.00, 5.00, 0.10),
}
CACHE_WRITE_MULTIPLIER = 1.25


def price_for(model):
    """Find pricing for a model id, tolerating prefixes/suffixes like
    'anthropic.claude-opus-5-5', 'claude-opus-5-5[1m]' or date suffixes."""
    if not model:
        return None
    m = model.lower()
    # longest key first so 'claude-opus-5-5' wins over 'claude-opus-5'
    for key in sorted(PRICING, key=len, reverse=True):
        if key in m:
            return PRICING[key]
    return None


def estimate_cost(model, inp, out, cache_write, cache_read):
    p = price_for(model)
    if not p:
        return 0.0
    pin, pout, pread = p
    return (inp * pin + out * pout + cache_write * pin * CACHE_WRITE_MULTIPLIER
            + cache_read * pread) / 1_000_000


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at                 TEXT NOT NULL,
    event_time                  TEXT,
    source                      TEXT,
    session_id                  TEXT,
    message_id                  TEXT UNIQUE,
    model                       TEXT,
    input_tokens                INTEGER NOT NULL DEFAULT 0,
    output_tokens               INTEGER NOT NULL DEFAULT 0,
    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_input_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd                    REAL NOT NULL DEFAULT 0,
    raw_json                    TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_events(model);
CREATE INDEX IF NOT EXISTS idx_usage_received ON usage_events(received_at);
CREATE INDEX IF NOT EXISTS idx_usage_event_time ON usage_events(event_time);
-- Every time filter and sort uses this expression, so index it directly.
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_events(COALESCE(event_time, received_at));
"""


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.version = 0                      # bumps on every write; SSE watches it
        self.changed = threading.Condition(self.lock)
        self._summaries = {}                  # (version, since) -> summary, shared by all clients
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # WAL + NORMAL sync: writes no longer wait for a full disk flush each
        # time, and reads never block on them. Safe against app crashes.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    _INSERT = """
        INSERT INTO usage_events (received_at, event_time, source, session_id,
            message_id, model, input_tokens, output_tokens,
            cache_creation_input_tokens, cache_read_input_tokens, cost_usd, raw_json)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(message_id) DO UPDATE SET
            input_tokens = MAX(input_tokens, excluded.input_tokens),
            output_tokens = MAX(output_tokens, excluded.output_tokens),
            cache_creation_input_tokens = MAX(cache_creation_input_tokens, excluded.cache_creation_input_tokens),
            cache_read_input_tokens = MAX(cache_read_input_tokens, excluded.cache_read_input_tokens),
            cost_usd = MAX(cost_usd, excluded.cost_usd)
        """

    def add(self, ev):
        self.add_many([ev])

    def add_many(self, evs):
        """Insert normalized events in one transaction. If a message_id already
        exists, keep the larger token counts (Claude Code writes a message's
        usage on several transcript lines as it streams)."""
        if not evs:
            return
        rows = [(ev["received_at"], ev["event_time"], ev["source"], ev["session_id"],
                 ev["message_id"], ev["model"], ev["input_tokens"], ev["output_tokens"],
                 ev["cache_creation_input_tokens"], ev["cache_read_input_tokens"],
                 ev["cost_usd"], ev["raw_json"]) for ev in evs]
        with self.lock:
            with self.conn:                   # one commit for the whole batch
                self.conn.executemany(self._INSERT, rows)
            self.version += 1
            self._summaries.clear()
            self.changed.notify_all()

    def summary(self, since=None):
        with self.lock:
            key = (self.version, since)
            hit = self._summaries.get(key)
            if hit is not None:
                return hit
            out = self._summary_locked(since)
            if len(self._summaries) > 32:
                self._summaries.clear()
            self._summaries[key] = out
            return out

    def _summary_locked(self, since):
        where, args = "", ()
        if since:
            where, args = "WHERE COALESCE(event_time, received_at) >= ?", (since,)
        cur = self.conn.cursor()
        by_model = [dict(r) for r in cur.execute(f"""
            SELECT COALESCE(model,'unknown') AS model,
                   COUNT(*) AS requests,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cache_creation_input_tokens) AS cache_creation_input_tokens,
                   SUM(cache_read_input_tokens) AS cache_read_input_tokens,
                   SUM(cost_usd) AS cost_usd
            FROM usage_events {where}
            GROUP BY model ORDER BY cost_usd DESC, requests DESC""", args)]
        recent = [dict(r) for r in cur.execute(f"""
            SELECT COALESCE(event_time, received_at) AS received_at, source, model, input_tokens, output_tokens,
                   cache_creation_input_tokens, cache_read_input_tokens, cost_usd
            FROM usage_events {where}
            ORDER BY COALESCE(event_time, received_at) DESC, id DESC LIMIT 15""", args)]
        totals = {k: sum((m[k] or 0) for m in by_model) for k in (
            "requests", "input_tokens", "output_tokens",
            "cache_creation_input_tokens", "cache_read_input_tokens", "cost_usd")}
        return {"version": self.version, "totals": totals,
                "by_model": by_model, "recent": recent}


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def normalize(obj):
    """Accept a few shapes and return a dict ready for Store.add()."""
    if not isinstance(obj, dict):
        raise ValueError("each event must be a JSON object")
    # Allow posting a whole Messages API response: {"id","model","usage",...}
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
    model = obj.get("model") or usage.get("model")
    inp = _int(usage.get("input_tokens"))
    out = _int(usage.get("output_tokens"))
    cw = _int(usage.get("cache_creation_input_tokens"))
    cr = _int(usage.get("cache_read_input_tokens"))
    if inp + out + cw + cr == 0:
        raise ValueError("event has no token counts")
    message_id = obj.get("message_id") or (obj.get("id") if str(obj.get("id", "")).startswith("msg") else None)
    cost = obj.get("cost_usd")
    cost = float(cost) if cost is not None else estimate_cost(model, inp, out, cw, cr)
    return {
        "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event_time": obj.get("timestamp") or obj.get("event_time"),
        "source": obj.get("source") or "api",
        "session_id": obj.get("session_id"),
        "message_id": message_id,
        "model": model,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_creation_input_tokens": cw,
        "cache_read_input_tokens": cr,
        "cost_usd": cost,
        "raw_json": json.dumps(obj)[:4000],
    }


# ---------------------------------------------------------------------------
# Claude Code hook installation (~/.claude/settings.json)
# ---------------------------------------------------------------------------
CLAUDE_SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
HOOK_EVENTS = ("Stop", "SubagentStop", "PostToolUse")
HOOK_MARKERS = ("claude_code_hook", "Claude Usage Monitor")


def _is_ours(cmd):
    return any(m in (cmd or "") for m in HOOK_MARKERS)


def _read_settings():
    try:
        with open(CLAUDE_SETTINGS) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def hook_status(cmd):
    """'connected' if our exact command is on every event, 'other' if an older
    copy of our hook is there, 'none' otherwise."""
    try:
        hooks = _read_settings().get("hooks", {})
    except Exception:
        return "unreadable"
    cmds = {e: [h.get("command") for g in hooks.get(e, []) for h in g.get("hooks", [])]
            for e in HOOK_EVENTS}
    if all(cmd in c for c in cmds.values()):
        return "connected"
    if any(_is_ours(x) for c in cmds.values() for x in c):
        return "other"
    return "none"


def install_hook(cmd):
    """Add our hook to Claude Code settings, replacing older copies of it.
    Keeps every other setting and hook; writes a .bak first."""
    settings = _read_settings()
    if os.path.exists(CLAUDE_SETTINGS):
        with open(CLAUDE_SETTINGS) as src, open(CLAUDE_SETTINGS + ".bak", "w") as dst:
            dst.write(src.read())
    hooks = settings.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        groups = []
        for g in hooks.get(event, []):
            kept = [h for h in g.get("hooks", []) if not _is_ours(h.get("command"))]
            if kept:
                groups.append(dict(g, hooks=kept))
        entry = {"hooks": [{"type": "command", "command": cmd}]}
        if event == "PostToolUse":
            entry = {"matcher": "*", **entry}
        groups.append(entry)
        hooks[event] = groups
    os.makedirs(os.path.dirname(CLAUDE_SETTINGS), exist_ok=True)
    tmp = CLAUDE_SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, CLAUDE_SETTINGS)


def default_hook_command():
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_code_hook.py")
    return f'"{sys.executable}" "{script}"'


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    store = None         # set in make_server()
    hook_command = None  # command line Claude Code should run as the hook
    server_version = "ClaudeUsageMonitor/1.1"
    # Keep-alive: the dashboard's many small fetches reuse one connection.
    protocol_version = "HTTP/1.1"
    SSE_PING = 15        # seconds between keep-alive pings on /events
    timeout = 120        # close idle kept-alive connections after this long

    def log_message(self, fmt, *args):  # quieter console
        if os.environ.get("USAGE_MONITOR_VERBOSE"):
            super().log_message(fmt, *args)

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        if path == "/":
            self._send(200, DASHBOARD_BYTES, "text/html; charset=utf-8")
        elif path == "/api/summary":
            self._json(self.store.summary(params.get("since")))
        elif path == "/events":
            self._stream(params.get("since"))
        elif path == "/api/hook":
            self._json({"status": hook_status(self.hook_command)})
        elif path == "/api/estimate":
            self._json(cached_estimate(self.store))
        elif path == "/api/limits":
            self._json(limits.get(self.store, force=params.get("force") == "1"))
        elif path == "/health":
            self._json({"ok": True, "version": self.store.version})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        # Always read the body first, so a refused request can't leave bytes
        # behind on a kept-alive connection.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        path = self.path.split("?")[0]
        if path in ("/api/refresh", "/api/hook"):
            # custom header forces a CORS preflight, so other websites can't trigger these
            if self.headers.get("X-Usage-Monitor") != "1":
                return self._json({"error": "forbidden"}, 403)
            try:
                if path == "/api/refresh":
                    # Re-scan Claude Code transcripts for anything the hook missed.
                    import claude_code_hook
                    host, port = self.server.server_address[:2]
                    return self._json({"imported": claude_code_hook.backfill(url=f"http://{host}:{port}/usage")})
                install_hook(self.hook_command)
                return self._json({"status": hook_status(self.hook_command)})
            except Exception as ex:
                return self._json({"error": str(ex)}, 500)
        if path != "/usage":
            return self._json({"error": "not found"}, 404)
        try:
            payload = json.loads(body or b"null")
        except ValueError as ex:  # bad JSON
            return self._json({"error": str(ex)}, 400)
        events = payload if isinstance(payload, list) else [payload]
        good, errors = [], []
        for e in events:
            try:
                good.append(normalize(e))
            except ValueError as ex:
                errors.append(str(ex))
        try:
            self.store.add_many(good)
        except sqlite3.Error as ex:
            # 503 tells the hook to keep these lines and send them again later.
            return self._json({"error": f"database busy: {ex}"}, 503)
        self._json({"accepted": len(good), "errors": errors},
                   200 if good or not errors else 400)

    def _stream(self, since):
        """Server-Sent Events: push a fresh summary whenever data changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")   # this response never ends
        self.end_headers()
        self.close_connection = True
        last = -1
        try:
            # Tell the browser to retry quickly; the page adds its own back-off.
            self.wfile.write(b"retry: 2000\n\n")
            while True:
                with self.store.changed:
                    if self.store.version == last:
                        self.store.changed.wait(timeout=self.SSE_PING)
                    current = self.store.version
                if current != last:
                    last = current
                    msg = "data: " + json.dumps(self.store.summary(since)) + "\n\n"
                else:
                    # A named event (not a comment) so the page can see the
                    # connection is alive and reconnect when these stop.
                    msg = "event: ping\ndata: {}\n\n"
                self.wfile.write(msg.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


_estimate_cache = {"key": None, "data": None}
_estimate_lock = threading.Lock()


def cached_estimate(store):
    """The estimate only changes when new usage arrives or the minute rolls
    over, so compute it once per (data version, minute)."""
    key = (store.version, int(time.time() // 60))
    with _estimate_lock:
        if _estimate_cache["key"] != key:
            _estimate_cache.update(key=key, data=estimator.estimate(store))
        return _estimate_cache["data"]


# ---------------------------------------------------------------------------
# Dashboard (single page, no external dependencies; pie charts drawn on canvas)
# ---------------------------------------------------------------------------
DASHBOARD_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Claude Usage Monitor</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 1024 1024%22%3E%3Cdefs%3E%3ClinearGradient id=%22bg%22 x1=%220%22 y1=%220%22 x2=%220%22 y2=%221%22%3E%3Cstop offset=%220%22 stop-color=%22%232b2925%22/%3E%3Cstop offset=%221%22 stop-color=%22%23141311%22/%3E%3C/linearGradient%3E%3CradialGradient id=%22glow%22 cx=%220.5%22 cy=%220.46%22 r=%220.5%22%3E%3Cstop offset=%220%22 stop-color=%22%23d97757%22 stop-opacity=%220.28%22/%3E%3Cstop offset=%221%22 stop-color=%22%23d97757%22 stop-opacity=%220%22/%3E%3C/radialGradient%3E%3ClinearGradient id=%22shine%22 x1=%220%22 y1=%220%22 x2=%220%22 y2=%221%22%3E%3Cstop offset=%220%22 stop-color=%22%23fff%22 stop-opacity=%220.10%22/%3E%3Cstop offset=%220.5%22 stop-color=%22%23fff%22 stop-opacity=%220%22/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect x=%22100%22 y=%22100%22 width=%22824%22 height=%22824%22 rx=%22185%22 fill=%22url(%23bg)%22/%3E%3Crect x=%22100%22 y=%22100%22 width=%22824%22 height=%22824%22 rx=%22185%22 fill=%22url(%23glow)%22/%3E%3Crect x=%22100%22 y=%22100%22 width=%22824%22 height=%22824%22 rx=%22185%22 fill=%22url(%23shine)%22/%3E%3Crect x=%22101.5%22 y=%22101.5%22 width=%22821%22 height=%22821%22 rx=%22183.5%22 fill=%22none%22 stroke=%22%23fff%22 stroke-opacity=%220.08%22 stroke-width=%223%22/%3E%3Cg transform=%22rotate(135 512 512)%22 fill=%22none%22 stroke-width=%2264%22%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%22250%22 stroke=%22%23ffffff%22 stroke-opacity=%220.09%22 stroke-dasharray=%221178.1 1570.8%22 stroke-linecap=%22round%22/%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%22250%22 stroke=%22%23d97757%22 stroke-dasharray=%22430 1140.8%22 stroke-dashoffset=%220%22 stroke-linecap=%22round%22/%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%22250%22 stroke=%22%236a9bcc%22 stroke-dasharray=%22230 1340.8%22 stroke-dashoffset=%22-470%22 stroke-linecap=%22round%22/%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%22250%22 stroke=%22%23c9a227%22 stroke-dasharray=%22140 1430.8%22 stroke-dashoffset=%22-740%22 stroke-linecap=%22round%22/%3E%3C/g%3E%3Cline x1=%22512%22 y1=%22512%22 x2=%22672%22 y2=%22420%22 stroke=%22%23f0eee9%22 stroke-width=%2222%22 stroke-linecap=%22round%22/%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%2244%22 fill=%22%23f0eee9%22/%3E%3Ccircle cx=%22512%22 cy=%22512%22 r=%2218%22 fill=%22%23d97757%22/%3E%3Cpolyline points=%22372,742 446,742 476,700 512,790 548,722 572,742 652,742%22 fill=%22none%22 stroke=%22%23f0eee9%22 stroke-width=%2220%22 stroke-linecap=%22round%22 stroke-linejoin=%22round%22/%3E%3Ccircle cx=%22652%22 cy=%22742%22 r=%2216%22 fill=%22%232e9e5b%22/%3E%3C/svg%3E">
<style>
:root{--bg:#f7f6f3;--card:#fff;--fg:#1f1e1c;--muted:#6b6862;--line:#e6e3dc}
@media (prefers-color-scheme: dark){:root{--bg:#1a1917;--card:#24231f;--fg:#f0eee9;--muted:#a19d95;--line:#3a3833}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px}
header{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
h1{font-size:20px;margin:0}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;
background:#c0392b;margin-right:6px}.dot.live{background:#2e9e5b}
select{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 8px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:16px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.stat .v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}.stat .k{color:var(--muted);font-size:12px}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:10px}
.chart h2,.tbl h2{font-size:14px;margin:0 0 8px}.pie{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
canvas{width:200px;height:200px}.legend{list-style:none;margin:0;padding:0;font-size:13px}
.legend li{display:flex;align-items:center;gap:6px;margin:3px 0}.sw{width:11px;height:11px;border-radius:3px;flex:none}
.legend .n{color:var(--muted);margin-left:auto;padding-left:10px;font-variant-numeric:tabular-nums}
.tbl{margin-top:10px;overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:right;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap;font-variant-numeric:tabular-nums}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}th{color:var(--muted);font-weight:500}
.empty{color:var(--muted);padding:30px 0;text-align:center}.conn{font-size:12px;font-weight:400;color:var(--muted);margin-left:6px}
.tools{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.ghost{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 10px;font:inherit;cursor:pointer}
.ghost:disabled{opacity:.6;cursor:default}
.hookbar{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:14px;flex-wrap:wrap}
.limits{margin-top:14px}.limits h2{font-size:14px;margin:0 0 10px;display:flex;justify-content:space-between;gap:8px}
.limits h2 small{color:var(--muted);font-weight:400}
.lim{margin:10px 0}.lim .top{display:flex;justify-content:space-between;gap:10px;font-size:13px}
.lim .pct{font-weight:600;font-variant-numeric:tabular-nums}.lim .sub{color:var(--muted);font-size:12px;margin-top:3px}
.track{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin-top:5px}
.fill{height:100%;border-radius:4px;background:#2e9e5b;transition:width .4s}.fill.warn{background:#c9a227}.fill.hot{background:#c0392b}
.limerr{color:var(--muted);font-size:13px}
.limits .note{color:var(--muted);font-size:12px;margin-top:8px}
#lim-chart{width:100%;height:120px;display:block}.histhead{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;
font-size:12px;color:var(--muted);margin:14px 0 4px}.histhead i{display:inline-block;width:10px;height:3px;margin:0 4px 2px 10px;vertical-align:middle}
.est{margin-bottom:10px}.est h2{font-size:14px;margin:0;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.est .tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:12px 0}
.est .tile{border:1px solid var(--line);border-radius:8px;padding:10px}
.est .tile .v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}.est .tile .k{color:var(--muted);font-size:12px}
.est .tile .s{color:var(--muted);font-size:12px;margin-top:2px;font-variant-numeric:tabular-nums}
.estmsg{margin-top:10px;padding:8px 10px;border-radius:6px;background:var(--bg);border:1px solid var(--line);font-size:13px}
.est canvas{width:100%;height:110px;display:block}.est .note{color:var(--muted);font-size:12px;margin-top:6px}
.hookbar button{background:#d97757;color:#fff;border:0;border-radius:6px;padding:7px 14px;font:inherit;cursor:pointer}
</style></head><body><main>
<header><h1><span id="dot" class="dot"></span>Claude Usage Monitor <small id="conn" class="conn" hidden></small></h1>
<div class="tools"><button id="refresh" class="ghost" title="Import any new Claude Code usage and reload the charts">&#x21bb; Refresh</button>
<label>Range <select id="range"><option value="">All time</option><option value="1">Last hour</option>
<option value="24" selected>Last 24 hours</option><option value="168">Last 7 days</option></select></label></div></header>
<div id="hookbar" class="card hookbar" hidden><span id="hooktext"></span>
<button id="hookbtn">Connect Claude Code</button></div>
<section id="limits" class="card limits" hidden><h2>Plan limits <small id="lim-src"></small></h2>
<div id="lim-bars"></div><div id="lim-err" class="limerr" hidden></div>
<div id="lim-hist" hidden><div class="histhead"><span>Account-wide usage, last 7 days</span><span class="lg">
<i style="background:#6a9bcc"></i>This week <i style="background:#d97757"></i>Current session</span></div>
<canvas id="lim-chart" height="120"></canvas></div>
<div class="note" id="lim-note" hidden>These limits are shared across your whole Claude account: chats on claude.ai and in the apps,
Claude Code in the cloud, and other computers. The token and cost numbers below count only Claude Code on this Mac.</div></section>
<section class="stats">
<div class="card stat"><div class="v" id="s-req">0</div><div class="k">Requests</div></div>
<div class="card stat"><div class="v" id="s-in">0</div><div class="k">Input tokens</div></div>
<div class="card stat"><div class="v" id="s-out">0</div><div class="k">Output tokens</div></div>
<div class="card stat"><div class="v" id="s-cache">0</div><div class="k">Cache read / write</div></div>
<div class="card stat"><div class="v" id="s-cost">$0.00</div><div class="k">Est. cost (API prices)</div></div>
</section>
<section id="est" class="card est" hidden><h2>Estimator <label style="font-weight:400">Based on
<select id="est-basis"><option value="0">last 7 days</option><option value="1">last 30 days</option></select></label></h2>
<div class="estmsg" id="est-msg" hidden></div><div class="tiles" id="est-tiles"></div><canvas id="est-chart" height="110"></canvas>
<div class="note" id="est-note"></div></section>
<section class="charts">
<div class="card chart"><h2>Tokens by model</h2><div class="pie"><canvas id="c-model" width="400" height="400"></canvas><ul class="legend" id="l-model"></ul></div></div>
<div class="card chart"><h2>Tokens by type</h2><div class="pie"><canvas id="c-type" width="400" height="400"></canvas><ul class="legend" id="l-type"></ul></div></div>
<div class="card chart"><h2>Est. cost by model</h2><div class="pie"><canvas id="c-cost" width="400" height="400"></canvas><ul class="legend" id="l-cost"></ul></div></div>
</section>
<section class="card tbl"><h2>Latest events</h2><table><thead><tr><th>Date &amp; time</th><th>Model</th><th>Input</th>
<th>Output</th><th>Cache write</th><th>Cache read</th><th>Cost</th></tr></thead><tbody id="recent"></tbody></table></section>
</main><script>
const COLORS=["#d97757","#6a9bcc","#788c5d","#c9a227","#9b6bb3","#4fa3a5","#c45a7a","#8a7f72"];
const when=t=>{const d=new Date(t),o={month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit"};
  if(d.getFullYear()!==new Date().getFullYear())o.year="numeric";return d.toLocaleString(undefined,o);};
const fmt=n=>(n||0).toLocaleString(), usd=n=>"$"+(n||0).toFixed((n||0)<1?4:2);
const short=m=>(m||"unknown").replace(/^anthropic\./,"");
function pie(canvasId,legendId,items,valFmt){
  const c=document.getElementById(canvasId),ctx=c.getContext("2d"),W=c.width,R=W/2-6;
  ctx.clearRect(0,0,W,W);const total=items.reduce((a,i)=>a+i.v,0);
  const ul=document.getElementById(legendId);ul.innerHTML="";
  if(!total){ctx.fillStyle=getComputedStyle(document.body).getPropertyValue("--line");
    ctx.beginPath();ctx.arc(W/2,W/2,R,0,7);ctx.fill();ul.innerHTML='<li class="empty">No data yet</li>';return;}
  let a=-Math.PI/2;items.forEach((it,i)=>{const s=it.v/total*2*Math.PI;ctx.beginPath();ctx.moveTo(W/2,W/2);
    ctx.arc(W/2,W/2,R,a,a+s);ctx.closePath();ctx.fillStyle=COLORS[i%COLORS.length];ctx.fill();
    ctx.strokeStyle=getComputedStyle(document.body).getPropertyValue("--card");ctx.lineWidth=3;ctx.stroke();a+=s;
    const li=document.createElement("li");li.innerHTML=`<span class="sw" style="background:${COLORS[i%COLORS.length]}"></span>`+
      `<span></span><span class="n">${valFmt(it.v)} · ${(it.v/total*100).toFixed(1)}%</span>`;
    li.children[1].textContent=it.label;ul.appendChild(li);});
  ctx.globalCompositeOperation="destination-out";ctx.beginPath();ctx.arc(W/2,W/2,R*0.55,0,7);ctx.fill();
  ctx.globalCompositeOperation="source-over";}
function render(d){
  const t=d.totals;
  document.getElementById("s-req").textContent=fmt(t.requests);
  document.getElementById("s-in").textContent=fmt(t.input_tokens);
  document.getElementById("s-out").textContent=fmt(t.output_tokens);
  document.getElementById("s-cache").textContent=fmt(t.cache_read_input_tokens)+" / "+fmt(t.cache_creation_input_tokens);
  document.getElementById("s-cost").textContent=usd(t.cost_usd);
  const tok=m=>m.input_tokens+m.output_tokens+m.cache_creation_input_tokens+m.cache_read_input_tokens;
  pie("c-model","l-model",d.by_model.map(m=>({label:short(m.model),v:tok(m)})),fmt);
  pie("c-type","l-type",[{label:"Input",v:t.input_tokens},{label:"Output",v:t.output_tokens},
    {label:"Cache write",v:t.cache_creation_input_tokens},{label:"Cache read",v:t.cache_read_input_tokens}],fmt);
  pie("c-cost","l-cost",d.by_model.map(m=>({label:short(m.model),v:m.cost_usd||0})),usd);
  const tb=document.getElementById("recent");tb.innerHTML="";
  estimate();
  if(!d.recent.length){tb.innerHTML='<tr><td colspan="7" class="empty">Waiting for usage events…</td></tr>';}
  d.recent.forEach(r=>{const tr=document.createElement("tr");
    [when(r.received_at),short(r.model),fmt(r.input_tokens),fmt(r.output_tokens),
     fmt(r.cache_creation_input_tokens),fmt(r.cache_read_input_tokens),usd(r.cost_usd)]
     .forEach((v,i)=>{const td=document.createElement("td");td.textContent=v;if(!i)td.style.whiteSpace="nowrap";tr.appendChild(td);});tb.appendChild(tr);});}
let es,lastSeen=0,retryTimer=null,fails=0,wasDown=false,pending=null;
// Live connection with automatic reconnect: on any drop, try again after
// 1, 2, 4 ... up to 30 s (with jitter), and reload every panel once it's back.
function status(live,text){const dot=document.getElementById("dot");dot.classList.toggle("live",live);
  const c=document.getElementById("conn");c.textContent=text||"";c.hidden=!text;}
function connect(){
  clearTimeout(retryTimer);retryTimer=null;if(es)es.close();const h=document.getElementById("range").value;
  const q=h?"?since="+encodeURIComponent(new Date(Date.now()-h*3600e3).toISOString().slice(0,19)):"";
  const me=es=new EventSource("/events"+q);lastSeen=Date.now();
  const alive=()=>{if(me!==es)return;lastSeen=Date.now();
    if(fails||wasDown){fails=0;if(wasDown){wasDown=false;resync();}}status(true,"");};
  me.onopen=alive;
  me.onerror=()=>{if(me!==es)return;me.close();scheduleReconnect();};
  me.addEventListener("ping",alive);
  me.onmessage=e=>{alive();const d=JSON.parse(e.data);
    // Don't draw while the window is hidden; draw the latest once it's shown.
    if(document.hidden){pending=d;}else{pending=null;render(d);}};}
function scheduleReconnect(){if(retryTimer)return;wasDown=true;
  const wait=Math.min(30e3,1e3*2**Math.min(fails,5))*(0.8+Math.random()*0.4);fails++;
  let left=Math.ceil(wait/1e3);status(false,`Reconnecting in ${left}s…`);
  const tick=setInterval(()=>{left--;if(left>0&&retryTimer)status(false,`Reconnecting in ${left}s…`);else clearInterval(tick);},1e3);
  retryTimer=setTimeout(()=>{retryTimer=null;status(false,"Reconnecting…");connect();},wait);}
function resync(){limits(false);estAt=0;hook(false);}
// After the Mac sleeps, the live connection can be left half-dead with no error.
// The server pings every 15 s: if nothing arrives for 40 s, or the clock jumped
// (the machine was asleep), reconnect at once and reload everything.
let lastTick=Date.now();
function wake(){fails=0;wasDown=true;connect();}
setInterval(()=>{const now=Date.now(),slept=now-lastTick>30e3;lastTick=now;
  if(slept||(!retryTimer&&now-lastSeen>40e3))wake();},5e3);
document.addEventListener("visibilitychange",()=>{if(document.hidden)return;
  if(pending){const d=pending;pending=null;render(d);}
  if(Date.now()-lastSeen>20e3)wake();});
window.addEventListener("focus",()=>{if(Date.now()-lastSeen>20e3)wake();});
window.addEventListener("online",wake);
async function hook(post){
  try{const r=await fetch("/api/hook",post?{method:"POST",headers:{"X-Usage-Monitor":"1"}}:{});
  const s=(await r.json()).status;const bar=document.getElementById("hookbar");
  if(s==="connected"){bar.hidden=true;if(post)alertOk();return;}
  bar.hidden=false;document.getElementById("hooktext").textContent=s==="other"
   ?"Claude Code is set up with an older copy of the hook. Update it to use this app."
   :"Claude Code isn't sending usage here yet.";
  document.getElementById("hookbtn").textContent=s==="other"?"Update hook":"Connect Claude Code";}catch(e){}}
function alertOk(){const b=document.getElementById("hookbar");b.hidden=false;
  document.getElementById("hookbtn").hidden=true;
  document.getElementById("hooktext").textContent="Connected. New Claude Code sessions will report usage here.";
  setTimeout(()=>{b.hidden=true},6000);}
document.getElementById("hookbtn").onclick=()=>hook(true);hook(false);
document.getElementById("refresh").onclick=async()=>{
  const b=document.getElementById("refresh");b.disabled=true;b.textContent="Refreshing…";let msg="↻ Refresh";
  try{const r=await fetch("/api/refresh",{method:"POST",headers:{"X-Usage-Monitor":"1"}});const j=await r.json();
    if(r.ok){msg=j.imported?`↻ Refreshed (+${j.imported})`:"↻ Up to date";}else{msg="↻ Refresh failed";}}catch(e){msg="↻ Refresh failed";}
  connect();hook(false);limits(true);b.textContent=msg;setTimeout(()=>{b.textContent="↻ Refresh";b.disabled=false;},2500);};
function resetText(t){if(!t)return"";const d=new Date(t),m=Math.round((d-Date.now())/60000);
  const at=d.toLocaleString(undefined,{weekday:"short",hour:"numeric",minute:"2-digit"});
  if(m<=0)return"Resets now";if(m<60)return`Resets in ${m} min (${at})`;
  if(m<1440)return`Resets in ${Math.floor(m/60)} hr ${m%60} min (${at})`;return`Resets ${at}`;}
const WINDOW_H={five_hour:5};
function pace(l){if(!l.resets_at||l.percent<=0)return"";const win=(WINDOW_H[l.key]||(l.key.startsWith("seven_day")?168:0))*3600e3;
  if(!win)return"";const left=new Date(l.resets_at)-Date.now(),el=win-left;if(left<=0||el<win*0.05)return"";
  const rate=l.percent/el,proj=l.percent+rate*left;if(l.percent>=100)return"Limit reached";
  if(proj<100)return`On pace for about ${Math.round(proj)}% by reset`;
  const hit=new Date(Date.now()+(100-l.percent)/rate);
  return"At this pace you'll hit it around "+hit.toLocaleString(undefined,{weekday:"short",hour:"numeric",minute:"2-digit"});}
let EST=null,estAt=0;
const big=n=>n>=1e6?(n/1e6).toFixed(n>=1e7?0:1)+"M":n>=1e3?(n/1e3).toFixed(n>=1e4?0:1)+"k":String(Math.round(n));
const money=n=>"$"+(n>=100?Math.round(n).toLocaleString():n.toFixed(2));
async function estimate(){if(Date.now()-estAt<10e3)return;estAt=Date.now();
  try{EST=await (await fetch("/api/estimate")).json();drawEst();}catch(e){}}
function drawEst(){const d=EST;if(!d)return;const box=document.getElementById("est");box.hidden=false;
  const b=d.bases[+document.getElementById("est-basis").value],tiles=document.getElementById("est-tiles");tiles.innerHTML="";
  const msg=document.getElementById("est-msg"),hd=d.history_days;
  msg.hidden=!(b.enough_history&&hd<7);
  msg.textContent=`Your log only goes back ${hd.toFixed(1)} days, so the 7-day and 30-day bases use the same data and show the same numbers. They'll start to differ once you have more than a week of history.`;
  if(b.enough_history&&hd>=7&&hd<30&&b.window_days===30){msg.hidden=false;
    msg.textContent=`Your log only goes back ${hd.toFixed(1)} days, so the 30-day basis uses those ${Math.floor(hd)} days.`;}
  const pace=b.window_days===7?"at your last-7-days pace":"at your last-30-days pace";
  const tile=(k,v,s)=>{const t=document.createElement("div");t.className="tile";
    t.innerHTML='<div class="v"></div><div class="k"></div><div class="s"></div>';
    t.children[0].textContent=v;t.children[1].textContent=k;t.children[2].textContent=s||"";tiles.append(t);};
  if(!b.enough_history){tiles.innerHTML='<div class="limerr">Not enough history yet. Estimates start after a day of usage.</div>';}
  else{const sub=x=>`${big(x.output_tokens)} output · ${big(x.requests)} requests`;
    tile("Per day, "+pace.replace("at your ","").replace(" pace"," average"),money(b.per_day.cost_usd),sub(b.per_day));
    tile("Next 7 days",money(b.next_7_days.cost_usd),sub(b.next_7_days));
    tile("Next 30 days",money(b.next_30_days.cost_usd),sub(b.next_30_days));
    tile(`All of ${d.month.label}`,money(b.this_month.cost_usd),`${money(d.month.to_date.cost_usd)} so far`);}
  const c=document.getElementById("est-chart"),dpr=window.devicePixelRatio||1;
  c.width=Math.round(c.clientWidth*dpr);c.height=Math.round(110*dpr);const x=c.getContext("2d");x.scale(dpr,dpr);
  const W=c.clientWidth,H=110;x.clearRect(0,0,W,H);
  const vals=d.daily.map(v=>v.cost_usd),avg=b.enough_history?b.per_day.cost_usd:0,mx=Math.max(avg,...vals)||1;
  const bw=W/vals.length,muted=getComputedStyle(document.body).getPropertyValue("--muted")||"#888";
  const winStart=vals.length-b.window_days;
  vals.forEach((v,i)=>{const h=(H-22)*v/mx;x.fillStyle=i>=winStart?COLORS[1]:"rgba(127,127,127,.35)";
    x.fillRect(i*bw+1,H-16-h,Math.max(1,bw-2),Math.max(h,v>0?2:0));});
  if(avg){const y=H-16-(H-22)*avg/mx;x.strokeStyle=COLORS[0];x.lineWidth=1.5;x.setLineDash([5,4]);
    x.beginPath();x.moveTo(0,y);x.lineTo(W,y);x.stroke();x.setLineDash([]);}
  x.fillStyle=muted;x.font="11px -apple-system,sans-serif";x.textAlign="left";
  x.textBaseline="bottom";x.fillText(new Date(d.daily[0].date+"T12:00").toLocaleDateString(undefined,{month:"short",day:"numeric"}),0,H);
  x.textAlign="right";x.fillText("Today",W,H);
  document.getElementById("est-note").textContent=(b.enough_history?`Estimated API cost per day, last 30 days. Dashed line: average per day over the ${b.label.toLowerCase()}`
    +". ":"")
    +"Estimates assume you keep the same pace and use API list prices.";}
document.getElementById("est-basis").onchange=drawEst;window.addEventListener("resize",drawEst);
let LIMHIST=null;
function drawHist(){const wrap=document.getElementById("lim-hist"),h=LIMHIST;
  const series=[["seven_day","#6a9bcc"],["five_hour","#d97757"]].filter(([k])=>h&&h[k]&&h[k].length>1);
  wrap.hidden=!series.length;if(!series.length)return;
  const c=document.getElementById("lim-chart"),dpr=window.devicePixelRatio||1;c.width=Math.round(c.clientWidth*dpr);c.height=Math.round(120*dpr);
  const x=c.getContext("2d");x.scale(dpr,dpr);const W=c.clientWidth,H=120,top=6,bot=16,t1=Date.now(),t0=t1-7*864e5;
  const X=t=>(t-t0)/(t1-t0)*W,Y=p=>top+(H-top-bot)*(1-Math.min(p,100)/100);
  const muted=getComputedStyle(document.body).getPropertyValue("--muted")||"#888";
  x.strokeStyle="rgba(127,127,127,.25)";x.lineWidth=1;[0,50,100].forEach(p=>{x.beginPath();x.moveTo(0,Y(p));x.lineTo(W,Y(p));x.stroke();});
  series.forEach(([k,col])=>{x.strokeStyle=col;x.lineWidth=1.8;x.beginPath();
    h[k].forEach(([t,p],i)=>{const px=X(new Date(t)),py=Y(p);i?x.lineTo(px,py):x.moveTo(px,py);});x.stroke();});
  x.fillStyle=muted;x.font="11px -apple-system,sans-serif";x.textBaseline="bottom";x.textAlign="left";
  x.fillText(new Date(t0).toLocaleDateString(undefined,{month:"short",day:"numeric"}),0,H);x.textAlign="right";x.fillText("Now",W,H);
  x.textBaseline="top";x.fillText("100%",W,Y(100)+1);}
window.addEventListener("resize",drawHist);
async function limits(force){
  try{const r=await fetch("/api/limits"+(force?"?force=1":""));const d=await r.json();
  const box=document.getElementById("limits"),bars=document.getElementById("lim-bars"),err=document.getElementById("lim-err");
  if(d.source==="off"){box.hidden=true;return;}box.hidden=false;bars.innerHTML="";
  document.getElementById("lim-src").textContent=d.source==="manual"?"your budgets from .env":"account-wide, from your Claude account";
  document.getElementById("lim-note").hidden=d.source!=="claude"||!d.limits.length;LIMHIST=d.history||null;drawHist();
  d.limits.forEach(l=>{const p=Math.max(0,l.percent),div=document.createElement("div");div.className="lim";
    const top=document.createElement("div");top.className="top";const a=document.createElement("span");a.textContent=l.label;
    const b=document.createElement("span");b.className="pct";b.textContent=Math.round(p)+"% used";top.append(a,b);
    const tr=document.createElement("div");tr.className="track";const f=document.createElement("div");
    f.className="fill"+(p>=90?" hot":p>=70?" warn":"");f.style.width=Math.min(100,p)+"%";tr.append(f);
    const sub=document.createElement("div");sub.className="sub";sub.textContent=[l.detail,resetText(l.resets_at),pace(l)].filter(Boolean).join(" · ");
    div.append(top,tr,sub);bars.append(div);});
  err.hidden=!d.error;err.textContent=(d.error||"")+(d.stale_since?" Showing the reading from "+new Date(d.stale_since).toLocaleTimeString(undefined,{hour:"numeric",minute:"2-digit"})+".":"");
  if(!d.limits.length&&!d.error){err.hidden=false;err.textContent="No limits to show.";}}catch(e){}}
limits(false);setInterval(()=>limits(false),60e3);
document.getElementById("range").onchange=()=>{const v=document.getElementById("range").value;
  if(v==="168"||v===""){document.getElementById("est-basis").value=v==="168"?"0":"1";drawEst();}connect();};connect();
setInterval(()=>{if(!retryTimer)connect();},5*60e3); // refresh the time window now and then
</script></body></html>
"""
DASHBOARD_BYTES = DASHBOARD_HTML.encode()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def post(url, payload):
    import claude_code_hook
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with claude_code_hook._opener(url).open(req, timeout=5) as r:
        return r.read().decode()


def catch_up_later(url, delay=1.0):
    """Import Claude Code usage that arrived while the monitor was closed
    (the hook couldn't reach it then). Runs in the background."""
    def run():
        time.sleep(delay)
        try:
            import claude_code_hook
            n = claude_code_hook.backfill(url=url)
            if n:
                print(f"Imported {n} usage records from Claude Code transcripts")
        except Exception as ex:
            print("Catch-up skipped:", ex)
    threading.Thread(target=run, daemon=True, name="catch-up").start()


def make_server(host, port, db, hook_command=None):
    Handler.store = Store(db)
    Handler.hook_command = hook_command or default_hook_command()
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    limits.start_polling(Handler.store)
    return httpd


def main(argv=None):
    ap = argparse.ArgumentParser(description="Local real-time Claude usage monitor")
    ap.add_argument("--host", default=os.environ.get("USAGE_MONITOR_HOST", DEFAULT_HOST))
    ap.add_argument("--port", type=int, default=int(os.environ.get("USAGE_MONITOR_PORT", DEFAULT_PORT)))
    ap.add_argument("--db", default=os.environ.get("USAGE_MONITOR_DB", DEFAULT_DB))
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("send", help="post one usage event to a running monitor")
    s.add_argument("--model", required=True)
    s.add_argument("--input", type=int, default=0)
    s.add_argument("--output", type=int, default=0)
    s.add_argument("--cache-write", type=int, default=0)
    s.add_argument("--cache-read", type=int, default=0)
    s.add_argument("--source", default="manual")
    sub.add_parser("demo", help="post some sample events to a running monitor")
    args = ap.parse_args(argv)
    url = f"http://{args.host}:{args.port}/usage"

    if args.cmd == "send":
        print(post(url, {"model": args.model, "source": args.source, "usage": {
            "input_tokens": args.input, "output_tokens": args.output,
            "cache_creation_input_tokens": args.cache_write,
            "cache_read_input_tokens": args.cache_read}}))
        return
    if args.cmd == "demo":
        import random
        models = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
        for _ in range(12):
            print(post(url, {"model": random.choice(models), "source": "demo", "usage": {
                "input_tokens": random.randint(200, 6000), "output_tokens": random.randint(50, 2500),
                "cache_creation_input_tokens": random.choice([0, 0, 3000]),
                "cache_read_input_tokens": random.choice([0, 8000, 20000])}}))
            time.sleep(0.4)
        return

    httpd = make_server(args.host, args.port, args.db)
    print(f"Claude Usage Monitor running at http://{args.host}:{args.port}")
    print(f"  POST usage to  http://{args.host}:{args.port}/usage")
    print(f"  SQLite log at  {args.db}")
    print("  Ctrl+C to stop")
    catch_up_later(url)   # anything Claude Code logged while we were closed
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
