"""The push-failure path (design §14 case 14): a failed push pauses pushes, the owner gets ONE email (to a fixed address,
at most one a day), the next Morning brief says so, and at most one repair attempt is allowed a day. No retry loop.

`mail_owner` takes no recipient: it always writes to cfg["owner_mail"] (set on the Mac), so Claude cannot mail anyone else.
himalaya's send syntax is UNVERIFIED on the Mac: `himalaya message send "<raw message>"` is assumed (headers + blank
line + body as one argument); confirm with `himalaya message send --help` and fix `_send_argv` only.
Config read with cfg.get: owner_mail (a Track 0 default, None until set).
"""
import re
from datetime import datetime

from mac_hub import actions
from mac_hub.cli import subprocess_run

MAX_TEXT = 2000
MAX_SUBJECT = 150

SCHEMA = """
CREATE TABLE IF NOT EXISTS push_state(id INTEGER PRIMARY KEY CHECK (id=1), state TEXT NOT NULL DEFAULT 'ok',
  since INTEGER, repair_used_on TEXT);
CREATE TABLE IF NOT EXISTS push_mail(day TEXT PRIMARY KEY, at INTEGER NOT NULL);
"""


def _ready(store):
    if not getattr(store, "_push_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
            store._db.execute("INSERT OR IGNORE INTO push_state(id, state) VALUES(1, 'ok')")
        store._push_ready = True


def push_state(store):
    """{"state": "ok"|"paused", "since": epoch|None, "repair_used_on": "YYYY-MM-DD"|None}."""
    _ready(store)
    with store._lock:
        state, since, used = store._db.execute("SELECT state, since, repair_used_on FROM push_state").fetchone()
    return {"state": state, "since": since, "repair_used_on": used}


def push_report(store, status, now):
    """`failed` pauses pushes (the first failure sets `since`), `confirmed` (he said "got it") resumes them, `sent`
    only checks the value. Returns push_state plus, on `failed`, `repair_attempt`: whether Claude may try ONE repair
    today (this call uses the day's attempt)."""
    if status not in ("sent", "failed", "confirmed"):
        raise ValueError("status must be sent, failed or confirmed")
    _ready(store)
    out = None
    with store._lock:
        if status == "failed":
            store._db.execute("UPDATE push_state SET state='paused', since=COALESCE(CASE WHEN state='paused' THEN since "
                              "END, ?)", (now,))
            out = dict(push_state(store), repair_attempt=repair_attempt(store, now))
        elif status == "confirmed":
            store._db.execute("UPDATE push_state SET state='ok', since=NULL")
    return out or push_state(store)


def repair_attempt(store, now):
    """True once a day while paused (and records it); False when pushes work or today's attempt is used."""
    _ready(store)
    today = actions.day_of(now)
    with store._lock:
        state, used = store._db.execute("SELECT state, repair_used_on FROM push_state").fetchone()
        if state != "paused" or used == today:
            return False
        store._db.execute("UPDATE push_state SET repair_used_on=?", (today,))
    return True


def _send_argv(raw):
    return ["himalaya", "message", "send", raw]


def mail_owner(store, cfg, subject, text, now, run=None):
    """One email to the owner, at most one a day, text at most 2000 characters. No recipient argument."""
    _ready(store)
    to = cfg.get("owner_mail")
    if not to:
        return {"status": "refused", "reason": "owner_mail is not set"}
    if not (text or "").strip() or not (subject or "").strip():
        raise ValueError("subject and text are required")
    if len(text) > MAX_TEXT:
        return {"status": "refused", "reason": "text over %d characters" % MAX_TEXT}
    subject = re.sub(r"[\r\n]+", " ", subject).strip()[:MAX_SUBJECT]
    today = actions.day_of(now)
    with store._lock:
        if store._db.execute("SELECT 1 FROM push_mail WHERE day=?", (today,)).fetchone():
            return {"status": "refused", "reason": "already mailed today"}
        store._db.execute("INSERT INTO push_mail(day, at) VALUES(?,?)", (today, now))   # first: no retry loop on a crash
    raw = "From: %s\r\nTo: %s\r\nSubject: %s\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n%s" % (
        to, to, subject, text)
    rc, out, err = (run or subprocess_run)(_send_argv(raw))
    if rc != 0:
        return {"status": "failed", "reason": "himalaya exited %s: %s" % (rc, (err or out or "").strip()[:200])}
    return {"status": "sent"}


def health(store, now):
    return {"push": push_state(store)}


# --- tools ---

S = {"type": "string"}


def _t_state(hub, args):
    return push_state(hub.store)


def _t_report(hub, args):
    return push_report(hub.store, args["status"], hub.now())


def _t_mail(hub, args):
    return mail_owner(hub.store, hub.cfg, args["subject"], args["text"], hub.now())


TOOLS = [
    {"name": "push_state", "hub_name": "hub_push_state", "fn": _t_state,
     "annotations": {"readOnlyHint": True, "openWorldHint": False},
     "description": "Mac hub: whether pushes to the owner's phone work (ok) or are paused after a failure. Check before "
                    "every push; paused means wait for the Morning brief.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
    {"name": "push_report", "hub_name": "hub_push_report", "fn": _t_report,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
     "description": "Mac hub: report a push result. failed pauses pushes and returns repair_attempt (true once a day: "
                    "you may try one repair, never a retry loop); confirmed (the owner said he got the notice) resumes "
                    "them; sent is a no-op.",
     "inputSchema": {"type": "object", "required": ["status"], "additionalProperties": False,
                     "properties": {"status": {"type": "string", "enum": ["sent", "failed", "confirmed"]}}}},
    {"name": "mail_owner", "hub_name": "hub_mail_owner", "fn": _t_mail,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
     "description": "Mac hub: email the owner himself (a fixed address; you cannot choose the recipient), at most one a "
                    "day, text up to 2000 characters. Use once when pushes fail.",
     "inputSchema": {"type": "object", "required": ["subject", "text"], "additionalProperties": False,
                     "properties": {"subject": S, "text": S}}},
]
