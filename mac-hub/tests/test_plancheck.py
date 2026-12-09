"""The evening plan check: problems found in code, fixes he answers by reaction or in words, lessons kept."""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, birthdays, gcal_write, plancheck, receipts
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_grants import at

ME = "100000009@lid"
GEO = {"tel aviv": (32.0853, 34.7818), "jerusalem": (31.7683, 35.2137), "ramat gan": (32.0684, 34.8248)}


def geocode(place):
    p = place.lower()
    return next((v for k, v in GEO.items() if k in p), None)


def ev(eid, title, start, end, loc="", guests=False):
    e = {"id": eid, "summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}, "location": loc}
    if guests:
        e["attendees"] = [{"email": "guest@example.com"}, {"email": "me@example.com", "self": True}]
    return e


class PlanCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        db = sqlite3.connect(self.bridge)
        db.execute("CREATE TABLE event_inbox_incoming(chat_id TEXT, message_id TEXT, sender TEXT, chat_name TEXT,"
                   " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE messages(chat_id TEXT, message_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER,"
                   " has_reaction INTEGER, cached_at INTEGER)")
        db.commit()
        db.close()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS, receipts=True, owner_chat_id=ME, bridge_db=self.bridge, whatsapp_receipts=True,
                        calendars={"personal": {"calendar_id": "primary"}},
                        auto_move=False)   # these test the fix flow; test_automove tests the silent moves
        self.cal = {}
        self.fired, self.sent = [], []
        self.fire_ok = True
        for target, fn in ((gcal_write, "list_events"), (gcal_write, "get_event"), (gcal_write, "patch_event"),
                           (birthdays, "upcoming")):
            p = mock.patch.object(target, fn, getattr(self, "_" + fn))
            p.start()
            self.addCleanup(p.stop)
        self.now = at(18, 0, day=(2026, 11, 16))    # Monday, before the evening check
        receipts.on_tick(self.store, self.cfg, {}, self.now, send=self.send)

    # fakes
    def _list_events(self, cfg, lo, hi, run=None, calendar="personal"):
        return [dict(e) for e in self.cal.values()]

    def _get_event(self, cfg, eid, run=None, calendar="personal"):
        return dict(self.cal[eid]) if eid in self.cal else None

    def _patch_event(self, cfg, eid, body, run=None, calendar="personal", send_updates="none"):
        for k in ("start", "end"):   # Google refuses a time without seconds (07.12.2026)
            if k in body:
                assert len(body[k]["dateTime"]) == len("2026-11-17T19:35:00+02:00"), body
        self.patched = (eid, body, send_updates)
        self.cal[eid].update(body)

    def _upcoming(self, store, cfg, now, run=None, days=2):
        return {"birthdays": [], "unread": []}

    def fire(self, store, cfg, secrets, text, now):
        self.fired.append(text)
        return {"fired": self.fire_ok}

    def send(self, chat, text):
        self.sent.append((chat, text))
        db = sqlite3.connect(self.bridge)
        db.execute("INSERT INTO messages VALUES(?,?,?,?,1,0,?)", (chat, "true_%s_3EB0F%04d" % (chat, len(self.sent)), self.now, text, self.now))
        db.commit()
        db.close()
        return {"ok": True}

    def tick(self, minutes=1):
        self.now += minutes * 60
        r = plancheck.on_tick(self.store, self.cfg, {}, self.now, run=lambda a: None, geocode=geocode, fire=self.fire)
        receipts.on_tick(self.store, self.cfg, {}, self.now, send=self.send, run=lambda a: None)
        return r

    def his(self, text, n=[0]):
        n[0] += 1
        db = sqlite3.connect(self.bridge)
        db.execute("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,1)", (ME, "w%d" % n[0], "me", "me", self.now, text))
        db.commit()
        db.close()

    def react(self, emoji, text):
        db = sqlite3.connect(self.bridge)
        r = db.execute("SELECT message_id FROM messages WHERE body=?", (text,)).fetchone()
        db.execute("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,1)",
                   (ME, "react:x%d:%s" % (len(self.sent), emoji), "OWNER", "me", self.now,
                    "[reaction %s] to: «» msg:%s" % (emoji, r[0].rsplit("_", 1)[-1])))
        db.commit()
        db.close()

    def two_meetings(self):
        self.cal["e1"] = ev("e1", "Work lunch", "2026-11-17T12:00:00+02:00", "2026-11-17T13:00:00+02:00", "Office, Tel Aviv", guests=True)
        self.cal["e2"] = ev("e2", "Coffee", "2026-11-17T13:30:00+02:00", "2026-11-17T14:30:00+02:00", "Cafe, Jerusalem")

    # tests
    def test_travel_estimates(self):
        self.assertEqual(plancheck.travel_minutes("Cafe, Tel Aviv", "Bar, Tel Aviv", geocode), plancheck.SAME_PLACE_MIN)
        self.assertEqual(plancheck.travel_minutes("Office, Tel Aviv", "office, tel aviv", geocode), 0)
        self.assertTrue(60 <= plancheck.travel_minutes("Tel Aviv", "Jerusalem", geocode) <= 80)
        self.assertIsNone(plancheck.travel_minutes("Somewhere unknown", "Tel Aviv", geocode))
        self.assertIsNone(plancheck.travel_minutes("", "Tel Aviv", geocode))

    def test_overlap_and_travel_are_found_once_and_wake_the_run_once(self):
        self.two_meetings()
        self.cal["e3"] = ev("e3", "Gym", "2026-11-17T14:00:00+02:00", "2026-11-17T15:00:00+02:00", "Jerusalem")
        self.cal["e4"] = ev("e4", "❓ Maybe drinks", "2026-11-17T14:00:00+02:00", "2026-11-17T15:00:00+02:00")
        self.now = at(19, 0, day=(2026, 11, 16))
        self.assertIsNone(self.tick()["evening"])                                           # before 19:30
        self.now = at(19, 35, day=(2026, 11, 16))
        r = self.tick()
        self.assertEqual((r["evening"]["new"], self.fired), (2, ["LOOKAHEAD"]))
        kinds = sorted(i["kind"] for i in plancheck.issues(self.store, self.cfg, self.now)["issues"])
        self.assertEqual(kinds, ["overlap", "travel"])                                      # the ❓ event is not a problem
        self.tick(10)
        self.assertEqual(self.fired, ["LOOKAHEAD"])                                         # once an evening

    def test_a_refused_wake_is_tried_again(self):
        self.two_meetings()
        self.fire_ok = False
        self.now = at(19, 35, day=(2026, 11, 16))
        self.tick()
        self.fire_ok = True
        self.tick()
        self.assertEqual(self.fired, ["LOOKAHEAD", "LOOKAHEAD"])

    def issue(self):
        self.two_meetings()
        self.now = at(19, 35, day=(2026, 11, 16))
        self.tick()
        return plancheck.issues(self.store, self.cfg, self.now)["issues"][0]

    def test_only_an_event_without_guests_is_ever_moved(self):
        i = self.issue()
        with self.assertRaises(ValueError):
            plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move lunch", self.now, "e1", "2026-11-17T11:00:00+02:00")
        with self.assertRaises(ValueError):
            plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move it far", self.now, "e2", "2026-12-25T15:00:00+02:00")
        with self.assertRaises(ValueError):
            plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "not in the problem", self.now, "e9", "2026-11-17T15:00:00+02:00")

    def test_his_thumbs_up_moves_the_coffee_and_keeps_its_length(self):
        i = self.issue()
        r = plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "להזיז את הקפה ל-15:00",
                                  self.now, "e2", "2026-11-17T15:00:00+02:00")
        self.assertEqual(r["status"], "saved")
        self.tick()
        text = self.sent[-1][1]
        self.assertEqual(text.split("\n")[-1], receipts.FIX_GUIDE_MOVE)
        self.react("\U0001F44D", text)
        self.tick()
        self.assertEqual(self.patched[0], "e2")
        self.assertEqual(self.patched[2], "none")                                           # nobody is mailed
        self.assertEqual(self.cal["e2"]["end"]["dateTime"][:16], "2026-11-17T16:00")
        self.assertEqual(plancheck.issues(self.store, self.cfg, self.now)["issues"], [])     # the problem is fixed

    def test_a_move_keeps_the_length_whatever_end_is_passed(self):
        i = self.issue()
        plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move coffee", self.now, "e2", "2026-11-17T15:00:00+02:00",
                              "2026-11-30T15:00:00+02:00")
        self.tick()
        self.react("\U0001F44D", self.sent[-1][1])
        self.tick()
        self.assertEqual(self.cal["e2"]["end"]["dateTime"][:16], "2026-11-17T16:00")

    def test_a_sad_face_drops_the_fix(self):
        i = self.issue()
        plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move coffee", self.now, "e2", "2026-11-17T15:00:00+02:00")
        self.tick()
        self.react("\U0001F622", self.sent[-1][1])
        self.tick()
        self.assertFalse(hasattr(self, "patched"))

    def test_his_words_wake_the_run_which_applies_them_and_they_stay_as_lessons(self):
        i = self.issue()
        plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move coffee to 15:00", self.now, "e2", "2026-11-17T15:00:00+02:00")
        self.tick()
        self.assertEqual(plancheck.apply_fix(self.store, self.cfg, i["issue_id"], "e2", "2026-11-17T17:00:00+02:00", None,
                                             self.now)["status"], "refused")                 # no words of his yet
        self.his("better at 17:00, I cycle slowly after lunch")
        self.tick()
        self.assertEqual(self.fired[-1][:4], "FIX ")
        data = plancheck.issues(self.store, self.cfg, self.now)
        self.assertEqual(data["his_answers_waiting"][0]["his_words"], "better at 17:00, I cycle slowly after lunch")
        r = plancheck.apply_fix(self.store, self.cfg, i["issue_id"], "e2", "2026-11-17T17:00:00+02:00", None, self.now)
        self.assertEqual(r["status"], "done")
        self.assertEqual(self.cal["e2"]["start"]["dateTime"][:16], "2026-11-17T17:00")
        self.tick()
        self.assertIn("✅", self.sent[-1][1])                                           # he is told
        later = plancheck.issues(self.store, self.cfg, self.now)
        self.assertEqual(later["his_answers_waiting"], [])
        self.assertEqual(later["his_fix_notes"][0]["his_words"], "better at 17:00, I cycle slowly after lunch")

    def test_a_note_to_himself_with_no_fix_waiting_is_never_read(self):
        self.tick()
        self.his("buy milk")
        self.tick()
        self.assertEqual(self.fired, [])
        self.assertEqual(plancheck.issues(self.store, self.cfg, self.now)["his_fix_notes"], [])

    def test_every_tool_argument_is_a_valid_python_name(self):
        # Python 3.12 (the Mac) refuses a keyword such as "from" when the connector builds the tool; 3.10 does not.
        import keyword
        from mac_hub import registry
        for tool in registry.module_tools():
            for name in (tool.get("inputSchema") or {}).get("properties") or {}:
                self.assertTrue(name.isidentifier() and not keyword.iskeyword(name), (tool["name"], name))

    def test_areas_and_travel_by_name(self):
        self.assertEqual(plancheck.area_set(self.store, "Test Friend Ori", "Jerusalem", self.now)["status"], "saved")
        self.assertEqual(plancheck.area_set(self.store, "Zohar", "Tel Aviv", self.now)["status"], "refused")
        with self.assertRaises(ValueError):
            plancheck.area_set(self.store, "Test Friend Tal", "Herzl St 12", self.now)
        self.assertEqual(plancheck.area_of(self.store, dict(self.cfg, home_area="Tel Aviv"), "me"), "Tel Aviv")
        self.assertEqual(plancheck.area_of(self.store, self.cfg, "test friend ori"), "Jerusalem")


if __name__ == "__main__":
    unittest.main()
