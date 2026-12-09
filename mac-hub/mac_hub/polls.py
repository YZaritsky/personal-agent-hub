"""Availability polls in WhatsApp groups (owner 2026-11-24: "check my calendar, see availability, and vote").

A poll reaches the hub as a WhatsApp item whose payload carries `poll` = {question, options, multi} (the bridge's
event_inbox_polls table, joined by whatsapp.py). When it is posted in a group he is active in (he wrote or reacted
there in the last `poll_active_days`, default 30), the listener run gets it under `polls` on the chat's batch item and
answers it with `hub_poll_vote`. The run only maps each option to a time slot; this module decides:

  - the chat is a group, the evidence batch holds it, he is active in it, it is not Zohar's, and it is not an
    army or reserve-duty group (owner 2026-11-25: its name holds one of `poll_exclude_words`, or its id is in
    `poll_excluded_chats`);
  - the poll is a stored poll of that chat, at most 7 days old, and the hub has not answered it before
    (the bridge itself refuses a poll he already voted in by hand: his own vote is never replaced);
  - every option named is an option of that poll; a slot has an offset, lies ahead, and ends after it starts;
  - FREE is decided here, from all his calendars (grants.travel_clash: a collision, or less than the travel buffer
    around an event elsewhere; a calendar that cannot be read refuses the whole vote);
  - the vote is the free options (the first free one on a one-answer poll); when none is free, the `none_option`
    the run named (the poll's own "cannot come" line), else nothing is sent (status none_free);
  - 08:00-22:00 only, at most MAX_PER_DAY votes a day, a test batch is a dry run.

Nothing but a vote can be sent from here: no text of the run reaches WhatsApp. The send goes through the Hermes
WhatsApp guard (wa_send.vote), like every other send of the hub.
"""
import json
import re
from datetime import datetime

from . import actions, calendars, grants, wa_send
from .actions import TZ, check_evidence, is_test_batch, new_action, zohar_hit, parse_aware, set_state

ACTIVE_DAYS, MAX_AGE, MAX_PER_DAY, MAX_AHEAD = 30, 7 * 86400, 6, 120 * 86400
GROUP = "@g.us"
# Army and reserve duty (miluim) groups are never answered (owner 2026-11-25). Matched in the group's name.
EXCLUDE_WORDS = ("מילואים", "מילואימ", "פלוגה", "פלוגת", "גדוד", "חטיבה", "חטיבת", "צבא", "צה\"ל",
                 "צהל", "סדיר", "צו 8", "miluim", "army", "idf", "reserve duty", "reserves", "battalion", "platoon")
NOTE = ("Polls of this group that the hub has not answered. When a poll asks when he can come (its options are days "
        "or hours), call hub_poll_vote once with EVERY option that names a time and the slot it means; the hub reads "
        "his calendars and votes for the free ones. Any other poll: leave it.")


def _refuse(reason):
    return {"action_id": None, "status": "refused", "reason": reason}


def active(store, cfg, key, now):
    """True when he wrote or reacted in this chat in the last poll_active_days."""
    since = now - int(cfg.get("poll_active_days", ACTIVE_DAYS)) * 86400
    with store._lock:
        rows = store._db.execute("SELECT payload FROM items WHERE key=? AND at>=?", (key, since)).fetchall()
    return any(json.loads(p).get("from_me") for (p,) in rows)


def excluded(store, cfg, key):
    """True for a group he ruled out: an id in poll_excluded_chats, or a name holding one of poll_exclude_words."""
    if key in (cfg.get("poll_excluded_chats") or []) or key[3:] in (cfg.get("poll_excluded_chats") or []):
        return True
    name = (store.chat_name(key) or "").lower()
    for w in (cfg.get("poll_exclude_words") or EXCLUDE_WORDS):
        w = w.lower()   # a number ("210") must stand alone, so "2100" or a phone number does not match
        if re.search(r"(?<!\d)%s(?!\d)" % re.escape(w), name) if w.isdigit() else w in name:
            return True
    return False


