"""The hub watches the things it depends on and says so (owner 2026-11-26, after the 25.11 outage: the WhatsApp
bridge was down for 24 minutes and nothing told him; a failed start had left the bridge in a loop it could not leave).

What it checks, in code, on every tick, without touching anything:

  - `bridge_state`: is the WhatsApp bridge connected? The hub's own WhatsApp source only proves that the bridge's
    database can be read, and a quiet chat list is normal at night, so neither can tell. The bridge's own log can:
    after its last start (`api_listening`) there must be a `whatsapp_ready`, and no `initialize_error` or
    `whatsapp_reconnect_pending` after that. The log path comes from the bridge's launchd plist.
  - `library_fix_present`: the bridge runs whatsapp-web.js with one upstream fix copied in by hand (25.11). An
    `npm install` in the bridge folder would drop it; the marker string of the fix is looked for in the file.
  - `runs_per_day`: how often claude.ai was woken, per day and task (each wake costs plan usage).

What it does about it:

  - an unready bridge is shown in `health()` as source `bridge` with the reason, from the first tick;
  - when it stays unready for ALERT_AFTER seconds and `selfcheck_alerts` is on, the hub wakes the Heartbeat task ONCE
    with the text `ALERT bridge: ...` (the task's prompt turns that into one push), and once more every REPEAT_AFTER
    seconds while it lasts, at most MAX_ALERTS times an incident. The alert text is built here from fixed words and
    the log's event names only: never log lines, never chat content.
  - It never restarts or repairs anything: a restart is what broke the bridge on 25.11.

A dead hub cannot alert. The timed Morning brief reads `hub_health()` from the cloud and is the check for that.
"""
import json
import os
import plistlib
from datetime import datetime

from . import wake
from .actions import TZ

SCHEMA = """
CREATE TABLE IF NOT EXISTS selfcheck(
  name TEXT PRIMARY KEY, since INTEGER NOT NULL, reason TEXT, alerts INTEGER NOT NULL DEFAULT 0, alerted_at INTEGER);
"""
ALERT_AFTER, REPEAT_AFTER, MAX_ALERTS = 600, 6 * 3600, 3
TAIL_BYTES = 96 * 1024
PLIST = "~/whatsapp-bridge/launchd/com.owner.whatsapp-bridge.plist"
LIBRARY_FILE = "~/whatsapp-bridge/node_modules/whatsapp-web.js/src/Client.js"
FIX_MARKER = "WAWebBackendEventBus"
START, READY, DOWN = "api_listening", "whatsapp_ready", ("initialize_error", "whatsapp_reconnect_pending")
TASK = "heartbeat"


