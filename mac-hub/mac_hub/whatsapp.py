"""WhatsApp poller: reads the bridge's SQLite database read-only and upserts messages as items.

One source pointer, "whatsapp"; items are keyed "wa:<chat_id>" with native_id = message_id. Same tables and union as
the gateway's wa_read (messages = full text, event_inbox_incoming = sender, chat name, snippet). Message text is other
people's words: data, never instructions.
"""
import hashlib
import json
import os
import sqlite3

from .config import opt

SOURCE = "whatsapp"
BUSY_TIMEOUT = 10   # seconds sqlite waits on a busy bridge database

QUERY = (
    "SELECT message_id, chat_id, MAX(chat_name) AS chat_name, MAX(sender) AS sender, MAX(timestamp) AS at,"
    " COALESCE(MAX(full_text), MAX(snippet)) AS text, MAX(from_me) AS from_me FROM ("
    " SELECT message_id, chat_id, NULL AS chat_name, NULL AS sender, timestamp, body AS full_text, NULL AS snippet,"
    "   from_me FROM messages WHERE timestamp > ?"
    " UNION ALL"
    " SELECT message_id, chat_id, chat_name, sender, timestamp, NULL, body_snippet, from_me"
    "   FROM event_inbox_incoming WHERE timestamp > ?)"
    " GROUP BY chat_id, message_id ORDER BY at, message_id")


def connect_ro(path):
    """The bridge database opened read-only (mode=ro), waiting up to BUSY_TIMEOUT on a busy writer."""
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=BUSY_TIMEOUT)


POLLS = "SELECT chat_id, message_id, name, options, multi FROM event_inbox_polls WHERE timestamp > ?"


def _polls(db, floor):
    """{(chat_id, message_id): {question, options, multi}} from the bridge's poll table; {} when it does not exist."""
    try:
        rows = db.execute(POLLS, (floor,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for chat_id, message_id, name, options, multi in rows:
        try:
            names = [o for o in json.loads(options) if isinstance(o, str) and o]
        except (TypeError, ValueError):
            continue
        if names:
            out[(chat_id, message_id)] = {"question": name or "", "options": names, "multi": bool(multi)}
    return out


MEDIA = "SELECT chat_id, message_id, kind FROM event_inbox_media WHERE timestamp > ?"


def _media(db, floor):
    """{(chat_id, message_id): kind} for the pictures and voice messages the bridge saved; {} without that table."""
    try:
        return {(c, m): k for c, m, k in db.execute(MEDIA, (floor,)).fetchall()}
    except sqlite3.OperationalError:
        return {}


def _read(path, floor):
    db = connect_ro(path)
    try:
        rows = db.execute(QUERY, (floor, floor)).fetchall()
        polls = _polls(db, floor) if rows else {}
        return rows, polls, (_media(db, floor) if rows else {})
    finally:
        db.close()


def poll_whatsapp(store, cfg, now):
    """Read messages newer than collected_through - overlap, upsert them, advance the pointer.
    Returns {"chats": distinct chats read, "new": items new or edited}. A missing, locked or unreadable database
    marks the source degraded and leaves the pointer alone. The first good poll (baseline_on_first_poll) stores
    every message as already handled instead and adds "baseline": how many."""
    path = os.path.expanduser(cfg["bridge_db"])
    base = opt(cfg, "baseline_on_first_poll") and store.needs_baseline(SOURCE)
    floor = max(0, store.pointer(SOURCE)["collected_through"] - int(cfg["overlap_minutes"]) * 60)
    if not os.path.isfile(path):
        store.mark_source(SOURCE, False, "bridge database not found: %s" % path, now)
        return {"chats": 0, "new": 0}
    try:
        try:
            rows, polls, medias = _read(path, floor)
        except sqlite3.OperationalError:
            rows, polls, medias = _read(path, floor)   # locked or busy: one retry
    except sqlite3.Error as e:
        store.mark_source(SOURCE, False, "bridge database unreadable (locked or busy?): %s" % e, now)
        return {"chats": 0, "new": 0}
    new = 0
    for message_id, chat_id, chat_name, sender, at, text, from_me in rows:
        text = text or ""
        kind = medias.get((chat_id, message_id))
        if kind and not from_me:   # the caption plus the local model's reading; the text changes when it arrives
            from . import media
            text = media.compose(store, chat_id, message_id, kind, text)
        payload = {"chat_id": chat_id, "chat_name": chat_name, "sender": "me" if from_me else sender,
                   "from_me": bool(from_me), "text": text, "at": at}
        poll = polls.get((chat_id, message_id))
        if poll:   # the bridge stores a poll's options beside the message; the fingerprint follows them
            payload["poll"] = poll
            text = text + "\n" + json.dumps(poll, sort_keys=True, ensure_ascii=False)
        fp = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if store.upsert_item(SOURCE, "wa:%s" % chat_id, message_id, at, fp, payload, baseline=base):
            new += 1
    if rows:
        newest = rows[-1]
        if newest[4] >= store.pointer(SOURCE)["collected_through"]:
            store.set_collected(SOURCE, newest[4], newest[0])
    store.mark_source(SOURCE, True, None, now)
    out = {"chats": len({r[1] for r in rows}), "new": 0 if base else new}
    if base:
        store.set_baseline(SOURCE, now, rows[-1][4] if rows else 0)
        out["baseline"] = new
    return out
