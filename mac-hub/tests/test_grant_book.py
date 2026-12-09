"""hub_grant_book: booking an agreed meetup with the grant itself as evidence, through actions.calendar_apply."""
import unittest

from mac_hub import actions, grants
from test_grants import CHAT, ZOHAR, Base, at
from track_a_fakes import CFG, FakeGws

START = "2026-11-12T18:00:00+02:00"


class GrantBookTest(Base):
    def setUp(self):
        super().setUp()
        self.cfg = dict(CFG, zohar_chat_ids=[ZOHAR])
        self.gws = FakeGws()
        self.g = self.open(now=at(10))["grant_id"]

    def book(self, now=None, **kw):
        a = dict(grant_id=self.g, title="☕ Dana", start=START, end=None, location=None, reason="agreed Thu",
                 now=now or at(12), run=self.gws)
        a.update(kw)
        return grants.grant_book(self.store, self.cfg, a.pop("grant_id"), a.pop("title"), a.pop("start"),
                                 a.pop("end"), a.pop("location"), a.pop("reason"), a.pop("now"), a.pop("run"))

    def refused(self, reason, **kw):
        r = self.book(**kw)
        self.assertEqual((r["status"], r["reason"]), ("refused", reason), r)
        self.assertEqual(self.gws.writes(), [])

    def test_success_and_grant_stays_open(self):
        self.msg(at(11), "Thursday 18:00 works")
        r = self.book()
        self.assertEqual(r["status"], "done", r)
        a = actions.get_action(self.store, r["action_id"])
        self.assertEqual((a["state"], a["kind"], a["batch_id"], a["key"]),
                         ("verified", "calendar_create", self.g, "wa:" + CHAT))
        self.assertEqual(r["after"]["end"], "2026-11-12T19:00:00+02:00")
        self.assertEqual(self.grant(self.g)["state"], "open")

    def test_bot_question_hands_over_and_refuses(self):   # security review 10.11: same scan as grant_send
        self.msg(at(11), "Thursday 18:00 works")
        self.msg(at(11) + 60, "wait, is this a bot?")
        self.refused("grant is not open")
        self.assertEqual(self.grant(self.g)["state"], "handover")

    def test_closed_grant_refused(self):
        self.msg(at(11), "ok")
        grants.close_grant(self.store, self.g, "agreed", at(11, 30))
        self.refused("grant is not open")

    def test_expired_grant_refused(self):
        self.msg(at(11), "ok")
        self.refused("grant is not open", now=at(10, day=(2026, 11, 20)))

    def test_no_reply_yet_refused(self):
        self.msg(at(11), "hi", from_me=True)
        self.msg(at(9), "old message before the grant")
        self.refused("no reply from them yet")

    def test_missing_offset_refused(self):
        self.msg(at(11), "ok")
        self.refused("date-time without an offset", start="2026-11-12T18:00:00")

    def test_title_prefix_required(self):
        self.msg(at(11), "ok")
        with self.assertRaises(ValueError):
            self.book(title="Dana")

    def test_zohar_refused(self):
        self.msg(at(11), "ok")
        self.refused("zohar", title="☕ Zohar")

    def test_never_lesson_refused(self):
        self.msg(at(11), "ok")
        actions._ready(self.store)
        actions.never_set(self.store, "calendar_create", CHAT, "les1", True, at(11))
        self.refused("never lesson")

    def test_cap_three_per_grant(self):
        self.msg(at(11), "ok")
        for i in range(3):
            self.assertEqual(self.book(title="☕ Dana%d" % i, start=START.replace("18", "1%d" % (i * 2)))["status"],
                             "done")
        r = self.book(title="☕ Dana9")
        self.assertEqual((r["status"], r["reason"]), ("refused", "3 writes in this batch already"))
        self.assertEqual(len(self.gws.writes()), 3)

    # --- the travel guard (owner 2026-11-19: never a slot that ignores the event before it) ---

    def ev(self, eid, start, end, location="", **kw):
        e = {"id": eid, "status": "confirmed", "summary": "Fixed", "start": {"dateTime": start}, "end": {"dateTime": end},
             "location": location}
        e.update(kw)
        self.gws.events[eid] = e

    def test_booking_inside_an_event_is_refused(self):
        self.msg(at(11), "ok")
        self.ev("fx", "2026-11-12T17:30:00+02:00", "2026-11-12T18:30:00+02:00", "Test Clinic")
        self.refused("collides with an event 17:30\u201318:30 on the personal calendar", location="Test Cafe")

    def test_too_soon_after_an_event_elsewhere_is_refused(self):
        self.msg(at(11), "ok")
        self.ev("fx", "2026-11-12T17:00:00+02:00", "2026-11-12T17:50:00+02:00", "Test Clinic")
        self.refused("starts 10 minutes after an event elsewhere (ends 17:50, buffer 20)", location="Test Cafe")
        self.refused("starts 10 minutes after an event elsewhere (ends 17:50, buffer 20)")   # unknown place: elsewhere
        self.assertEqual(self.book(start="2026-11-12T18:10:00+02:00", location="Test Cafe")["status"], "done")

    def test_same_place_needs_no_travel_buffer(self):
        self.msg(at(11), "ok")
        self.ev("fx", "2026-11-12T17:00:00+02:00", "2026-11-12T17:50:00+02:00", "Test Clinic")
        self.assertEqual(self.book(location="test clinic")["status"], "done")

    def test_next_event_too_soon_is_refused(self):
        self.msg(at(11), "ok")
        self.ev("fx", "2026-11-12T19:10:00+02:00", "2026-11-12T20:00:00+02:00", "Test Clinic")
        self.refused("ends 10 minutes before an event elsewhere (starts 19:10, buffer 20)", location="Test Cafe")
        self.assertEqual(self.book(end="2026-11-12T18:50:00+02:00", location="Test Cafe")["status"], "done")

    def test_an_accepted_plan_zohar_made_blocks_and_is_named_by_hours_only(self):   # owner 07.12.2026
        self.msg(at(11), "ok")
        self.ev("c", "2026-11-12T17:30:00+02:00", "2026-11-12T20:00:00+02:00", "Test Park",
                organizer={"email": "zohar@example.com", "displayName": "Zohar"},
                attendees=[{"self": True, "responseStatus": "accepted"}])
        self.refused("collides with an event 17:30\u201320:00 on the personal calendar", location="Test Cafe")

    def test_free_declined_cancelled_and_zohar_events_do_not_block(self):
        self.msg(at(11), "ok")
        self.ev("a", "2026-11-12T17:00:00+02:00", "2026-11-12T17:55:00+02:00", "X", transparency="transparent")
        self.ev("b", "2026-11-12T17:00:00+02:00", "2026-11-12T17:55:00+02:00", "X", status="cancelled")
        self.ev("c", "2026-11-12T17:00:00+02:00", "2026-11-12T17:55:00+02:00", "X",
                organizer={"email": "zohar@example.com", "displayName": "Zohar"})
        self.ev("d", "2026-11-12T17:00:00+02:00", "2026-11-12T17:55:00+02:00", "X",
                attendees=[{"self": True, "responseStatus": "declined"}])
        self.assertEqual(self.book(location="Test Cafe")["status"], "done")

    def test_calendar_unreadable_refuses_instead_of_guessing(self):
        self.msg(at(11), "ok")
        self.gws.boom_list = True
        r = self.book(location="Test Cafe")
        self.assertEqual((r["status"], r["reason"]), ("refused", "could not read the calendar around the slot"))
        self.assertEqual(self.gws.writes(), [])

    def test_undo_works(self):
        self.msg(at(11), "ok")
        r = self.book()
        u = actions.undo(self.store, self.cfg, r["action_id"], at(13), self.gws)
        self.assertEqual(u["status"], "done", u)
        self.assertEqual(actions.get_action(self.store, r["action_id"])["state"], "undone")

    def test_registered_tool(self):
        t = {x["hub_name"]: x for x in grants.TOOLS}["hub_grant_book"]
        self.assertFalse(t["annotations"]["readOnlyHint"])