def _poll_of(payload):
    p = (payload or {}).get("poll")
    if not isinstance(p, dict) or not isinstance(p.get("options"), list):
        return None
    options = [o for o in p["options"] if isinstance(o, str) and o]
    return {"question": str(p.get("question") or ""), "options": options, "multi": bool(p.get("multi"))} if options else None


def _answered(store, poll_id):
    with store._lock:
        return store._db.execute(
            "SELECT 1 FROM actions WHERE kind='poll_vote' AND target=? AND test=0 AND state IN "
            "('intent','written','verified','uncertain')", (poll_id,)).fetchone() is not None


def open_polls(store, cfg, key, now):
    """The polls of a group he is active in that the hub has not answered: [{poll_id, at, question, options, multi}]."""
    if (not key.startswith("wa:") or not key.endswith(GROUP) or excluded(store, cfg, key)
            or not active(store, cfg, key, now)):
        return []
    with store._lock:
        rows = store._db.execute("SELECT native_id, at, payload FROM items WHERE key=? AND at>=? ORDER BY at",
                                 (key, now - MAX_AGE)).fetchall()
    out = []
    for native_id, at, payload in rows:
        poll = _poll_of(json.loads(payload))
        if poll and not _answered(store, native_id):
            out.append(dict(poll, poll_id=native_id, at=datetime.fromtimestamp(at, TZ).isoformat(timespec="seconds")))
    return out


def wants_run(store, cfg, key, items, now):
    """A new poll in a group he is active in is worth a run, whatever its words (used by the listener's filter)."""
    return (key.endswith(GROUP) and any(_poll_of(i.get("payload")) for i in items) and not excluded(store, cfg, key)
            and active(store, cfg, key, now))


def decorate_item(store, item, now, cfg=None):
    key = str(item.get("key") or "")
    polls = open_polls(store, cfg or {}, key, now) if key.startswith("wa:") else []
    return {"polls": polls, "polls_note": NOTE} if polls else {}


def votes_today(store, now):
    day = datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with store._lock:
        return store._db.execute(
            "SELECT COUNT(*) FROM actions WHERE kind='poll_vote' AND test=0 AND at>=? AND state IN "
            "('intent','written','verified','uncertain')", (int(day.timestamp()),)).fetchone()[0]


