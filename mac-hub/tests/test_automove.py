"""🗺️ Planner's silent moves: his solo events move around plans with other people; places are filled from what is
known (owner 2026-12-07)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import automove, calendars, gcal_write, plancheck, wa_events
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_grants import at

DAY = "2026-11-17"
ME = {"email": "me@example.com", "self": True, "responseStatus": "accepted"}


def ev(eid, title, start, end, loc="", guests=False, cal="personal", **kw):
    e = {"id": eid, "summary": title, "start": {"dateTime": "%sT%s:00+02:00" % (DAY, start)},
         "end": {"dateTime": "%sT%s:00+02:00" % (DAY, end)}, "location": loc, "_cal": cal,
         "organizer": {"email": "me@example.com", "self": True}}
    if guests:
        e["attendees"] = [{"email": "guest@example.com"}, ME]
    e.update(kw)
    return e


class AutoMoveTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS, calendars={"personal": {"calendar_id": "primary"}, "corp": {"calendar_id": "me@corp.example"}},
                        auto_move=True)
        self.cal, self.history, self.patches = {}, [], []
        for target, fn in ((gcal_write, "list_events"), (gcal_write, "get_event"), (gcal_write, "patch_event"),
                           (calendars, "_fetch")):
            p = mock.patch.object(target, fn, getattr(self, "fake" + fn.lstrip("_")))
            p.start()
            self.addCleanup(p.stop)
        self.now = at(19, 35, day=(2026, 11, 16))

    def fakelist_events(self, cfg, lo, hi, run=None, calendar="personal"):
        for t in (lo, hi):   # Google refuses a time without seconds (07.12.2026)
            assert len(t) == len("2026-11-17T19:35:00+02:00"), t
        return [dict(e) for e in self.cal.values() if e["_cal"] == calendar]

    def fakeget_event(self, cfg, eid, run=None, calendar="personal"):
        return dict(self.cal[eid]) if eid in self.cal else None

    def fakepatch_event(self, cfg, eid, body, run=None, calendar="personal", send_updates="none"):
        for k in ("start", "end"):   # Google refuses a time without seconds (07.12.2026)
            if k in body:
                assert len(body[k]["dateTime"]) == len("2026-11-17T19:35:00+02:00"), body
        self.patches.append((eid, body, send_updates))
        self.cal[eid].update(body)

    def fakefetch(self, spec, lo, hi, run):
        for t in (lo, hi):
            assert len(t) >= len("2026-11-17T19:35:00Z"), t
        return list(self.history) if spec["calendar_id"] == "primary" else []

    def evening(self, day=(2026, 11, 16)):
        self.now = at(19, 35, day=day)
        return plancheck.evening(self.store, self.cfg, {}, self.now, run=lambda a: None, geocode=lambda p: None,
                                 fire=lambda *a: {"fired": True})

    def times(self, eid):
        return self.cal[eid]["start"]["dateTime"][11:16], self.cal[eid]["end"]["dateTime"][11:16]

    def test_his_example_the_workout_moves_30_minutes_earlier(self):
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["t"] = ev("t", "פגישה", "18:00", "19:00", guests=True)
        r = self.evening()
        self.assertEqual(self.times("w"), ("16:30", "17:30"))           # same length, out of the way
        self.assertEqual(self.times("t"), ("18:00", "19:00"))           # with people: stone
        self.assertEqual((r["moved"], r["new"]), (1, 0))                 # nothing left to ask him about
        self.assertTrue(all(u == "none" for _, _, u in self.patches))    # nobody is mailed

    def test_a_plan_zohar_made_is_stone_and_stays_private(self):
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["n"] = ev("n", "Light show", "17:30", "20:00", loc="Test Park",
                           organizer={"email": "zohar@example.com"}, attendees=[ME])
        self.cal["m"] = ev("m", "Standup", "15:00", "15:15", guests=True)
        self.evening()
        self.assertEqual(self.times("w"), ("16:00", "17:00"))           # earlier until it fits before her plan
        self.assertNotIn("n", [p[0] for p in self.patches])

    def test_two_plans_with_people_never_move_and_stay_a_problem(self):
        self.cal["a"] = ev("a", "Dinner", "19:00", "21:00", guests=True)
        self.cal["b"] = ev("b", "Meetup", "20:00", "21:00", guests=True)
        r = self.evening()
        self.assertEqual((self.patches, r["new"]), ([], 1))
        self.assertEqual(plancheck.issues(self.store, self.cfg, self.now)["issues"][0]["kind"], "overlap")

    def test_more_than_an_hour_away_is_not_moved(self):
        self.cal["w"] = ev("w", "💪 Workout", "09:00", "12:00")
        self.cal["t"] = ev("t", "Course", "08:00", "11:30", guests=True)
        self.cal["x"] = ev("x", "Lunch", "12:15", "14:00", guests=True)
        r = self.evening()
        self.assertEqual((self.patches, r["new"]), ([], 1))              # left as a problem for him

    def test_he_put_it_back_so_it_is_left_alone(self):
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["t"] = ev("t", "פגישה", "18:00", "19:00", guests=True)
        self.evening()
        self.cal["w"].update(start={"dateTime": DAY + "T17:00:00+02:00"}, end={"dateTime": DAY + "T18:00:00+02:00"})
        self.patches.clear()
        with self.store._lock:
            self.store._db.execute("DELETE FROM plan_meta")
            self.store._db.execute("UPDATE auto_moves SET day=0")      # not today's move: only "put back" holds it
        self.evening()
        self.assertEqual(self.patches, [])

    def test_meetings_back_to_back_at_work_are_fine(self):
        self.cal["w"] = ev("w", "Focus time", "10:00", "11:00", cal="corp")
        self.cal["t"] = ev("t", "Review", "11:00", "12:00", guests=True, cal="corp")
        self.assertEqual(self.evening()["moved"], 0)

    def test_places_from_earlier_events_written_on_his_own_kept_for_shared(self):
        self.history = [ev("old1", "💪 Workout", "07:00", "08:00", loc="Corp gym"),
                        ev("old2", "💪 workout", "07:00", "08:00", loc="Corp gym"),
                        ev("old3", "Team dinner", "19:00", "21:00", loc="Test Bistro"),
                        ev("old4", "Team dinner", "19:00", "21:00", loc="Test Bistro")]
        self.cal["w"] = ev("w", "💪 Workout", "07:00", "08:00")
        self.cal["d"] = ev("d", "Team dinner", "20:00", "22:00", guests=True)
        self.cal["u"] = ev("u", "Something new", "12:00", "13:00")
        self.assertEqual(self.evening()["placed"], 2)
        self.assertEqual(self.cal["w"]["location"], "Corp gym")          # his own: written on the event
        self.assertEqual(self.cal["d"]["location"], "")                 # with people: never changed
        self.assertEqual(automove.saved_place(self.store, "d"), "Test Bistro")
        self.assertEqual(self.cal["u"]["location"], "")                 # nothing known: never guessed

    def test_one_past_event_at_a_place_is_not_enough(self):
        self.history = [ev("old1", "Dinner", "19:00", "21:00", loc="Test Bistro"),
                        ev("old2", "Yoga", "07:00", "08:00", loc="Studio A"), ev("old3", "Yoga", "07:00", "08:00", loc="Studio B"),
                        ev("old4", "Lesson", "07:00", "08:00", loc="Test Hall", recurringEventId="ser1")]
        self.cal["d"] = ev("d", "Dinner", "20:00", "22:00")
        self.cal["y"] = ev("y", "Yoga", "07:00", "08:00")
        self.cal["l"] = ev("l", "Lesson", "12:00", "13:00", recurringEventId="ser1")
        self.assertEqual(self.evening()["placed"], 1)
        self.assertEqual((self.cal["d"]["location"], self.cal["y"]["location"], self.cal["l"]["location"]),
                         ("", "", "Test Hall"))                          # once, or no majority: nothing; a series: yes

    def test_a_coffee_the_hub_booked_is_a_plan_with_a_person(self):
        from mac_hub import actions
        self.cal["c"] = ev("c", "☕ Test Friend", "18:00", "19:00")       # no guests: the hub never invites
        actions.new_action(self.store, "event_create", self.now, "g_20261207_abcd", "wa:100000007@c.us", None, False, "c")
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.evening()
        self.assertEqual((self.times("c"), self.times("w")), (("18:00", "19:00"), ("16:30", "17:30")))

    def test_an_invitation_or_a_hidden_guest_list_is_stone(self):
        self.cal["i"] = ev("i", "All hands", "17:00", "18:00", organizer={"email": "boss@example.com"})
        self.cal["h"] = ev("h", "Offsite", "18:00", "19:00", attendeesOmitted=True)
        self.evening()
        self.assertEqual(self.patches, [])

    def test_an_event_he_cannot_edit_never_stops_the_evening(self):
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["t"] = ev("t", "פגישה", "18:00", "19:00", guests=True)
        def refuse(*a, **k):
            raise gcal_write.GcalError("403 forbidden")
        with mock.patch.object(gcal_write, "patch_event", refuse):
            r = self.evening()
        self.assertEqual((r["read"], r["moved"]), (True, 0))
        self.assertEqual(self.times("w"), ("17:00", "18:00"))
        with self.store._lock:
            self.assertEqual(self.store._db.execute("SELECT state FROM auto_moves").fetchall(), [("failed",)])

    def test_off_unless_switched_on_moves_are_only_written_down(self):
        self.cfg.pop("auto_move")
        self.history = [ev("o1", "💪 Workout", "07:00", "08:00", loc="Corp gym"), ev("o2", "💪 Workout", "07:00", "08:00", loc="Corp gym")]
        self.cal["w"] = ev("w", "💪 Workout", "17:00", "18:00")
        self.cal["t"] = ev("t", "פגישה", "18:00", "19:00", guests=True)
        self.evening()
        self.assertEqual(self.patches, [])                                  # nothing written on his calendar
        with self.store._lock:
            self.assertEqual(self.store._db.execute("SELECT state FROM auto_moves").fetchall(), [("dry",)])
        self.assertEqual(automove.saved_place(self.store, "w"), "Corp gym")  # kept here only

    def test_an_agent_saves_a_place_from_a_chat(self):
        self.cal["c"] = ev("c", "☕ Test Friend", "18:00", "19:00")
        self.assertIn("phone", automove.place_set(self.store, self.cfg, "c", "personal", "054-123-4567", self.now)["reason"])
        r = automove.place_set(self.store, self.cfg, "c", "personal", "Test Cafe, Tel Aviv", self.now)
        self.assertEqual(r, {"status": "saved", "written_on_event_tonight": True})
        self.evening()
        self.assertEqual(self.cal["c"]["location"], "Test Cafe, Tel Aviv")
        with self.assertRaises(ValueError):
            automove.place_set(self.store, self.cfg, "c", "zohar", "x", self.now)

    def test_private_plan_title_and_place_are_never_shown(self):
        self.cal["n"] = ev("n", "Light show", "19:00", "21:00", loc="Test Park",
                           organizer={"email": "zohar@example.com"}, attendees=[ME])
        self.cal["b"] = ev("b", "Meetup", "20:00", "21:00", guests=True)
        self.evening()
        shown = str(plancheck.issues(self.store, self.cfg, self.now))
        self.assertIn(wa_events.BUSY_PRIVATE, shown)
        self.assertNotIn("Light show", shown)
        self.assertNotIn("Test Park", shown)


if __name__ == "__main__":
    unittest.main()
