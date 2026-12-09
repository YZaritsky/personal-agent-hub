"""🗺️ Planner's silent moves and the places of his events (owner 2026-12-07: "For events that are ONLY ME (like
workout) he can move them a bit. For events that rely on other people they are stone - they don't move. Other events
move around them ... I expect it to move 30 mins earlier the workout"; "no need for a short note to me I just want it
to happen"; "add locations to all events so this'll be documented ... from wherever you can fetch the data").

Called from the evening check (plancheck.evening), in code, no model run, before any problem is stored:

  1. places: an event with no location gets one only from a place the hub knows for sure: one an agent saved for it
     (`hub_event_place_set`, from a WhatsApp chat or what it learned), else the location his earlier events of the
     same title had most often (the last HISTORY_DAYS). His own event with nobody invited gets the location written on
     it (no mail goes out); an event with other people keeps it here only (a change would mail them; Zohar's events are
     never changed) and the hub uses it for travel. Nothing is ever guessed.
  2. moves: for two events that clash (they overlap, or the time between them is shorter than the trip plus a margin),
     when exactly one is SOLO and the other is STONE, the solo one
     moves: earlier first, then later, in STEP minutes up to MAX_SHIFT, same day, same length, never into another
     event or its trip, never in the next LEAD minutes. With no place known for one of them, the trip counts as
     UNKNOWN_TRAVEL (his example: a workout until 18:00 and a session at 18:00 elsewhere moves 30 minutes earlier),
     except between two events of his work calendar (meetings back to back at the office).

SOLO: on his calendar, he is the organizer, nobody invited, the guest list not hidden, not Zohar's, and not made by
the hub from a chat or a grant (a coffee the listener or the coordinator booked has no guests but is a plan with a
person). Everything else is STONE.

Live only with cfg `auto_move: true` (07.12, until a dry run on his real calendar was read): otherwise the moves are
only written down (`auto_moves`, state `dry`) and places are kept here, never written on an event.

Guards: at most MAX_MOVES moves an evening, each event at most once a day; an event he put back where it was is never
moved again; every write is read back and logged as an action (`hub_undo` reverses it); no message goes to anyone.
"""
import json
from collections import Counter
from datetime import datetime

