"""Receipts he answers with a reaction (owner 2026-12-06: "can I mark those with emojis instead of writing text",
"mention that emoji-guide on the end of the msgs he writes to me").

For every calendar change the listener makes, the hub's own code writes one short line to HIS OWN WhatsApp chat (the
chat with himself), ending with a guide of what each reaction does on that message. He reacts; the bridge already
stores reactions as rows; the hub's code acts. No model run reads or writes anything here.

  receipt   `#a1b2 📅 נוסף ליומן: ❓ קפה עם דנה · יום ג׳ 08.12 19:00` + the guide line
  👍        (only on a tentative event) make it final: the ❓ leaves the title
  😢        undo the change (the hub's own undo, read back)
  😮        send him the reason the run gave for the change
  ❤️ / 😂   written down as "good" / "ignore" for the Friday review; nothing else happens

Guards, in code:
  - off unless cfg `receipts` is true and cfg `owner_chat_id` names his own chat; nothing is ever sent to another chat;
  - only reactions that are his own (from_me) and in his own chat count. A reaction is matched to its receipt by the
    WhatsApp id of the message it answers: the bridge writes it at the end of the reaction row (` msg:<id>`, bridge
    patch 2026-12-06; the bridge never managed to store the reacted-to text), and the hub reads the id of each
    receipt it sent from the bridge's own message cache, which the send's read-back fills;
  - he may change his reaction (why first, then undo): each kind acts once per receipt, and an undo closes it.
    Reaction rows are followed by the bridge table's rowid, so a row that lands late is never skipped and none acts
    twice;
  - the guide lists only the reactions that do something on that message, and says so when an undo would notify
    guests (undoing an event with invited people mails them);
  - a thumbs-up is filed under the chat's own key (marked `rec_id = receipt:<ref>`), so the listener's next run sees
    the event as final;
  - sends go through the one send adapter (the Hermes guard), 08:00-22:00, at most MAX_PER_DAY a day; a send whose
    result is unknown is never repeated; a receipt that could not go out within a day is dropped;
  - the listener never reads his own chat while receipts are on (`wa_events._skip_reason`): a receipt carries a day
    and an hour and would otherwise come back as a "plan";
  - a change made from a reaction (`rec_id` `receipt:<ref>`) gets no receipt of its own.

Replies he approves (owner 2026-12-06: "if it's something you can answer on your own, request me in the whatsapp msg
and I'll approve with emojis"): a run stores a drafted reply with `hub_propose_reply`; the hub shows it in his own
chat as a receipt (who wrote, their last message, the reply) and on his thumbs-up the hub's code sends exactly that
stored text through `reply.send_approved`. Sad face or laugh: dropped. Only a one-person chat (never a group), never
Zohar's chat, never a chat a coordinator owns (reply.py's own checks), at most once, within 48 hours. No run sends it.

Ideas (owner 2026-12-06: "every once in a while I want the agent to suggest new features it can do for me; I'll reply
with the emojis"): the 🔍 Daily review run may store ONE idea with `hub_suggest_idea` (at most one every 20 hours, in
code; it was one every 6 days until the review became daily on 08.12.2026). The hub shows it in his own chat; thumbs-up marks it wanted, sad face declined, and both reach
`hub_week_review` (`ideas`), so a declined idea is never offered again and a wanted one is built by a person: nothing
is built or switched on by a reaction.

Notes (owner 2026-12-06, after he paused the Morning brief: "question 1 - yes"): once a day from 08:30 a birthday line
(today and tomorrow, from his own calendar), and a warning whenever a coordinator message to someone was not sent. Their
guide offers only feedback (heart: useful, laugh: not needed), written down for the Friday review.
"""
import hashlib
import json
import re
import secrets
import sqlite3
import os
from datetime import datetime

from . import actions, gcal_write, grants, wa_send
from .actions import TZ
from .cli import subprocess_run

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts(
  ref TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE, tentative INTEGER NOT NULL DEFAULT 0, made_at INTEGER NOT NULL,
  state TEXT NOT NULL, sent_at INTEGER, reaction TEXT, reacted_at INTEGER, result TEXT, wa_id TEXT, shown_sha TEXT);
