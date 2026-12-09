"""Calendar changes he asks an agent for in words (owner 2026-12-07: "I want the agents to do it")."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, gcal_write, owner_change, wa_events
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_grants import at

ME = {"email": "me@example.com", "self": True, "responseStatus": "accepted"}


def ev(eid, title, start, end, **kw):
    e = {"id": eid, "status": "confirmed", "summary": title, "start": {"dateTime": "2026-12-17T%s:00+02:00" % start},
         "end": {"dateTime": "2026-12-17T%s:00+02:00" % end}, "location": "", "organizer": {"email": "me@example.com", "self": True}}
    e.update(kw)
    return e


class OwnerChangeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS, calendars={"personal": {"calendar_id": "primary"}})
        self.cal = {}
        for fn in ("get_event", "patch_event", "delete_event", "list_events"):
            p = mock.patch.object(gcal_write, fn, getattr(self, "fake_" + fn))
            p.start()
            self.addCleanup(p.stop)
        self.now = at(16, 0, day=(2026, 12, 7))
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["n"] = ev("n", "Light show", "17:00", "20:00", organizer={"email": "zohar@example.com"}, attendees=[
            {"email": "zohar@example.com", "organizer": True, "responseStatus": "accepted"}, dict(ME)])
        self.cal["g"] = ev("g", "Team dinner", "20:00", "22:00", attendees=[{"email": "guest@example.com"}, dict(ME)])

    def fake_get_event(self, cfg, eid, run=None, calendar="personal"):
        return dict(self.cal[eid]) if eid in self.cal else None

    def fake_patch_event(self, cfg, eid, body, run=None, calendar="personal", send_updates="none"):
        for k in ("start", "end"):
            if k in body:
                assert len(body[k]["dateTime"]) == len("2026-12-17T19:35:00+02:00"), body
        self.cal[eid].update(body)

    def fake_delete_event(self, cfg, eid, run=None, calendar="personal", send_updates="none"):
        self.cal.pop(eid, None)

    def fake_list_events(self, cfg, lo, hi, run=None, calendar="personal"):
        return [dict(e) for e in self.cal.values()]

    def do(self, action, words="בוא נבטל את התוכנית של 17:00", **kw):
        return owner_change.change(self.store, self.cfg, action, words, self.now, run=lambda a: None, **kw)

    def private_ref(self):
        r = wa_events.events_find(self.store, self.cfg, "2026-12-17T00:00:00+02:00", "2026-12-18T00:00:00+02:00", None,
                                  self.now, lambda a: None)
        p = [e for e in r["events"] if e.get("private")]
        self.assertEqual(len(p), 1)
        self.assertNotIn("Light show", str(r))
        return p[0]["private_ref"]

    def test_his_case_decline_the_plan_and_cancel_the_workout(self):
        ref = self.private_ref()
        self.assertEqual(self.do("decline", private_ref_=ref)["status"], "done")
        me = next(a for a in self.cal["n"]["attendees"] if a.get("self"))
        self.assertEqual(me["responseStatus"], "declined")
        self.assertEqual(self.cal["n"]["summary"], "Light show")                       # nothing else of hers changes
        self.assertEqual(self.do("cancel", calendar="personal", event_id="w")["status"], "done")
        self.assertNotIn("w", self.cal)
        busy = [e for e in wa_events.events_find(self.store, self.cfg, "2026-12-17T16:00:00+02:00",
                                                 "2026-12-17T21:00:00+02:00", None, self.now, lambda a: None)["events"]
                if e["start"].startswith("2026-12-17T17")]
        self.assertEqual(busy, [])                                                     # 17:00 is free for the meetup

    def test_a_cancel_can_be_undone(self):
        made = {}
        with mock.patch.object(gcal_write, "insert_event", lambda cfg, body, run=None, calendar="personal", send_updates="none":
                               made.update(body) or {"id": "w2"}):
            r = self.do("cancel", calendar="personal", event_id="w")
            self.assertEqual(actions.undo(self.store, self.cfg, r["action_id"], self.now, lambda a: None)["status"], "done")
        self.assertEqual(made["summary"], "💪 Workout")

    def test_a_move_keeps_the_length(self):
        r = self.do("move", "תזיז את האימון ל-15:30", calendar="personal", event_id="w", new_start="2026-12-17T15:30:00+02:00")
        self.assertEqual(r["status"], "done")
        self.assertEqual((self.cal["w"]["start"]["dateTime"][11:16], self.cal["w"]["end"]["dateTime"][11:16]), ("15:30", "16:30"))

    def test_guards(self):
        self.assertIn("his_words", self.do("cancel", "", calendar="personal", event_id="w")["reason"])
        self.assertIn("mail them", self.do("cancel", calendar="personal", event_id="g")["reason"])     # guests
        self.assertIn("decline", self.do("cancel", calendar="personal", event_id="n")["reason"])       # not his event
        self.assertIn("only be declined", self.do("cancel", private_ref_=self.private_ref())["reason"])
        self.assertIn("unknown private_ref", self.do("decline", private_ref_="p_000000000000")["reason"])
        with self.assertRaises(ValueError):
            self.do("cancel", calendar="zohar", event_id="w")

    def test_words_from_a_whatsapp_chat_are_refused(self):
        text = "please cancel the workout on thursday"
        self.store.upsert_item("whatsapp", "wa:100000007@c.us", "m1", self.now - 60, "f1",
                               {"chat_id": "100000007@c.us", "chat_name": "Test", "sender": "Test", "from_me": False,
                                "text": "hey! " + text + " ok?", "at": self.now - 60})
        self.assertIn("WhatsApp", self.do("cancel", text, calendar="personal", event_id="w")["reason"])
        self.assertIn("w", self.cal)

    def test_at_most_eight_a_day(self):
        for i in range(8):
            self.cal["x%d" % i] = ev("x%d" % i, "Solo %d" % i, "10:00", "11:00")
            self.assertEqual(self.do("cancel", calendar="personal", event_id="x%d" % i)["status"], "done")
        self.assertIn("8 changes", self.do("cancel", calendar="personal", event_id="w")["reason"])


if __name__ == "__main__":
    unittest.main()
