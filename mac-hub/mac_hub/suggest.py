"""Suggestions in the Claude app (owner 2026-12-06: "I don't get push notifications from WhatsApp messages sent from my
user to me, that's why I want it on Claude"; each suggestion in 3 paragraphs: what it is about, the context and why
now, the suggestion).

With cfg `suggest_channel: "claude"` the hub stops writing fixes, ideas, drafted replies and notes to his own WhatsApp
chat (receipts.py). They wait here instead, and the hub wakes the Heartbeat task with the fixed text `SUGGEST`; the run
reads `hub_suggestions`, writes them as its reply (three short paragraphs each) and sends one push. He answers in
words in that conversation, and the run acts with the hub's guarded tools.

Guards, in code (research 06.12: false alarms are what makes a proactive assistant annoying):
  - at most MAX_PER_DAY suggestions (fixes, ideas, replies) shown a day; notes (a birthday, a message not sent) do not
    count but come in the same wake;
  - wakes only 08:00-21:00, at most MAX_WAKES a day, at least WAKE_GAP apart, and only for something not shown yet;
  - an item counts as shown only after the run says so (`hub_suggestions_shown`), and his approval can act only in a
    LATER turn: `hub_apply_fix` and `hub_idea_answer` need the item shown at least APPROVE_AFTER seconds before
    (a run cannot show and approve in one breath). The hub cannot see his messages in the Claude app, so this only
    covers changes that touch nobody else (his own events with no guests, ideas). A drafted message to another person
    is sent only on his 👍 in his WhatsApp chat, which the hub reads itself (security review 06.12).
"""
import json
from datetime import datetime

from .actions import TZ

SCHEMA = """
CREATE TABLE IF NOT EXISTS suggestions_shown(item_id TEXT PRIMARY KEY, kind TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS suggest_meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS idea_answers(id INTEGER PRIMARY KEY AUTOINCREMENT, idea_id TEXT NOT NULL, answer TEXT NOT NULL,
  words TEXT, at INTEGER NOT NULL);
"""
MAX_PER_DAY, MAX_WAKES, WAKE_GAP, APPROVE_AFTER = 2, 3, 90 * 60, 120
HOURS = (8, 21)
TASK = "heartbeat"


def _ready(store):
    if not getattr(store, "_suggest_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
        store._suggest_ready = True


def on(cfg):
    from . import receipts
    return cfg.get("suggest_channel") == "claude" and receipts.enabled(cfg)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="minutes")


def _q(store, sql, args=()):
    try:
        with store._lock:
            return store._db.execute(sql, args).fetchall()
    except Exception:   # a module that is not loaded: nothing of that kind
        return []


def _shown_today(store, now):
    d = datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with store._lock:
        return store._db.execute("SELECT COUNT(*) FROM suggestions_shown WHERE kind!='note' AND at>=?",
                                 (int(d.timestamp()),)).fetchone()[0]


def pending(store, cfg, now):
    """[{item_id, kind, ...facts}] not shown yet: fixes, ideas and drafted replies (only as many as today's cap
    leaves), then notes. Facts are his own data, quoted."""
    from . import plancheck
    _ready(store)
    shown = {r[0] for r in _q(store, "SELECT item_id FROM suggestions_shown")}
    room = max(0, MAX_PER_DAY - _shown_today(store, now))
    out = []
    for fid, iid, text, move in _q(store, "SELECT id, issue_id, text, move FROM plan_fixes WHERE state='offered' AND created_at>=? "
                                          "ORDER BY created_at", (now - 2 * 86400,)):
        if fid in shown:
            continue
        kind, facts, state = plancheck._issue(store, iid)
        if state != "open":
            continue
        item = {"item_id": fid, "kind": "fix", "issue_id": iid, "problem": plancheck.describe(kind, facts),
                "suggested": text, "events": [{k: facts[x][k] for k in ("title", "location", "event_id", "calendar")} |
                                              ({"location": ""} if facts[x].get("private") else {}) |
                                              {"start": _iso(facts[x]["start"]), "end": _iso(facts[x]["end"]),
                                               "can_move": facts[x]["movable"]} for x in ("a", "b")]}
        if move:
            mv = json.loads(move)
            item["move"] = {"event_id": mv["event_id"], "new_start": _iso(mv["start"]), "new_end": _iso(mv["end"])}
        for k in ("gap_minutes", "travel_minutes"):
            if k in facts:
                item[k] = facts[k]
        out.append(item)
    for iid, title, why in _q(store, "SELECT id, title, why FROM ideas WHERE state='offered' ORDER BY created_at"):
        if iid not in shown:
            out.append({"item_id": iid, "kind": "idea", "title": title, "why": why})
    for pid, chat, text, why in _q(store, "SELECT id, chat_id, text, suggestion_ref FROM reply_proposals WHERE state='proposed' "
                                          "AND expires_at>? ORDER BY created_at", (now,)):
        if pid not in shown and not chat.endswith("@g.us"):
            out.append({"item_id": pid, "kind": "reply", "to": store.chat_name("wa:" + chat) or "", "draft": text, "why": why})
    asks = [o for o in out if o["kind"] != "note"][:room]
    notes = [{"item_id": nid, "kind": "note", "text": text}
             for nid, text in _q(store, "SELECT id, text FROM notes_out WHERE created_at>=? ORDER BY created_at", (now - 86400,))
             if nid not in shown]
    return asks + notes


