"""Shared fakes for the Track A tests: an in-memory personal calendar behind gws argv, and batch/change builders."""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

T0 = 1_800_000_000   # 2027-01-15 08:00 UTC
CFG = {"calendars": {"personal": {"calendar_id": "primary", "env": {}}}, "zohar_chat_ids": ["999@s.whatsapp.net"]}
START = "2027-01-20T10:00:00+02:00"


def epoch(s):
    return int(datetime.fromisoformat(s).timestamp())


class FakeGws:
    """An in-memory personal calendar behind the `gws calendar events` argv."""

    def __init__(self, events=None):
        self.events = dict(events or {})
        self.calls = []
        self.n = 0
        self.boom = None   # a BaseException raised on this verb (a killed run)
        self.boom_list = False   # list fails like gws would (non-zero exit)
        self.drop_alerts = False

    def __call__(self, argv):
        i = argv.index("events")
        verb = argv[i + 1]
        params = json.loads(argv[argv.index("--params") + 1])
        body = json.loads(argv[argv.index("--json") + 1]) if "--json" in argv else None
        self.calls.append((verb, params, body))
        if self.boom and verb == self.boom:
            raise KillRun()
        if verb == "get":
            ev = self.events.get(params["eventId"])
            return (0, json.dumps(ev), "") if ev else (1, "", "404 Not Found")
        if verb == "insert":
            self.n += 1
            ev = dict(body, id="ev%d" % self.n)
            if self.drop_alerts:
                ev["reminders"] = {"useDefault": True}
            self.events[ev["id"]] = ev
            return 0, json.dumps(ev), ""
        if verb == "patch":
            self.events[params["eventId"]].update(body)
            return 0, json.dumps(self.events[params["eventId"]]), ""
        if verb == "delete":
            self.events.pop(params["eventId"], None)
            return 0, "", ""
        if verb == "list":
            if self.boom_list:
                return 1, "", "gws: calendar unreachable"
            lo, hi = epoch(params["timeMin"]), epoch(params["timeMax"])
            items = [e for e in self.events.values() if lo <= epoch(e["start"]["dateTime"]) <= hi]
            return 0, json.dumps({"items": items}), ""
        return 1, "", "unknown"

    def writes(self):
        return [c for c in self.calls if c[0] in ("insert", "patch", "delete")]


class KillRun(BaseException):
    pass


def live_event(i="e1", summary="Dentist", start="2027-01-18T09:00:00+02:00", end="2027-01-18T10:00:00+02:00", **kw):
    ev = {"id": i, "status": "confirmed", "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end},
          "location": "", "attendees": [{"self": True, "email": "me@example.com"}]}
    ev.update(kw)
    return ev


def make_batch(store, items, created=T0, test=False):
    ids = []
    for n, (key, payload) in enumerate(items):
        store.upsert_item("src", key, "n%s%d" % (key, n), created, "fp%s%d" % (key, n), payload)
        ids.append(store._db.execute("SELECT id FROM items WHERE key=? AND native_id=?",
                                     (key, "n%s%d" % (key, n))).fetchone()[0])
    bid = "b_test_%d" % len(store._db.execute("SELECT id FROM batches").fetchall())
    store.add_batch(bid, created, ids, test=test)
    return bid


def create(bid, **kw):
    c = {"batch_id": bid, "key": "wa:c1", "op": "create", "title": "Lunch with Dana", "start": START,
         "reason": "agreed in chat"}
    c.update(kw)
    return c
