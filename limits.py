"""
Plan limits for the dashboard: how much of the Claude subscription's usage
windows (the 5-hour session and the weekly limits) are used, the same numbers
Claude Code shows under /usage.

Source, in order:
  1. Claude's own usage endpoint, called with the OAuth sign-in Claude Code
     already stored on this machine (macOS Keychain item "Claude Code-credentials",
     or ~/.claude/.credentials.json). Only that token and this request go to
     api.anthropic.com; nothing from the local log is sent.
  2. Manual budgets from .env (USAGE_MONITOR_LIMIT_5H / USAGE_MONITOR_LIMIT_WEEK,
     in estimated API dollars), measured against the local log.

These numbers are account-wide: they include usage from claude.ai chats, the
desktop and mobile apps, and Claude Code sessions in the cloud or on other
machines, not only Claude Code on this Mac. Each successful check is saved in
the limit_snapshots table, so the dashboard can chart account-wide usage over
time. While the server runs it checks every USAGE_MONITOR_LIMITS_TTL seconds
in the background, even with the window closed.

Set USAGE_MONITOR_LIMITS=manual to never call the endpoint, or off to hide the
limits panel.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
LABELS = {
    "five_hour": "Current session (5 hours)",
    "seven_day": "This week, all models",
    "seven_day_opus": "This week, Opus",
    "seven_day_sonnet": "This week, Sonnet",
    "seven_day_oauth_apps": "This week, apps",
}
_cache = {"at": 0.0, "data": None, "good": None}
# After a network failure (offline, Wi-Fi still waking up) try again after a
# minute instead of waiting the full TTL, so the panel reconnects by itself.
RETRY_AFTER_ERROR = 60
# Reading the Keychain starts a subprocess; keep the token in memory for a
# while and drop it as soon as Claude says it's no longer valid.
TOKEN_TTL = 600
_token = {"value": None, "at": 0.0}
# Never call Claude more often than this, whatever asks (page loads, Refresh,
# waking from sleep). After an HTTP 429 we wait as long as Retry-After says,
# or back off exponentially (2, 4, 8 ... up to 30 minutes) when it doesn't.
MIN_INTERVAL = 60
_backoff = {"until": 0.0, "step": 0}
_lock = threading.Lock()


def _mode():
    return (os.environ.get("USAGE_MONITOR_LIMITS") or "auto").strip().lower()


def _ttl():
    try:
        return max(MIN_INTERVAL, int(os.environ.get("USAGE_MONITOR_LIMITS_TTL") or 300))
    except ValueError:
        return 300


def _token_from(blob):
    try:
        d = json.loads(blob)
    except (TypeError, ValueError):
        return None
    o = d.get("claudeAiOauth") if isinstance(d, dict) else None
    return (o or {}).get("accessToken") or None


def oauth_token():
    """Claude Code's stored sign-in token, or None. Never logged. Cached in
    memory for TOKEN_TTL seconds."""
    now = time.time()
    if _token["value"] and now - _token["at"] < TOKEN_TTL:
        return _token["value"]
    tok = _read_token()
    _token.update(value=tok, at=now)
    return tok


def _forget_token():
    _token.update(value=None, at=0.0)


def _read_token():
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True, text=True, timeout=20)
            if out.returncode == 0:
                tok = _token_from(out.stdout.strip())
                if tok:
                    return tok
        except Exception:
            pass
    path = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                        ".credentials.json")
    try:
        with open(path) as f:
            return _token_from(f.read())
    except OSError:
        return None


def parse(data):
    """Turn the endpoint's JSON into a list of bars. Any window that has a
    utilization number is shown, so new windows appear without a code change."""
    bars = []
    if not isinstance(data, dict):
        return bars
    for key, v in data.items():
        if not isinstance(v, dict) or v.get("utilization") is None:
            continue
        try:
            pct = float(v["utilization"])
        except (TypeError, ValueError):
            continue
        bars.append({"key": key, "label": LABELS.get(key) or key.replace("_", " ").capitalize(),
                     "percent": round(pct, 1), "resets_at": v.get("resets_at")})
    order = list(LABELS)
    bars.sort(key=lambda b: order.index(b["key"]) if b["key"] in order else len(order))
    return bars


def _from_claude():
    tok = oauth_token()
    if not tok:
        return {"source": "claude", "limits": [],
                "error": "Couldn't find a Claude Code sign-in on this Mac. Sign in to Claude Code, then refresh."}
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": "Bearer " + tok,
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": "claude-usage-monitor",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _note_429(e.headers.get("Retry-After"))
            return {"source": "claude", "limits": [], "rate_limited": True,
                    "error": "Claude asked the monitor to check less often (HTTP 429). " + _wait_text()}
        if e.code in (401, 403):
            _forget_token()   # Claude Code may have renewed it; re-read next time
            return {"source": "claude", "limits": [], "retry_soon": True,
                    "error": "Your Claude Code sign-in has expired. Run Claude Code once to renew it."}
        return {"source": "claude", "limits": [], "retry_soon": e.code >= 500,
                "error": f"Claude's usage service returned HTTP {e.code}."}
    except Exception as e:
        return {"source": "claude", "limits": [], "retry_soon": True,
                "error": f"Couldn't reach Claude's usage service ({e.__class__.__name__}). Retrying shortly."}
    _backoff.update(until=0.0, step=0)
    bars = parse(data)
    return {"source": "claude", "limits": bars,
            "error": None if bars else "Claude didn't report any usage limits for this account."}


def _note_429(retry_after):
    """Remember not to call again until Claude says it's OK."""
    wait = None
    try:
        wait = int(float(retry_after))
    except (TypeError, ValueError):
        if retry_after:
            try:
                from email.utils import parsedate_to_datetime
                wait = int(parsedate_to_datetime(retry_after).timestamp() - time.time())
            except Exception:
                wait = None
    _backoff["step"] = min(_backoff["step"] + 1, 5)
    if wait is None or wait <= 0:
        wait = min(120 * 2 ** (_backoff["step"] - 1), 1800)
    _backoff["until"] = time.time() + max(wait, MIN_INTERVAL)


