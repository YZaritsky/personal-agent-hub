"""`work_calendar_apply`: skip, move or decline ONE occurrence on the owner's Corp work calendar, after his explicit yes.

Any Claude chat or task may call it (the Morning brief page, a chat where he says "skip tomorrow's lunch"), so every
guard is code. The calendar is always cfg["calendars"]["corp"] and must be his own address (WORK_ADDRESS); it is never
an argument. Only events that start in the next 7 days. Never a series: a series id plus `date` is resolved to that
day's single occurrence, and only that occurrence is touched. skip and move only for an event he organizes with no
other guests; decline only for an event someone else organizes, as an RSVP "no" with no comment, never a delete. At
most 3 writes per Asia/Jerusalem day. Never Zohar. Every write is an intent row in actions.py's `actions` table first,
is read back after, and `hub_undo` reverses it (work_undo below).

No confirm code (owner 11.11: "it should just work. remove the need for a code"): one call writes when every guard
passes. The 11.11 code flow is in docs/decisions/2026-11-11-work-calendar-confirm-code.md (superseded).
"""
import re
from datetime import datetime, timedelta

from mac_hub import calendars, gcal_write
from mac_hub.actions import (TZ, _epoch_of, _ready, _same_time, get_action, new_action, parse_aware, set_state)
from mac_hub.cli import subprocess_run

CAL = "corp"
WORK_ADDRESS = "owner@corp.example"
OPS = ("skip", "move", "decline")
MAX_WRITES_PER_DAY = 3
WINDOW = 7 * 86400
KINDS = tuple("workcal_" + op for op in OPS)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _refuse(reason):
    return {"action_id": None, "status": "refused", "reason": reason}


def _undo_hint(aid):
    return {"tool": "hub_undo", "action_id": aid}


def _day_bounds(day):
    """Epoch seconds of the start and end of an Asia/Jerusalem day "YYYY-MM-DD" (DST-safe)."""
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
    return int(d.timestamp()), int((d + timedelta(days=1)).replace(tzinfo=TZ).timestamp())


