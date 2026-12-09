"""The hub writes down what went wrong, in its own fixed words (owner 2026-12-06).

Before this, a message the WhatsApp bridge refused was dropped and nothing told him: three coordinator messages
between 20:00 and 22:00 were lost that way (the bridge's own hours end at 20:00, his rule and the hub say 22:00).

  - `record(store, key, now)`: one row per problem. The same key within 24 hours is the same row with a count; at most
    MAX_NEW_PER_DAY new rows a day. A key is one of WHAT: code picks it, so no chat text, name or error line can reach
    the review through this table. No tool writes here: a model run has no way in.
  - `week(store, days, now)`: the rows of the last days, in `hub_week_review` as `problems`.
  - on every tick the source `sends` in `hub_health` is ok, or carries how many messages to people were not sent in
    the last 24 hours and why. It is marked on every tick, so it is never "stale".
"""
from datetime import datetime

from .actions import TZ

SCHEMA = """
CREATE TABLE IF NOT EXISTS problems(
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
  count INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS problems_key ON problems(key, last_at);
"""
WHAT = {
    "send:after_hours": "a message to a person was refused: outside the WhatsApp bridge's own sending hours",
    "send:guard_refused": "a message to a person was refused by the WhatsApp guard",
    "send:not_sent": "a message to a person was not sent",
    "bridge:unready": "the WhatsApp bridge was not connected for 10 minutes or more",
    "receipt:not_sent": "a receipt to his own chat was not sent",
}
SAME, MAX_NEW_PER_DAY = 86400, 10
SOURCE = "sends"


def _ready(store):
    if not getattr(store, "_problems_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
        store._problems_ready = True


def _iso(epoch):
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


def send_kind(error):
    """The key for a send that definitely did not go out. Only the kind is kept: the error text itself may hold a path."""
    e = str(error or "")
    if "Send policy: outside" in e or "outside 08:00" in e:
        return "send:after_hours"
    if "guard refused" in e:
        return "send:guard_refused"
    return "send:not_sent"


def record(store, key, now, min_gap=0):
    """True when the problem was written or counted. `min_gap`: count the same key at most once in that many seconds
    (a state that is checked every tick is one problem, not one a minute)."""
    if key not in WHAT:
        return False
    _ready(store)
    with store._lock:
        row = store._db.execute("SELECT id, last_at FROM problems WHERE key=? AND last_at>=? ORDER BY id DESC LIMIT 1",
                                (key, now - SAME)).fetchone()
        if row:
            if now - row[1] < min_gap:
                return False
            store._db.execute("UPDATE problems SET count=count+1, last_at=? WHERE id=?", (now, row[0]))
            return True
        if store._db.execute("SELECT COUNT(*) FROM problems WHERE first_at>=?", (now - SAME,)).fetchone()[0] >= MAX_NEW_PER_DAY:
            return False
        store._db.execute("INSERT INTO problems(key, first_at, last_at) VALUES(?,?,?)", (key, now, now))
    return True


def week(store, days, now):
    """[{what, count, first_at, last_at}] for the last `days` days, newest first."""
    _ready(store)
    with store._lock:
        rows = store._db.execute("SELECT key, count, first_at, last_at FROM problems WHERE last_at>=? ORDER BY last_at DESC",
                                 (now - days * 86400,)).fetchall()
    return [{"what": WHAT.get(k, "unknown"), "count": n, "first_at": _iso(a), "last_at": _iso(b)} for k, n, a, b in rows]


def _unsent(store, now):
    with store._lock:
        return store._db.execute("SELECT key, count, last_at FROM problems WHERE key LIKE 'send:%' AND last_at>=? "
                                 "ORDER BY last_at DESC", (now - SAME,)).fetchall()


def on_tick(store, cfg, secrets, now):
    _ready(store)
    rows = _unsent(store, now)
    if not rows:
        store.mark_source(SOURCE, True, None, now)
        return {"unsent_24h": 0}
    n = sum(r[1] for r in rows)
    store.mark_source(SOURCE, False, "%d message(s) to people were not sent in the last 24 hours; the newest at %s: %s" % (
        n, datetime.fromtimestamp(rows[0][2], TZ).strftime("%H:%M"), WHAT[rows[0][0]]), now)
    return {"unsent_24h": n}


def health(store, now):
    _ready(store)
    return {"unsent_24h": sum(r[1] for r in _unsent(store, now)), "this_week": len(week(store, 7, now))}
