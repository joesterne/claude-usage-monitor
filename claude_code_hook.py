#!/usr/bin/env python3
"""
Claude Code hook -> Claude Usage Monitor.

Claude Code runs this script on hook events (see README). It receives the hook
JSON on stdin, which includes `transcript_path`. The script reads any new lines
in that transcript, pulls out the `usage` block from each assistant message
(input_tokens, output_tokens, cache_creation_input_tokens,
cache_read_input_tokens) plus the model and message id, and POSTs them to the
local monitor.

It remembers how far it has read in each transcript (in
~/.claude-usage-monitor/offsets.json), so every run only sends what is new.
If the monitor is restarting it retries for under a second; if it's closed,
the unsent lines simply go with the next run after it comes back.
It never blocks Claude Code: on any error it exits 0 quietly.

Settings (.env or environment):
  USAGE_MONITOR_URL     default http://127.0.0.1:8765/usage
  CLAUDE_PROJECTS_DIR   default ~/.claude/projects (used by backfill)
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import env  # noqa: F401  (loads .env settings into os.environ)

URL = os.environ.get("USAGE_MONITOR_URL") or "http://{}:{}/usage".format(
    os.environ.get("USAGE_MONITOR_HOST", "127.0.0.1"), os.environ.get("USAGE_MONITOR_PORT", "8765"))
STATE_DIR = os.path.join(os.path.expanduser("~"), ".claude-usage-monitor")
STATE_FILE = os.path.join(STATE_DIR, "offsets.json")
META = "__monitor__"   # bookkeeping kept in the offsets file, not a transcript path


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def read_new_events(path, offset, session_id, size=None):
    events = []
    size = os.path.getsize(path) if size is None else size
    if offset > size:          # transcript was rewritten; start over
        offset = 0
    if offset == size:         # nothing new: don't even open the file
        return events, offset
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):   # partial line still being written
                break
            offset += len(raw)
            # Most lines are tool output and user turns. Skip anything that
            # can't hold a usage block before paying for a JSON parse.
            if b'"usage"' not in raw or b'"assistant"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            msg = entry.get("message") if isinstance(entry, dict) else None
            if not isinstance(msg, dict) or entry.get("type") != "assistant":
                continue
            usage = msg.get("usage")
            model = msg.get("model")
            if not isinstance(usage, dict) or not model or model == "<synthetic>":
                continue
            events.append({
                "source": "claude-code",
                "model": model,
                "message_id": msg.get("id"),
                "session_id": entry.get("sessionId") or session_id,
                "timestamp": entry.get("timestamp"),
                "usage": {k: usage.get(k, 0) for k in (
                    "input_tokens", "output_tokens",
                    "cache_creation_input_tokens", "cache_read_input_tokens")},
            })
    return events, offset


BATCH = 500
# Retry pauses when the monitor can't be reached (it may be restarting).
# Kept short so Claude Code never waits long on this hook.
RETRY_DELAYS = (0.2, 0.5)
# After a failed send, skip the retries for this long: the monitor is probably
# closed, and the unsent lines are picked up by the next successful run.
DOWN_GRACE = 60


_local_opener = None


def _opener(url):
    """Talk to a monitor on this machine directly, never through an HTTP
    proxy set in the environment (which can't reach 127.0.0.1). Only plain
    HTTP handlers are built: setting up HTTPS costs more than the request."""
    global _local_opener
    host = urllib.parse.urlsplit(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener()
    if _local_opener is None:
        _local_opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.HTTPHandler(), urllib.request.HTTPDefaultErrorHandler(),
                        urllib.request.HTTPErrorProcessor(), urllib.request.UnknownHandler()):
            _local_opener.add_handler(handler)
    return _local_opener


def _send_once(opener, url, chunk):
    req = urllib.request.Request(url, data=json.dumps(chunk).encode(),
                                 headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=10) as r:
        r.read()


def _transient(ex):
    if isinstance(ex, urllib.error.HTTPError):
        return ex.code >= 500          # 4xx won't get better by retrying
    return isinstance(ex, (urllib.error.URLError, ConnectionError, TimeoutError, OSError))


def post(batch, url=None, retries=RETRY_DELAYS):
    """Send events in chunks of BATCH. Retries briefly if the monitor is
    restarting. If it still can't be reached this raises, offsets aren't
    saved, and the same lines are sent next time."""
    url = url or URL
    opener = _opener(url)
    for i in range(0, len(batch), BATCH):
        chunk = batch[i:i + BATCH]
        for attempt in range(len(retries) + 1):
            try:
                _send_once(opener, url, chunk)
                break
            except Exception as ex:
                if attempt >= len(retries) or not _transient(ex):
                    raise
                time.sleep(retries[attempt])


def sync(paths, session_id=None, url=None):
    """Send unseen usage from the given transcripts. Returns events sent.

    Events from several transcripts go in shared batches, and the offsets file
    is written once per batch, not once per transcript."""
    state = load_state()
    meta = state.pop(META, {})
    down_at = meta.get("down_at", 0)
    retries = () if time.time() - down_at < DOWN_GRACE else RETRY_DELAYS
    total, pending, offsets, dirty = 0, [], {}, False

    def flush():
        nonlocal total, pending, offsets, dirty
        if pending:
            post(pending, url, retries)
            total += len(pending)
        state.update(offsets)
        dirty = dirty or bool(offsets)
        pending, offsets = [], {}

    try:
        for p in paths:
            if not p:
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            old = state.get(p, 0)
            if old == size:
                continue
            evs, new_off = read_new_events(p, old, session_id, size)
            pending += evs
            offsets[p] = new_off
            if len(pending) >= BATCH:
                flush()
        flush()
        if "down_at" in meta:
            meta.pop("down_at")
            dirty = True
    except Exception:
        meta["down_at"] = time.time()
        dirty = True
        raise
    finally:
        if dirty:
            if meta:
                state[META] = meta
            else:
                state.pop(META, None)
            save_state(state)
    return total


def backfill(url=None, projects_dir=None):
    """Catch up on every Claude Code transcript on this machine, e.g. sessions
    that ran while the monitor was closed. Safe to repeat: offsets skip what was
    already sent and the server de-duplicates by message id."""
    root = os.path.expanduser(projects_dir or os.environ.get("CLAUDE_PROJECTS_DIR")
                              or os.path.join("~", ".claude", "projects"))
    paths = []
    for dirpath, _, files in os.walk(root):
        paths += [os.path.join(dirpath, f) for f in files if f.endswith(".jsonl")]
    return sync(sorted(paths), url=url)


def main(stdin=None):
    try:
        hook = json.load(stdin or sys.stdin)
    except Exception:
        return
    sync([hook.get("transcript_path"), hook.get("agent_transcript_path")], hook.get("session_id"))


def run_safely(stdin=None):
    """Entry point that never fails, so Claude Code is never interrupted."""
    try:
        main(stdin)
    except Exception:
        pass


if __name__ == "__main__":
    run_safely()
    sys.exit(0)