from . import actions, calendars, gcal_write
from .actions import TZ
from .cli import subprocess_run

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_places(
  event_id TEXT PRIMARY KEY, calendar TEXT NOT NULL, place TEXT NOT NULL, source TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS auto_moves(
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, day INTEGER NOT NULL, old_start INTEGER NOT NULL,
  new_start INTEGER NOT NULL, action_id TEXT, at INTEGER NOT NULL, state TEXT);
"""
STEP, MAX_SHIFT, LEAD = 15 * 60, 60 * 60, 60 * 60
UNKNOWN_TRAVEL, MARGIN = 25, 5
MAX_MOVES, MAX_PLACE = 5, 120
HISTORY_DAYS = 120
WORK = "corp"


def _ready(store):
    if not getattr(store, "_automove_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
        store._automove_ready = True


def live(cfg):
    return cfg.get("auto_move") is True


def _from_hub_plan(store, event_id):
    """True when the hub made this event from a WhatsApp chat or a grant: a plan with a person, even with no guests."""
    try:
        with store._lock:
            return store._db.execute("SELECT 1 FROM actions WHERE target=? AND (key LIKE 'wa:%' OR batch_id LIKE 'g\\_%' "
                                     "ESCAPE '\\') LIMIT 1", (event_id,)).fetchone() is not None
    except Exception:
        return True   # cannot tell: stone


def solo(store, e):
    return bool(e["movable"] and e.get("own") and not e.get("private") and not _from_hub_plan(store, e["event_id"]))


def _iso(epoch):
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="minutes")


def _day(epoch):
    return int(datetime.fromtimestamp(epoch, TZ).strftime("%Y%m%d"))


def _clean(place):
    return " ".join(str(place or "").split())[:MAX_PLACE]


# --- places ---

def saved_place(store, event_id):
    _ready(store)
    with store._lock:
        r = store._db.execute("SELECT place FROM event_places WHERE event_id=?", (event_id,)).fetchone()
    return r[0] if r else None


def _history(cfg, now, run):
    """{"series:<id>" or normalized title: location} from his events of the last HISTORY_DAYS (never Zohar's calendar):
    a recurring series with a location on any of its events, or a title seen with the same place at least twice and
    more often than all its other places together. One dinner at one place does not make every dinner there."""
    seen = {}
    for cal, spec in (cfg.get("calendars") or {}).items():
        if calendars._zohar(cal, spec.get("calendar_id"), spec.get("summary")):
            continue
        try:
            evs = calendars._fetch(spec, calendars._iso(now - HISTORY_DAYS * 86400), calendars._iso(now), run)
        except Exception:
            continue
        for ev in evs:
            loc, key = _clean(ev.get("location")), actions.norm_title(ev.get("summary"))
            if loc and key and ev.get("status") != "cancelled":
                seen.setdefault(key, Counter())[loc] += 1
                if ev.get("recurringEventId"):
                    seen.setdefault("series:" + ev["recurringEventId"], Counter())[loc] += 1
    out = {}
    for k, c in seen.items():
        (place, n), total = c.most_common(1)[0], sum(c.values())
        if k.startswith("series:") or (n >= 2 and n * 2 > total):
            out[k] = place
    return out


def fill_places(store, cfg, evs, now, run=None, history=None):
    """Give every event of `evs` (plancheck.read_days rows) a known place. Writes it on his solo events, keeps it here
    for the others; updates `evs` in place. Returns how many got a place."""
    _ready(store)
    run = run or subprocess_run
    missing = [e for e in evs if not e["location"]]
    if not missing:
        return 0
    hist = history if history is not None else _history(cfg, now, run)
    n = 0
    for e in missing:
        place, source = saved_place(store, e["event_id"]), "agent"
        if not place and not e.get("private"):
            place, source = (hist.get("series:" + e["series"]) if e.get("series") else None) \
                or hist.get(actions.norm_title(e["title"])), "earlier events"
        if not place:
            continue
        if live(cfg) and solo(store, e) and _write_place(store, cfg, e, place, now, run):
            source += ", written on the event"
        else:
            with store._lock:
                store._db.execute("INSERT INTO event_places(event_id, calendar, place, source, at) VALUES(?,?,?,?,?) "
                                  "ON CONFLICT(event_id) DO NOTHING", (e["event_id"], e["calendar"], place, source, now))
        e["location"] = place
        n += 1
    return n


def _write_place(store, cfg, e, place, now, run):
    """Write the location on his own event with nobody invited, read it back, log it (undo puts the old one back)."""
    from . import plancheck
    try:
        live = gcal_write.get_event(cfg, e["event_id"], run, calendar=e["calendar"])
        if live is None or not plancheck._movable(cfg, live) or _clean(live.get("location")):
            return False
        s, en = plancheck._timed(live)
        before = {"calendar": e["calendar"], "summary": live.get("summary") or "", "start": plancheck._rfc(s), "end": plancheck._rfc(en),
                  "location": "", "guests": []}
        aid = actions.new_action(store, "event_move", now, None, None, "planner:place", False, e["event_id"], before,
                                 dict(before, location=place))
        gcal_write.patch_event(cfg, e["event_id"], {"location": place}, run, calendar=e["calendar"], send_updates="none")
        got = gcal_write.get_event(cfg, e["event_id"], run, calendar=e["calendar"]) or {}
        ok = _clean(got.get("location")) == place
        actions.set_state(store, aid, "verified" if ok else "failed", now, error=None if ok else "read-back differs")
        return ok
    except gcal_write.GcalError:
        return False


def place_set(store, cfg, event_id, calendar, place, now, run=None):
    """An agent saves where an event is (from a WhatsApp chat or what it learned). Kept here; the evening check writes
    it on his solo events."""
    from . import people, plancheck
    _ready(store)
    place = _clean(place)
    if not event_id or not place:
        raise ValueError("event_id and place are required")
    if people.SECRET.search(place):
        return {"status": "refused", "reason": "looks like a phone number or a code: not a place"}
    cals = cfg.get("calendars") or {}
    if calendar not in cals or calendars._zohar(calendar, cals[calendar].get("calendar_id"), cals[calendar].get("summary")):
        raise ValueError("calendar is one of: " + ", ".join(c for c in cals if not calendars._zohar(c)))
    live = gcal_write.get_event(cfg, event_id, run or subprocess_run, calendar=calendar)
    if live is None:
        return {"status": "refused", "reason": "no such event on that calendar"}
    if _clean(live.get("location")):
        return {"status": "same", "reason": "the event already has a location"}
    with store._lock:
        store._db.execute("INSERT INTO event_places(event_id, calendar, place, source, at) VALUES(?,?,?,?,?) "
                          "ON CONFLICT(event_id) DO UPDATE SET place=excluded.place, source=excluded.source, at=excluded.at",
                          (event_id, calendar, place, "agent", now))
    return {"status": "saved", "written_on_event_tonight": bool(globals()["live"](cfg) and plancheck._movable(cfg, live))}


# --- moves ---

def _need(a, b, geocode):
    """Minutes needed between a (first) and b (second)."""
    from . import plancheck
    t = plancheck.travel_minutes(a["location"], b["location"], geocode)
    if t is not None:
        return t + MARGIN
    if a["calendar"] == WORK and b["calendar"] == WORK:
        return 0
    return UNKNOWN_TRAVEL + MARGIN


def _clash(a, b, geocode):
    """True when a and b (any order) overlap or leave less time between them than the trip needs."""
    first, second = (a, b) if a["start"] <= b["start"] else (b, a)
    if second["start"] < first["end"]:
        return True
    return (second["start"] - first["end"]) // 60 < _need(first, second, geocode)


def _fits(m, evs, geocode):
    return not any(o["event_id"] != m["event_id"] and _clash(m, o, geocode) for o in evs)


def _moved_back(store, ev):
    """He put it back: an earlier auto-move of this event started from the time it has now."""
    with store._lock:
        return store._db.execute("SELECT 1 FROM auto_moves WHERE event_id=? AND old_start=? AND state='moved'",
                                 (ev["event_id"], ev["start"])).fetchone() is not None


def _moved_today(store, ev, now):
    with store._lock:
        return store._db.execute("SELECT 1 FROM auto_moves WHERE event_id=? AND day=?",
                                 (ev["event_id"], _day(now))).fetchone() is not None


def plan_moves(store, evs, now, geocode=None):
    """[(solo event, new start)] for each solo event that clashes with a stone one and fits elsewhere."""
    _ready(store)
    out, taken = [], set()
    for s in evs:
        if solo(store, s):
            continue
        for m in evs:
            if (not solo(store, m) or m["event_id"] in taken or not _clash(m, s, geocode) or len(out) >= MAX_MOVES
                    or _moved_back(store, m) or _moved_today(store, m, now)):
                continue
            length = m["end"] - m["start"]
            for delta in [-d for d in range(STEP, MAX_SHIFT + 1, STEP)] + list(range(STEP, MAX_SHIFT + 1, STEP)):
                cand = dict(m, start=m["start"] + delta, end=m["start"] + delta + length)
                if cand["start"] < now + LEAD or _day(cand["start"]) != _day(m["start"]) or _day(cand["end"] - 1) != _day(m["start"]):
                    continue
                if _fits(cand, evs, geocode):
                    out.append((m, cand["start"]))
                    taken.add(m["event_id"])
                    m.update(start=cand["start"], end=cand["end"])   # later checks see it where it went
                    break
    return out


def auto_moves(store, cfg, evs, now, run=None, geocode=None):
    """Make the moves `plan_moves` finds. Returns [{event_id, title, from, to, result}]."""
    from . import plancheck
    if cfg.get("auto_move") is False:
        return []
    before = {e["event_id"]: (e["start"], e["end"]) for e in evs}
    done = []
    for m, start in plan_moves(store, evs, now, geocode):
        old_start, old_end = before[m["event_id"]]
        mv = {"calendar": m["calendar"], "event_id": m["event_id"], "start": start, "end": start + (old_end - old_start),
              "title": m["title"], "old_start": old_start, "old_end": old_end}
        if not live(cfg):
            res = "dry"
        else:
            try:
                res = plancheck._move(store, cfg, mv, "planner:auto", now, run)
            except gcal_write.GcalError as err:   # one event he cannot edit never stops the evening check
                res = "failed: " + str(err)[:80]
        aid = None
        if res == "moved":
            with store._lock:
                r = store._db.execute("SELECT id FROM actions WHERE target=? AND kind='event_move' ORDER BY at DESC, id DESC "
                                      "LIMIT 1", (m["event_id"],)).fetchone()
            aid = r[0] if r else None
        with store._lock:   # every attempt is written down, so a failure is not tried again today
            store._db.execute("INSERT INTO auto_moves(event_id, day, old_start, new_start, action_id, at, state) "
                              "VALUES(?,?,?,?,?,?,?)", (m["event_id"], _day(now), old_start, start, aid, now,
                                                        "moved" if res == "moved" else "dry" if res == "dry" else "failed"))
        if res != "moved":
            m.update(start=old_start, end=old_end)   # not moved: the evening check sees it where it is
        done.append({"event_id": m["event_id"], "title": m["title"], "from": _iso(old_start), "to": _iso(start), "result": res})
    return done


def health(store, now):
    _ready(store)
    with store._lock:
        return {"moves_this_week": store._db.execute("SELECT COUNT(*) FROM auto_moves WHERE at>=?", (now - 7 * 86400,)).fetchone()[0],
                "places_kept": store._db.execute("SELECT COUNT(*) FROM event_places").fetchone()[0]}


def _t_place(hub, args):
    return place_set(hub.store, hub.cfg, args["event_id"], args["calendar"], args["place"], hub.now(), hub.run)


S = {"type": "string"}
TOOLS = [
    {"name": "event_place_set", "hub_name": "hub_event_place_set", "fn": _t_place,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
     "description": "Mac hub: save WHERE one of his events is, when you learned it for sure (the chat that set it up "
                    "named the place, or what is known about the person or the place). event_id and calendar from "
                    "hub_events_find; place as it was said (an address, a venue, a city). Only for an event with no "
                    "location yet; never a guess. Kept on his Mac; the evening check writes it on his own events.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["event_id", "calendar", "place"],
                     "properties": {"event_id": S, "calendar": S, "place": S}}},
]
