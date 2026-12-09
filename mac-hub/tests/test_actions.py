import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, gcal_write
from mac_hub.batches import ack_batch
from mac_hub.store import Store

from track_a_fakes import (CFG, START, T0, FakeGws, KillRun, create, epoch, live_event, make_batch)  # noqa: E402


class ActionsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.gws = FakeGws()
        self.now = T0 + 600
        self.bid = make_batch(self.store, [("wa:c1", {"chat_id": "c1@s.whatsapp.net", "chat_name": "Dana", "text": "x"}),
                                           ("cal:personal:e1", {"calendar": "personal", "event_id": "e1",
                                                                "summary": "Dentist", "attendees": 1}),
                                           ("wa:c2", {"chat_id": "c2@s.whatsapp.net", "chat_name": "Eli", "text": "y"})])

    def apply(self, change, run=None):
        return actions.calendar_apply(self.store, CFG, change, self.now, run or self.gws)

    def refused(self, change, reason):
        before = len(self.gws.writes())
        r = self.apply(change)
        self.assertEqual((r["status"], r.get("reason")), ("refused", reason), r)
        self.assertEqual(len(self.gws.writes()), before)
        return r

    # --- the happy path and its read-back ---

    def test_two_alerts_30_and_15(self):
        r = self.apply(create(self.bid))
        self.assertEqual(r["status"], "done")
        body = self.gws.writes()[0][2]
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": [
            {"method": "popup", "minutes": 30}, {"method": "popup", "minutes": 15}]})
        self.assertEqual(body["description"], "")
        self.assertEqual(self.gws.writes()[0][1]["sendUpdates"], "none")
        self.assertEqual(body["end"]["dateTime"], "2027-01-20T11:00:00+02:00")   # default 60 minutes

    def test_intent_then_verified_after_read_back(self):
        states = []
        orig = self.gws.__call__

        def spy(argv):
            if "insert" in argv:
                states.append(self.store._db.execute("SELECT state FROM actions").fetchone()[0])
            return orig(argv)

        r = self.apply(create(self.bid), run=spy)
        self.assertEqual(states, ["intent"])   # the intent row exists before gws is called
        a = actions.get_action(self.store, r["action_id"])
        self.assertEqual((a["state"], a["target"]), ("verified", "ev1"))
        self.assertIn("get", [c[0] for c in self.gws.calls])
        self.assertRegex(r["action_id"], r"^act_\d{12}_[0-9a-f]{4}$")
        self.assertEqual(r["undo"], {"tool": "hub_undo", "action_id": r["action_id"]})
        self.assertIsNone(r["before"])

    def test_read_back_mismatch_is_failed(self):
        self.gws.drop_alerts = True
        r = self.apply(create(self.bid))
        self.assertEqual(r["status"], "failed")
        self.assertEqual(actions.get_action(self.store, r["action_id"])["state"], "failed")

    # --- refusals, one test per reason ---

    def test_refuses_not_the_personal_calendar(self):
        self.refused(create(self.bid, key="cal:corp:e9"), "not the personal calendar")

    def test_refuses_zohar(self):
        self.refused(create(self.bid, title="Dinner with Zohar"), "zohar")

    def test_refuses_zohar_chat_id(self):
        b = make_batch(self.store, [("wa:999@s.whatsapp.net", {"chat_id": "999@s.whatsapp.net", "text": "z"})])
        self.refused(create(b, key="wa:999@s.whatsapp.net"), "zohar")

    def test_refuses_key_not_in_this_batch(self):
        self.refused(create(self.bid, key="wa:other"), "key not in this batch")
        self.refused(create("b_unknown"), "key not in this batch")

    def test_refuses_batch_older_than_2_hours(self):
        self.now = T0 + 2 * 3600 + 1
        self.refused(create(self.bid), "batch older than 2 hours")

    def test_refuses_guests_on_the_event(self):
        b = make_batch(self.store, [("cal:personal:e5", {"calendar": "personal", "event_id": "e5", "attendees": 3})])
        self.refused({"batch_id": b, "key": "cal:personal:e5", "op": "update", "event_id": "e5", "start": START,
                      "reason": "r"}, "guests on the event")

    def test_guest_added_since_evidence_refused(self):
        self.gws.events["e1"] = live_event(attendees=[{"self": True}, {"email": "guest@example.com"}])
        self.refused({"batch_id": self.bid, "key": "cal:personal:e1", "op": "update", "event_id": "e1",
                      "start": "2027-01-18T11:00:00+02:00", "reason": "r"}, "guests on the event")

    def test_refuses_recurring_event(self):
        self.gws.events["e1"] = live_event(recurringEventId="series1")
        self.refused({"batch_id": self.bid, "key": "cal:personal:e1", "op": "update", "event_id": "e1",
                      "start": "2027-01-18T11:00:00+02:00", "reason": "r"}, "recurring event")

    def test_refuses_only_time_and_place_may_change(self):
        self.gws.events["e1"] = live_event()
        self.refused({"batch_id": self.bid, "key": "cal:personal:e1", "op": "update", "event_id": "e1",
                      "title": "Something else", "start": "2027-01-18T11:00:00+02:00", "reason": "r"},
                     "only time and place may change")

    def test_refuses_move_of_more_than_2_days(self):
        self.gws.events["e1"] = live_event()
        self.refused({"batch_id": self.bid, "key": "cal:personal:e1", "op": "update", "event_id": "e1",
                      "start": "2027-01-21T09:00:00+02:00", "reason": "r"}, "move of more than 2 days")

    def test_refuses_never_lesson(self):
        actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", True, T0)
        self.refused(create(self.bid), "never lesson")

    def test_never_set_between_two_runs_blocks(self):
        self.assertEqual(self.apply(create(self.bid, title="First thing")) ["status"], "done")
        actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", True, self.now)
        b2 = make_batch(self.store, [("wa:c1", {"chat_id": "c1@s.whatsapp.net", "text": "again"})])
        r = self.apply(create(b2, title="Second matter", start="2027-01-22T10:00:00+02:00"))
        self.assertEqual((r["status"], r["reason"]), ("refused", "never lesson"))
        actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", False, self.now, owner=True)
        self.assertEqual(self.apply(create(b2, title="Second matter", start="2027-01-22T10:00:00+02:00"))["status"],
                         "done")

    def test_refuses_3_writes_in_this_batch_already(self):
        for i, t in enumerate(["Alpha", "Bravo", "Charlie"]):
            self.assertEqual(self.apply(create(self.bid, title=t, start="2027-01-2%dT10:00:00+02:00" % (i + 1)))
                             ["status"], "done")
        self.refused(create(self.bid, title="Delta", start="2027-01-25T10:00:00+02:00"),
                     "3 writes in this batch already")

    def test_naive_datetime_refused(self):
        self.refused(create(self.bid, start="2027-01-20T10:00:00"), "date-time without an offset")

    def test_create_refused_when_similar_event_exists(self):
        self.gws.events["x1"] = live_event("x1", "Lunch Dana", "2027-01-20T10:30:00+02:00", "2027-01-20T11:30:00+02:00")
        self.refused(create(self.bid), "exists")

    def test_create_allowed_when_event_far_or_different(self):
        self.gws.events["x1"] = live_event("x1", "Lunch Dana", "2027-01-20T12:30:00+02:00", "2027-01-20T13:30:00+02:00")
        self.gws.events["x2"] = live_event("x2", "Gym", "2027-01-20T10:15:00+02:00", "2027-01-20T11:00:00+02:00")
        self.assertEqual(self.apply(create(self.bid))["status"], "done")

    # --- update, undo, pending ---

    def update(self, **kw):
        c = {"batch_id": self.bid, "key": "cal:personal:e1", "op": "update", "event_id": "e1",
             "start": "2027-01-19T09:00:00+02:00", "reason": "moved in chat"}
        c.update(kw)
        return self.apply(c)

    def test_update_moves_and_keeps_duration(self):
        self.gws.events["e1"] = live_event()
        r = self.update(location="Clinic B")
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(r["before"]["start"], "2027-01-18T09:00:00+02:00")
        self.assertEqual(self.gws.events["e1"]["end"]["dateTime"], "2027-01-19T10:00:00+02:00")
        self.assertEqual(self.gws.events["e1"]["location"], "Clinic B")

    def test_undo_update_restores_before(self):
        self.gws.events["e1"] = live_event()
        r = self.update()
        u = actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)
        self.assertEqual(u["status"], "done", u)
        self.assertEqual(self.gws.events["e1"]["start"]["dateTime"], "2027-01-18T09:00:00+02:00")
        self.assertEqual(actions.get_action(self.store, r["action_id"])["state"], "undone")

    def test_undo_create_deletes_with_read_back(self):
        r = self.apply(create(self.bid))
        u = actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)
        self.assertEqual(u["status"], "done")
        self.assertEqual(self.gws.events, {})
        self.assertEqual(self.gws.calls[-1][0], "get")   # the read-back
        again = actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)
        self.assertEqual(again["status"], "refused")

    def test_undo_refused_when_changed_since(self):
        r = self.apply(create(self.bid))
        self.gws.events["ev1"]["start"] = {"dateTime": "2027-01-20T15:00:00+02:00"}   # he moved it by hand
        u = actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)
        self.assertEqual((u["status"], u["reason"]), ("refused", "changed since"))
        self.assertIn("ev1", self.gws.events)

    def test_killed_between_write_and_ack_shows_in_pending(self):
        r = self.apply(create(self.bid))   # written and verified, but the run never acked
        p = actions.pending(self.store, self.now)
        self.assertEqual([x["action_id"] for x in p], [r["action_id"]])
        ack_batch(self.store, self.bid, [{"key": k, "outcome": "watching"} for k in
                                         ("wa:c1", "cal:personal:e1", "wa:c2")], self.now)
        self.assertEqual(actions.pending(self.store, self.now), [])

    def test_killed_mid_write_leaves_an_intent(self):
        self.gws.boom = "insert"
        with self.assertRaises(KillRun):
            self.apply(create(self.bid))
        p = actions.pending(self.store, self.now)
        self.assertEqual([x["state"] for x in p], ["intent"])

    def test_killed_mid_undo_shows_undo_requested_in_pending(self):
        r = self.apply(create(self.bid))
        self.gws.boom = "delete"
        with self.assertRaises(KillRun):
            actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)
        self.assertEqual([x["state"] for x in actions.pending(self.store, self.now)], ["undo_requested"])

    # --- test batches ---

    def test_test_batch_is_dry_run(self):
        with open(os.path.join(actions.FIXTURES, "unit_fixture.json"), "w") as f:
            json.dump({"items": [{"key": "wa:t1", "payload": {"chat_id": "t1@s.whatsapp.net", "text": "hi"}}]}, f)
        self.addCleanup(os.remove, os.path.join(actions.FIXTURES, "unit_fixture.json"))
        tb = actions.test_batch(self.store, "unit_fixture", self.now)
        self.assertTrue(tb["test"])
        self.assertTrue(actions.is_test_batch(self.store, tb["batch_id"]))
        r = self.apply(create(tb["batch_id"], key="wa:t1"))
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(self.gws.calls, [])
        self.assertEqual(actions.pending(self.store, self.now), [])   # dry runs never reconcile

    def test_test_batch_rejects_path_tricks(self):
        for name in ("../store", "a/b", "", "NOPE"):
            with self.assertRaises(ValueError):
                actions.test_batch(self.store, name, self.now)

    def test_agent_cannot_lift_a_never_lesson(self):
        actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", True, self.now)
        with self.assertRaises(ValueError):
            actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", False, self.now)
        tool = [t for t in actions.TOOLS if t["hub_name"] == "hub_never_set"][0]
        self.assertNotIn("active", tool["inputSchema"]["properties"])
        tool["fn"](mock.Mock(store=self.store, now=lambda: self.now),
                   {"action": "calendar_create", "chat_id": "c1@s.whatsapp.net", "lesson_ref": "les1", "active": False})
        self.refused(create(self.bid), "never lesson")

    def test_owner_cli_lifts_a_never_lesson(self):
        n = actions.never_set(self.store, "calendar_create", "c1@s.whatsapp.net", "les1", True, self.now)
        self.assertFalse(actions.lift_never(self.store, n["id"], self.now)["active"])
        self.assertEqual(self.apply(create(self.bid))["status"], "done")

    def test_never_set_validates(self):
        with self.assertRaises(ValueError):
            actions.never_set(self.store, "send_message", "c1", None, True, self.now)

    def test_tools_shape(self):
        names = {t["hub_name"]: t for t in actions.TOOLS}
        self.assertEqual(sorted(names), ["hub_calendar_apply", "hub_never_set", "hub_pending_actions",
                                         "hub_test_batch", "hub_undo"])
        for t in actions.TOOLS:
            self.assertTrue(t["description"] and t["annotations"] and callable(t["fn"]))
            self.assertFalse(t["inputSchema"].get("additionalProperties", True))

    def test_gws_writes_target_personal_calendar_only(self):
        self.apply(create(self.bid))
        for verb, params, body in self.gws.calls:
            self.assertEqual(params["calendarId"], "primary")
        argv = gcal_write._argv(CFG, "insert", {}, {"a": 1})
        self.assertIn('"sendUpdates": "none"', " ".join(argv))


if __name__ == "__main__":
    unittest.main()
