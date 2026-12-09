"""Voice file: how the owner writes, built by code (no model) for hub_notes("voice") and the meetup coordinator.

`build()` reads his OWN sent messages from the WhatsApp bridge database (read-only), keeps a plain sample, puts the
text he approved (voice-approved.md) in verbatim as "Owner-approved voice", and writes ~/.mac-hub/voice.md atomically
with mode 0600. It leaves out Zohar's private chats, messages with a link or a 6+ digit number, and anything that is not
his own message. Port of ~/.hermes/scripts/build_voice.py (lead: compare with that file on the Air when it can be read).
Only what HE typed (owner 2026-12-08: "feed it msgs that I write and not bot made msgs"): his own chat (receipts and
notes the hub sends him) is left out, and so is every text the hub sent for him (`grant_sends`, `reply_proposals` in
the hub's state, matched by message id or by chat and text). Sends that bypassed the hub (the Hermes era, before
10.11.2026) cannot be told apart. "When he makes plans" repeats his messages about days, hours and places, so the
Coordinator sees how he proposes a time or a place.
Run: `python3 -m mac_hub.voice` (daily 04:00 by extras.json entry `voice`).
Records: docs/decisions/2026-11-10-voice-file-built-by-hub-code.md, 2026-12-08-coordinator-acts-like-him.md.
"""
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

from . import calendars
from .whatsapp import connect_ro

TZ = ZoneInfo("Asia/Jerusalem")
MAX_MESSAGES = 300
MAX_PLAN = 80
MIN_CHARS, MAX_CHARS = 2, 300
MAX_FILE_BYTES = 60000   # hub_notes cuts at 64000
APPROVED_DEFAULT = "~/.hermes/personal-knowledge/voice-approved.md"
OUT_DEFAULT = "~/.mac-hub/voice.md"
_LINK = re.compile(r"https?://|www\.|\b\w+\.(?:com|co\.il|net|org|io)\b", re.I)
_LONG_NUMBER = re.compile(r"\d[\d\s\-]{4,}\d|\d{6,}")
# a message about a plan: an hour, a weekday or day word, or a place word (Hebrew as he writes it, and English)
_PLAN = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|(?<!\d)(?:[1-9]|1\d|2[0-3])\s*(?:בערב|בבוקר)"
                   r"|אצלי|אצלך|אצלכם|נפגש|ניפגש|להיפגש|נשב|לשבת ב|קפה|בירה|ארוחה|איפה|אזור|מתי|פנוי|פנויה|מחר|"
                   r"ראשון|שני|שלישי|רביעי|חמישי|שישי|שבת|מוצ\"ש|שבוע הבא|"
                   r"\b(?:my place|meet|where|when|tomorrow|coffee|beer|dinner|lunch)\b", re.I)


def _norm(text):
    return " ".join(str(text or "").split())


def agent_sent(state_db):
    """(message ids, {(chat_id, text)}) of everything the hub sent for him: grant sends in any state and approved
    replies. Missing file or tables: nothing (the sample is then only filtered by the other rules)."""
    ids, pairs = set(), set()
    path = os.path.expanduser(state_db or "")
    if not path or not os.path.isfile(path):
        return ids, pairs
    db = connect_ro(path)
    try:
        for table in ("grant_sends", "reply_proposals"):
            try:
                rows = db.execute("SELECT chat_id, text, message_id FROM %s" % table).fetchall()
            except sqlite3.OperationalError:
                continue
            for chat, text, mid in rows:
                pairs.add((chat, _norm(text)))
                if mid:
                    ids.add(mid)
    finally:
        db.close()
    return ids, pairs


def _own_messages(bridge_db, exclude_chat_ids, sent=(set(), set())):
    db = connect_ro(os.path.expanduser(bridge_db))
    try:
        names = {}
        try:
            for chat, name in db.execute("SELECT chat_id, MAX(chat_name) FROM event_inbox_incoming GROUP BY chat_id"):
                names[chat] = name
        except sqlite3.OperationalError:   # no inbox table: ids alone decide
            pass
        rows = db.execute("SELECT chat_id, timestamp, body, message_id FROM messages WHERE from_me=1 "
                          "AND body IS NOT NULL ORDER BY timestamp, rowid").fetchall()
    finally:
        db.close()
    sent_ids, sent_pairs = sent
    out = []
    for chat, at, body, mid in rows:
        if chat in exclude_chat_ids or calendars._zohar(names.get(chat)):
            continue
        text = _norm(body)
        if (mid and mid in sent_ids) or (chat, text) in sent_pairs:
            continue   # the hub sent this for him: not his own writing
        if not MIN_CHARS <= len(text) <= MAX_CHARS or _LINK.search(text) or _LONG_NUMBER.search(text):
            continue
        out.append(text)
    return out


def build(bridge_db, approved_path, out_path, now, exclude_chat_ids=(), max_messages=MAX_MESSAGES, state_db=None):
    """Write the voice file. {"messages_read": how many of his messages it holds, "plans": how many about plans,
    "bytes": file size}."""
    every = list(dict.fromkeys(_own_messages(bridge_db, set(exclude_chat_ids or ()), agent_sent(state_db))))
    texts = every[-max_messages:]
    plans = [t for t in every if _PLAN.search(t)][-MAX_PLAN:]
    approved_path = os.path.expanduser(approved_path)
    approved = ""
    if os.path.isfile(approved_path):
        with open(approved_path, encoding="utf-8") as f:
            approved = f.read().strip()
    stamp = datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d %H:%M %Z")
    head = ("# How he writes\n\nBuilt by mac_hub/voice.py on %s (Asia/Jerusalem). No model wrote this: his own sent "
            "messages, plain (never what the agents sent for him).\n\n## Owner-approved voice\n\n%s\n\n"
            "## When he makes plans (days, hours, places; oldest first)\n\n%s\n\n"
            "## His recent messages (oldest first)\n\n"
            % (stamp, approved or "(nothing approved yet)", "\n".join("- " + t for t in plans) or "(none yet)"))
    lines = ["- " + t for t in texts]
    while lines and len((head + "\n".join(lines)).encode("utf-8")) > MAX_FILE_BYTES:
        lines.pop(0)   # the oldest go first
    data = (head + "\n".join(lines) + "\n").encode("utf-8")
    out_path = os.path.expanduser(out_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out_path) or ".", prefix=".voice-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out_path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return {"messages_read": len(lines), "plans": len(plans), "bytes": len(data)}


def main(argv=None):
    import time
    from . import config
    from .receipts import owner_chats
    cfg = config.load()
    exclude = list(cfg.get("zohar_chat_ids") or []) + owner_chats(cfg)
    result = build(cfg["bridge_db"], APPROVED_DEFAULT, OUT_DEFAULT, int(time.time()), exclude,
                   state_db=cfg.get("state_db"))
    print("voice file written: %(messages_read)d messages, %(plans)d about plans, %(bytes)d bytes" % result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
