"""The hub's 1-minute loop: poll, cut a batch, wake claude.ai. `python3 -m mac_hub.loop`.

secrets.json is re-read on every tick (the owner adds the heartbeat secret after install); a missing, unreadable or
malformed secret shows in health() as source "wake" with "no valid heartbeat secret", never as an exception.
"""
import signal
import sys
import threading
import time

from . import config, registry, update
from .batches import cut_batch
from .calendars import poll_calendars
from .cli import subprocess_run
from .gmail import poll_gmail
from .store import Store
from .config import opt
from .wake import NO_SECRET, fire, urllib_post, valid_heartbeat
from .whatsapp import poll_whatsapp

TASK = "heartbeat"


def _safe(name, fn):
    try:
        return fn()
    except Exception as e:   # one source failing must not stop the others
        return {"error": type(e).__name__}


def load_secrets(path="~/.mac-hub/secrets.json"):
    """config.secrets(path), or {} when it is missing, not 0600, unreadable or not JSON (never raises)."""
    try:
        return config.secrets(path)
    except Exception:
        return {}


def tick(store, cfg, secrets, now, run=subprocess_run, post=urllib_post):
    if valid_heartbeat(secrets) is None:
        store.mark_source("wake", False, NO_SECRET, now)
    else:
        store.mark_source("wake", True, None, now)
    polled = {"whatsapp": _safe("whatsapp", lambda: poll_whatsapp(store, cfg, now))}
    if not cfg.get("calendar_only"):   # calendar-only mode (owner 2026-11-15): WhatsApp is the only source
        polled["calendars"] = _safe("calendars", lambda: poll_calendars(store, cfg, now, run=run))
        polled["gmail"] = _safe("gmail", lambda: poll_gmail(store, cfg, now, run=run))
    out = {"polled": polled, "batch": None, "fire": None, "redelivered": None}
    modules = registry.on_tick(store, cfg, secrets, now)   # the track modules' work; each failure stays its own
    if modules:
        out["modules"] = modules
    for name, r in modules.items():
        if isinstance(r, dict) and "error" in r:
            store.mark_source("module:" + name, False, r["error"], now)
        else:
            store.mark_source("module:" + name, True, None, now, create=False)
    for name, r in polled.items():
        if isinstance(r, dict) and "error" in r:
            store.mark_source("poller:" + name, False, r["error"], now)
        else:   # ok again after an earlier exception (never adds an entry for a poller that never failed)
            store.mark_source("poller:" + name, True, None, now, create=False)
    bid = _safe("cut", lambda: cut_batch(store, cfg, now))
    if isinstance(bid, dict):
        bid = None
    out["batch"] = bid
    if bid:
        out["fire"] = fire(store, cfg, secrets, TASK, "batch " + bid, now, post=post, batch=bid)
        return out
    store.fail_exhausted(now, int(cfg["redeliver_minutes"]) * 60, int(opt(cfg, "max_offers")))
    old = store.redeliverable_batch(now, int(cfg["redeliver_minutes"]) * 60, TASK)
    if old:
        out["redelivered"] = old
        out["fire"] = fire(store, cfg, secrets, TASK, "batch " + old, now, post=post, batch=old)
    return out


def _line(now, r):
    counts = " ".join("%s=%s" % (k, ("err" if "error" in v else v.get("new", "-")) if isinstance(v, dict) else "?") for k, v in r["polled"].items())
    fired = r["fire"]["fired"] if r["fire"] else "-"
    return "tick %d %s batch=%s redelivered=%s fired=%s" % (now, counts, r["batch"] or "-", r["redelivered"] or "-", fired)


def step(store, cfg, now, secrets_path="~/.mac-hub/secrets.json", run=subprocess_run, post=urllib_post):
    """One tick with secrets.json read fresh."""
    return tick(store, cfg, load_secrets(secrets_path), now, run=run, post=post)


def main():
    cfg = config.load()
    cfg[update.LIVE_KEY] = True   # only this process self-updates; tests calling tick() never do
    if registry.on_start(cfg) == "exit":   # e.g. the updater swapped the code: launchd restarts us on the new one
        return 0
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    with Store(cfg["state_db"]) as store:
        while not stop.is_set():
            now = int(time.time())
            try:
                print(_line(now, step(store, cfg, now)), flush=True)
            except Exception as e:
                print("tick %d error=%s" % (now, type(e).__name__), flush=True)
            stop.wait(60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