if __name__ == "__main__":
    unittest.main()


class GrantKindTest(Base):
    def setUp(self):
        super().setUp()
        self.cfg = dict(CFG, zohar_chat_ids=[ZOHAR])
        self.gws = FakeGws()

    def open_kind(self, kind):
        return grants.open_grant(self.store, self.cfg, CHAT, "a test purpose", 24, 4, at(10), kind=kind)["grant_id"]

    def test_kind_is_stored_and_shown(self):
        g = self.open_kind("service")
        self.assertEqual(grants.grant_status(self.store, g, at(10))["grants"][0]["kind"], "service")

    def test_unknown_kind_refused(self):
        with self.assertRaises(ValueError):
            self.open_kind("party")

    def test_service_books_any_short_title(self):
        g = self.open_kind("service")
        self.msg(at(11), "Thursday 10:00 is free")
        r = grants.grant_book(self.store, self.cfg, g, "\U0001f488 Haircut", START, None, None, "agreed", at(12),
                              self.gws)
        self.assertEqual(r["status"], "done", r)

    def test_ask_never_books(self):
        g = self.open_kind("ask")
        self.msg(at(11), "yes it is ready")
        r = grants.grant_book(self.store, self.cfg, g, "☕ Garage", START, None, None, "x", at(12), self.gws)
        self.assertEqual((r["status"], r["reason"]), ("refused", "an ask grant never books"))
        self.assertEqual(self.gws.writes(), [])

    def test_meetup_still_needs_the_coffee_prefix(self):
        g = self.open_kind("meetup")
        self.msg(at(11), "ok")
        with self.assertRaises(ValueError):
            grants.grant_book(self.store, self.cfg, g, "Dana", START, None, None, "x", at(12), self.gws)

    def test_old_grants_table_gets_the_kind_column(self):
        db = self.store._db
        db.execute("DROP TABLE grants")
        db.execute("CREATE TABLE grants(id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, chat_name TEXT, purpose TEXT NOT "
                   "NULL, state TEXT NOT NULL, opened_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, max_msgs "
                   "INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0, last_in_at INTEGER, last_out_at INTEGER, pointer "
                   "INTEGER NOT NULL, scan_item_id INTEGER NOT NULL DEFAULT 0, last_wake_at INTEGER, woke_in_at INTEGER, "
                   "nudges INTEGER NOT NULL DEFAULT 0, handover_reason TEXT, handover_woken INTEGER NOT NULL DEFAULT 0, "
                   "closed_reason TEXT, closed_at INTEGER)")
        grants._kind_ready.discard(id(self.store))
        g = self.open_kind("ask")
        self.assertEqual(grants.grant_status(self.store, g, at(10))["grants"][0]["kind"], "ask")
