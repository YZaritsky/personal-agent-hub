import json
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, loop, wa_events
from mac_hub.batches import cut_batch
from mac_hub.store import Store

from track_a_fakes import T0, make_batch  # noqa: E402

ME, WORK = "me@example.com", "me@corp.example"
CFG = {"calendars": {"personal": {"calendar_id": "primary", "env": {}},
                     "corp": {"calendar_id": WORK, "env": {}}},
       "owner_mail": ME, "zohar_chat_ids": ["999@s.whatsapp.net"], "calendar_only": True,
       "batch_minutes": 15, "overlap_minutes": 60, "redeliver_minutes": 30, "max_msgs_per_chat": 40,
       "bridge_db": "/nonexistent/bridge.sqlite"}
START, MOVED = "2027-01-20T10:00:00+02:00", "2027-01-21T18:00:00+02:00"
OPEN = dict(CFG, zohar_in_listener=True)   # he opened Zohar's private chat for his own calendar


def epoch(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


class TwoCalendars:
    """In-memory personal and Corp calendars behind the `gws calendar events` argv (keyed by calendarId)."""

    def __init__(self):
        self.cals = {"primary": {}, WORK: {}}
        self.calls = []
        self.n = 0
        self.keep_description = None

    def __call__(self, argv):
        i = argv.index("events")
        verb = argv[i + 1]
        params = json.loads(argv[argv.index("--params") + 1])
        body = json.loads(argv[argv.index("--json") + 1]) if "--json" in argv else None
        self.calls.append((verb, params, body))
        cal = self.cals[params["calendarId"]]
        owner = ME if params["calendarId"] == "primary" else WORK
        if verb == "get":
            ev = cal.get(params["eventId"])
            return (0, json.dumps(ev), "") if ev else (1, "", "404 Not Found")
        if verb == "insert":
            self.n += 1
            ev = dict(body, id="ev%d" % self.n, status="confirmed", organizer={"email": owner, "self": True})
            if ev.get("attendees"):
                ev["attendees"] = ev["attendees"] + [{"email": owner, "self": True}]
            if self.keep_description is not None:
                ev["description"] = self.keep_description
            cal[ev["id"]] = ev
            return 0, json.dumps(ev), ""
        if verb == "patch":
            cal[params["eventId"]].update(body)
            return 0, json.dumps(cal[params["eventId"]]), ""
        if verb == "delete":
            cal.pop(params["eventId"], None)
            return 0, "", ""
        if verb == "list":
            lo, hi = epoch(params["timeMin"]), epoch(params["timeMax"])
            items = [e for e in cal.values() if (e.get("start") or {}).get("dateTime")
                     and lo <= epoch(e["start"]["dateTime"]) <= hi]
            return 0, json.dumps({"items": items}), ""
        return 1, "", "unknown"

    def writes(self):
        return [c for c in self.calls if c[0] in ("insert", "patch", "delete")]

    def add(self, cal, i, summary, start, end=None, **kw):
        owner = ME if cal == "primary" else WORK
        ev = {"id": i, "status": "confirmed", "summary": summary, "start": {"dateTime": start},
              "end": {"dateTime": end or start.replace("T10", "T11").replace("T18", "T19")}, "location": "",
              "organizer": {"email": owner, "self": True}}
        ev.update(kw)
        self.cals[cal][i] = ev
        return ev


def guest(email, name):
    return {"email": email, "displayName": name}


class WaEventsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.gws = TwoCalendars()
        self.now = T0 + 600
        # two past events are where the hub learns addresses from
        self.gws.add("primary", "old1", "Run", "2027-01-10T10:00:00+02:00",
                     attendees=[guest("dana.levi@example.com", "Dana Levi"), {"email": ME, "self": True}])
        self.gws.add(WORK, "old2", "Sync", "2027-01-11T10:00:00+02:00",
                     attendees=[guest("avi.levi@corp.example", "Avi Levi"), guest("avi.cohen@corp.example", "Avi Cohen"),
                                guest("zohar@example.com", "Zohar"), {"email": WORK, "self": True}])
        self.bid = make_batch(self.store, [
            ("wa:dana@c.us", {"chat_id": "dana@c.us", "chat_name": "Dana Levi", "text": "tomorrow at 10?"}),
            ("wa:avi@c.us", {"chat_id": "avi@c.us", "chat_name": "Avi Levi", "text": "lunch at 13:00"}),
            ("mail:7", {"from": "x", "subject": "y"})])

    def apply(self, **kw):
        c = {"batch_id": self.bid, "key": "wa:dana@c.us", "op": "create", "title": "Coffee with Dana", "start": START,
             "reason": "agreed in chat"}
        c.update(kw)
        return wa_events.event_apply(self.store, CFG, c, self.now, self.gws)

    def refused(self, reason, **kw):
        before = len(self.gws.writes())
        r = self.apply(**kw)
        self.assertEqual((r["status"], r.get("reason")), ("refused", reason), r)
        self.assertEqual(len(self.gws.writes()), before)

    def last_write(self):
        return self.gws.writes()[-1]

    # --- create: guests, calendar, description ---

    def test_known_guest_is_invited_and_notified(self):
        r = self.apply(guests=[{"name": "Dana Levi"}])
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual((verb, params["calendarId"], params["sendUpdates"]), ("insert", "primary", "all"))
        self.assertEqual(body["attendees"], [{"email": "dana.levi@example.com"}])
        self.assertEqual((r["invited"], r["not_invited"], r["calendar"]), (["Dana Levi"], [], "personal"))

    def test_unknown_guest_is_not_invited_and_nobody_is_mailed(self):
        r = self.apply(guests=[{"name": "Somebody New"}, {"name": "X", "email": "made.up@example.com"}])
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertNotIn("attendees", body)
        self.assertEqual(params["sendUpdates"], "none")
        self.assertEqual([g["why"] for g in r["not_invited"]], ["no known address", "address not on any of his events"])

    def test_ambiguous_first_name_is_not_invited(self):
        r = self.apply(key="wa:avi@c.us", title="Lunch Avi", guests=[{"name": "Avi"}])
        self.assertEqual((r["status"], r["invited"]), ("done", []))
        self.assertEqual(r["not_invited"], [{"name": "Avi", "why": "no known address"}])

    def test_name_matches_the_words_of_the_address(self):
        self.gws.add(WORK, "old3", "1:1", "2027-01-12T10:00:00+02:00", attendees=[{"email": "guy.tester@corp.example"}])
        r = self.apply(key="wa:avi@c.us", title="Lunch Avi", guests=[{"name": "Guy Tester"}])
        self.assertEqual(r["after"]["guests"], ["guy.tester@corp.example"])

    def test_corp_guest_puts_the_event_on_the_corp_calendar(self):
        r = self.apply(key="wa:avi@c.us", title="Lunch with Avi", guests=[{"name": "Avi Levi"}])
        self.assertEqual((r["status"], r["calendar"]), ("done", "corp"), r)
        self.assertEqual(self.last_write()[1]["calendarId"], WORK)

    def test_description_only_without_guests(self):
        alone = self.apply(title="Dentist", description="bring the x-ray")
        self.assertEqual((alone["after"]["description"], alone["description_dropped"]), ("bring the x-ray", False))
        with_guest = self.apply(title="Run with Dana", start="2027-01-22T10:00:00+02:00",
                                guests=[{"name": "Dana Levi"}], description="she said she has a family event")
        self.assertEqual(with_guest["status"], "done", with_guest)
        self.assertEqual((self.last_write()[2]["description"], with_guest["description_dropped"]), ("", True))

    def test_guest_event_that_reads_back_with_a_description_fails(self):
        self.gws.keep_description = "leaked"
        r = self.apply(guests=[{"name": "Dana Levi"}], description="private")
        self.assertEqual(r["status"], "failed")

    def test_zohar_is_never_invited_and_her_chat_is_refused(self):
        self.refused("zohar", guests=[{"name": "Zohar"}])
        b = make_batch(self.store, [("wa:999@s.whatsapp.net", {"chat_id": "999@s.whatsapp.net", "text": "at 10"})])
        self.refused("zohar", batch_id=b, key="wa:999@s.whatsapp.net")

    def test_refusals(self):
        self.refused("evidence must be a WhatsApp chat", key="mail:7")
        self.refused("key not in this batch", key="wa:other@c.us")
        self.refused("date-time without an offset", start="2027-01-20T10:00:00")
        self.refused("start is in the past", start="2027-01-14T10:00:00+02:00")
        self.refused("end is not after start", end=START)
        self.refused("more than 6 guests", guests=[{"name": "P %d" % i} for i in range(7)])
        self.gws.add("primary", "dup", "Coffee Dana", "2027-01-20T10:30:00+02:00")
        self.refused("exists")
        self.now = T0 + 2 * 3600 + 1
        self.refused("batch older than 2 hours", start="2027-01-25T10:00:00+02:00")

    def test_never_lesson_and_caps(self):
        actions.never_set(self.store, "calendar_create", "dana@c.us", "les1", True, self.now)
        self.refused("never lesson")
        for i in range(5):
            r = self.apply(key="wa:avi@c.us", title="Thing %d" % i, start="2027-02-%02dT10:00:00+02:00" % (i + 1))
            self.assertEqual(r["status"], "done", r)
        self.refused("5 writes in this batch already", key="wa:avi@c.us", title="Sixth",
                     start="2027-03-01T10:00:00+02:00")

    def test_chat_with_an_open_coordination_grant_is_left_to_the_meetups_task(self):
        from mac_hub import grants
        self.store._db.executescript(grants.SCHEMA)
        b = make_batch(self.store, [("wa:972500000001@c.us", {"chat_id": "972500000001@c.us", "chat_name": "Eli",
                                                               "text": "tomorrow at 10"})])
        g = grants.open_grant(self.store, CFG, "972500000001@c.us", "coffee next week", 24, 4, self.now)
        self.assertIn("grant_id", g, g)
        self.refused("coordination grant open on this chat", batch_id=b, key="wa:972500000001@c.us")
        self.assertEqual(wa_events._skip_reason(self.store, CFG, "wa:972500000001@c.us",
                                                [{"payload": {"text": "tomorrow at 10"}}], self.now),
                         "coordination grant open: the Meetups task owns this chat")

    def test_test_batch_is_a_dry_run(self):
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws)
        b = make_batch(self.store, [("wa:dana@c.us", {"chat_id": "dana@c.us", "chat_name": "Dana Levi",
                                                      "text": "at 10"})], test=True)
        r = self.apply(batch_id=b, guests=[{"name": "Dana Levi"}])
        self.assertEqual((r["status"], r["after"]["guests"]), ("dry_run", ["dana.levi@example.com"]))
        self.assertEqual(self.gws.writes(), [])

    def test_weekly_event_invites_nobody_and_can_be_undone(self):
        r = self.apply(title="Breakfast at the office", repeat="weekly", guests=[{"name": "Dana Levi"}],
                       description="every Thursday")
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual((body["recurrence"], body["start"]["timeZone"], body["end"]["timeZone"], params["sendUpdates"]),
                         (["RRULE:FREQ=WEEKLY"], "Asia/Jerusalem", "Asia/Jerusalem", "none"))
        self.assertNotIn("attendees", body)
        self.assertEqual(r["not_invited"], [{"name": "Dana Levi", "why": "repeating event: nobody is invited"}])
        self.assertEqual((r["repeat"], r["after"]["description"], r["after"]["repeat"]),
                         ("weekly", "every Thursday", "weekly"))
        self.assertEqual(wa_events.events_recent(self.store, 24, self.now)["events"][0]["repeats"], "weekly")
        self.refused("a whole recurring series", op="move", event_id=r["event_id"], start=MOVED)
        self.refused("a whole recurring series", op="cancel", event_id=r["event_id"])
        self.assertEqual(actions.undo(self.store, CFG, r["action_id"], self.now, self.gws)["status"], "done")
        self.assertNotIn(r["event_id"], self.gws.cals["primary"])

    def test_weekly_event_until_a_date_and_its_refusals(self):
        r = self.apply(key="wa:avi@c.us", title="Gym", start="2027-02-02T07:00:00+02:00", repeat="weekly",
                       repeat_until="2027-03-31")
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(self.last_write()[2]["recurrence"], ["RRULE:FREQ=WEEKLY;UNTIL=20270331T205959Z"])
        self.refused("repeat_until is not after the start", title="Yoga", start="2027-02-03T07:00:00+02:00",
                     repeat="weekly", repeat_until="2027-02-03")
        for bad in (dict(repeat="daily"), dict(repeat="weekly", op="move", event_id="x", start=MOVED),
                    dict(repeat_until="2027-03-31"), dict(repeat="weekly", repeat_until="31.3")):
            with self.assertRaises(ValueError):
                self.apply(**bad)

    def test_weekly_dry_run_on_a_test_batch(self):
        b = make_batch(self.store, [("wa:dana@c.us", {"chat_id": "dana@c.us", "chat_name": "Dana Levi",
                                                      "text": "every Thursday at 9"})], test=True)
        r = self.apply(batch_id=b, title="Breakfast", repeat="weekly", guests=[{"name": "Dana Levi"}])
        self.assertEqual((r["status"], r["after"]["repeat"], r["after"]["guests"], r["not_invited"][0]["why"]),
                         ("dry_run", "weekly", [], "repeating event: nobody is invited"))
        self.assertEqual(self.gws.writes(), [])

    # --- tentative events: agreed, but not final (owner 2026-11-18) ---

    def test_tentative_event_is_marked_and_invites_nobody(self):
        r = self.apply(title="Saturday night with Dana", tentative=True, guests=[{"name": "Dana Levi"}],
                       description="Agreed: Saturday night. Open: the hour")
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual(body["summary"], "\u2753 Saturday night with Dana")
        self.assertNotIn("attendees", body)
        self.assertEqual(params["sendUpdates"], "none")
        self.assertEqual(r["not_invited"], [{"name": "Dana Levi", "why": "tentative event: nobody is invited"}])
        self.assertEqual((r["tentative"], r["after"]["tentative"], r["after"]["guests"], r["after"]["description"]),
                         (True, True, [], "Agreed: Saturday night. Open: the hour"))
        with self.assertRaises(ValueError):
            self.apply(tentative=True, op="cancel", event_id=r["event_id"])
        with self.assertRaises(ValueError):
            self.apply(tentative="yes")

    def test_tentative_dry_run_on_a_test_batch(self):
        b = make_batch(self.store, [("wa:dana@c.us", {"chat_id": "dana@c.us", "chat_name": "Dana Levi",
                                                      "text": "Saturday night"})], test=True)
        r = self.apply(batch_id=b, title="Saturday night", tentative=True, guests=[{"name": "Dana Levi"}])
        self.assertEqual((r["status"], r["after"]["tentative"], r["after"]["summary"], r["after"]["guests"],
                          r["not_invited"][0]["why"]),
                         ("dry_run", True, "\u2753 Saturday night", [], "tentative event: nobody is invited"))
        self.assertEqual(self.gws.writes(), [])

    def test_a_move_keeps_the_mark_until_the_run_says_final(self):
        r = self.apply(title="Saturday night with Dana", tentative=True)
        later = self.apply(op="move", event_id=r["event_id"], start=MOVED, title=None)   # still not final
        self.assertEqual(later["status"], "done", later)
        self.assertEqual(later["after"]["summary"], "\u2753 Saturday night with Dana")
        self.assertNotIn("summary", self.last_write()[2])
        final = self.apply(op="move", event_id=r["event_id"], start="2027-01-21T20:30:00+02:00", tentative=False,
                           location="Dana's place", title=None)
        self.assertEqual(final["status"], "done", final)
        self.assertEqual((self.last_write()[2]["summary"], final["after"]["summary"], final["after"]["location"]),
                         ("Saturday night with Dana", "Saturday night with Dana", "Dana's place"))
        again = self.apply(op="move", event_id=r["event_id"], start="2027-01-21T21:00:00+02:00", tentative=True,
                           title="Saturday night at Dana's")
        self.assertEqual(again["after"]["summary"], "\u2753 Saturday night at Dana's")

    def test_a_second_create_on_the_day_of_a_tentative_event_is_refused(self):
        r = self.apply(title="Saturday night with Dana", tentative=True)
        self.refused("a tentative event from this chat exists that day: move it", title="Dinner at Dana's",
                     start="2027-01-20T20:00:00+02:00")
        self.assertEqual(self.apply(key="wa:avi@c.us", title="Lunch Avi", start="2027-01-20T13:00:00+02:00")["status"],
                         "done")                                                    # another chat is not held back
        self.apply(op="move", event_id=r["event_id"], start=START, tentative=False, title=None)
        self.assertEqual(self.apply(title="Dinner at Dana's", start="2027-01-20T20:00:00+02:00")["status"], "done")

    # --- his own events: a run names the event in its ack, the hub then follows the chat for it ---

    def handled(self, key, ref, test=False):
        """A run acked this chat `already_handled` with `ref`."""
        self.h = getattr(self, "h", 0) + 1
        bid = make_batch(self.store, [(key, {"chat_id": key[3:], "text": "סגור", "from_me": True, "n": self.h})],
                         created=self.now - 60, test=test)
        self.store.ack_batch_row(bid, self.now - 30, [(key, "already_handled", json.dumps({"ref": ref, "reason": "exists"}))])

    def soon(self, hours=30):
        return datetime.fromtimestamp(self.now + hours * 3600, wa_events.TZ).isoformat()

    def open_ids(self, key, now=None):
        got = wa_events.decorate_item(self.store, {"key": key}, now or self.now)
        return [(e["event_id"], e["calendar"]) for e in got.get("open_events") or []]

    def test_his_own_event_named_in_an_ack_is_followed_like_a_hub_event(self):
        self.gws.add("primary", "hand1", "Dinner with Dana", self.soon(), location="Old place")
        self.gws.add(WORK, "hand2", "Sync with Avi", self.soon())
        self.handled("wa:dana@c.us", "hand1")
        self.handled("wa:avi@c.us", "hand2")
        self.assertEqual(wa_events.link_events(self.store, CFG, self.now, self.gws), 2)
        got = wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now)["open_events"]
        self.assertEqual([(e["event_id"], e["calendar"], e["title"], e["location"], e["tentative"]) for e in got],
                         [("hand1", "personal", "Dinner with Dana", "Old place", False)])
        self.assertEqual(self.open_ids("wa:avi@c.us"), [("hand2", "corp")])
        calls = len(self.gws.calls)
        self.assertEqual(wa_events.link_events(self.store, CFG, self.now + 60, self.gws), 0)   # an ack is read once
        self.assertEqual(len(self.gws.calls), calls)
        # the other side sends the place with no time word and he wrote nothing: the chat reaches the run
        self.store.upsert_item("whatsapp", "wa:dana@c.us", "p1", self.now + 120, "fpp1",
                               {"chat_id": "dana@c.us", "text": "https://maps.app.goo.gl/abc", "from_me": False})
        self.store.upsert_item("whatsapp", "wa:zed@c.us", "p2", self.now + 120, "fpp2",
                               {"chat_id": "zed@c.us", "text": "https://maps.app.goo.gl/abc", "from_me": False})
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 130), 1)
        self.assertEqual([g["key"] for g in self.store.pending_items(-1, exclude_open=True)], ["wa:dana@c.us"])
        # the hub cancels it: no longer an open event of the chat
        self.assertEqual(self.apply(op="cancel", event_id="hand1")["status"], "done")
        self.assertEqual(self.open_ids("wa:dana@c.us"), [])

    def test_an_ack_links_only_an_event_he_organizes(self):
        self.gws.add("primary", "theirs", "Party", self.soon(), organizer={"email": "host@example.com"})
        self.gws.add("primary", "series", "Weekly", self.soon(), recurrence=["RRULE:FREQ=WEEKLY"])
        self.gws.add("primary", "past1", "Old", self.soon(-48))
        self.gws.add("primary", "withzohar", "Dinner with Zohar", self.soon())
        made = self.apply(title="Coffee", start=self.soon(50))
        refs = {"wa:a@c.us": "theirs", "wa:b@c.us": "series", "wa:c@c.us": "gone1", "wa:d@c.us": None,
                "wa:e@c.us": "not an id!", "wa:f@c.us": "past1", "wa:g@c.us": "withzohar", "wa:h@c.us": made["action_id"]}
        for key, ref in refs.items():
            self.handled(key, ref)
        self.handled("wa:t@c.us", "hand1", test=True)
        self.gws.add("primary", "hand1", "Real", self.soon())
        while self.store._db.execute("SELECT COUNT(*) FROM event_links").fetchone()[0] < 9:
            self.assertEqual(wa_events.link_events(self.store, CFG, self.now, self.gws), 0)
        for key in list(refs) + ["wa:t@c.us"]:
            self.assertEqual(self.open_ids(key), [], key)
        self.assertEqual(dict(self.store._db.execute("SELECT key, why FROM event_links")),
                         {"wa:a@c.us": "not his event", "wa:b@c.us": "a recurring series", "wa:c@c.us": "not found",
                          "wa:d@c.us": "no event id in ref", "wa:e@c.us": "no event id in ref", "wa:f@c.us": "started",
                          "wa:g@c.us": "zohar", "wa:h@c.us": "a hub action", "wa:t@c.us": "test batch"})

    def test_zohar_event_is_linked_only_from_her_own_opened_chat(self):
        self.gws.add("primary", "withzohar", "Dinner with Zohar", self.soon())
        self.handled("wa:999@s.whatsapp.net", "withzohar")
        self.assertEqual(wa_events.link_events(self.store, OPEN, self.now, self.gws), 1)
        self.assertEqual(self.open_ids("wa:999@s.whatsapp.net"), [("withzohar", "personal")])

    def test_a_calendar_that_cannot_be_read_is_tried_again_later(self):
        self.gws.add("primary", "hand1", "Dinner", self.soon())
        self.handled("wa:dana@c.us", "hand1")

        def down(argv):
            return 1, "", "500 backend error"
        self.assertEqual(wa_events.link_events(self.store, CFG, self.now, down), 0)
        self.assertEqual(wa_events.link_events(self.store, CFG, self.now + 60, self.gws), 0)      # backing off
        self.assertEqual(wa_events.link_events(self.store, CFG, self.now + 700, self.gws), 1)

    def test_the_batch_tells_the_run_to_name_an_existing_event_in_the_ack(self):
        out = {"batch_id": "b1", "items": [{"key": "wa:dana@c.us"}]}
        self.assertIn("ref", wa_events.decorate_batch(self.store, CFG, out, self.now)["ack_note"])
        self.assertFalse(wa_events.decorate_batch(self.store, CFG, {"batch_id": None, "items": []}, self.now))
        self.assertFalse(wa_events.decorate_batch(self.store, dict(CFG, calendar_only=False), out, self.now))

    def test_a_proposed_new_time_moves_a_final_event_and_marks_it_until_answered(self):
        r = self.apply(title="Coffee with Dana")
        m = self.apply(op="move", event_id=r["event_id"], start=MOVED, tentative=True, title=None)
        self.assertEqual(m["status"], "done", m)
        ev = self.gws.cals["primary"][r["event_id"]]
        self.assertEqual((ev["summary"], ev["start"]["dateTime"]), ("\u2753 Coffee with Dana", MOVED))
        got = wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now)["open_events"]
        self.assertEqual([(e["event_id"], e["tentative"]) for e in got], [(r["event_id"], True)])
        self.apply(op="move", event_id=r["event_id"], start=MOVED, tentative=False, title=None)   # the yes
        self.assertEqual(self.gws.cals["primary"][r["event_id"]]["summary"], "Coffee with Dana")

    # --- clash check at write time (owner 2026-11-26) ---

    def busy(self, start, end, i="busy1", cal="primary", **kw):
        return self.gws.add(cal, i, "Standup", start, end, **kw)

    def test_a_final_event_that_collides_is_written_marked_and_reported(self):
        self.busy("2027-01-20T10:30:00+02:00", "2027-01-20T11:30:00+02:00", cal=WORK)       # on the other calendar
        r = self.apply()                                                                    # 10:00-11:00, personal
        self.assertEqual(r["status"], "done", r)
        self.assertIn("collides with an event 10:30", r["clash"])
        self.assertEqual(self.gws.cals["primary"][r["event_id"]]["summary"], "\u26a0\ufe0f Coffee with Dana")
        got = wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now)["open_events"]
        self.assertEqual([e["tentative"] for e in got], [False])                            # a warning is not "not final"
        free = self.apply(key="wa:avi@c.us", title="Lunch Avi", start="2027-01-20T13:00:00+02:00")
        self.assertNotIn("clash", free)
        self.assertEqual(self.gws.cals["primary"][free["event_id"]]["summary"], "Lunch Avi")

    def test_the_clash_mark_never_reaches_a_guest_and_a_guessed_hour_is_not_checked(self):
        self.busy("2027-01-20T10:30:00+02:00", "2027-01-20T11:30:00+02:00")
        r = self.apply(guests=[{"name": "Dana Levi"}])
        self.assertIn("collides", r["clash"])                                               # he is still told
        self.assertEqual(self.gws.cals["primary"][r["event_id"]]["summary"], "Coffee with Dana")
        t = self.apply(key="wa:avi@c.us", title="Saturday thing", start="2027-01-20T10:45:00+02:00", tentative=True)
        self.assertNotIn("clash", t)                                                        # the hour is a guess
        self.assertEqual(self.gws.cals["primary"][t["event_id"]]["summary"], "\u2753 Saturday thing")

    def test_travel_time_counts_only_between_two_known_places(self):
        self.busy("2027-01-20T08:00:00+02:00", "2027-01-20T09:50:00+02:00", location="Haifa port")
        r = self.apply(location="Tel Aviv cafe")                                            # starts 10 minutes later, elsewhere
        self.assertIn("starts 10 minutes after an event elsewhere", r["clash"])
        self.busy("2027-01-21T08:00:00+02:00", "2027-01-21T09:50:00+02:00", i="busy2")      # no place on it
        r2 = self.apply(key="wa:avi@c.us", title="Lunch Avi", start="2027-01-21T10:00:00+02:00", location="Tel Aviv cafe")
        self.assertNotIn("clash", r2)                                                       # an unknown place is no travel
        r3 = self.apply(key="wa:avi@c.us", title="Tea Avi", start="2027-01-22T10:00:00+02:00")
        self.assertNotIn("clash", r3)

    def test_a_move_checks_the_new_slot_without_itself_and_clears_the_mark(self):
        self.busy("2027-01-20T10:30:00+02:00", "2027-01-20T11:30:00+02:00")
        r = self.apply()
        eid = r["event_id"]
        same = self.apply(op="move", event_id=eid, start=START, title=None, location="Cafe Noir")   # only a place
        self.assertIn("collides with an event 10:30", same["clash"])                        # still the other event, not itself
        moved = self.apply(op="move", event_id=eid, start="2027-01-20T14:00:00+02:00", title=None)
        self.assertEqual((moved["status"], moved.get("clash")), ("done", None), moved)
        self.assertEqual(self.gws.cals["primary"][eid]["summary"], "Coffee with Dana")      # the mark goes with the clash

    def test_a_placeholder_event_with_a_guessed_hour_is_not_a_clash(self):
        self.busy("2027-01-20T10:15:00+02:00", "2027-01-20T12:15:00+02:00", i="guess")
        self.gws.cals["primary"]["guess"]["summary"] = "\u2753 Saturday thing"      # another chat's proposal, hour guessed
        r = self.apply()
        self.assertEqual((r["status"], r.get("clash")), ("done", None), r)
        self.assertEqual(self.gws.cals["primary"][r["event_id"]]["summary"], "Coffee with Dana")

    def test_an_unreadable_calendar_never_blocks_or_marks_the_write(self):
        real = self.gws

        def flaky(argv):
            params = json.loads(argv[argv.index("--params") + 1])
            if argv[argv.index("events") + 1] == "list" and "timeMin" in params and params["calendarId"] == WORK \
                    and flaky.on:
                return 1, "", "500 backend error"
            return real(argv)
        flaky.on = False
        c = {"batch_id": self.bid, "key": "wa:dana@c.us", "op": "create", "title": "Coffee with Dana", "start": START,
             "reason": "agreed in chat"}
        orig = wa_events._clash

        def clash_with_outage(*a, **k):
            flaky.on = True
            try:
                return orig(*a, **k)
            finally:
                flaky.on = False
        with mock.patch.object(wa_events, "_clash", clash_with_outage):
            r = wa_events.event_apply(self.store, CFG, c, self.now, flaky)
        self.assertEqual((r["status"], r.get("clash"), r.get("clash_check")), ("done", None, "calendars could not be read"), r)
        self.assertEqual(real.cals["primary"][r["event_id"]]["summary"], "Coffee with Dana")

    def test_open_events_reach_the_batch_item(self):
        self.assertEqual(wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now), {})
        r = self.apply(title="Saturday night with Dana", tentative=True)
        got = wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now)
        self.assertEqual([(e["event_id"], e["title"], e["tentative"], e["calendar"]) for e in got["open_events"]],
                         [(r["event_id"], "\u2753 Saturday night with Dana", True, "personal")])
        self.assertTrue(got["open_events_note"])
        self.assertEqual(wa_events.decorate_item(self.store, {"key": "wa:avi@c.us"}, self.now), {})
        self.assertEqual(wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, epoch(START) + 3 * 3600), {})
        self.apply(op="cancel", event_id=r["event_id"])
        self.assertEqual(wa_events.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now), {})

    # --- Zohar's private chat, opened for his own calendar (owner 2026-11-18) ---

    def zohar(self, **kw):
        """A change whose evidence is Zohar's private chat, with `zohar_in_listener` on."""
        if not hasattr(self, "nb"):
            self.nb = make_batch(self.store, [("wa:999@s.whatsapp.net", {"chat_id": "999@s.whatsapp.net",
                                                                        "chat_name": "Zohar", "text": "at 20:00?"})])
        c = {"batch_id": self.nb, "key": "wa:999@s.whatsapp.net", "op": "create", "title": "Dinner with Zohar",
             "start": START, "reason": "agreed in chat"}
        c.update(kw)
        return wa_events.event_apply(self.store, OPEN, c, self.now, self.gws)

    def test_open_zohar_chat_creates_his_event_and_invites_her(self):
        r = self.zohar(guests=[{"name": "Zohar"}])
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual((verb, params["calendarId"], params["sendUpdates"]), ("insert", "primary", "all"))
        self.assertEqual(body["attendees"], [{"email": "zohar@example.com"}])
        self.assertEqual(r["not_invited"], [])

    def test_open_zohar_chat_changes_nothing_for_other_chats(self):
        c = {"batch_id": self.bid, "key": "wa:dana@c.us", "op": "create", "title": "Coffee with Dana", "start": START,
             "reason": "agreed in chat", "guests": [{"name": "Zohar"}]}
        r = wa_events.event_apply(self.store, OPEN, c, self.now, self.gws)
        self.assertEqual((r["status"], r["reason"]), ("refused", "zohar"))
        c = dict(c, title="Dinner with Zohar", guests=[])
        self.assertEqual(wa_events.event_apply(self.store, OPEN, c, self.now, self.gws)["reason"], "zohar")
        self.assertEqual(self.gws.writes(), [])

    def test_open_zohar_chat_adds_a_place_and_her_to_his_event_and_undoes_it(self):
        self.gws.add("primary", "eve", "Evening out", START)
        r = self.zohar(op="move", event_id="eve", start=START, location="Cafe Test", guests=[{"name": "Zohar"}])
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual((verb, body["location"], params["sendUpdates"]), ("patch", "Cafe Test", "all"))
        self.assertEqual(body["attendees"], [{"email": "zohar@example.com"}])
        self.assertEqual((r["after"]["location"], r["after"]["guests"]), ("Cafe Test", ["zohar@example.com"]))
        self.assertEqual(actions.undo(self.store, OPEN, r["action_id"], self.now, self.gws)["status"], "done")
        ev = self.gws.cals["primary"]["eve"]
        self.assertEqual((ev["location"], ev["attendees"]), ("", []))

    def test_open_zohar_chat_never_touches_her_events_or_events_with_other_guests(self):
        self.gws.add("primary", "hers", "Dinner", START, organizer={"email": "zohar@example.com"},
                     attendees=[{"email": ME, "self": True}, guest("zohar@example.com", "Zohar")])
        r = self.zohar(op="move", event_id="hers", start=MOVED)
        self.assertEqual((r["status"], r["reason"]), ("refused", "not his event (someone else organizes it)"))
        self.gws.add("primary", "trio", "Board games", START, attendees=[guest("dana.levi@example.com", "Dana Levi")])
        r = self.zohar(op="move", event_id="trio", start=START, location="Cafe Test")
        self.assertEqual((r["status"], r["reason"]), ("refused", "event not linked to this chat"))
        self.assertEqual(self.gws.writes(), [])

    def test_open_zohar_chat_with_no_known_address_invites_nobody(self):
        del self.gws.cals[WORK]["old2"]
        r = self.zohar(guests=[{"name": "Zohar"}])
        self.assertEqual((r["status"], r["invited"]), ("done", []))
        self.assertEqual(r["not_invited"][0]["why"], "zohar's address is not known")
        self.assertEqual(self.last_write()[1]["sendUpdates"], "none")

    def test_closed_by_default_and_her_address_is_not_harvested(self):
        self.refused("zohar", batch_id=make_batch(self.store, [("wa:999@s.whatsapp.net", {
            "chat_id": "999@s.whatsapp.net", "text": "at 10"})]), key="wa:999@s.whatsapp.net")
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws, force=True)
        self.assertNotIn("zohar@example.com", [c["email"] for c in wa_events._contacts(self.store)])
        wa_events.refresh_contacts(self.store, OPEN, self.now, self.gws, force=True)
        self.assertIn("zohar@example.com", [c["email"] for c in wa_events._contacts(self.store)])

    # --- which events teach addresses (owner 2026-12-07) ---

    def known(self):
        return {c["email"]: c["name"] for c in wa_events._contacts(self.store)}

    def test_an_invitation_he_has_not_accepted_teaches_no_address(self):
        for i, status in enumerate([None, "needsAction", "tentative", "declined"]):
            me = {"email": ME, "self": True}
            if status:
                me["responseStatus"] = status
            self.gws.add("primary", "inv%d" % i, "Drinks", "2027-01-12T18:00:00+02:00",
                         organizer={"email": "stranger@example.net"},
                         attendees=[guest("omer.fake@example.net", "Omer Bar"), me])
        r = self.apply(guests=[{"name": "Omer Bar"}])   # the hub builds its table here, as the listener does
        self.assertEqual((r["status"], r["invited"]), ("done", []), r)
        self.assertEqual(r["not_invited"], [{"name": "Omer Bar", "why": "no known address"}])
        self.assertNotIn("omer.fake@example.net", self.known())
        self.assertNotIn("stranger@example.net", self.known())
        self.assertIn("dana.levi@example.com", self.known())            # his own events still teach
        self.gws.cals["primary"]["inv1"]["attendees"][1]["responseStatus"] = "accepted"
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws, force=True)
        self.assertEqual((self.known()["omer.fake@example.net"], self.known()["stranger@example.net"]),
                         ("Omer Bar", ""))                               # once he accepts, the event is his

    def test_an_unanswered_invitation_naming_a_corp_organizer_teaches_nothing(self):
        me = {"email": WORK, "self": True, "responseStatus": "needsAction"}   # an emailed .ics names any organizer
        self.gws.add(WORK, "w1", "Planning", "2027-01-12T10:00:00+02:00", organizer={"email": "lead@corp.example"},
                     attendees=[guest("eyal.fake@example.net", "Eyal Tester"), me])
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws, force=True)
        self.assertFalse({"eyal.fake@example.net", "lead@corp.example"} & set(self.known()))
        self.assertIn("avi.levi@corp.example", self.known())                 # his own Corp meeting still teaches
        me["responseStatus"] = "accepted"
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws, force=True)
        self.assertIn("eyal.fake@example.net", self.known())

    def test_a_new_rule_rebuilds_the_table_at_once_but_only_from_both_calendars(self):
        self.gws.add("primary", "inv", "Drinks", "2027-01-12T18:00:00+02:00", organizer={"email": "x@example.net"},
                     attendees=[guest("omer.fake@example.net", "Omer Bar"), {"email": ME, "self": True}])
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws)
        with self.store._lock:   # a table built by the old rule, which learned from every invitation
            self.store._db.execute("INSERT OR REPLACE INTO contacts(email, name, calendar, seen_at) VALUES(?,?,?,?)",
                                   ("omer.fake@example.net", "Omer Bar", "personal", self.now))
            self.store._db.execute("UPDATE contacts_meta SET rule=?", (wa_events.CONTACTS_RULE - 1,))
        down = lambda argv: (1, "", "down") if WORK in argv[argv.index("--params") + 1] else self.gws(argv)
        self.assertIsNotNone(wa_events.refresh_contacts(self.store, CFG, self.now + 60, down))
        self.assertIn("omer.fake@example.net", self.known())             # one calendar unread: old rows stay
        self.assertIsNotNone(wa_events.refresh_contacts(self.store, CFG, self.now + 120, self.gws))
        self.assertNotIn("omer.fake@example.net", self.known())          # within 12 hours, rebuilt anyway
        self.assertIsNone(wa_events.refresh_contacts(self.store, CFG, self.now + 180, self.gws))

    def test_events_find_shows_his_events_with_zohar_only_when_open(self):
        self.gws.add("primary", "c", "Dinner with Zohar", "2027-01-20T20:00:00+02:00")
        self.gws.add("primary", "h", "Zohar's thing", "2027-01-20T21:00:00+02:00", organizer={"email": "zohar@example.com"})
        span = ("2027-01-20T00:00:00+02:00", "2027-01-21T00:00:00+02:00")
        ids = lambda cfg: [e["event_id"] for e in wa_events.events_find(self.store, cfg, *span, None, self.now,
                                                                       self.gws)["events"]]
        self.assertEqual((ids(CFG), ids(OPEN)), ([None], ["c"]))   # closed: his own plan is a busy block only

    # --- move and cancel ---

    def test_move_notifies_guests_and_keeps_length(self):
        made = self.apply(guests=[{"name": "Dana Levi"}])
        r = self.apply(op="move", event_id=made["event_id"], start=MOVED)
        self.assertEqual(r["status"], "done", r)
        verb, params, body = self.last_write()
        self.assertEqual((verb, params["sendUpdates"]), ("patch", "all"))
        self.assertEqual(body["end"]["dateTime"], "2027-01-21T19:00:00+02:00")
        self.assertNotIn("description", body)

    def test_move_of_a_guest_event_changes_the_time_only(self):
        made = self.apply(guests=[{"name": "Dana Levi"}])
        r = self.apply(op="move", event_id=made["event_id"], start=MOVED, title="Coffee - she has a family event",
                       location="the clinic")
        self.assertEqual((r["status"], r["title_and_place_kept"]), ("done", True), r)
        self.assertEqual(sorted(self.last_write()[2]), ["end", "start"])
        solo = self.apply(title="Errand", start="2027-01-28T10:00:00+02:00")
        r = self.apply(op="move", event_id=solo["event_id"], start="2027-01-29T10:00:00+02:00", title="Errand B",
                       location="Mall")
        self.assertEqual((r["after"]["summary"], r["after"]["location"], r["title_and_place_kept"]),
                         ("Errand B", "Mall", False))

    def test_move_distance_and_text_length_caps(self):
        made = self.apply(title="Errand Dana")
        self.refused("move of more than 60 days", op="move", event_id=made["event_id"],
                     start="2027-06-01T10:00:00+02:00")
        self.refused("title or location longer than 120 characters", title="x" * 121,
                     start="2027-01-30T10:00:00+02:00")

    def test_unknown_coordination_state_refuses_and_keeps_the_chat_for_the_run(self):
        with mock.patch("mac_hub.grants.chat_has_open_grant", side_effect=RuntimeError("db")):
            self.refused("coordination state unknown")
            self.assertIsNone(wa_events._skip_reason(self.store, CFG, "wa:dana@c.us",
                                                     [{"payload": {"text": "tomorrow at 10", "from_me": True}}],
                                                     self.now))

    def test_move_and_cancel_need_his_own_linked_event(self):
        self.gws.add("primary", "theirs", "Dana party", START, organizer={"email": "dana.levi@example.com"})
        self.refused("not his event (someone else organizes it)", op="move", event_id="theirs", start=MOVED)
        self.gws.add("primary", "unrelated", "Board meeting", START)
        self.refused("event not linked to this chat", op="cancel", event_id="unrelated")
        self.gws.add("primary", "series", "Dana weekly", START, recurrence=["RRULE:FREQ=WEEKLY"])
        self.refused("a whole recurring series", op="cancel", event_id="series")
        self.gws.add("primary", "past", "Dana lunch", "2027-01-15T06:00:00+02:00")
        self.refused("the event already started", op="cancel", event_id="past")
        r = self.apply(op="cancel", event_id="nope")
        self.assertEqual(r["status"], "failed")

    def test_event_linked_by_title_or_guest(self):
        self.gws.add("primary", "t1", "Dinner Dana", START)
        self.assertEqual(self.apply(op="move", event_id="t1", start=MOVED)["status"], "done")
        self.gws.add(WORK, "t2", "Planning", START, attendees=[guest("avi.levi@corp.example", "Avi Levi")])
        r = self.apply(key="wa:avi@c.us", op="cancel", calendar="corp", event_id="t2")
        self.assertEqual((r["status"], r["guests_notified"]), ("done", True), r)
        self.assertEqual(self.last_write()[1]["sendUpdates"], "all")
        self.assertNotIn("t2", self.gws.cals[WORK])

    def test_undo_create_move_cancel(self):
        made = self.apply(guests=[{"name": "Dana Levi"}])
        moved = self.apply(op="move", event_id=made["event_id"], start=MOVED)
        self.assertEqual(actions.undo(self.store, CFG, moved["action_id"], self.now, self.gws)["status"], "done")
        self.assertEqual(self.gws.cals["primary"][made["event_id"]]["start"]["dateTime"], START)
        gone = self.apply(op="cancel", event_id=made["event_id"])
        self.assertEqual(gone["status"], "done", gone)
        back = actions.undo(self.store, CFG, gone["action_id"], self.now, self.gws)
        self.assertEqual(back["status"], "done", back)
        ev = self.gws.cals["primary"][back["event_id"]]
        self.assertEqual((ev["summary"], ev["attendees"][0]["email"]), ("Coffee with Dana", "dana.levi@example.com"))
        fresh = self.apply(title="Solo errand", start="2027-01-27T10:00:00+02:00")
        self.assertEqual(actions.undo(self.store, CFG, fresh["action_id"], self.now, self.gws)["status"], "done")
        self.assertNotIn(fresh["event_id"], self.gws.cals["primary"])

    def test_events_recent_lists_what_was_done_with_the_undo_id(self):
        made = self.apply(guests=[{"name": "Dana Levi"}])
        self.now += 60
        moved = self.apply(op="move", event_id=made["event_id"], start=MOVED)
        self.now += 60
        r = wa_events.events_recent(self.store, None, self.now)
        self.assertEqual([(e["what"], e["state"], e["action_id"]) for e in r["events"]],
                         [("moved", "verified", moved["action_id"]), ("created", "verified", made["action_id"])])
        self.assertEqual((r["events"][0]["was_start"], r["events"][0]["start"], r["events"][0]["chat"]),
                         (START, MOVED, "Dana Levi"))
        self.assertEqual(r["events"][1]["guests"], ["dana.levi@example.com"])
        actions.undo(self.store, CFG, moved["action_id"], self.now, self.gws)
        self.assertEqual(wa_events.events_recent(self.store, 24, self.now)["events"][0]["state"], "undone")
        self.assertEqual(wa_events.events_recent(self.store, 1, self.now + 2 * 3600)["events"], [])
        b = make_batch(self.store, [("wa:dana@c.us", {"chat_id": "dana@c.us", "text": "at 10"})], test=True)
        self.apply(batch_id=b, title="Dry", start="2027-02-01T10:00:00+02:00")
        self.assertNotIn("Dry", [e["title"] for e in wa_events.events_recent(self.store, 24, self.now)["events"]])

    def test_saved_contacts_are_used_survive_rebuilds_and_can_change(self):
        save = lambda *a: wa_events.contact_set(self.store, CFG, *a, "he said so", self.now)
        self.assertEqual(save("Somebody New", "New.Person@Example.com", None)["status"], "saved")
        made = self.apply(guests=[{"name": "Somebody New"}])
        self.assertEqual((made["status"], made["after"]["guests"]), ("done", ["new.person@example.com"]))
        wa_events.refresh_contacts(self.store, CFG, self.now, self.gws, force=True)   # the calendar rebuild keeps it
        got = wa_events.contacts_list(self.store, CFG, None, self.now)
        self.assertEqual([(c["name"], c["email"]) for c in got["saved"]], [("Somebody New", "new.person@example.com")])
        self.assertEqual(save("somebody  new", "other@example.com", None)["was"], "new.person@example.com")
        self.assertEqual(len(wa_events.contacts_list(self.store, CFG, None, self.now)["saved"]), 1)
        found = wa_events.contacts_list(self.store, CFG, "dana", self.now)
        self.assertEqual((found["saved"], found["from_calendar"]),
                         ([], [{"name": "Dana Levi", "email": "dana.levi@example.com"}]))
        self.assertEqual(save("Somebody New", "", None)["status"], "removed")
        self.assertEqual(save("Somebody New", "", None)["status"], "not found")
        r = self.apply(title="Tea", start="2027-01-23T10:00:00+02:00", guests=[{"name": "Somebody New"}])
        self.assertEqual(r["not_invited"], [{"name": "Somebody New", "why": "no known address"}])

    def test_saved_and_calendar_addresses_that_differ_invite_nobody(self):
        save = lambda name, email, wid=None: wa_events.contact_set(self.store, CFG, name, email, wid, "chat", self.now)
        save("Avi Levi", "other@example.com")              # the calendar says avi.levi@corp.example
        r = self.apply(key="wa:avi@c.us", title="Lunch with Avi", guests=[{"name": "Avi Levi"}])
        self.assertEqual((r["after"]["guests"], r["not_invited"]),
                         ([], [{"name": "Avi Levi", "why": "saved address and calendar address differ"}]), r)
        self.assertNotIn("attendees", self.last_write()[2])
        save("Avi Levi", "avi.levi@corp.example")              # the same address in both: invited
        r = self.apply(key="wa:avi@c.us", title="Sync Avi", start="2027-01-23T10:00:00+02:00",
                       guests=[{"name": "Avi Levi"}])
        self.assertEqual(r["after"]["guests"], ["avi.levi@corp.example"])

    def test_saved_names_match_exactly(self):
        save = lambda name, email, wid=None: wa_events.contact_set(self.store, CFG, name, email, wid, "chat", self.now)
        save("Avi", "avi.home@example.com", "avi@c.us")   # a first name two colleagues share: the saved row answers
        r = self.apply(title="Coffee Avi", guests=[{"name": "Avi"}])
        self.assertEqual(r["after"]["guests"], ["avi.home@example.com"], r)
        save("Omer Bar Lev", "omer@example.com")
        for i, part in enumerate(("Omer Bar", "Omer", "omer")):   # no part-name and no address-word match
            r = self.apply(title="Thing %d" % i, start="2027-01-2%dT10:00:00+02:00" % (4 + i), guests=[{"name": part}])
            self.assertEqual((r["after"]["guests"], r["not_invited"][0]["why"]), ([], "no known address"), part)
        r = self.apply(title="Dinner", start="2027-01-28T10:00:00+02:00", guests=[{"name": "lev omer BAR"}])
        self.assertEqual(r["after"]["guests"], ["omer@example.com"])

    def test_contact_set_refusals(self):
        save = lambda name, email, wid=None, at=0: wa_events.contact_set(self.store, CFG, name, email, wid, None,
                                                                         self.now + at)
        for args, why in ((("Bad", "not-an-email"), "not an email address"), (("Zohar", "n@example.com"), "zohar"),
                          (("Me", ME), "his own address"),
                          (("Team", "t@example.com", "team@g.us"), "whatsapp_id must be one person's chat, not a group")):
            self.assertEqual(save(*args).get("reason"), why, args)
        with self.assertRaises(ValueError):
            save("  ", "x@example.com")

    def test_contact_set_waits_while_a_run_may_be_reading_messages(self):
        save = lambda at: wa_events.contact_set(self.store, CFG, "Eve", "eve@example.com", None, None, self.now + at)
        busy = "a listener run is in progress: try again in a few minutes"
        self.assertEqual(save(0)["status"], "saved")                        # an unclaimed batch is not a run
        self.assertIsNotNone(self.store.claim_batch(self.now, 1800))        # a run claims a batch
        self.assertEqual(save(10).get("reason"), busy)
        self.assertEqual(save(1700).get("reason"), busy)                    # a run that died blocks for 30 minutes
        self.assertEqual(save(1801)["status"], "saved")
        self.store._db.execute("UPDATE batches SET acked_at=? WHERE offered_at IS NOT NULL", (self.now + 2000,))
        self.assertEqual(save(2200).get("reason"), busy)                    # 5 minutes after the ack still count
        self.assertEqual(save(2301)["status"], "saved")
        tb = make_batch(self.store, [("wa:x@c.us", {"chat_id": "x@c.us", "text": "t"})], created=self.now + 3000,
                        test=True)
        self.assertEqual(save(3010).get("reason"), busy)                    # a test run counts too
        self.store._db.execute("UPDATE batches SET acked_at=? WHERE bid=?", (self.now + 3020, tb))
        self.assertEqual(save(3100).get("reason"), busy)
        self.assertEqual(save(3400)["status"], "saved")
        wa_events.prefilter(self.store, CFG, self.now + 3500)               # the code filter's own batch is no run
        self.item_plain("wa:f@c.us", "חחח", self.now + 3500)
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 3500), 1)
        self.assertEqual(save(3510)["status"], "saved")

    def item_plain(self, key, text, at):
        self.store.upsert_item("whatsapp", key, "p%d" % at, at, "fp%d" % at, {"chat_id": key[3:], "text": text})

    def test_removing_and_re_adding_does_not_reset_the_daily_cap(self):
        save = lambda name, email, at=0: wa_events.contact_set(self.store, CFG, name, email, None, None, self.now + at)
        for i in range(5):
            self.assertEqual(save("Loop", "loop%d@example.com" % i)["status"], "saved")
            self.assertEqual(save("Loop", "")["status"], "removed")
        self.assertEqual(save("Loop", "again@example.com").get("reason"), "10 contacts changed today already")
        self.assertEqual(save("Loop", "").get("reason"), "10 contacts changed today already")
        self.assertEqual(save("Loop", "again@example.com", 86400)["status"], "saved")
        log = self.store._db.execute("SELECT action, COUNT(*) FROM owner_contact_changes GROUP BY action ORDER BY 1").fetchall()
        self.assertEqual(log, [("removed", 5), ("saved", 6)])

    def test_week_review_numbers(self):
        made = self.apply(guests=[{"name": "Dana Levi"}, {"name": "Unknown Friend"}])
        self.assertEqual(made["status"], "done", made)
        week = 7 * 86400
        iso = lambda t: datetime.fromtimestamp(t, wa_events.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.gws.cals["primary"][made["event_id"]]["created"] = iso(self.now)
        self.gws.add("primary", "h1", "Padel with Omer", "2027-01-22T10:00:00+02:00", created=iso(self.now - 3600),
                     attendees=[guest("omer@example.com", "Omer Bar")])
        self.gws.add(WORK, "h2", "Design review", "2027-01-23T10:00:00+02:00", created=iso(self.now - 7200))
        self.gws.add("primary", "old", "Dentist", "2027-01-24T10:00:00+02:00", created=iso(self.now - week - 3600))
        self.gws.add("primary", "theirs", "Their party", "2027-01-25T10:00:00+02:00", created=iso(self.now - 60),
                     organizer={"email": "someone@example.com"})
        self.gws.add("primary", "ng", "Dinner with Zohar", "2027-01-26T10:00:00+02:00", created=iso(self.now - 60))
        self.gws.add("primary", "bd", "Birthday", "2027-01-27T10:00:00+02:00", created=iso(self.now - 60),
                     eventType="birthday")
        for i in range(3):
            self.store.upsert_item("whatsapp", "wa:dana@c.us", "w%d" % i, self.now - 100 + i, "f%d" % i,
                                   {"chat_id": "dana@c.us", "chat_name": "Dana Levi", "text": "x", "from_me": i < 2})
        self.store.upsert_item("whatsapp", "wa:quiet@c.us", "q1", self.now - 50, "fq",
                               {"chat_id": "quiet@c.us", "chat_name": "Quiet", "text": "x", "from_me": False})
        self.store.upsert_item("whatsapp", "wa:n@newsletter", "n1", self.now - 50, "fn",
                               {"chat_id": "n@newsletter", "text": "x", "from_me": True})
        r = wa_events.week_review(self.store, CFG, None, self.now + 60, self.gws)
        self.assertEqual((r["days"], r["listener"]["counts"], r["listener"]["not_invited"]),
                         (7, {"created": 1}, ["Unknown Friend"]))
        self.assertEqual(r["contacts_changed"], [])
        wa_events.contact_set(self.store, CFG, "Unknown Friend", "uf@example.com", None, "chat", self.now + 60)
        changed = wa_events.week_review(self.store, CFG, 7, self.now + 120, self.gws)["contacts_changed"]
        self.assertEqual([(c["name"], c["action"], c["email"], c["was"], c["replaced"]) for c in changed],
                         [("unknown friend", "saved", "uf@example.com", None, False)])
        wa_events.contact_set(self.store, CFG, "Unknown Friend", "new@example.com", None, "chat", self.now + 90)
        last = wa_events.week_review(self.store, CFG, 7, self.now + 120, self.gws)["contacts_changed"][-1]
        self.assertEqual((last["email"], last["was"], last["replaced"]), ("new@example.com", "uf@example.com", True))
        self.assertEqual([(e["calendar"], e["title"]) for e in r["added_by_hand"]],
                         [("personal", "Padel with Omer"), ("corp", "Design review")])
        self.assertEqual(r["added_by_hand"][0]["guests"], ["Omer Bar"])
        self.assertEqual([(c["whatsapp_id"], c["his"], c["messages"]) for c in r["busiest_chats"]],
                         [("dana@c.us", 2, 4)])   # 3 here + the batch item from setUp; chats he never wrote in are left out
        self.assertNotIn("calendar_errors", r)
        with self.assertRaises(Exception):
            json.dumps(r).index("Dinner with Zohar")

    # --- events_find ---

    def test_events_find_shows_an_accepted_plan_zohar_made_as_busy_only(self):
        me = [{"email": ME, "self": True, "responseStatus": "accepted"}]
        self.gws.add("primary", "s", "Light show", "2027-01-20T17:00:00+02:00",
                     organizer={"email": "zohar@example.com"}, attendees=me)
        self.gws.add("primary", "t", "Her yoga", "2027-01-20T09:00:00+02:00", organizer={"email": "zohar@example.com"})
        r = wa_events.events_find(self.store, CFG, "2027-01-20T00:00:00+02:00", "2027-01-21T00:00:00+02:00", None,
                                  self.now, self.gws)
        self.assertEqual([(e["event_id"], e["title"], e["location"], e["guests"]) for e in r["events"]],
                         [(None, wa_events.BUSY_PRIVATE, "", [])])               # not accepted: not his time
        self.assertTrue(r["events"][0]["start"].startswith("2027-01-20T17:00"))
        self.assertNotIn("Light show", json.dumps(r))

    def test_events_find_both_calendars_without_zohar(self):
        self.gws.add("primary", "a", "Coffee Dana", START, attendees=[guest("dana.levi@example.com", "Dana Levi")])
        self.gws.add(WORK, "b", "Retro", "2027-01-20T12:00:00+02:00")
        self.gws.add("primary", "c", "Dinner with Zohar", "2027-01-20T20:00:00+02:00")
        r = wa_events.events_find(self.store, CFG, "2027-01-20T00:00:00+02:00", "2027-01-21T00:00:00+02:00", None,
                                  self.now, self.gws)
        self.assertEqual([(e["calendar"], e["event_id"], e["yours"]) for e in r["events"]],
                         [("personal", "a", True), ("corp", "b", True), ("personal", None, False)])
        self.assertEqual(r["events"][2]["title"], wa_events.BUSY_PRIVATE)
        self.assertNotIn("Zohar", json.dumps(r))   # busy, and nothing about her
        self.assertEqual(r["events"][0]["guests"], ["Dana Levi"])
        only = wa_events.events_find(self.store, CFG, "2027-01-20T00:00:00+02:00", "2027-01-21T00:00:00+02:00",
                                     "dana", self.now, self.gws)
        self.assertEqual([e["event_id"] for e in only["events"]], ["a"])
        with self.assertRaises(ValueError):
            wa_events.events_find(self.store, CFG, "2027-01-20T00:00:00", "2027-01-21T00:00:00+02:00", None, self.now)


def loop_cfg():
    from mac_hub.config import DEFAULTS
    return dict(DEFAULTS)


class CalendarOnlyTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.now = T0

    def item(self, key, text, at=None, me=False, n=[0]):
        n[0] += 1
        self.store.upsert_item("whatsapp" if key.startswith("wa:") else "gmail:personal", key, "m%d" % n[0],
                               at or self.now, "fp%d" % n[0],
                               {"chat_id": key[3:], "chat_name": "Dana", "text": text, "from_me": me})

    def outcomes(self):
        return {k: json.loads(d)["reason"] for k, d in self.store._db.execute("SELECT key, detail FROM outcomes")}

    def kept(self):
        return [g["key"] for g in self.store.pending_items(-1, exclude_open=True)]

    def test_cue_words(self):
        for text in ("מחר ב-8?", "נפגש בערב", "let's meet tomorrow", "at 18:30", "ביום שלישי", "can we reschedule",
                     "ב8 אצלי", "קבענו", "17.11 works", "אז קבוע"):
            self.assertTrue(wa_events.has_cue(text), text)
        for text in ("חחח", "תודה רבה", "ok thanks", "👍", "nice photo", ""):
            self.assertFalse(wa_events.has_cue(text), text)

    def test_a_picture_reading_is_a_cue_only_through_a_time_or_a_date(self):
        pic = "[picture, read by a local model] "
        for text in (pic + "Two people having dinner and coffee in the morning", pic + "A receipt for 12.90 and a call log",
                     "look " + pic + "A meeting room on a weekend"):
            self.assertFalse(wa_events.has_cue(text), text)
        for text in (pic + "An invitation, 27.11 at 20:30", pic + "A poster, doors open 19:00", "מחר? " + pic + "A cat",
                     "[voice message, read by a local model] נפגשים מחר בשמונה בערב"):
            self.assertTrue(wa_events.has_cue(text), text)

    def test_cue_sees_an_hour_glued_to_a_hebrew_prefix(self):
        # 21.11.2026: "ש20:00" and "ל-19;30" were dropped as "no time or plan words" and the event kept the old hour
        for text in ("נשמע ש20:00 עדיף", "הזמנתי ל-19;30", "ל19:30", "מ20.30", "בשמונה וחצי", "רבע לתשע"):
            self.assertTrue(wa_events.has_cue(text), text)
        for text in ("עולה 1250 שקל", "חחח 100%", "גרסה 12345"):
            self.assertFalse(wa_events.has_cue(text), text)

    def test_prefilter_answers_what_cannot_be_a_plan(self):
        self.item("wa:a@c.us", "חחח תודה", me=True)
        self.item("wa:b@c.us", "מחר ב-8?", me=True)
        self.item("wa:g@g.us", "sale today at 10:00, everything must go")
        self.item("wa:news@newsletter", "breaking: meeting tomorrow at 10")
        self.item("wa:999@s.whatsapp.net", "מחר בערב?", me=True)
        self.item("mail:1", "invoice")
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 5)
        self.assertEqual(self.outcomes(), {"wa:a@c.us": "code filter: no time or plan words",
                                           "wa:g@g.us": "code filter: time words, waiting for his answer",
                                           "wa:news@newsletter": "code filter: channel or broadcast",
                                           "wa:999@s.whatsapp.net": "code filter: zohar",
                                           "mail:1": "code filter: calendar-only mode: not a WhatsApp chat"})
        self.assertEqual(self.kept(), ["wa:b@c.us"])
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 60), 0)

    def test_a_severe_weather_signal_reaches_the_run_in_calendar_only_mode(self):
        sig = {"watcher": "weather_vs_plans", "level": "severe", "title": "Picnic", "facts": {}}
        self.store.upsert_item("lookahead", "sig:aaa", "aaa", self.now, "f1", sig)
        self.store.upsert_item("lookahead", "sig:bbb", "bbb", self.now, "f2", dict(sig, level="risk"))
        self.store.upsert_item("lookahead", "sig:ccc", "ccc", self.now, "f3", dict(sig, watcher="clashes"))
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 2)
        self.assertEqual(self.kept(), ["sig:aaa"])

    def test_prefilter_keeps_zohar_chat_when_he_opened_it(self):
        self.item("wa:999@s.whatsapp.net", "מחר בערב?", me=True)
        self.assertEqual(wa_events.prefilter(self.store, OPEN, self.now), 0)
        self.assertEqual(self.kept(), ["wa:999@s.whatsapp.net"])

    def tentative_event(self, key, start="2027-01-20T20:30:00+02:00"):
        aid = actions.new_action(self.store, "event_create", self.now - 86400 * 2, "b_old", key, None, False, None, None,
                                 {"calendar": "personal", "summary": "\u2753 Saturday night", "start": start,
                                  "end": start, "tentative": True})
        actions.set_state(self.store, aid, "verified", self.now - 86400 * 2, target="ev1")

    def test_prefilter_follows_a_chat_with_a_tentative_event(self):
        self.tentative_event("wa:g@g.us")
        self.item("wa:g@g.us", "אז 21:00")                    # the others set the hour; he wrote nothing today
        self.item("wa:h@g.us", "אז 21:00")                    # the same words in a chat with no event of his
        self.item("wa:p@g.us", "בסוף אצל גיל")               # a place, no time word
        self.tentative_event("wa:p@g.us")
        self.item("wa:q@g.us", "חחח")
        self.tentative_event("wa:q@g.us")
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 2)
        self.assertEqual(sorted(self.kept()), ["wa:g@g.us", "wa:p@g.us"])
        self.assertEqual(self.outcomes(), {"wa:h@g.us": "code filter: time words, waiting for his answer",
                                           "wa:q@g.us": "code filter: no time or plan words"})

    def final_event(self, key, hours, kind="event_create", target="ev2"):
        start = datetime.fromtimestamp(self.now + hours * 3600, wa_events.TZ).isoformat()
        aid = actions.new_action(self.store, kind, self.now - 86400, "b_old", key, None, False, None, None,
                                 {"summary": "Saturday night", "start": start, "end": start, "location": "Old place"})
        actions.set_state(self.store, aid, "verified", self.now - 86400, target=target)

    def test_prefilter_follows_a_chat_with_a_final_event_that_is_near(self):
        self.final_event("wa:g@g.us", 30)
        self.item("wa:g@g.us", "https://maps.app.goo.gl/abc?g_st=iw")   # the others send the place; he wrote nothing
        self.final_event("wa:t@g.us", 30)
        self.item("wa:t@g.us", "הזמנתי ל-19;30")                         # the others booked another hour
        self.final_event("wa:w@c.us", 30)
        self.item("wa:w@c.us", "שימו בוויז ותתקשרו")
        self.final_event("wa:q@g.us", 30)
        self.item("wa:q@g.us", "חחח")                                    # chatter in a chat with an event
        self.item("wa:n@g.us", "https://maps.app.goo.gl/abc?g_st=iw")   # the same link in a chat with no event
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 2)
        self.assertEqual(sorted(self.kept()), ["wa:g@g.us", "wa:t@g.us", "wa:w@c.us"])
        self.assertEqual(self.outcomes(), {"wa:q@g.us": "code filter: no time or plan words",
                                           "wa:n@g.us": "code filter: no time or plan words"})

    def test_a_far_final_event_is_followed_only_through_his_own_messages(self):
        self.final_event("wa:g@g.us", 24 * 10)
        self.item("wa:g@g.us", "אולי נעבור לבר ברחוב אחר")                # the others, ten days ahead: no run
        self.final_event("wa:h@g.us", 24 * 10)
        self.item("wa:h@g.us", "בסוף אצל גיל", me=True)                 # he moves the place himself
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 1)
        self.assertEqual(self.kept(), ["wa:h@g.us"])

    def test_an_event_a_coordination_booked_is_an_open_event_of_the_chat(self):
        self.final_event("wa:e@c.us", 48, kind="calendar_create", target="evc")
        got = wa_events.decorate_item(self.store, {"key": "wa:e@c.us"}, self.now)
        self.assertEqual([(e["event_id"], e["calendar"], e["tentative"]) for e in got["open_events"]],
                         [("evc", "personal", False)])
        self.item("wa:e@c.us", "נשב בקפה ברחוב הראשי")                    # the place arrives later, from the other side
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 0)
        self.assertEqual(self.kept(), ["wa:e@c.us"])

    def test_the_week_review_lists_what_the_filter_dropped_in_a_chat_with_an_event(self):
        # 22.11.2026: place changes were dropped by the code filter and nobody saw it. The review now gets the list.
        self.item("wa:early@g.us", "חחח", at=self.now - 3 * 86400)           # dropped BEFORE its event existed
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now - 3 * 86400 + 60), 1)
        self.final_event("wa:early@g.us", 30, target="ev9")                 # (final_event logs it a day ago)
        self.final_event("wa:g@g.us", 30)                                   # an event of this chat, made yesterday
        self.item("wa:g@g.us", "חחח איזה יום", at=self.now - 3600)            # dropped while the event was open
        self.item("wa:n@g.us", "חחח", at=self.now - 3600)                    # dropped in a chat with no event
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now - 3500), 2)
        self.store.record_fire(self.now - 100, "heartbeat", 200, "x", True)
        got = wa_events.week_review(self.store, CFG, 7, self.now, run=lambda argv: (0, '{"items": []}', ""))
        audit = got["filtered_with_an_open_event"]
        self.assertEqual([(a["chat"], a["reason"], a["messages"]) for a in audit], [("Dana", "no time or plan words", 1)])
        self.assertEqual(sum(sum(d.values()) for d in got["wake_ups_by_day"].values()), 1)

    def test_replay_cuts_a_real_batch_from_a_chats_stored_messages(self):
        for n, text in enumerate(("נפגשים במוצש?", "סגור", "מעולה")):
            self.item("wa:g@g.us", text, at=self.now - 3600 * (50 - n), me=(n == 1))
        self.item("wa:g@g.us", "ישן מדי", at=self.now - 86400 * 9)
        r = wa_events.replay_chat(self.store, CFG, "wa:g@g.us", 3, self.now)
        self.assertEqual((r["status"], r["messages"]), ("cut", 3))
        self.assertFalse(actions.is_test_batch(self.store, r["batch_id"]))
        from mac_hub.batches import get_batch
        got = get_batch(self.store, dict(loop_cfg(), **CFG), None, self.now + 1)
        self.assertEqual((got["batch_id"], len(got["items"][0]["messages"])), (r["batch_id"], 3))
        self.assertEqual(wa_events.replay_chat(self.store, CFG, "wa:999@s.whatsapp.net", 3, self.now)["reason"], "zohar")
        self.assertEqual(wa_events.replay_chat(self.store, CFG, "wa:none@c.us", 3, self.now)["reason"],
                         "no stored messages of this chat in that time")
        with self.assertRaises(ValueError):
            wa_events.replay_chat(self.store, CFG, "wa:g@g.us", 30, self.now)

    def test_his_answer_to_a_proposal_reaches_the_run_without_time_words(self):
        self.item("wa:b@g.us", "מחר ב-8 אצלי?")                     # a group member proposes; he has not written
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 1)
        self.item("wa:b@g.us", "ועוד משהו", at=self.now + 60)        # more from them: still waiting, no run
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 60), 1)
        self.item("wa:b@g.us", "סגור 👍", at=self.now + 120, me=True)  # his answer: now it is a plan
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 120), 0)
        self.assertEqual(self.kept(), ["wa:b@g.us"])

    def test_a_proposal_in_a_private_chat_does_not_wait_for_his_answer(self):
        # owner 24.11.2026: "no need to wait for my yes ever": a friend's "tomorrow at 8?" reaches the run at once
        self.item("wa:b@c.us", "מחר ב-8 אצלי?")
        self.item("wa:l@lid", "tomorrow at 8?")
        self.item("wa:c@c.us", "חחח מה קורה")                         # no time or plan words: still nothing to decide
        self.item("wa:g@g.us", "מחר ב-8 אצלי?")                      # a group he did not write in still waits for him
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 2)
        self.assertEqual(sorted(self.kept()), ["wa:b@c.us", "wa:l@lid"])

    def test_an_answer_to_a_tentative_event_reaches_the_run(self):
        # the run made a tentative event from a proposal; the yes that closes it has no time word
        for key in ("wa:a@c.us", "wa:b@c.us", "wa:c@g.us", "wa:d@g.us", "wa:f@c.us"):
            self.tentative_event(key)
        self.item("wa:a@c.us", "סגור 👍", me=True)                    # his yes
        self.item("wa:b@c.us", "כן מעולה")                            # their yes
        self.item("wa:c@g.us", "[reaction 👍] to: «»", me=True)        # his thumbs-up in a group
        self.item("wa:d@g.us", "חחח איזה סרטון")                      # the others' chatter
        self.tentative_event("wa:h@c.us")
        self.item("wa:h@c.us", "לא תאמין מה קרה לי עכשיו עם הרכב", me=True)   # a long message with "לא" is no answer
        self.item("wa:e@c.us", "כן מעולה")                            # a yes in a chat with nothing open
        self.item("wa:f@c.us", "לא, אי אפשר")                         # their no: the run calls the event off
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 3)
        self.assertEqual(sorted(self.kept()), ["wa:a@c.us", "wa:b@c.us", "wa:c@g.us", "wa:f@c.us"])

    def test_a_chat_the_run_is_watching_stays_with_the_run(self):
        self.item("wa:b@c.us", "מחר ב-8?", at=self.now - 3600, me=True)   # he proposes
        bid = cut_batch(self.store, CFG, self.now - 3000)
        self.store.ack_batch_row(bid, self.now - 2900, [("wa:b@c.us", "watching", "{}")])
        self.item("wa:b@c.us", "סגור 👍")                                 # her yes has no time words
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now), 0)
        self.assertEqual(self.kept(), ["wa:b@c.us"])
        bid = cut_batch(self.store, CFG, self.now)
        self.store.ack_batch_row(bid, self.now + 10, [("wa:b@c.us", "calendar", "{}")])
        self.item("wa:b@c.us", "תודה!", at=self.now + 60)                  # the plan is booked: chatter wakes nobody
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 60), 1)
        self.item("wa:c@c.us", "סגור 👍", at=self.now + 60, me=True)       # a yes in a chat with nothing open
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 61), 1)

    def test_filter_batch_does_not_delay_the_next_real_batch(self):
        self.item("wa:b@c.us", "מחר ב-8?", at=self.now - 3600, me=True)
        first = cut_batch(self.store, CFG, self.now - 1000)
        self.assertIsNotNone(first)
        self.item("wa:a@c.us", "חחח")
        self.item("wa:d@c.us", "נפגש ביום שני?", me=True)
        wa_events.prefilter(self.store, CFG, self.now - 50)
        self.assertIsNotNone(cut_batch(self.store, CFG, self.now))   # 1000 s after the last real batch: not reset

    def test_a_test_batch_never_reaches_a_real_batch(self):
        tb = actions.test_batch(self.store, "listener", self.now)
        self.assertEqual(tb["items"], 21)
        self.assertEqual(self.store.pending_items(-1, exclude_open=True), [])
        self.assertEqual(self.store.pending_items(-1), [])
        self.assertEqual(wa_events.prefilter(self.store, CFG, self.now + 60), 0)
        self.assertIsNone(cut_batch(self.store, CFG, self.now + 3600))
        self.item("wa:real@c.us", "מחר ב-8?", at=self.now + 3700, me=True)
        real = cut_batch(self.store, CFG, self.now + 7200)
        keys = {r["key"] for r in self.store.items_by_ids(self.store.get_batch_row(real)["item_ids"])}
        self.assertEqual(keys, {"wa:real@c.us"})

    def test_health_leaves_out_the_sources_that_are_switched_off(self):
        from mac_hub import tools
        for name in ("whatsapp", "gmail:personal", "cal:corp", "cal:personal", "lookahead", "wake"):
            self.store.mark_source(name, True, None, self.now - 86400)
        on = tools.tool_health(tools.Hub(self.store, CFG, None, clock=lambda: self.now), {})
        self.assertEqual(sorted(on["sources"]), ["wake", "whatsapp"])
        self.assertIn("calendar_only", on["mode"])
        off = tools.tool_health(tools.Hub(self.store, dict(CFG, calendar_only=False), None, clock=lambda: self.now), {})
        self.assertEqual(len(off["sources"]), 6)
        self.assertNotIn("mode", off)

    def test_on_tick_is_off_without_the_switch(self):
        self.item("wa:a@c.us", "חחח")
        self.assertIsNone(wa_events.on_tick(self.store, dict(CFG, calendar_only=False), {}, self.now))
        self.assertEqual(self.outcomes(), {})

    def test_calendar_only_tick_polls_whatsapp_only(self):
        boom = lambda argv: (1, "", "boom")
        with mock.patch.object(loop.registry, "on_tick", return_value={}):   # the core only: no module runs here
            r = loop.tick(self.store, CFG, {}, self.now, run=boom, post=lambda *a, **k: (200, ""))
            self.assertEqual(list(r["polled"]), ["whatsapp"])
            r = loop.tick(self.store, dict(CFG, calendar_only=False, calendar_days=14), {}, self.now + 60,
                          run=boom, post=lambda *a, **k: (200, ""))
            self.assertEqual(sorted(r["polled"]), ["calendars", "gmail", "whatsapp"])