def poll_vote(store, cfg, args, now, run=None, vote=None):
    """Answer one availability poll, or refuse. See the module text. `vote(chat_id, poll_id, options) -> wa_send
    dict` and `run` (the gws runner) are injectable."""
    key, batch_id, poll_id = args.get("key"), args.get("batch_id"), args.get("poll_id")
    slots, none_option = args.get("options"), args.get("none_option")
    if not (isinstance(key, str) and key.startswith("wa:") and key.endswith(GROUP)):
        return _refuse("polls are answered in group chats only")
    if not isinstance(poll_id, str) or not poll_id:
        raise ValueError("poll_id is the poll's id from `polls`")
    if not isinstance(slots, list) or not slots or not all(isinstance(s, dict) for s in slots):
        raise ValueError("options is a list of {option, start, end}")
    why, rows = check_evidence(store, batch_id, key, now)
    if why:
        return _refuse(why)
    if zohar_hit(cfg, key, rows):
        return _refuse("zohar")
    if excluded(store, cfg, key):
        return _refuse("an army or reserve-duty group (excluded)")
    if not active(store, cfg, key, now):
        return _refuse("he is not active in this group")
    with store._lock:
        row = store._db.execute("SELECT at, payload FROM items WHERE key=? AND native_id=?", (key, poll_id)).fetchone()
    poll = _poll_of(json.loads(row[1])) if row else None
    if poll is None:
        return _refuse("no such poll in this chat")
    if now - row[0] > MAX_AGE:
        return _refuse("the poll is older than 7 days")
    if _answered(store, poll_id):
        return _refuse("the hub already answered this poll")
    names = [s.get("option") for s in slots]
    if len(set(names)) != len(names) or any(n not in poll["options"] for n in names):
        return _refuse("an option that is not in the poll (or named twice)")
    if none_option is not None and (none_option not in poll["options"] or none_option in names):
        return _refuse("none_option is not a separate option of the poll")
    parsed = []
    for s in slots:
        a, b = parse_aware(s.get("start")), parse_aware(s.get("end"))
        if a is None or b is None:
            return _refuse("date-time without an offset")
        if b <= a:
            return _refuse("end is not after start")
        if int(a.timestamp()) < now:
            return _refuse("a slot that already started")
        if int(a.timestamp()) > now + MAX_AHEAD:
            return _refuse("a slot more than 120 days ahead")
        parsed.append((s["option"], s["start"], s["end"]))
    test = is_test_batch(store, batch_id)
    if not test:
        if not grants.in_window(now):
            return _refuse("outside 08:00–22:00")
        if votes_today(store, now) >= MAX_PER_DAY:
            return _refuse("%d poll votes today already" % MAX_PER_DAY)
    free, busy = [], {}
    for option, start, end in parsed:   # a test batch never reaches gws: every slot counts as free
        clash = None if test else grants.travel_clash(cfg, start, end, "", run)
        if clash == "could not read the calendar around the slot":
            return _refuse(clash)
        if clash:
            busy[option] = clash
        else:
            free.append(option)
    order = {o: n for n, o in enumerate(poll["options"])}
    free.sort(key=order.get)
    chosen = free if poll["multi"] else free[:1]
    if not chosen and none_option is not None:
        chosen = [none_option]
    after = {"chat": key, "question": poll["question"][:200], "voted": chosen, "busy": busy, "multi": poll["multi"]}
    if not chosen:
        return {"action_id": None, "status": "none_free", "busy": busy,
                "reason": "busy in every option and the poll has no cannot-come line: nothing was sent"}
    if test:
        aid = new_action(store, "poll_vote", now, batch_id, key, None, True, poll_id, None, after, state="verified")
        return {"action_id": aid, "status": "dry_run", "voted": chosen, "busy": busy}
    aid = new_action(store, "poll_vote", now, batch_id, key, None, False, poll_id, None, after)
    vote = vote or (lambda c, m, o: wa_send.vote(c, m, o, cfg=cfg))
    try:
        r = vote(key[3:], poll_id, chosen)
    except Exception as e:
        r = {"ok": False, "uncertain": True, "error": type(e).__name__}
    r = r if isinstance(r, dict) else {"ok": False, "uncertain": True, "error": "bad adapter result"}
    if r.get("ok") is True:
        set_state(store, aid, "verified", now)
        return {"action_id": aid, "status": "done", "voted": chosen, "busy": busy}
    if r.get("uncertain"):
        set_state(store, aid, "uncertain", now, error=r.get("error"))
        return {"action_id": aid, "status": "failed", "reason": "the vote may have gone out; do not vote again"}
    set_state(store, aid, "failed", now, error=r.get("error"))
    return {"action_id": aid, "status": "failed", "reason": str(r.get("error"))[:200]}


def _t_vote(hub, args):
    return poll_vote(hub.store, hub.cfg, args, hub.now(), hub.run)


S = {"type": "string"}
TOOLS = [
    {"name": "poll_vote", "hub_name": "hub_poll_vote", "fn": _t_vote,
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
     "description": "Mac hub: answer ONE availability poll in a WhatsApp group he is active in, from his calendars. "
                    "Needs evidence (batch_id and the group's wa: key) and the poll_id from the item's `polls`. "
                    "options: EVERY poll option that names a time, each {option (exact text), start, end} (ISO 8601 "
                    "with offset: the slot that option means). The hub checks both calendars itself and votes for "
                    "the free options (one option on a one-answer poll). none_option: the poll's own 'cannot come' "
                    "line, voted only when he is free in none. Returns status done (voted, busy), none_free (nothing "
                    "sent), refused (reason; do not retry), failed, or dry_run (test batch).",
     "inputSchema": {"type": "object", "required": ["batch_id", "key", "poll_id", "options"],
                     "additionalProperties": False,
                     "properties": {"batch_id": S, "key": S, "poll_id": S, "none_option": S,
                                    "options": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                                        "type": "object", "required": ["option", "start", "end"],
                                        "additionalProperties": False,
                                        "properties": {"option": S, "start": S, "end": S}}}}}},
]