def _local_day(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime("%Y-%m-%d")


def _iso(epoch):
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


def _me(ev):
    """His own attendee entry, or None."""
    for a in ev.get("attendees") or []:
        if isinstance(a, dict) and (a.get("self") or (a.get("email") or "").lower() == WORK_ADDRESS):
            return a
    return None


def _organized_by_him(ev):
    org = ev.get("organizer") or {}
    return bool(org.get("self")) or (org.get("email") or "").lower() == WORK_ADDRESS


def _other_guests(ev):
    """Anyone on the event besides him (rooms count: a booked room is someone else's resource)."""
    return [a for a in ev.get("attendees") or [] if isinstance(a, dict) and a is not _me(ev)
            and not a.get("self") and (a.get("email") or "").lower() != WORK_ADDRESS]


def _zohar(ev):
    org, creator = ev.get("organizer") or {}, ev.get("creator") or {}
    return calendars._zohar(ev.get("summary"), org.get("email"), org.get("displayName"), creator.get("email"),
                           *[a.get("email") for a in ev.get("attendees") or [] if isinstance(a, dict)],
                           *[a.get("displayName") for a in ev.get("attendees") or [] if isinstance(a, dict)])


def _snapshot(ev):
    me = _me(ev) or {}
    return {"event_id": ev.get("id"), "summary": ev.get("summary") or "",
            "start": (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date"),
            "end": (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date"),
            "status": ev.get("status") or "confirmed", "my_response": me.get("responseStatus")}


def writes_today(store, now):
    """Real work-calendar writes started on today's Asia/Jerusalem day, whatever became of them."""
    _ready(store)
    lo, hi = _day_bounds(_local_day(now))
    with store._lock:
        return store._db.execute(
            "SELECT COUNT(*) FROM actions WHERE kind IN (%s) AND test=0 AND at>=? AND at<?" % ",".join("?" * len(KINDS)),
            (*KINDS, lo, hi)).fetchone()[0]


def _decision_used(store, decision_ref, event_id):
    with store._lock:
        return store._db.execute(
            "SELECT 1 FROM actions WHERE kind IN (%s) AND key=? AND target=? AND test=0 AND state!='undone'"
            % ",".join("?" * len(KINDS)), (*KINDS, decision_ref, event_id)).fetchone() is not None


def _occurrence(cfg, event_id, day, run):
    """(the single occurrence to act on, or None, refusal reason or None). A series id is resolved to its occurrence
    on `day`; the series itself is never returned."""
    ev = gcal_write.get_event(cfg, event_id, run, calendar=CAL)
    if ev is None:
        return None, "event not found"
    if not ev.get("recurrence"):
        return ev, None
    lo, hi = _day_bounds(day)
    found = [e for e in gcal_write.list_events(cfg, _iso(lo), _iso(hi), run, calendar=CAL)
             if e.get("recurringEventId") == ev.get("id") and e.get("status") != "cancelled"]
    if len(found) != 1:
        return None, "series: no single occurrence on that date"
    return found[0], None


def apply(store, cfg, change, now, run=None):
    """Skip, move or decline one occurrence if every guard passes.
    {"action_id", "status": "done"|"refused"|"failed", "reason"?, "before"?, "after"?, "undo"?}."""
    run = run or subprocess_run
    _ready(store)
    op, day = change.get("op"), change.get("date")
    decision_ref, reason = (change.get("decision_ref") or "").strip(), (change.get("reason") or "").strip()
    if op not in OPS:
        return _refuse("op must be skip, move or decline")
    if not decision_ref:
        return _refuse("no decision_ref: needs his explicit yes")
    if len(decision_ref) > 200:
        return _refuse("decision_ref too long")
    if not reason:
        return _refuse("no reason")
    if not change.get("event_id"):
        return _refuse("no event_id")
    if not (isinstance(day, str) and _DATE.match(day)):
        return _refuse("date must be YYYY-MM-DD")
    spec = (cfg.get("calendars") or {}).get(CAL) or {}
    if (spec.get("calendar_id") or "").lower() != WORK_ADDRESS or calendars._zohar(CAL, spec.get("calendar_id"),
                                                                                    spec.get("summary")):
        return _refuse("not his work calendar")
    start = end = None
    if op == "move":
        try:
            start, end = parse_aware(change.get("start")), parse_aware(change.get("end"))
        except ValueError:
            return _refuse("move needs start and end as ISO date-times")
        if start is None or end is None:
            return _refuse("date-time without an offset")
        if end <= start:
            return _refuse("end before start")
        if _local_day(int(start.timestamp())) != day or _local_day(int(end.timestamp()) - 1) != day:
            return _refuse("move must stay on the same day")
        if int(start.timestamp()) < now:
            return _refuse("move into the past")
    if writes_today(store, now) >= MAX_WRITES_PER_DAY:
        return _refuse("3 work-calendar writes today already")
    try:
        ev, before, after, why = _check_live(store, cfg, change, op, day, start, end, decision_ref, now, run)
        if why:
            return _refuse(why) if why != "event not found" else {"action_id": None, "status": "failed", "reason": why}
        return _write(store, cfg, ev, op, before, after, decision_ref, now, run)
    except gcal_write.GcalError as e:
        return {"action_id": None, "status": "failed", "reason": str(e)[:300]}


def _check_live(store, cfg, change, op, day, start, end, decision_ref, now, run):
    """(occurrence, before, after, refusal reason or None) from the live event; writes nothing."""
    ev, why = _occurrence(cfg, change["event_id"], day, run)
    if why:
        return None, None, None, why
    if ev.get("recurrence"):
        return None, None, None, "series"   # never reached: _occurrence never returns a series
    if _zohar(ev):
        return None, None, None, "zohar"
    ev_start = _epoch_of(ev.get("start"))
    if ev_start is None:
        return None, None, None, "all-day event"
    if _local_day(ev_start) != day:
        return None, None, None, "event is not on that date"
    if not now <= ev_start <= now + WINDOW:
        return None, None, None, "not in the next 7 days"
    if _decision_used(store, decision_ref, ev["id"]):
        return None, None, None, "decision already used for this event"
    before = _snapshot(ev)
    if op in ("skip", "move"):
        if not _organized_by_him(ev):
            return None, None, None, "he doesn't organize it: decline instead"
        if _other_guests(ev):
            return None, None, None, "other guests on the event"
    if op == "skip":
        return ev, before, dict(before, status="cancelled"), None
    if op == "move":
        return ev, before, dict(before, start=start.isoformat(), end=end.isoformat()), None
    if _organized_by_him(ev):
        return None, None, None, "he organizes it: skip instead"
    if _me(ev) is None:
        return None, None, None, "he is not invited"
    if before["my_response"] == "declined":
        return None, None, None, "already declined"
    return ev, before, dict(before, my_response="declined"), None


def _write(store, cfg, ev, op, before, after, decision_ref, now, run):
    aid = new_action(store, "workcal_" + op, now, None, decision_ref, None, False, ev["id"], before, after)
    if op == "skip":
        gcal_write.delete_event(cfg, ev["id"], run, calendar=CAL)
        set_state(store, aid, "written", now)
        ok = gcal_write.get_event(cfg, ev["id"], run, calendar=CAL) is None
    elif op == "move":
        gcal_write.patch_event(cfg, ev["id"], {"start": {"dateTime": after["start"]}, "end": {"dateTime": after["end"]}},
                               run, calendar=CAL)
        set_state(store, aid, "written", now)
        got = _snapshot(gcal_write.get_event(cfg, ev["id"], run, calendar=CAL) or {})
        ok = _same_time(got["start"], after["start"]) and _same_time(got["end"], after["end"])
    else:
        gcal_write.patch_event(cfg, ev["id"], _rsvp_body(ev, "declined"), run, calendar=CAL)
        set_state(store, aid, "written", now)
        got = gcal_write.get_event(cfg, ev["id"], run, calendar=CAL)
        ok = got is not None and (_me(got) or {}).get("responseStatus") == "declined"
    if not ok:
        set_state(store, aid, "failed", now, error="read-back differs from what was written")
        return {"action_id": aid, "status": "failed", "reason": "read-back differs", "before": before, "after": after,
                "undo": _undo_hint(aid)}
    set_state(store, aid, "verified", now)
    return {"action_id": aid, "status": "done", "before": before, "after": after, "undo": _undo_hint(aid)}


def _rsvp_body(ev, response):
    """A patch that changes only his response, with no comment: the whole guest list as it is (a patch replaces the
    list), or, when Google left guests out, just his entry with attendeesOmitted."""
    mine = dict(_me(ev), responseStatus=response)
    mine.pop("comment", None)
    if ev.get("attendeesOmitted"):
        return {"attendeesOmitted": True, "attendees": [mine]}
    me = _me(ev)
    return {"attendees": [mine if a is me else a for a in ev.get("attendees") or []]}


def work_undo(store, cfg, a, now, run=None):
    """actions.undo hands workcal_* rows here: bring the occurrence back, put the time back, or restore his answer."""
    run = run or subprocess_run
    aid, target, before, after = a["id"], a["target"], a["before"] or {}, a["after"] or {}
    try:
        live = gcal_write.get_event(cfg, target, run, calendar=CAL)
        if a["kind"] == "workcal_skip":
            if live is not None:
                return {"action_id": aid, "status": "refused", "reason": "changed since"}
            set_state(store, aid, "undo_requested", now)
            gcal_write.patch_event(cfg, target, {"status": "confirmed"}, run, calendar=CAL)
            got = gcal_write.get_event(cfg, target, run, calendar=CAL)
            ok = got is not None and _same_time(_snapshot(got)["start"], before.get("start"))
        elif a["kind"] == "workcal_move":
            snap = _snapshot(live or {})
            if live is None or not (_same_time(snap["start"], after.get("start")) and _same_time(snap["end"], after.get("end"))):
                return {"action_id": aid, "status": "refused", "reason": "changed since"}
            set_state(store, aid, "undo_requested", now)
            gcal_write.patch_event(cfg, target, {"start": {"dateTime": before["start"]}, "end": {"dateTime": before["end"]}},
                                   run, calendar=CAL)
            got = _snapshot(gcal_write.get_event(cfg, target, run, calendar=CAL) or {})
            ok = _same_time(got["start"], before["start"]) and _same_time(got["end"], before["end"])
        else:
            if live is None or (_me(live) or {}).get("responseStatus") != "declined":
                return {"action_id": aid, "status": "refused", "reason": "changed since"}
            set_state(store, aid, "undo_requested", now)
            gcal_write.patch_event(cfg, target, _rsvp_body(live, before.get("my_response") or "needsAction"), run,
                                   calendar=CAL)
            got = gcal_write.get_event(cfg, target, run, calendar=CAL)
            ok = got is not None and (_me(got) or {}).get("responseStatus") == (before.get("my_response") or "needsAction")
    except gcal_write.GcalError as e:
        set_state(store, aid, "failed", now, error=str(e))
        return {"action_id": aid, "status": "failed", "reason": str(e)[:300]}
    if not ok:
        set_state(store, aid, "failed", now, error="undo read-back differs")
        return {"action_id": aid, "status": "failed", "reason": "read-back differs"}
    set_state(store, aid, "undone", now)
    return {"action_id": aid, "status": "done"}


def health(store, now):
    return {"writes_today": writes_today(store, now), "max_per_day": MAX_WRITES_PER_DAY}


# --- tool ---

S = {"type": "string"}


def _t_apply(hub, args):
    return apply(hub.store, hub.cfg, args, hub.now(), hub.run)


TOOLS = [
    {"name": "work_calendar_apply", "hub_name": "hub_work_calendar_apply", "fn": _t_apply,
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
     "description": "Mac hub: change ONE occurrence on the owner's Corp work calendar when he asks. op skip: remove "
                    "one occurrence of an event he organizes with no other guests. op move: same day, new start and "
                    "end (ISO with offset). op decline: RSVP no to an event someone else organizes (no comment, never "
                    "deleted). A series id plus date acts on that day's occurrence only. Only events in the next 7 "
                    "days; at most 3 writes a day; never Zohar. decision_ref: the brief page's decision id, or in a "
                    "chat \"chat:\" plus his words. Returns done (before, after, action_id for hub_undo), refused "
                    "(reason: tell him you stopped before changing anything) or failed.",
     "inputSchema": {"type": "object", "required": ["event_id", "op", "date", "reason", "decision_ref"],
                     "additionalProperties": False,
                     "properties": {
                         "event_id": dict(S, description="The work-calendar event id (an occurrence, or the series id "
                                                         "with date)."),
                         "op": {"type": "string", "enum": list(OPS)},
                         "date": dict(S, description="The occurrence's day, YYYY-MM-DD (Asia/Jerusalem)."),
                         "start": dict(S, description="move only: ISO 8601 with offset, e.g. 2026-11-12T13:30:00+02:00."),
                         "end": dict(S, description="move only: ISO 8601 with offset, same day."),
                         "reason": dict(S, description="One sentence: why."),
                         "decision_ref": dict(S, description="His yes: the brief's decision id (e.g. "
                                                             "2026-11-11_lunch-clash) or \"chat: <his words>\".")}}},
]
