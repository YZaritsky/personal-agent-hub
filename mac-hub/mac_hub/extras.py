"""Extras: the Hermes cron scripts that must keep running once Hermes is off, run as child processes of the poller.

No new launchd plists (Ruling 6): a new plist needs `launchctl`, which Hermes's guard blocks and the owner should not
run. `registry.on_tick` calls `on_tick` once a minute; it starts each job that is due, one instance per job, ends one
that outlives its `timeout_s`, and records every run in `extras_runs(name, started_at, ended_at, rc)`.

mac-hub/extras.json is a list of jobs:
  {"name", "schedule": {"weekly": "fri 14:30"} | {"daily": "03:00"} | {"every_minutes": 5}, "argv", "timeout_s",
   "confirm_on_mac"?: true, "note"?}
Times are Asia/Jerusalem. `argv[0]` is a file under `extras_bin_dir` (default ~/.mac-hub/extras/bin), or `python3`
(this interpreter, run from the hub folder: `["python3", "-m", "mac_hub.voice"]`). A job marked "confirm_on_mac" names a
script this repo does not contain; it never runs until the lead has read the real file on the Mac and removed the flag.

A job seen for the first time starts its clock then (it does not run at once). A slot missed while the Mac slept runs
once on wake. Output goes to <extras_log_dir>/extra-<name>.log (default ~/.mac-hub/logs).
Config keys (all optional): extras_file, extras_bin_dir, extras_log_dir.
Record: docs/decisions/2026-11-10-extras-run-inside-the-poller.md.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import cli

TZ = ZoneInfo("Asia/Jerusalem")
HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_JOBS_FILE = os.path.join(HUB_DIR, "extras.json")
DEFAULT_BIN_DIR = "~/.mac-hub/extras/bin"
DEFAULT_LOG_DIR = "~/.mac-hub/logs"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
RC_TIMEOUT = 124
RC_START_FAILED = 127
RC_INTERRUPTED = -2   # the poller died while the child was running

SCHEMA = """
CREATE TABLE IF NOT EXISTS extras_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, started_at INTEGER NOT NULL, ended_at INTEGER, rc INTEGER);
CREATE INDEX IF NOT EXISTS extras_runs_name ON extras_runs(name, started_at);
CREATE TABLE IF NOT EXISTS extras_seen(name TEXT PRIMARY KEY, first_seen INTEGER NOT NULL);
"""

popen = subprocess.Popen   # replaced in tests
_RUNNING = {}              # name -> {"proc", "row", "started", "timeout"}


# --- schedules ---

def _hhmm(text):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text) if isinstance(text, str) else None
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)), int(m.group(2))


def _parse_schedule(sched):
    """("every", seconds) | ("daily", (h, m)) | ("weekly", (weekday, h, m)) or None when malformed."""
    if not isinstance(sched, dict) or len(sched) != 1:
        return None
    (kind, val), = sched.items()
    if kind == "every_minutes":
        return ("every", val * 60) if isinstance(val, int) and not isinstance(val, bool) and val >= 1 else None
    if kind == "daily":
        t = _hhmm(val)
        return ("daily", t) if t else None
    if kind == "weekly" and isinstance(val, str):
        parts = val.lower().split()
        t = _hhmm(parts[1]) if len(parts) == 2 else None
        if t and parts[0] in DAYS:
            return ("weekly", (DAYS.index(parts[0]),) + t)
    return None


def _latest_slot(parsed, now):
    """Epoch of the newest daily/weekly slot at or before `now` (Jerusalem wall clock, DST-safe)."""
    kind, spec = parsed
    local = datetime.fromtimestamp(now, TZ)
    best = None
    for back in range(0, 9):
        day = (local - timedelta(days=back)).date()
        if kind == "weekly" and day.weekday() != spec[0]:
            continue
        h, m = spec[-2:]
        slot = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ).timestamp()
        if slot <= now and (best is None or slot > best):
            best = slot
    return int(best) if best is not None else None


def due(job, last_start, now):
    """True when `job` should start at `now`: for every_minutes, `last_start` is at least that old (or None); for
    daily/weekly, the newest slot at or before `now` is later than `last_start` (a missed slot counts once)."""
    parsed = _parse_schedule((job or {}).get("schedule"))
    if parsed is None:
        return False
    if parsed[0] == "every":
        return last_start is None or now - last_start >= parsed[1]
    slot = _latest_slot(parsed, now)
    return slot is not None and (last_start is None or last_start < slot)


# --- the job list ---

def _normalize(job):
    """The job as a dict with validated fields, or None when it is malformed."""
    if not isinstance(job, dict) or not isinstance(job.get("name"), str) or not NAME_RE.match(job["name"]):
        return None
    argv = job.get("argv")
    if (not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv)
            or _parse_schedule(job.get("schedule")) is None):
        return None
    if argv[0] != "python3" and (os.path.isabs(argv[0]) or os.path.normpath(argv[0]).split(os.sep)[0] == ".."):
        return None
    t = job.get("timeout_s", 3600)
    if not isinstance(t, int) or isinstance(t, bool) or not 1 <= t <= 86400:
        return None
    return {"name": job["name"], "schedule": job["schedule"], "argv": list(argv), "timeout_s": t,
            "confirm_on_mac": bool(job.get("confirm_on_mac"))}


def load_jobs(cfg):
    """The valid jobs of the extras file; a missing or unreadable file is no jobs, a bad entry is skipped."""
    path = os.path.expanduser((cfg or {}).get("extras_file") or DEFAULT_JOBS_FILE)
    try:
        with open(path) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    return [j for j in (_normalize(x) for x in raw) if j] if isinstance(raw, list) else []


# --- running ---

def _db(store):
    return store._db, store._lock   # the poller's own tables live on the hub's connection


def _argv(job, cfg):
    argv = list(job["argv"])
    if argv[0] == "python3":
        argv[0] = sys.executable
    else:
        argv[0] = os.path.join(os.path.expanduser(cfg.get("extras_bin_dir") or DEFAULT_BIN_DIR), argv[0])
    return argv


def _env():
    env = dict(os.environ)
    have = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    have += [d for d in (os.path.expanduser(x) for x in cli.TOOL_PATH_DIRS) if d not in have]
    env["PATH"] = os.pathsep.join(have)
    env.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    return env


def _finish(store, name, rc, now):
    db, lock = _db(store)
    run = _RUNNING.pop(name, None)
    with lock:
        if run is not None:
            db.execute("UPDATE extras_runs SET ended_at=?, rc=? WHERE id=?", (now, rc, run["row"]))


def _spawn(store, job, cfg, now):
    db, lock = _db(store)
    log_dir = os.path.expanduser(cfg.get("extras_log_dir") or DEFAULT_LOG_DIR)
    os.makedirs(log_dir, exist_ok=True)
    with lock:
        row = db.execute("INSERT INTO extras_runs(name, started_at) VALUES(?,?)", (job["name"], now)).lastrowid
    try:
        with open(os.path.join(log_dir, "extra-%s.log" % job["name"]), "ab") as log:
            proc = popen(_argv(job, cfg), cwd=HUB_DIR, env=_env(), stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT)
    except OSError:
        with lock:
            db.execute("UPDATE extras_runs SET ended_at=?, rc=? WHERE id=?", (now, RC_START_FAILED, row))
        return False
    _RUNNING[job["name"]] = {"proc": proc, "row": row, "started": now, "timeout": job["timeout_s"]}
    return True


def _reap(store, now):
    """Record finished children, end overdue ones; close runs left open by a dead poller. Returns names killed."""
    db, lock = _db(store)
    killed = []
    for name, run in list(_RUNNING.items()):
        rc = run["proc"].poll()
        if rc is None and now - run["started"] > run["timeout"]:
            run["proc"].kill()
            try:
                run["proc"].wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            rc = RC_TIMEOUT
            killed.append(name)
        if rc is not None:
            _finish(store, name, rc, now)
    tracked = {r["row"] for r in _RUNNING.values()}
    with lock:
        for id_, in db.execute("SELECT id FROM extras_runs WHERE ended_at IS NULL").fetchall():
            if id_ not in tracked:
                db.execute("UPDATE extras_runs SET ended_at=?, rc=? WHERE id=?", (now, RC_INTERRUPTED, id_))
    return killed


def _last_start(store, name):
    db, lock = _db(store)
    with lock:
        r = db.execute("SELECT MAX(started_at) FROM extras_runs WHERE name=?", (name,)).fetchone()
        seen = db.execute("SELECT first_seen FROM extras_seen WHERE name=?", (name,)).fetchone()
    return r[0] if r and r[0] is not None else (seen[0] if seen else None)


def _first_sight(store, name, now):
    db, lock = _db(store)
    with lock:
        db.execute("INSERT OR IGNORE INTO extras_seen(name, first_seen) VALUES(?,?)", (name, now))


def on_tick(store, cfg, secrets, now):
    killed = _reap(store, now)
    started = []
    for job in load_jobs(cfg):
        name = job["name"]
        if job["confirm_on_mac"] or name in _RUNNING:
            continue
        last = _last_start(store, name)
        if last is None:   # first sight: the clock starts now; a weekly job does not run on the day it is installed
            _first_sight(store, name, now)
            continue
        if due(job, last, now) and _spawn(store, job, cfg, now):
            started.append(name)
    if not started and not killed:
        return None
    out = {}
    if started:
        out["started"] = started
    if killed:
        out["killed"] = killed
    return out


def health(store, now, cfg=None):
    """{"jobs": {name: {...}}, "failing": [names whose last run failed], "unconfirmed": [names that never run yet]}."""
    db, lock = _db(store)
    jobs, failing, unconfirmed = {}, [], []
    for job in load_jobs(cfg or {}):
        name = job["name"]
        with lock:
            r = db.execute("SELECT started_at, ended_at, rc FROM extras_runs WHERE name=? ORDER BY id DESC LIMIT 1",
                           (name,)).fetchone()
        started, ended, rc = r if r else (None, None, None)
        ok = rc in (None, 0)
        jobs[name] = {"last_start": started, "last_end": ended, "last_rc": rc, "running": name in _RUNNING or
                      (started is not None and ended is None), "ok": ok, "confirm_on_mac": job["confirm_on_mac"]}
        if job["confirm_on_mac"]:
            unconfirmed.append(name)
        elif not ok:
            failing.append(name)
    return {"jobs": jobs, "failing": failing, "unconfirmed": unconfirmed}