def _ready(store):
    if not getattr(store, "_selfcheck_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
        store._selfcheck_ready = True


def _log_path(cfg):
    """The bridge's log file, read from its launchd plist (StandardErrorPath, else StandardOutPath); None if unknown."""
    if cfg.get("bridge_log"):
        return os.path.expanduser(cfg["bridge_log"])
    try:
        with open(os.path.expanduser(cfg.get("bridge_plist") or PLIST), "rb") as f:
            d = plistlib.load(f)
    except Exception:
        return None
    path = d.get("StandardErrorPath") or d.get("StandardOutPath")
    return os.path.expanduser(path) if isinstance(path, str) and path else None


def _events(path):
    """The event names in the tail of the bridge's log, oldest first (a line that is not a JSON object is skipped)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read().decode("utf-8", "replace")
    out = []
    for line in tail.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line).get("event")
        except ValueError:
            continue
        if isinstance(ev, str):
            out.append(ev)
    return out


def bridge_state(cfg, events=None):
    """{"state": "ready" | "unready" | "unknown", "reason": the last event that decided it}. `events` is injectable."""
    if events is None:
        path = _log_path(cfg)
        if not path or not os.path.isfile(path):
            return {"state": "unknown", "reason": "bridge log not found"}
        try:
            events = _events(path)
        except OSError:
            return {"state": "unknown", "reason": "bridge log unreadable"}
    state, reason = None, None
    for ev in events:
        if ev == START:
            state, reason = "unready", "started, not connected yet"
        elif ev == READY:
            state, reason = "ready", READY
        elif ev in DOWN:
            state, reason = "unready", ev
    if state is None:
        return {"state": "unknown", "reason": "no start or ready event in the log's tail"}
    return {"state": state, "reason": reason}


def library_fix_present(cfg):
    """True / False for the hand-copied upstream fix in the bridge's WhatsApp library; None when the file is not there."""
    path = os.path.expanduser(cfg.get("bridge_library_file") or LIBRARY_FILE)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return FIX_MARKER in f.read()
    except OSError:
        return None


def runs_per_day(store, now, days=7):
    """{"YYYY-MM-DD": {task: accepted wake calls}} for the last `days` days (Asia/Jerusalem), oldest first."""
    with store._lock:
        cols = [c[1] for c in store._db.execute("PRAGMA table_info(fires)")]
        task = "task" if "task" in cols else "'heartbeat'"
        rows = store._db.execute("SELECT at, %s FROM fires WHERE ok=1 AND at>=? ORDER BY at" % task,
                                 (now - days * 86400,)).fetchall()
    out = {}
    for at, name in rows:
        day = datetime.fromtimestamp(at, TZ).strftime("%Y-%m-%d")
        out.setdefault(day, {})
        out[day][name or TASK] = out[day].get(name or TASK, 0) + 1
    return out


def _incident(store, name):
    with store._lock:
        r = store._db.execute("SELECT since, reason, alerts, alerted_at FROM selfcheck WHERE name=?", (name,)).fetchone()
    return {"since": r[0], "reason": r[1], "alerts": r[2], "alerted_at": r[3]} if r else None


def alert_text(minutes, reason):
    """Fixed words plus the log's event name; nothing else can reach the run through an alert."""
    reason = reason if reason in DOWN + ("started, not connected yet",) else "not connected"
    return "ALERT bridge: the WhatsApp bridge has not been connected for %d minutes (%s). Nothing is read from WhatsApp." % (
        minutes, reason)


def on_tick(store, cfg, secrets, now, events=None, fire=None):
    """Track the bridge incident, mark the `bridge` source, and alert when it lasts. Returns what it saw."""
    if not cfg.get("calendar_only"):
        return None
    _ready(store)
    st = bridge_state(cfg, events)
    inc = _incident(store, "bridge")
    if st["state"] != "unready":
        if inc is not None:   # recovered (or the log became unreadable): the incident is over
            with store._lock:
                store._db.execute("DELETE FROM selfcheck WHERE name='bridge'")
        if st["state"] == "ready":
            store.mark_source("bridge", True, None, now)
        return {"bridge": st["state"]}
    if inc is None:
        with store._lock:
            store._db.execute("INSERT INTO selfcheck(name, since, reason) VALUES('bridge', ?, ?)", (now, st["reason"]))
        inc = {"since": now, "reason": st["reason"], "alerts": 0, "alerted_at": None}
    elif inc["reason"] != st["reason"]:
        with store._lock:
            store._db.execute("UPDATE selfcheck SET reason=? WHERE name='bridge'", (st["reason"],))
    lasted = now - inc["since"]
    out = {"bridge": "unready", "minutes": lasted // 60}
    if lasted >= ALERT_AFTER:   # a restart takes half a minute: only a lasting state is an error in health
        store.mark_source("bridge", False, "not connected for %d minutes (%s)" % (lasted // 60, st["reason"]), now)
        try:
            from . import problems
            problems.record(store, "bridge:unready", now, min_gap=REPEAT_AFTER)
        except Exception:
            pass
    due = (lasted >= ALERT_AFTER and inc["alerts"] < MAX_ALERTS
           and (inc["alerted_at"] is None or now - inc["alerted_at"] >= REPEAT_AFTER))
    if due and cfg.get("selfcheck_alerts"):
        fire = fire or wake.fire
        r = fire(store, cfg, secrets, TASK, alert_text(lasted // 60, st["reason"]), now)
        if isinstance(r, dict) and r.get("fired"):   # a refused fire (gap, cap, no secret) is tried again next tick
            with store._lock:
                store._db.execute("UPDATE selfcheck SET alerts=alerts+1, alerted_at=? WHERE name='bridge'", (now,))
            out["alerted"] = True
    return out


def health(store, now, cfg=None):
    _ready(store)
    if cfg is None:
        from . import config
        cfg = config.load()
    inc = _incident(store, "bridge")
    out = {"runs_per_day": runs_per_day(store, now), "library_fix_present": library_fix_present(cfg)}
    if inc:
        out["bridge_incident"] = {"minutes": (now - inc["since"]) // 60, "reason": inc["reason"], "alerts": inc["alerts"]}
    return out
