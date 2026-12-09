"""hub_work_calendar_apply: skip, move or decline ONE occurrence on the owner's Corp work calendar, behind code guards."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, registry, work_calendar
from mac_hub.store import Store

from track_a_fakes import T0, FakeGws  # noqa: E402

ME = "owner@corp.example"
CFG = {"calendars": {"personal": {"calendar_id": "primary", "env": {}},
                     "corp": {"calendar_id": ME, "env": {}}}, "zohar_chat_ids": []}
DAY = "2027-01-16"   # T0 is 2027-01-15 10:00 Asia/Jerusalem


class WorkGws(FakeGws):
    """FakeGws, with Google's behaviour for a deleted event (kept as status cancelled, so get says gone and a patch to
    confirmed brings it back) and the calendar id of every call recorded."""

    def __call__(self, argv):
        i = argv.index("events")
        verb, params = argv[i + 1], json.loads(argv[argv.index("--params") + 1])
        if verb == "delete":
            self.calls.append((verb, params, None))
            self.events[params["eventId"]]["status"] = "cancelled"
            return 0, "", ""
        if verb == "get":
            self.calls.append((verb, params, None))
            ev = self.events.get(params["eventId"])
            return (0, json.dumps(ev), "") if ev and ev.get("status") != "cancelled" else (1, "", "404 Not Found")
        if verb == "list":
            self.calls.append((verb, params, None))
            lo, hi = params["timeMin"], params["timeMax"]
            from track_a_fakes import epoch
            items = [e for e in self.events.values() if e.get("start", {}).get("dateTime")
                     and epoch(lo) <= epoch(e["start"]["dateTime"]) < epoch(hi)]
            return 0, json.dumps({"items": items}), ""
        return super().__call__(argv)


def lunch(i="lunch1", start="2027-01-16T12:30:00+02:00", end="2027-01-16T13:30:00+02:00", **kw):
    ev = {"id": i, "status": "confirmed", "summary": "🍲 Lunch", "start": {"dateTime": start}, "end": {"dateTime": end},
          "organizer": {"email": ME, "self": True}, "creator": {"email": ME, "self": True}}
    ev.update(kw)
    return ev


def meeting(i="m1", start="2027-01-16T15:00:00+02:00", end="2027-01-16T15:30:00+02:00", **kw):
    ev = {"id": i, "status": "confirmed", "summary": "Design review", "start": {"dateTime": start},
          "end": {"dateTime": end}, "organizer": {"email": "dana@corp.example"},
          "attendees": [{"email": "dana@corp.example", "organizer": True, "responseStatus": "accepted"},
                        {"email": ME, "self": True, "responseStatus": "accepted", "comment": "old note"},
                        {"email": "eli@corp.example", "responseStatus": "needsAction"}]}
    ev.update(kw)
    return ev


class WorkCalendarTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.gws = WorkGws({"lunch1": lunch(), "m1": meeting()})
        self.now = T0

    def apply(self, cfg=CFG, **kw):
        change = {"event_id": "lunch1", "op": "skip", "date": DAY, "reason": "clashes with the offsite",
                  "decision_ref": "2027-01-16_lunch-clash"}
        change.update(kw)
        return work_calendar.apply(self.store, cfg, change, self.now, self.gws)

    def refused(self, why, **kw):
        before = len(self.gws.writes())
        r = self.apply(**kw)
        self.assertEqual((r["status"], r.get("reason")), ("refused", why), r)
        self.assertEqual(len(self.gws.writes()), before, "a refusal writes nothing")
        return r

    def undo(self, aid):
        return actions.undo(self.store, CFG, aid, self.now + 60, self.gws)

    # --- the three ops, read back and undone ---

    def test_skip_removes_one_occurrence_and_undo_brings_it_back(self):
        r = self.apply()
        self.assertEqual(r["status"], "done", r)
        self.assertEqual((r["before"]["status"], r["after"]["status"]), ("confirmed", "cancelled"))
        self.assertEqual(self.gws.writes(), [("delete", {"eventId": "lunch1", "calendarId": ME, "sendUpdates": "none"}, None)])
        self.assertEqual(r["undo"], {"tool": "hub_undo", "action_id": r["action_id"]})
        self.assertEqual(self.undo(r["action_id"])["status"], "done")
        self.assertEqual(self.gws.events["lunch1"]["status"], "confirmed")

    def test_move_same_day_and_undo_puts_it_back(self):
        r = self.apply(op="move", start="2027-01-16T14:00:00+02:00", end="2027-01-16T14:45:00+02:00")
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(self.gws.events["lunch1"]["start"]["dateTime"], "2027-01-16T14:00:00+02:00")
        self.assertEqual(r["before"]["start"], "2027-01-16T12:30:00+02:00")
        self.assertEqual(self.undo(r["action_id"])["status"], "done")
        self.assertEqual(self.gws.events["lunch1"]["start"]["dateTime"], "2027-01-16T12:30:00+02:00")

    def test_decline_changes_only_his_answer_with_no_comment_and_undo_restores_it(self):
        r = self.apply(event_id="m1", op="decline")
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.gws.writes()[0]
        self.assertEqual(verb, "patch", "a decline never deletes")
        self.assertEqual([a.get("responseStatus") for a in body["attendees"]], ["accepted", "declined", "needsAction"])
        self.assertNotIn("comment", body["attendees"][1])
        self.assertEqual((r["before"]["my_response"], r["after"]["my_response"]), ("accepted", "declined"))
        self.assertEqual(self.undo(r["action_id"])["status"], "done")
        self.assertEqual(work_calendar._me(self.gws.events["m1"])["responseStatus"], "accepted")

    def test_decline_with_guests_omitted_sends_only_his_entry(self):
        self.gws.events["m1"].update(attendeesOmitted=True, attendees=[{"email": ME, "self": True, "responseStatus": "needsAction"}])
        self.assertEqual(self.apply(event_id="m1", op="decline")["status"], "done")
        self.assertEqual(self.gws.writes()[0][2], {"attendeesOmitted": True, "attendees": [
            {"email": ME, "self": True, "responseStatus": "declined"}]})

    def test_series_id_acts_on_that_days_occurrence_only(self):
        self.gws.events = {"daily": lunch("daily", recurrence=["RRULE:FREQ=DAILY"], start="2027-01-01T12:30:00+02:00",
                                          end="2027-01-01T13:30:00+02:00"),
                           "daily_20270116": lunch("daily_20270116", recurringEventId="daily"),
                           "daily_20270117": lunch("daily_20270117", recurringEventId="daily",
                                                   start="2027-01-17T12:30:00+02:00", end="2027-01-17T13:30:00+02:00")}
        r = self.apply(event_id="daily")
        self.assertEqual(r["status"], "done", r)
        self.assertEqual([(w[0], w[1]["eventId"]) for w in self.gws.writes()], [("delete", "daily_20270116")])
        self.assertEqual(self.gws.events["daily"]["status"], "confirmed", "the series is never touched")

    def test_series_without_an_occurrence_that_day_refused(self):
        self.gws.events = {"daily": lunch("daily", recurrence=["RRULE:FREQ=DAILY"])}
        self.refused("series: no single occurrence on that date", event_id="daily", date="2027-01-18")

    # --- the guards ---

    def test_refuses_without_decision_ref(self):
        self.refused("no decision_ref: needs his explicit yes", decision_ref="")
        self.refused("no decision_ref: needs his explicit yes", decision_ref="   ")

    def test_refuses_without_reason_or_bad_op_or_date(self):
        self.refused("no reason", reason="")
        self.refused("op must be skip, move or decline", op="delete")
        self.refused("date must be YYYY-MM-DD", date="tomorrow")

    def test_only_his_own_work_calendar(self):
        other = {"calendars": {"corp": {"calendar_id": "someone@corp.example", "env": {}}}}
        self.refused("not his work calendar", cfg=other)
        self.refused("not his work calendar", cfg={"calendars": {"corp": {"calendar_id": ME, "summary": "Zohar", "env": {}}}})
        self.refused("not his work calendar", cfg={"calendars": {"personal": {"calendar_id": "primary"}}})
        for _, params, _ in self.gws.calls:
            self.assertEqual(params["calendarId"], ME)

    def test_every_call_goes_to_the_work_calendar(self):
        self.apply()
        self.apply(event_id="m1", op="decline", decision_ref="d2")
        self.assertTrue(self.gws.calls)
        self.assertEqual({p["calendarId"] for _, p, _ in self.gws.calls}, {ME})

    def test_refuses_zohar(self):
        self.gws.events["lunch1"]["summary"] = "Lunch with Zohar"
        self.refused("zohar")
        self.gws.events["m1"]["organizer"] = {"email": "zohar@example.com"}
        self.refused("zohar", event_id="m1", op="decline")

    def test_only_the_next_7_days(self):
        self.gws.events["far"] = lunch("far", start="2027-01-23T12:30:00+02:00", end="2027-01-23T13:30:00+02:00")
        self.refused("not in the next 7 days", event_id="far", date="2027-01-23")
        self.gws.events["past"] = lunch("past", start="2027-01-15T08:00:00+02:00", end="2027-01-15T09:00:00+02:00")
        self.refused("not in the next 7 days", event_id="past", date="2027-01-15")

    def test_date_must_be_the_events_day(self):
        self.refused("event is not on that date", date="2027-01-17")

    def test_skip_and_move_refused_with_other_guests(self):
        self.gws.events["lunch1"]["attendees"] = [{"email": ME, "self": True}, {"email": "dana@corp.example"}]
        self.refused("other guests on the event")
        self.refused("other guests on the event", op="move", start="2027-01-16T14:00:00+02:00", end="2027-01-16T15:00:00+02:00")
        self.gws.events["lunch1"]["attendees"] = [{"email": "room-3@resource.calendar.google.com", "resource": True}]
        self.refused("other guests on the event")

    def test_skip_refused_on_someone_elses_event_and_decline_on_his_own(self):
        self.refused("he doesn't organize it: decline instead", event_id="m1")
        self.refused("he organizes it: skip instead", op="decline")

    def test_decline_refused_when_not_invited_or_already_declined(self):
        self.gws.events["m1"]["attendees"] = [{"email": "dana@corp.example", "organizer": True}]
        self.refused("he is not invited", event_id="m1", op="decline")
        self.gws.events["m1"]["attendees"] = [{"email": ME, "self": True, "responseStatus": "declined"}]
        self.refused("already declined", event_id="m1", op="decline")

    def test_move_stays_on_the_same_day_with_offsets(self):
        self.refused("move must stay on the same day", op="move", start="2027-01-17T12:30:00+02:00", end="2027-01-17T13:30:00+02:00")
        self.refused("move must stay on the same day", op="move", start="2027-01-16T23:30:00+02:00", end="2027-01-17T00:30:00+02:00")
        self.refused("date-time without an offset", op="move", start="2027-01-16T14:00:00", end="2027-01-16T15:00:00")
        self.refused("end before start", op="move", start="2027-01-16T15:00:00+02:00", end="2027-01-16T14:00:00+02:00")
        self.refused("move needs start and end as ISO date-times", op="move")

    def test_at_most_3_writes_a_day(self):
        for n in range(3):
            self.gws.events["l%d" % n] = lunch("l%d" % n)
            self.assertEqual(self.apply(event_id="l%d" % n, decision_ref="d%d" % n)["status"], "done")
        self.gws.events["l3"] = lunch("l3")
        self.refused("3 work-calendar writes today already", event_id="l3", decision_ref="d3")
        self.now += 86400   # the next Asia/Jerusalem day
        self.gws.events["l4"] = lunch("l4", start="2027-01-17T12:30:00+02:00", end="2027-01-17T13:30:00+02:00")
        self.assertEqual(self.apply(event_id="l4", date="2027-01-17", decision_ref="d4")["status"], "done")

    def test_one_decision_acts_once_per_event(self):
        r = self.apply(op="move", start="2027-01-16T14:00:00+02:00", end="2027-01-16T15:00:00+02:00")
        self.assertEqual(r["status"], "done")
        self.refused("decision already used for this event", op="move", start="2027-01-16T16:00:00+02:00",
                     end="2027-01-16T17:00:00+02:00")

    def test_read_back_mismatch_is_failed_with_undo(self):
        orig = self.gws.events

        class Sticky(WorkGws):
            def __call__(s, argv):
                if "patch" in argv:
                    s.calls.append(("patch", json.loads(argv[argv.index("--params") + 1]), None))
                    return 0, "{}", ""   # says ok, changes nothing
                return super().__call__(argv)
        self.gws = Sticky(orig)
        r = self.apply(op="move", start="2027-01-16T14:00:00+02:00", end="2027-01-16T15:00:00+02:00")
        self.assertEqual((r["status"], r["reason"]), ("failed", "read-back differs"))
        self.assertTrue(r["action_id"])

    def test_gws_error_is_failed(self):
        def broken(argv):
            return 1, "", "403 insufficient authentication scopes"
        r = work_calendar.apply(self.store, CFG, {"event_id": "lunch1", "op": "skip", "date": DAY, "reason": "x",
                                                  "decision_ref": "d"}, self.now, broken)
        self.assertEqual(r["status"], "failed")
        self.assertIn("insufficient", r["reason"])

    def test_undo_refused_when_changed_since(self):
        r = self.apply(op="move", start="2027-01-16T14:00:00+02:00", end="2027-01-16T15:00:00+02:00")
        self.gws.events["lunch1"]["start"] = {"dateTime": "2027-01-16T16:00:00+02:00"}
        self.assertEqual(self.undo(r["action_id"])["reason"], "changed since")

    def test_tool_shape_and_registry(self):
        (t,) = work_calendar.TOOLS
        self.assertEqual(t["hub_name"], "hub_work_calendar_apply")
        self.assertFalse(t["inputSchema"]["additionalProperties"])
        self.assertEqual(sorted(t["inputSchema"]["required"]), ["date", "decision_ref", "event_id", "op", "reason"])
        self.assertIn("work_calendar", registry.MODULES)
        self.assertEqual(work_calendar.health(self.store, self.now), {"writes_today": 0, "max_per_day": 3})
        self.assertNotIn("confirm_code", t["inputSchema"]["properties"], "no code: one call writes (owner 11.11)")

    def test_one_call_writes_no_code_no_reminder(self):
        calls = []
        r = work_calendar.apply(self.store, CFG, {"event_id": "lunch1", "op": "skip", "date": DAY, "reason": "x",
                                                  "decision_ref": "chat: skip it"}, self.now, self.gws)
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(len(self.gws.writes()), 1)


if __name__ == "__main__":
    unittest.main()