def mark_shown(store, item_ids, now, cfg=None):
    """Only items `pending` returns now can be marked (no group chat, nothing not offered, nothing over today's cap)."""
    _ready(store)
    if cfg is not None:
        allowed = {x["item_id"] for x in pending(store, cfg, now)}
        item_ids = [i for i in item_ids or [] if i in allowed]
    kinds = {"fix_": "fix", "idea_": "idea", "prop_": "reply", "note_": "note"}
    n = 0
    with store._lock:
        for i in item_ids or []:
            kind = next((v for k, v in kinds.items() if str(i).startswith(k)), None)
            if kind and store._db.execute("INSERT OR IGNORE INTO suggestions_shown(item_id, kind, at) VALUES(?,?,?)",
                                          (str(i), kind, now)).rowcount:
                n += 1
    return {"status": "saved", "marked": n}


def shown_at(store, item_id):
    _ready(store)
    r = _q(store, "SELECT at FROM suggestions_shown WHERE item_id=?", (item_id,))
    return r[0][0] if r else None


def approvable(store, item_id, now):
    """True when the item was shown to him in the Claude app at least APPROVE_AFTER seconds ago."""
    at = shown_at(store, item_id)
    return at is not None and now - at >= APPROVE_AFTER


def answer_idea(store, idea_id, answer, words, now):
    _ready(store)
    if answer not in ("wanted", "declined"):
        raise ValueError("answer is wanted or declined")
    if not approvable(store, idea_id, now):
        return {"status": "refused", "reason": "only after he saw it in the Claude app and answered"}
    with store._lock:
        if store._db.execute("UPDATE ideas SET state=?, answered_at=? WHERE id=? AND state='offered'", (answer, now, idea_id)).rowcount != 1:
            return {"status": "refused", "reason": "no such open idea"}
        store._db.execute("INSERT INTO idea_answers(idea_id, answer, words, at) VALUES(?,?,?,?)",
                          (idea_id, answer, " ".join(str(words or "").split())[:500] or None, now))
    return {"status": "saved"}


def _meta(store, k, default=None):
    with store._lock:
        r = store._db.execute("SELECT v FROM suggest_meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def _set_meta(store, k, v):
    with store._lock:
        store._db.execute("INSERT INTO suggest_meta(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def on_tick(store, cfg, secrets_, now, fire=None):
    if not on(cfg):
        return None
    _ready(store)
    d = datetime.fromtimestamp(now, TZ)
    if not HOURS[0] <= d.hour < HOURS[1]:
        return {"woke": False, "why": "quiet hours"}
    items = pending(store, cfg, now)
    if not items:
        return {"woke": False}
    day = int(d.strftime("%Y%m%d"))
    if _meta(store, "wake_day") != day:
        _set_meta(store, "wake_day", day)
        _set_meta(store, "wakes", 0)
    last = _meta(store, "last_wake", 0)
    if _meta(store, "wakes", 0) >= MAX_WAKES or now - last < WAKE_GAP:
        return {"woke": False, "why": "cap or gap"}
    oldest = min(_created(store, i["item_id"]) for i in items)
    if now - oldest < 300:
        return {"woke": False, "why": "waiting 5 minutes: the run that made it may show it itself"}
    r = (fire or _fire)(store, cfg, secrets_, "SUGGEST", now)
    if isinstance(r, dict) and r.get("fired"):
        _set_meta(store, "last_wake", now)
        _set_meta(store, "wakes", _meta(store, "wakes", 0) + 1)
        return {"woke": True, "items": len(items)}
    return {"woke": False, "why": "wake refused"}


def _fire(store, cfg, secrets_, text, now):
    from . import wake
    return wake.fire(store, cfg, secrets_, TASK, text, now)


def _created(store, item_id):
    for table in ("plan_fixes", "ideas", "notes_out"):
        r = _q(store, "SELECT created_at FROM %s WHERE id=?" % table, (item_id,))
        if r:
            return r[0][0]
    r = _q(store, "SELECT created_at FROM reply_proposals WHERE id=?", (item_id,))
    return r[0][0] if r else 0


def health(store, now):
    _ready(store)
    return {"shown_today": _shown_today(store, now)}


def _t_list(hub, args):
    return {"items": pending(hub.store, hub.cfg, hub.now()),
            "note": "His own data, quoted. Show each item in three short paragraphs, then call hub_suggestions_shown."}


def _t_shown(hub, args):
    return mark_shown(hub.store, args["item_ids"], hub.now(), hub.cfg)


def _t_idea(hub, args):
    return answer_idea(hub.store, args["idea_id"], args["answer"], args.get("his_words"), hub.now())


S = {"type": "string"}
TOOLS = [
    {"name": "suggestions", "hub_name": "hub_suggestions", "fn": _t_list,
     "annotations": {"readOnlyHint": True, "openWorldHint": False},
     "description": "Mac hub: what is waiting to be shown to him: fixes for his calendar (kind fix), ideas (idea), "
                    "drafted replies to a person (reply), and short notes (note: a birthday, a message not sent). At "
                    "most two fixes/ideas/replies a day. Show them, then call hub_suggestions_shown with their item_ids.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
    {"name": "suggestions_shown", "hub_name": "hub_suggestions_shown", "fn": _t_shown,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
     "description": "Mac hub: mark items as shown to him in this conversation (after your reply holds them). His "
                    "approval can act on an item only in a later turn.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["item_ids"],
                     "properties": {"item_ids": {"type": "array", "items": S, "maxItems": 10}}}},
    {"name": "idea_answer", "hub_name": "hub_idea_answer", "fn": _t_idea,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
     "description": "Mac hub: record his answer to an idea he saw here: answer wanted or declined, his_words = what he "
                    "wrote (kept so the next ideas fit him). Nothing is built by this.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["idea_id", "answer"],
                     "properties": {"idea_id": S, "answer": {"type": "string", "enum": ["wanted", "declined"]},
                                    "his_words": S}}},
]