CREATE TABLE IF NOT EXISTS receipts_meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notes_out(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ideas(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, why TEXT NOT NULL, state TEXT NOT NULL, created_at INTEGER NOT NULL,
  answered_at INTEGER);
"""
CHAT_ID = re.compile(r"\d{5,20}@(?:c\.us|lid|s\.whatsapp\.net)")
REACTED = re.compile(r"^\[reaction (.{1,12}?)\] to: «(?:#([0-9a-f]{4})(?![0-9a-f]))?")
TARGET = re.compile(r" msg:([0-9A-Za-z]{6,64})\s*$")
FIND_ID_FOR = 3600   # how long after a send the hub keeps looking for the receipt's WhatsApp id
MAX_PER_DAY, MAX_PER_TICK, KEEP = 20, 3, 86400
PURPOSE = "a note from his own agent to his own chat"
OWN = "receipt:"   # rec_id of a change made from a reaction
NOTE = "note_"
FIX = "fix_"
FIX_GUIDE_MOVE = " \u00b7 ".join(["\U0001F44D \u05d1\u05e6\u05e2", "\U0001F622 \u05dc\u05d0", "\U0001F62E \u05dc\u05de\u05d4",
                                  "\u270d\ufe0f \u05d0\u05d5 \u05db\u05ea\u05d5\u05d1 \u05dc\u05d9 \u05de\u05d4 \u05dc\u05e2\u05e9\u05d5\u05ea"])
FIX_GUIDE_TEXT = " \u00b7 ".join(["\U0001F44D \u05de\u05e7\u05d5\u05d1\u05dc", "\U0001F622 \u05dc\u05d0", "\U0001F62E \u05dc\u05de\u05d4",
                                  "\u270d\ufe0f \u05d0\u05d5 \u05db\u05ea\u05d5\u05d1 \u05dc\u05d9 \u05de\u05d4 \u05dc\u05e2\u05e9\u05d5\u05ea"])
NOTE_GUIDE = " · ".join(["❤️ שימושי", "😂 לא צריך"])
BIRTHDAY_FROM = (8, 30)   # local time the daily birthday line may go out
WHY_NOT_SENT = {"send:after_hours": "מחוץ לשעות השליחה",
                "send:guard_refused": "השומר של וואטסאפ סירב",
                "send:not_sent": "לא ידוע למה"}
# the reason in his words for every error the send path writes (owner 07.12.2026: "why don't we see the reason? we
# should"); an error not listed here is shown as its own short text, with paths and long numbers taken out
WHY_PLAIN = [("already owned by another task", "לצ׳אט הזה עוד הייתה פתוחה הרשאת שליחה קודמת"),
             ("Invalid temporary permission", "השומר ביקש הרשאת שליחה לא תקינה"),
             ("not found in chat", "השליחה לא הגיבה, ואחר כך לא מצאתי את ההודעה בצ׳אט"),
             ("delivery uncertain", "לא ברור אם נמסרה, ולא מצאתי אותה בצ׳אט"),
             ("Exact chat not found", "השומר לא מצא את הצ׳אט"),
             ("could not open a one-message grant", "השומר לא פתח אישור לשליחה"),
             ("owner-approved link", "לא הצלחתי לרשום את האישור שלך לשליחה"),
             ("not connected", "וואטסאפ לא היה מחובר"), ("unready", "וואטסאפ לא היה מחובר"),
             ("timed out", "וואטסאפ לא הגיב בזמן"), ("timeout", "וואטסאפ לא הגיב בזמן"),
             ("text too long", "ההודעה ארוכה מדי"),
             ("not found: nothing sent", "כלי השליחה חסר במחשב"),
             ("stuck", "נתקע אחרי הרבה הודעות בלי סיכום")]
PATHS = re.compile(r"(?:~|/)[\w./-]+|\d{5,}\S*")


def why_not_sent(error):
    """One short Hebrew reason for a send that did not go out, never "unknown" when the hub has the error."""
    from . import problems
    kind = problems.send_kind(error)
    if kind in ("send:after_hours", "send:guard_refused"):
        return WHY_NOT_SENT[kind]
    e = str(error or "")
    for needle, why in WHY_PLAIN:
        if needle.lower() in e.lower():
            return why
    short = " ".join(PATHS.sub("…", e).split())[:60]
    return ("סיבה: " + short) if short else WHY_NOT_SENT["send:not_sent"]


IDEA, IDEA_GAP = "idea_", 20 * 3600   # one a day (owner 2026-12-08: the review is daily); was 6 days
IDEA_GUIDE = " · ".join(["👍 רוצה", "😢 לא", "😮 למה"])
PROPOSAL = "prop_"   # receipts.action_id of a drafted reply (reply_proposals.id)
SHOWN_MAX = 400      # a reply is shown whole or not at all: a longer one, or one with a line break, is never shown
REPLY_GUIDE = " · ".join(["👍 שלח", "😢 לא", "😮 למה",
                               "😂 התעלם"])
MEANING = {"\U0001F44D": "final", "\U0001F622": "undo", "\U0001F62E": "why", "❤": "good", "\U0001F602": "ignore"}
GUIDE = {"final": "\U0001F44D סופי", "undo": "\U0001F622 בטל",
         "restore": "\U0001F622 החזר", "why": "\U0001F62E למה",
         "good": "❤️ עוד כזה", "ignore": "\U0001F602 התעלם"}
VERB = {"event_create": "נוסף ליומן", "event_move": "הוזז",
        "event_cancel": "בוטל"}
DAYS = ("ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "שבת", "א׳")   # Monday first
LINK = re.compile(r"https?://\S+|www\.\S+|\b[a-z0-9-]+\.(?:com|net|org|io|co|il|ly|me)\b\S*", re.I)


def _ready(store):
    if not getattr(store, "_receipts_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
            cols = [c[1] for c in store._db.execute("PRAGMA table_info(receipts)")]
            for col in ("wa_id", "shown_sha"):   # a table made by an earlier version (receipts were off: it is empty)
                if col not in cols:
                    store._db.execute("ALTER TABLE receipts ADD COLUMN %s TEXT" % col)
        store._receipts_ready = True


def owner_chats(cfg):
    """His own chat ids (a phone id and a @lid one are the same chat), from cfg `owner_chat_id`: a string or a list."""
    v = cfg.get("owner_chat_id")
    v = [v] if isinstance(v, str) else (v if isinstance(v, list) else [])
    ids = [c for c in v if isinstance(c, str) and CHAT_ID.fullmatch(c)]
    return sorted(ids, key=lambda c: 0 if c.endswith("@lid") else 1)   # the guard knows his own chat only by its @lid id


def enabled(cfg):
    return cfg.get("receipts") is True and bool(owner_chats(cfg))


def _meta(store, k, default=None):
    with store._lock:
        r = store._db.execute("SELECT v FROM receipts_meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def _set_meta(store, k, v):
    with store._lock:
        store._db.execute("INSERT INTO receipts_meta(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def _when(iso):
    try:
        d = datetime.fromisoformat(iso).astimezone(TZ)
    except (TypeError, ValueError):
        return ""
    return "יום %s %s" % (DAYS[d.weekday()], d.strftime("%d.%m %H:%M"))


def _clean(text, limit):
    return " ".join(LINK.sub("", str(text or "")).split())[:limit]


GUESTS_TOLD = " (המוזמנים יקבלו הודעה)"


def guide(kind, tentative, guests=False):
    """The reactions that do something on this receipt, as one line. With invited people, the undo says they are told."""
    keys = (["final"] if tentative and kind != "event_cancel" else []) + [
        "restore" if kind == "event_cancel" else "undo", "why", "good", "ignore"]
    return " · ".join(GUIDE[k] + (GUESTS_TOLD if guests and k in ("undo", "restore") else "") for k in keys)


def text_for(ref, a):
    """The receipt of one action: the reference first, what changed, when, and the guide as the last line."""
    ev = (a["before"] if a["kind"] == "event_cancel" else a["after"]) or {}
    title = _clean(ev.get("summary"), 80) or "אירוע"
    line = "#%s \U0001F4C5 %s: %s" % (ref, VERB.get(a["kind"], "שונה"), title)
    when = _when(ev.get("start"))
    if when:
        line += " · " + when
    return line + "\n" + guide(a["kind"], _tentative(a), bool(ev.get("guests")))


def _tentative(a):
    ev = (a["after"] or {}) if a["kind"] != "event_cancel" else {}
    return (ev.get("summary") or "").lstrip().startswith("❓")


def _send(cfg, text, send):
    chat = owner_chats(cfg)[0]
    if send is not None:
        return send(chat, text)
    return wa_send.send(chat, text, cfg=cfg, purpose=PURPOSE)


def _sent_today(store, now):
    with store._lock:
        return store._db.execute("SELECT COUNT(*) FROM receipts WHERE sent_at>=?", (now - 86400,)).fetchone()[0]


def _proposals(store, now, since):
    """Drafted replies to one-person chats, still open, made since receipts were switched on, with no receipt yet."""
    with store._lock:
        try:
            rows = store._db.execute(
                "SELECT id FROM reply_proposals WHERE state='proposed' AND created_at>=? AND expires_at>? AND "
                "chat_id NOT LIKE '%@g.us' AND id NOT IN (SELECT action_id FROM receipts) ORDER BY created_at, rowid "
                "LIMIT 10", (since, now)).fetchall()
        except Exception:   # the reply module is not loaded: nothing to show
            return []
    return [r[0] for r in rows if _showable(_proposal(store, r[0]))]


def _showable(p):
    """Only a reply to ONE person (an allowlist of id shapes, not a block of groups) whose whole text fits the receipt
    on one line: what he sees is exactly what is sent."""
    return bool(p) and bool(CHAT_ID.fullmatch(p["chat_id"] or "")) and 0 < len(p["text"] or "") <= SHOWN_MAX \
        and "\n" not in p["text"] and "\r" not in p["text"]


def _sha(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _proposal(store, pid):
    with store._lock:
        r = store._db.execute("SELECT chat_id, text, suggestion_ref, state, created_at FROM reply_proposals WHERE id=?",
                              (pid,)).fetchone()
    return dict(zip(("chat_id", "text", "why", "state", "created_at"), r)) if r else None


def _last_from_them(store, chat_id):
    """The newest message from the other side in that chat, as the hub stored it (his own data, to his own chat)."""
    with store._lock:
        rows = store._db.execute("SELECT payload FROM items WHERE key=? ORDER BY at DESC, id DESC LIMIT 20",
                                 ("wa:" + chat_id,)).fetchall()
    for (payload,) in rows:
        try:
            d = json.loads(payload)
        except ValueError:
            continue
        if not d.get("from_me") and d.get("text"):
            return d["text"]
    return ""


def proposal_text(store, ref, p):
    """The receipt of a drafted reply: reference first, who and what they wrote, the reply, the guide last."""
    name = _clean(store.chat_name("wa:" + p["chat_id"]), 40) or "צ׳אט"
    them = _clean(_last_from_them(store, p["chat_id"]), 120)
    line = "#%s 💬 %s" % (ref, name) + (": «%s»" % them if them else "")
    return line + "\n➡️ " + p["text"] + "\n" + REPLY_GUIDE   # whole, one line (_showable)


def suggest_idea(store, title, why, now):
    """Store one idea for him. At most one every IDEA_GAP; never the same title twice."""
    _ready(store)
    title, why = _clean(title, 120), _clean(why, 300)
    if not title or not why:
        raise ValueError("title and why are required")
    with store._lock:
        last = store._db.execute("SELECT MAX(created_at) FROM ideas").fetchone()[0]
        if last and now - last < IDEA_GAP:
            return {"status": "refused", "reason": "one idea a day: the last one was stored less than 20 hours ago"}
        if store._db.execute("SELECT 1 FROM ideas WHERE lower(title)=lower(?)", (title,)).fetchone():
            return {"status": "refused", "reason": "this idea was already offered"}
        iid = IDEA + secrets.token_hex(4)
        store._db.execute("INSERT INTO ideas(id, title, why, state, created_at) VALUES(?,?,?,'offered',?)", (iid, title, why, now))
    return {"status": "saved", "idea_id": iid, "note": "The hub shows it to him in his own WhatsApp chat; he answers by reaction."}


def ideas(store, now, days=365):
    """[{title, state, at}] of the ideas offered in the last days, newest first (offered, wanted, declined)."""
    _ready(store)
    with store._lock:
        rows = store._db.execute("SELECT title, state, created_at FROM ideas WHERE created_at>=? ORDER BY created_at DESC",
                                 (now - days * 86400,)).fetchall()
    return [{"title": a, "state": b, "at": datetime.fromtimestamp(c, TZ).isoformat(timespec="minutes")} for a, b, c in rows]


def idea_text(ref, row):
    return "#%s 💡 %s\n%s" % (ref, row[0], IDEA_GUIDE)


def _add_note(store, kind, text, now):
    with store._lock:
        store._db.execute("INSERT INTO notes_out(id, kind, text, created_at) VALUES(?,?,?,?)",
                          (NOTE + secrets.token_hex(4), kind, text[:500], now))


def birthday_note(store, cfg, now, run=None):
    """Once a day from BIRTHDAY_FROM: one line with today's and tomorrow's birthdays. Nothing on a day with none; a
    calendar that cannot be read is tried again on the next tick (the day is marked only after a good read)."""
    from . import birthdays
    d = datetime.fromtimestamp(now, TZ)
    day = int(d.strftime("%Y%m%d"))
    if (d.hour, d.minute) < BIRTHDAY_FROM or _meta(store, "birthday_day") == day:
        return 0
    try:
        res = birthdays.upcoming(store, cfg, now, run, 1)
    except Exception:
        return 0
    if res.get("unread"):
        return 0
    lines = []
    for b in res.get("birthdays") or []:
        name = _clean(b.get("name"), 60)
        if name and b.get("in_days") == 0:
            lines.append("🎂 היום יום ההולדת של " + name)
        elif name and b.get("in_days") == 1:
            lines.append("🎂 מחר יום ההולדת של " + name)
    if lines:
        _add_note(store, "birthday", " · ".join(lines[:6]), now)
    _set_meta(store, "birthday_day", day)
    return len(lines)


def not_sent_notes(store, now):
    """A warning for every coordinator message that was not sent, since receipts were switched on."""
    from . import problems
    seen = _meta(store, "failed_send_row")
    with store._lock:
        if seen is None:
            seen = store._db.execute("SELECT COALESCE(MAX(rowid), 0) FROM grant_sends").fetchone()[0]
            _set_meta(store, "failed_send_row", seen)
            return 0
        rows = store._db.execute("SELECT rowid, chat_id, error FROM grant_sends WHERE state='failed' AND rowid>? ORDER BY rowid",
                                 (seen,)).fetchall()
        top = store._db.execute("SELECT COALESCE(MAX(rowid), 0) FROM grant_sends").fetchone()[0]
    for rid, chat, error in rows:
        name = _clean(store.chat_name("wa:" + chat), 40) or "מישהו"
        why = why_not_sent(error)
        _add_note(store, "not_sent", "⚠️ הודעה ל" + name +
                  " לא נשלחה (" + why + "). כדאי לענות לו בעצמך", now)
    _set_meta(store, "failed_send_row", top)
    return len(rows)


def _queue(store, now, since, cfg=None):
    """A receipt row for each verified, real event change since receipts were switched on that has none yet, and
    for each open drafted reply."""
    with store._lock:
        rows = store._db.execute(
            "SELECT id FROM actions WHERE test=0 AND kind IN ('event_create','event_move','event_cancel') AND "
            "state='verified' AND at>=? AND COALESCE(rec_id,'') NOT LIKE ? AND id NOT IN (SELECT action_id FROM receipts) "
            "ORDER BY at, rowid LIMIT 20", (since, OWN + "%")).fetchall()
        for (aid,) in rows:
            while True:
                ref = secrets.token_hex(2)
                if store._db.execute("SELECT 1 FROM receipts WHERE ref=?", (ref,)).fetchone() is None:
                    break
            a = actions.get_action(store, aid)
            store._db.execute("INSERT INTO receipts(ref, action_id, tentative, made_at, state) VALUES(?,?,?,?,'waiting')",
                              (ref, aid, 1 if _tentative(a) else 0, now))
    with store._lock:
        idea_ids = [r[0] for r in store._db.execute(
            "SELECT id FROM ideas WHERE state='offered' AND created_at>=? AND id NOT IN (SELECT action_id FROM receipts) "
            "ORDER BY created_at", (since,))]
        try:
            fix_ids = [r[0] for r in store._db.execute(
                "SELECT id FROM plan_fixes WHERE state='offered' AND created_at>=? AND id NOT IN (SELECT action_id FROM receipts) "
                "ORDER BY created_at", (since,))]
        except Exception:   # the plan check is not loaded
            fix_ids = []
        note_ids = [r[0] for r in store._db.execute(
            "SELECT id FROM notes_out WHERE created_at>=? AND id NOT IN (SELECT action_id FROM receipts) ORDER BY created_at",
            (since,))]
    props = _proposals(store, now, since) + idea_ids + note_ids + fix_ids
    if (cfg or {}).get("suggest_channel") == "claude":   # these go to the Claude app instead (suggest.py), except a
        props = [p for p in props if str(p).startswith(PROPOSAL)]   # draft to another person: his 👍 here sends it
    with store._lock:
        for pid in props:
            while True:
                ref = secrets.token_hex(2)
                if store._db.execute("SELECT 1 FROM receipts WHERE ref=?", (ref,)).fetchone() is None:
                    break
            store._db.execute("INSERT INTO receipts(ref, action_id, tentative, made_at, state) VALUES(?,?,0,?,'waiting')",
                              (ref, pid, now))
    return len(rows) + len(props)


def whatsapp_on(cfg):
    """True only when `whatsapp_receipts` is true. Off by default since he asked (owner 2026-12-07: "remove the
    whatsapp msgs I get on personal, I don't like them"): nothing is sent to his own chat."""
    return cfg.get("whatsapp_receipts") is True


def _deliver(store, cfg, now, send, connect=None):
    out = {"sent": 0}
    if not whatsapp_on(cfg):
        with store._lock:
            store._db.execute("UPDATE receipts SET state='off' WHERE state='waiting'")
        return out
    with store._lock:
        store._db.execute("UPDATE receipts SET state='expired' WHERE state='waiting' AND made_at<?", (now - KEEP,))
        rows = store._db.execute("SELECT ref, action_id FROM receipts WHERE state='waiting' ORDER BY made_at, rowid LIMIT ?",
                                 (MAX_PER_TICK,)).fetchall()
    if not rows or not grants.in_window(now):
        return out
    for ref, aid in rows:
        if _sent_today(store, now) >= MAX_PER_DAY:
            break
        if aid.startswith(FIX):
            with store._lock:
                row = store._db.execute("SELECT text, move, state FROM plan_fixes WHERE id=?", (aid,)).fetchone()
            if row is None or row[2] != "offered":
                _state(store, ref, "expired")
                continue
            body = "#%s \U0001F5D3\ufe0f %s\n%s" % (ref, row[0], FIX_GUIDE_MOVE if row[1] else FIX_GUIDE_TEXT)
        elif aid.startswith(NOTE):
            with store._lock:
                row = store._db.execute("SELECT text FROM notes_out WHERE id=?", (aid,)).fetchone()
            if row is None:
                _state(store, ref, "expired")
                continue
            body = "#%s %s\n%s" % (ref, row[0], NOTE_GUIDE)
        elif aid.startswith(IDEA):
            with store._lock:
                row = store._db.execute("SELECT title, state FROM ideas WHERE id=?", (aid,)).fetchone()
            if row is None or row[1] != "offered":
                _state(store, ref, "expired")
                continue
            body = idea_text(ref, row)
        elif aid.startswith(PROPOSAL):
            p = _proposal(store, aid)
            if p is None or p["state"] != "proposed" or not _showable(p):   # sent, dropped or expired since
                _state(store, ref, "expired")
                continue
            body = proposal_text(store, ref, p)
            with store._lock:   # the exact text he will see; the thumbs-up sends only that
                store._db.execute("UPDATE receipts SET shown_sha=? WHERE ref=?", (_sha(p["text"]), ref))
        else:
            a = actions.get_action(store, aid)
            if a is None or a["state"] != "verified":   # undone or failed since: nothing to tell
                _state(store, ref, "expired")
                continue
            body = text_for(ref, a)
        with store._lock:   # the intent is written before the send: a crash in between never sends twice
            store._db.execute("UPDATE receipts SET state='sending', sent_at=? WHERE ref=?", (now, ref))
        try:
            r = _send(cfg, body, send)
        except Exception as e:
            r = {"ok": False, "uncertain": True, "error": type(e).__name__}
        r = r if isinstance(r, dict) else {"ok": False, "uncertain": True}
        if r.get("ok") is True:
            _state(store, ref, "sent")
            out["sent"] += 1
            _remember_id(store, cfg, ref, connect)
        elif r.get("uncertain"):
            _state(store, ref, "uncertain")   # it may have gone out: never sent again, a reaction on it still counts
        else:
            _state(store, ref, "failed")
            try:
                from . import problems
                problems.record(store, "receipt:not_sent", now)
            except Exception:
                pass
            break   # the guard refused: do not hammer it with the next ones in the same tick
    return out


def wa_id_of(cfg, ref, connect=None):
    """The WhatsApp id of the receipt `#ref` in his own chat, from the bridge's message cache; None when not there yet."""
    chats = owner_chats(cfg)
    if not chats:
        return None
    try:
        db = _bridge(cfg, connect)
    except Exception:
        return None
    try:
        r = db.execute("SELECT message_id FROM messages WHERE from_me=1 AND body LIKE ? AND chat_id IN (%s) "
                       "ORDER BY timestamp DESC LIMIT 1" % ",".join("?" * len(chats)), ["#%s %%" % ref] + chats).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    wid = str(r[0]).rsplit("_", 1)[-1] if r and r[0] else ""
    return wid if re.fullmatch(r"[0-9A-Za-z]{6,64}", wid) else None


def _remember_id(store, cfg, ref, connect=None):
    wid = wa_id_of(cfg, ref, connect)
    if wid:
        with store._lock:
            store._db.execute("UPDATE receipts SET wa_id=? WHERE ref=? AND wa_id IS NULL", (wid, ref))
    return wid


def _state(store, ref, state, result=None):
    with store._lock:
        if result is None:
            store._db.execute("UPDATE receipts SET state=? WHERE ref=?", (state, ref))
        else:
            store._db.execute("UPDATE receipts SET state=?, result=? WHERE ref=?", (state, result, ref))


def _note(store, cfg, now, send, ref, text):
    """A short follow-up line in his own chat (no guide: there is nothing to answer). Never repeated."""
    if not whatsapp_on(cfg) or not grants.in_window(now) or _sent_today(store, now) >= MAX_PER_DAY * 2:
        return False
    try:
        r = _send(cfg, "#%s %s" % (ref, text), send)
    except Exception:
        return False
    return isinstance(r, dict) and r.get("ok") is True


def _reason(store, a):
    """What the run said when it reported this change (its `reason` for the chat), links removed."""
    with store._lock:
        r = store._db.execute("SELECT detail FROM outcomes WHERE key=? AND at>=? ORDER BY at, id LIMIT 1",
                              (a["key"], a["at"] - 5)).fetchone()
    return _clean(r[0] if r else "", 300)


def finalize(store, cfg, ref, a, now, run=None):
    """His 👍 on a tentative event: the ❓ leaves its title. Only an event with no guests (a tentative one has none)."""
    run = run or subprocess_run
    cal = (a["after"] or {}).get("calendar") or "personal"
    if a["kind"] == "event_cancel" or not a["target"]:
        return "nothing to make final"
    live = gcal_write.get_event(cfg, a["target"], run, calendar=cal)
    if live is None:
        return "the event is gone"
    was = live.get("summary") or ""
    title = was.lstrip().lstrip("❓").strip()
    if title == was or not title:
        return "already final"
    if any(isinstance(g, dict) and not g.get("self") for g in live.get("attendees") or []):
        return "has guests: not changed"
    before = {"calendar": cal, "summary": was, "start": (live.get("start") or {}).get("dateTime"),
              "end": (live.get("end") or {}).get("dateTime"), "location": live.get("location") or "", "guests": [],
              "description": live.get("description") or ""}
    aid = actions.new_action(store, "event_move", now, None, a["key"], OWN + ref, False, a["target"], before,
                             dict(before, summary=title))   # under the chat's key: its open event is final from now
    gcal_write.patch_event(cfg, a["target"], {"summary": title}, run, calendar=cal, send_updates="none")
    actions.set_state(store, aid, "written", now)
    got = gcal_write.get_event(cfg, a["target"], run, calendar=cal) or {}
    if (got.get("summary") or "") != title:
        actions.set_state(store, aid, "failed", now, error="read-back differs from what was written")
        return "failed: read-back differs"
    actions.set_state(store, aid, "verified", now)
    return "final"


def _drop(store, pid, now):
    with store._lock:
        store._db.execute("UPDATE reply_proposals SET state='declined', error='he said no' WHERE id=? AND state='proposed'",
                          (pid,))


def _apply_reply(store, cfg, ref, pid, what, now, send, reply_send):
    """His reaction on a drafted reply. Thumbs-up: the hub sends the stored text, through reply.py's own checks."""
    from . import reply
    p = _proposal(store, pid)
    if p is None:
        return "unknown proposal"
    name = _clean(store.chat_name("wa:" + p["chat_id"]), 40)
    if what == "final":   # the thumbs-up
        with store._lock:
            shown = store._db.execute("SELECT shown_sha FROM receipts WHERE ref=?", (ref,)).fetchone()
        if not _showable(p):
            return "not a one-person chat or not shown whole: never sent from a reaction"
        if not shown or shown[0] != _sha(p["text"]):
            return "the text differs from what he saw: not sent"
        try:   # his reaction is the approval; the 2-minute wait guards a run that proposes and sends at once
            reply.send_approved(store, dict(cfg, reply_min_age_seconds=0), pid, now, send=reply_send)
        except ValueError as e:
            _note(store, cfg, now, send, ref, "לא נשלח: " + _clean(str(e), 120))
            return "not sent: " + str(e)[:80]
        _note(store, cfg, now, send, ref, "✅ נשלח ל" + (name or "צ׳אט"))
        return "sent"
    if what in ("undo", "ignore"):
        _drop(store, pid, now)
        return "dropped"
    if what == "why":
        _note(store, cfg, now, send, ref, "💬 " + (_clean(p["why"], 300) or "לא נשמרה סיבה"))
        return "explained"
    return what


def _apply_idea(store, cfg, ref, iid, what, now, send):
    with store._lock:
        row = store._db.execute("SELECT why, state FROM ideas WHERE id=?", (iid,)).fetchone()
    if row is None:
        return "unknown idea"
    if what in ("final", "undo", "ignore"):
        state = "wanted" if what == "final" else "declined"
        with store._lock:
            store._db.execute("UPDATE ideas SET state=?, answered_at=? WHERE id=?", (state, now, iid))
        if state == "wanted":
            _note(store, cfg, now, send, ref, "👍 רשמתי. זה יופיע בסיכום השבועי")
        return state
    if what == "why":
        _note(store, cfg, now, send, ref, "💬 " + _clean(row[0], 300))
        return "explained"
    return what


def _apply_fix(store, cfg, ref, fid, what, now, send, run):
    from . import plancheck
    with store._lock:
        row = store._db.execute("SELECT issue_id, text FROM plan_fixes WHERE id=?", (fid,)).fetchone()
    if row is None:
        return "unknown fix"
    if what == "final":
        res = plancheck.apply_offered(store, cfg, fid, now, run)
        _note(store, cfg, now, send, ref, "\u2705 \u05d1\u05d5\u05e6\u05e2" if res in ("moved", "noted") else
              "\u05dc\u05d0 \u05d1\u05d5\u05e6\u05e2: " + _clean(res, 80))
        return res
    if what in ("undo", "ignore"):
        plancheck.drop(store, fid)
        return "dropped"
    if what == "why":
        kind, facts, _ = plancheck._issue(store, row[0])
        _note(store, cfg, now, send, ref, "\U0001F4AC " + (_clean(plancheck.describe(kind, facts), 300) if kind else ""))
        return "explained"
    return what


def _apply(store, cfg, ref, aid, tentative, what, now, send, run, reply_send=None):
    if aid.startswith(FIX):
        return _apply_fix(store, cfg, ref, aid, what, now, send, run)
    if aid.startswith(NOTE):
        return what if what in ("good", "ignore") else "no action on a note"
    if aid.startswith(IDEA):
        return _apply_idea(store, cfg, ref, aid, what, now, send)
    if aid.startswith(PROPOSAL):
        return _apply_reply(store, cfg, ref, aid, what, now, send, reply_send)
    a = actions.get_action(store, aid)
    if a is None:
        return "unknown action"
    title = _clean(((a["before"] if a["kind"] == "event_cancel" else a["after"]) or {}).get("summary"), 80)
    if what == "undo":
        r = actions.undo(store, cfg, aid, now, run)
        ok = isinstance(r, dict) and r.get("status") == "done"
        _note(store, cfg, now, send, ref, ("↩️ בוטל: " if ok else
                                           "לא הצלחתי לבטל: ") + title)
        return "undone" if ok else "undo " + str((r or {}).get("status") or "failed")
    if what == "final":
        if not tentative:
            return "not tentative: nothing to make final"
        res = finalize(store, cfg, ref, a, now, run)
        if res == "final":
            _note(store, cfg, now, send, ref, "✅ סופי: " + title.lstrip("❓").strip())
        return res
    if what == "why":
        why = _reason(store, a)
        _note(store, cfg, now, send, ref, "\U0001F4AC " + (why or "לא נשמרה סיבה"))
        return "explained" if why else "no reason stored"
    return what   # good / ignore: written down, nothing else happens


def _bridge(cfg, connect):
    return connect() if connect else sqlite3.connect(
        "file:%s?mode=ro" % os.path.expanduser(cfg["bridge_db"]), uri=True, timeout=10)


def last_row(cfg, connect=None):
    """The newest rowid of the bridge's message table (the place to start following reactions from), None if unreadable."""
    try:
        db = _bridge(cfg, connect)
    except Exception:
        return None
    try:
        return db.execute("SELECT COALESCE(MAX(rowid), 0) FROM event_inbox_incoming").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        db.close()


def read_reactions(cfg, after, connect=None):
    """(rows, newest): rows = [(emoji, ref, wa_id)] of HIS reactions in HIS own chat with a rowid above `after`, in the
    order the bridge stored them (ref from a quoted `#ref`, wa_id from the bridge's ` msg:<id>`; either may be None);
    newest = the highest rowid looked at (`after` when nothing new or unreadable)."""
    chats = owner_chats(cfg)
    if not chats:
        return [], after
    try:
        db = _bridge(cfg, connect)
    except Exception:
        return [], after
    try:
        rows = db.execute(
            "SELECT rowid, body_snippet FROM event_inbox_incoming WHERE from_me=1 AND message_id LIKE 'react:%%' "
            "AND rowid>? AND chat_id IN (%s) ORDER BY rowid" % ",".join("?" * len(chats)), [after] + chats).fetchall()
    except sqlite3.Error:
        return [], after
    finally:
        db.close()
    out, newest = [], after
    for rid, body in rows:
        newest = max(newest, rid)
        m = REACTED.match(body or "")
        if m:
            target = TARGET.search(body)
            out.append((m.group(1).replace("\ufe0f", "").strip(), m.group(2), target.group(1) if target else None))
    return out, newest


def on_tick(store, cfg, secrets_, now, send=None, run=None, connect=None, reply_send=None):
    if not enabled(cfg):
        return None
    _ready(store)
    since = _meta(store, "since")
    if since is None:   # switched on now: older changes get no receipt
        since = now
        _set_meta(store, "since", now)
    # Birthday notes only when switched on (owner 2026-12-07: "I don't need that if it's written already on my calendar").
    out = {"birthdays": birthday_note(store, cfg, now, run) if cfg.get("birthday_notes") is True else 0,
           "not_sent": not_sent_notes(store, now)}
    out["queued"] = _queue(store, now, since, cfg)
    out.update(_deliver(store, cfg, now, send, connect))
    with store._lock:   # a read-back that landed late: look for the id again for an hour
        late = [r[0] for r in store._db.execute("SELECT ref FROM receipts WHERE wa_id IS NULL AND state IN ('sent','uncertain') "
                                                "AND sent_at>=?", (now - FIND_ID_FOR,))]
    for ref in late:
        _remember_id(store, cfg, ref, connect)
    seen = _meta(store, "seen_row")
    if seen is None:   # start from the bridge's newest row: reactions from before the switch-on never count
        seen = last_row(cfg, connect)
        if seen is None:
            out["reactions"] = 0   # the bridge could not be read: try again next tick
            return out
        _set_meta(store, "seen_row", seen)
    rows, newest = read_reactions(cfg, seen, connect)
    acted = 0
    for emoji, ref, wid in rows:
        what = MEANING.get(emoji)
        if what is None:
            continue
        with store._lock:
            r = None
            if wid:
                r = store._db.execute("SELECT action_id, tentative, state, reaction, ref FROM receipts WHERE wa_id=?", (wid,)).fetchone()
            if r is None and ref:
                r = store._db.execute("SELECT action_id, tentative, state, reaction, ref FROM receipts WHERE ref=?", (ref,)).fetchone()
            if r is not None:
                ref = r[4]
            done = (r[3] or "").split(",") if r else []
            if r is None or r[2] not in ("sent", "uncertain") or "undo" in done or what in done:
                continue   # not a receipt of the hub, closed by an undo, or this kind already acted on it
            store._db.execute("UPDATE receipts SET reaction=?, reacted_at=? WHERE ref=?",
                              (",".join([d for d in done if d] + [what]), now, ref))
        try:
            res = _apply(store, cfg, ref, r[0], bool(r[1]), what, now, send, run, reply_send)
        except Exception as e:
            res = "failed: " + type(e).__name__
        with store._lock:
            store._db.execute("UPDATE receipts SET result=? WHERE ref=?", (str(res)[:120], ref))
        acted += 1
    _set_meta(store, "seen_row", newest)
    out["reactions"] = acted
    return out


def week(store, days, now):
    """How he answered the receipts of the last days: {sent, answered: {undo: n, final: n, why: n, good: n, ignore: n}}."""
    _ready(store)
    with store._lock:
        sent = store._db.execute("SELECT COUNT(*) FROM receipts WHERE sent_at>=? AND state IN ('sent','uncertain')",
                                 (now - days * 86400,)).fetchone()[0]
        rows = store._db.execute("SELECT reaction FROM receipts WHERE reacted_at>=?", (now - days * 86400,)).fetchall()
    answered = {}
    for (kinds,) in rows:
        for k in (kinds or "").split(","):
            if k:
                answered[k] = answered.get(k, 0) + 1
    return {"sent": sent, "answered": answered}


def health(store, now):
    _ready(store)
    with store._lock:
        rows = store._db.execute("SELECT state, COUNT(*) FROM receipts WHERE made_at>=? GROUP BY 1", (now - 86400,)).fetchall()
    return {"last_24h": {k: n for k, n in rows}}


def _t_idea(hub, args):
    return suggest_idea(hub.store, args["title"], args["why"], hub.now())


TOOLS = [
    {"name": "suggest_idea", "hub_name": "hub_suggest_idea", "fn": _t_idea,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
     "description": "Mac hub: offer him ONE new thing his agent could do for him (title: one short line in Hebrew, "
                    "first person from the agent, e.g. 'לסכם לך כל ערב מה נקבע היום'; why: one sentence from what you "
                    "saw in the period). The hub shows it to him and he answers. At most one "
                    "every 20 hours and never a title offered before (see `ideas` in hub_week_review). Nothing is built "
                    "or switched on by it.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["title", "why"],
                     "properties": {"title": {"type": "string", "maxLength": 120}, "why": {"type": "string", "maxLength": 300}}}},
]