def _wait_text():
    left = max(0, int(_backoff["until"] - time.time()))
    return f"Next check in about {max(1, round(left / 60))} min." if left else ""


def _budget(name):
    try:
        v = float(os.environ.get(name) or 0)
        return v if v > 0 else None
    except ValueError:
        return None


def _from_manual(store):
    bars = []
    for key, label, hours, env in (("five_hour", "Last 5 hours vs budget", 5, "USAGE_MONITOR_LIMIT_5H"),
                                   ("seven_day", "Last 7 days vs budget", 168, "USAGE_MONITOR_LIMIT_WEEK")):
        budget = _budget(env)
        if budget is None:
            continue
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
        spent = store.summary(since)["totals"]["cost_usd"] or 0
        bars.append({"key": key, "label": label, "percent": round(100 * spent / budget, 1),
                     "resets_at": None, "detail": f"${spent:.2f} of ${budget:.2f} (est. API prices)"})
    return bars


def get(store, force=False):
    """Limits for the dashboard, cached for USAGE_MONITOR_LIMITS_TTL seconds."""
    mode = _mode()
    if mode == "off":
        return {"source": "off", "limits": [], "error": None}
    with _lock:
        now = time.time()
        age = now - _cache["at"]
        data = _cache["data"]
        fresh = data and age < (RETRY_AFTER_ERROR if data.get("retry_soon") else _ttl())
        # "force" (Refresh, waking up) may skip the normal wait, but never the
        # one-minute floor or a back-off Claude asked for.
        blocked = (_cache["data"] and age < MIN_INTERVAL) or now < _backoff["until"]
        if (fresh and not force) or (blocked and _cache["data"]):
            out = dict(_cache["data"])
            if now < _backoff["until"] and out.get("rate_limited"):
                out["error"] = "Claude asked the monitor to check less often (HTTP 429). " + _wait_text()
        else:
            out = _from_claude() if mode != "manual" else {"source": "manual", "limits": [], "error": None}
            _cache.update(at=now, data=out)
            if out["limits"]:
                _cache["good"] = (now, out)
                record(store, out["limits"])
            out = dict(out)
        # While Claude is refusing or out of reach, keep showing the last good reading.
        if not out["limits"] and _cache["good"] and (out.get("rate_limited") or out.get("retry_soon")):
            good_at, good = _cache["good"]
            out = dict(good, error=out["error"], stale_since=time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(good_at)))
    if not out["limits"]:
        manual = _from_manual(store)
        if manual:
            out = {"source": "manual", "limits": manual,
                   "error": out.get("error") if mode != "manual" else None}
    out["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_cache["at"] or time.time()))
    if out["source"] == "claude":
        out["history"] = history(store)
    return out


SNAP_SCHEMA = """CREATE TABLE IF NOT EXISTS limit_snapshots (
    at TEXT NOT NULL, key TEXT NOT NULL, percent REAL NOT NULL, resets_at TEXT);
CREATE INDEX IF NOT EXISTS idx_limit_snapshots_at ON limit_snapshots(at);"""


def _ensure_schema(store):
    """Create the snapshots table once per store, not on every call
    (executescript also forces a commit)."""
    if not getattr(store, "_snapshots_ready", False):
        store.conn.executescript(SNAP_SCHEMA)
        store._snapshots_ready = True


_history = {"key": None, "data": None}


def record(store, bars):
    """Save one reading of each window (account-wide usage over time)."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with store.lock:
        _ensure_schema(store)
        with store.conn:
            store.conn.executemany(
                "INSERT INTO limit_snapshots (at, key, percent, resets_at) VALUES (?,?,?,?)",
                [(at, b["key"], b["percent"], b.get("resets_at")) for b in bars])
    _history["key"] = None


def history(store, days=7):
    """Readings from the last `days`, at most one per window per 10 minutes.
    Recomputed only after a new reading or when the minute changes."""
    cache_key = (id(store), days, int(time.time() // 60))
    if _history["key"] == cache_key:
        return _history["data"]
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    with store.lock:
        _ensure_schema(store)
        rows = store.conn.execute(
            "SELECT at, key, percent FROM limit_snapshots WHERE at >= ? ORDER BY at", (since,)).fetchall()
    out, last = {}, {}
    for at, key, pct in rows:
        bucket = at[:15]  # "YYYY-MM-DDTHH:M", i.e. one 10-minute bucket
        if last.get(key) == bucket:
            out[key][-1] = [at, pct]
            continue
        last[key] = bucket
        out.setdefault(key, []).append([at, pct])
    _history.update(key=cache_key, data=out)
    return out


def start_polling(store):
    """Check limits in the background so account-wide history keeps building
    while the window is closed. Only in auto mode."""
    if _mode() != "auto":
        return

    def loop():
        while True:
            try:
                get(store, force=True)
            except Exception:
                pass
            wait = RETRY_AFTER_ERROR if (_cache["data"] or {}).get("retry_soon") else _ttl()
            _sleep_aware(max(wait, _backoff["until"] - time.time()))
    threading.Thread(target=loop, daemon=True, name="limits-poll").start()


def _sleep_aware(seconds, step=15):
    """Sleep in short steps and return early if the wall clock jumps (the Mac
    was asleep), so the first check after waking isn't minutes late."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        before = time.time()
        time.sleep(min(step, left))
        if time.time() - before > min(step, left) + 30:
            return