if __name__ == "__main__":
    unittest.main()


class GroupMembersTest(unittest.TestCase):
    """Owner 07.12.2026: two groups with the same people are the same plan; the members tell."""

    def test_members_and_same_people_groups(self):
        from mac_hub.store import Store
        s = Store(":memory:")
        self.addCleanup(s.close)
        now = 1_800_000_000
        DANA, ORI, ZOHAR, NOBODY = "100000011@lid", "100000012@lid", "100000013@lid", "100000099@lid"
        def msg(chat, name, sender, i, me=False):
            s.upsert_item("whatsapp", "wa:" + chat, "m%d" % i, now - 60, "f%d" % i,
                          {"chat_id": chat, "chat_name": name, "sender": sender, "from_me": me, "text": "hi", "at": now - 60})
        for i, (cid, name) in enumerate(((DANA, "Test Friend Dana"), (ORI, "Test Friend Ori"), (ZOHAR, "Zohar"))):
            msg(cid, name, name, 100 + i)                                  # his one-to-one chats name the ids
        msg("g1@g.us", "Test Group A", DANA, 1)
        msg("g1@g.us", "Test Group A", ORI, 2)
        msg("g1@g.us", "Test Group A", DANA, 3)
        msg("g1@g.us", "Test Group A", "100000001@lid", 4, me=True)
        msg("g2@g.us", "Test Group B", ORI, 5)
        msg("g2@g.us", "Test Group B", DANA, 6)
        msg("g3@g.us", "Test Group C", ORI, 7)
        msg("g3@g.us", "Test Group C", ZOHAR, 8)
        msg("g4@g.us", "Test Group D", NOBODY, 9)                         # nobody he has a chat with
        r = wa_events.decorate_item(s, {"key": "wa:g1@g.us"}, now)
        self.assertEqual(r["group_members"], ["Test Friend Dana", "Test Friend Ori"])   # names, never him
        self.assertEqual(r["same_people_groups"], ["Test Group B"])
        self.assertEqual(wa_events.decorate_item(s, {"key": "wa:g3@g.us"}, now)["group_members"], ["Test Friend Ori"])   # never Zohar
        self.assertNotIn("group_members", wa_events.decorate_item(s, {"key": "wa:g4@g.us"}, now))   # never a raw id
        self.assertNotIn("group_members", wa_events.decorate_item(s, {"key": "wa:" + DANA}, now))
