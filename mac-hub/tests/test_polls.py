import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, polls, wa_events, wa_send, whatsapp
from mac_hub.store import Store

from track_a_fakes import T0, FakeGws, live_event, make_batch  # noqa: E402

CFG = {"calendars": {"personal": {"calendar_id": "primary", "env": {}}}, "zohar_chat_ids": ["999@s.whatsapp.net"],
       "calendar_only": True}
GROUP = "wa:trip@g.us"
TUE, WED, THU = ("2027-01-19T19:00:00+02:00", "2027-01-20T19:00:00+02:00", "2027-01-21T19:00:00+02:00")
POLL = {"question": "When can you come?", "options": ["Tuesday 19:00", "Wednesday 19:00", "Thursday 19:00", "Can't"],
        "multi": True}


def slot(option, start):
    return {"option": option, "start": start, "end": start.replace("T19", "T21")}


class Voter:
    def __init__(self, result=None):
        self.calls, self.result = [], result or {"ok": True}

    def __call__(self, chat_id, poll_id, options):
        self.calls.append((chat_id, poll_id, options))
        return self.result


class PollsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.now = T0   # 2027-01-15 10:00 Asia/Jerusalem
        self.gws = FakeGws({"busy": live_event("busy", "Dinner", WED, WED.replace("T19", "T20"))})
        self.voter = Voter()
        self.put(GROUP, "m-me", "see you", me=True, at=T0 - 3 * 86400)   # he wrote in the group three days ago
        self.bid = self.poll(GROUP, "p1")

    def put(self, key, native, text, me=False, at=None, poll=None):
        payload = {"chat_id": key[3:], "chat_name": "Trip", "text": text, "from_me": me}
        if poll:
            payload["poll"] = poll
        self.store.upsert_item("whatsapp", key, native, at or self.now, "fp" + native, payload)
        return self.store._db.execute("SELECT id FROM items WHERE key=? AND native_id=?", (key, native)).fetchone()[0]

    def poll(self, key, native, poll=POLL, at=None, test=False):
        item = self.put(key, native, poll["question"], at=at, poll=poll)
        bid = "b_%s_%s" % (native, "t" if test else "r")
        self.store.add_batch(bid, self.now, [item], test=test)
        return bid

    def vote(self, **kw):
        args = {"batch_id": self.bid, "key": GROUP, "poll_id": "p1",
                "options": [slot("Tuesday 19:00", TUE), slot("Wednesday 19:00", WED), slot("Thursday 19:00", THU)]}
        args.update(kw)
        return polls.poll_vote(self.store, CFG, args, self.now, self.gws, self.voter)

    def refused(self, reason, **kw):
        r = self.vote(**kw)
        self.assertEqual((r["status"], r.get("reason")), ("refused", reason), r)
        self.assertEqual(self.voter.calls, [])

    def test_votes_for_the_free_options_and_only_once(self):
        r = self.vote()
        self.assertEqual((r["status"], r["voted"]), ("done", ["Tuesday 19:00", "Thursday 19:00"]), r)
        self.assertIn("collides", r["busy"]["Wednesday 19:00"])
        self.assertEqual(self.voter.calls, [("trip@g.us", "p1", ["Tuesday 19:00", "Thursday 19:00"])])
        a = actions.get_action(self.store, r["action_id"])
        self.assertEqual((a["kind"], a["state"], a["target"]), ("poll_vote", "verified", "p1"))
        self.assertEqual(polls.open_polls(self.store, CFG, GROUP, self.now), [])
        self.voter.calls.clear()
        self.refused("the hub already answered this poll")

    def test_a_one_answer_poll_gets_the_first_free_option(self):
        self.bid = self.poll(GROUP, "p2", dict(POLL, multi=False))
        r = self.vote(poll_id="p2", options=[slot("Thursday 19:00", THU), slot("Wednesday 19:00", WED),
                                             slot("Tuesday 19:00", TUE)])
        self.assertEqual(r["voted"], ["Tuesday 19:00"])

    def test_busy_everywhere_votes_the_cannot_line_or_nothing(self):
        r = self.vote(options=[slot("Wednesday 19:00", WED)])
        self.assertEqual((r["status"], r["action_id"]), ("none_free", None), r)
        self.assertEqual(self.voter.calls, [])
        r = self.vote(options=[slot("Wednesday 19:00", WED)], none_option="Can't")
        self.assertEqual((r["status"], r["voted"]), ("done", ["Can't"]), r)

    def test_refusals_send_nothing(self):
        self.refused("polls are answered in group chats only", key="wa:dana@c.us")
        self.refused("key not in this batch", batch_id="nope")
        self.refused("no such poll in this chat", poll_id="m-me")
        self.refused("an option that is not in the poll (or named twice)", options=[slot("Friday", TUE)])
        self.refused("an option that is not in the poll (or named twice)",
                     options=[slot("Tuesday 19:00", TUE), slot("Tuesday 19:00", TUE)])
        self.refused("none_option is not a separate option of the poll", none_option="Tuesday 19:00")
        self.refused("date-time without an offset", options=[{"option": "Tuesday 19:00",
                                                              "start": "2027-01-19T19:00:00", "end": TUE}])
        self.refused("end is not after start", options=[{"option": "Tuesday 19:00", "start": TUE, "end": TUE}])
        self.refused("a slot that already started",
                     options=[slot("Tuesday 19:00", "2027-01-14T19:00:00+02:00")])
        self.gws.boom_list = True
        self.refused("could not read the calendar around the slot")

    def test_only_a_group_he_is_active_in(self):
        other = "wa:quiet@g.us"
        self.put(other, "old", "hi", me=True, at=T0 - 40 * 86400)     # he last wrote there 40 days ago
        self.bid = self.poll(other, "p3")
        self.refused("he is not active in this group", key=other, poll_id="p3")
        self.assertEqual(polls.open_polls(self.store, CFG, other, self.now), [])
        self.assertEqual([p["poll_id"] for p in polls.open_polls(self.store, CFG, GROUP, self.now)], ["p1"])

    def test_army_and_reserve_duty_groups_are_never_answered(self):
        army = "wa:unit@g.us"
        self.store.upsert_item("whatsapp", army, "a-me", self.now - 86400, "fa", {
            "chat_id": "unit@g.us", "chat_name": "Test unit פלוגת בדיקה מילואים", "text": "hi", "from_me": True})
        item = self.store._db.execute("SELECT id FROM items WHERE native_id='a-me'").fetchone()[0]
        self.store.upsert_item("whatsapp", army, "a-p", self.now, "fb", {
            "chat_id": "unit@g.us", "chat_name": "Test unit פלוגת בדיקה מילואים", "text": "When?", "from_me": False, "poll": POLL})
        poll = self.store._db.execute("SELECT id FROM items WHERE native_id='a-p'").fetchone()[0]
        self.store.add_batch("b_army", self.now, [item, poll])
        self.bid = "b_army"
        self.refused("an army or reserve-duty group (excluded)", key=army, poll_id="a-p")
        self.assertEqual(polls.open_polls(self.store, CFG, army, self.now), [])
        self.assertFalse(polls.wants_run(self.store, CFG, army, [{"payload": {"poll": POLL}}], self.now))
        for name, out in (("קבוצת מילואים דרום", True), ("גדוד בדיקה", True), ("חברים מהצבא", True), ("Trip 2100", False),
                          ("Trip", False)):
            self.store.upsert_item("whatsapp", "wa:n@g.us", "n-" + name, self.now + 1, "fn", {"chat_name": name, "text": "x"})
            self.assertEqual(polls.excluded(self.store, CFG, "wa:n@g.us"), out, name)
        listed = dict(CFG, poll_excluded_chats=["trip@g.us"])
        self.assertEqual(polls.open_polls(self.store, listed, GROUP, self.now), [])
        self.assertEqual([p["poll_id"] for p in polls.open_polls(self.store, CFG, GROUP, self.now)], ["p1"])

    def test_window_day_cap_and_old_polls(self):
        night = self.now + 13 * 3600   # 23:00
        item = self.put(GROUP, "late", "another message", at=night)
        self.store.add_batch("b_night", night, [item])
        r = polls.poll_vote(self.store, CFG, {"batch_id": "b_night", "key": GROUP, "poll_id": "p1",
                                              "options": [slot("Tuesday 19:00", TUE)]}, night, self.gws, self.voter)
        self.assertEqual(r["reason"], "outside 08:00–22:00")
        for n in range(polls.MAX_PER_DAY):
            aid = actions.new_action(self.store, "poll_vote", self.now, "b", GROUP, None, False, "x%d" % n, None, {})
            actions.set_state(self.store, aid, "verified", self.now)
        self.refused("%d poll votes today already" % polls.MAX_PER_DAY)
        self.bid = self.poll(GROUP, "p-old", at=self.now - 8 * 86400)
        self.refused("the poll is older than 7 days", poll_id="p-old")

    def test_a_test_batch_is_a_dry_run(self):
        bid = self.poll(GROUP, "p4", test=True)
        r = self.vote(batch_id=bid, poll_id="p4")
        self.assertEqual((r["status"], len(r["voted"])), ("dry_run", 3), r)
        self.assertEqual((self.voter.calls, self.gws.calls), ([], []))

    def test_an_uncertain_vote_is_never_repeated(self):
        self.voter.result = {"ok": False, "uncertain": True, "error": "timeout"}
        r = self.vote()
        self.assertEqual(r["status"], "failed")
        self.voter.calls.clear()
        self.refused("the hub already answered this poll")

    def test_the_batch_item_carries_the_poll_and_the_filter_keeps_it(self):
        got = polls.decorate_item(self.store, {"key": GROUP}, self.now)
        self.assertEqual([(p["poll_id"], p["options"][0], p["multi"]) for p in got["polls"]],
                         [("p1", "Tuesday 19:00", True)])
        self.assertTrue(got["polls_note"])
        self.assertEqual(polls.decorate_item(self.store, {"key": "wa:dana@c.us"}, self.now), {})
        store = Store(":memory:")
        self.addCleanup(store.close)
        store._db.executescript(actions.SCHEMA)
        for key, me_at in (("wa:live@g.us", T0 - 86400 * 5), ("wa:dead@g.us", T0 - 86400 * 50)):
            store.upsert_item("whatsapp", key, "me" + key, me_at, "f1", {"chat_id": key[3:], "text": "hi", "from_me": True})
            store.upsert_item("whatsapp", key, "p" + key, T0, "f2", {"chat_id": key[3:], "text": "Pick one", "from_me": False,
                                                              "poll": {"question": "Pick one", "options": ["A", "B"],
                                                                       "multi": False}})
        self.assertEqual(wa_events.prefilter(store, CFG, T0), 1)   # the group he left long ago: its poll wakes nobody
        self.assertEqual([g["key"] for g in store.pending_items(-1, exclude_open=True)], ["wa:live@g.us"])


class PollPlumbingTest(unittest.TestCase):
    def test_the_poller_attaches_the_polls_options(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "bridge.sqlite")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE messages(message_id TEXT, chat_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE event_inbox_incoming(message_id TEXT, chat_id TEXT, chat_name TEXT, sender TEXT,"
                   " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE event_inbox_polls(chat_id TEXT, message_id TEXT, name TEXT, options TEXT, multi INTEGER,"
                   " timestamp INTEGER)")
        db.execute("INSERT INTO event_inbox_incoming VALUES('p1','g@g.us','Trip','Dana',?,'[poll] When? | A / B',0)", (T0,))
        db.execute("INSERT INTO event_inbox_incoming VALUES('m2','g@g.us','Trip','Dana',?,'hello',0)", (T0 + 1,))
        db.execute("INSERT INTO event_inbox_polls VALUES('g@g.us','p1','When?',?,1,?)", (json.dumps(["A", "B"]), T0))
        db.commit()
        db.close()
        store = Store(":memory:")
        self.addCleanup(store.close)
        whatsapp.poll_whatsapp(store, {"bridge_db": path, "overlap_minutes": 60, "baseline_on_first_poll": False}, T0 + 9)
        items = {i["native_id"]: i["payload"] for g in store.pending_items(-1) for i in g["items"]}
        self.assertEqual(items["p1"]["poll"], {"question": "When?", "options": ["A", "B"], "multi": True})
        self.assertNotIn("poll", items["m2"])

    def test_the_vote_goes_through_the_guard_cli(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        py, script = os.path.join(tmp.name, "python3"), os.path.join(tmp.name, "wa.py")
        for f in (py, script):
            open(f, "w").close()
        calls = []

        def run(argv, timeout):
            calls.append(argv[2:])
            return (2, "REFUSED: Poll: already voted", "") if argv[2] == "vote" and len(calls) > 3 else (0, "", "")
        cfg = {"wa_python": py, "wa_access_script": script}
        r = wa_send.vote("g@g.us", "p1", ["A", "B"], cfg=cfg, run=run)
        self.assertEqual(r, {"ok": True})
        self.assertEqual([c[0] for c in calls], ["open", "vote", "stop"])
        self.assertEqual(calls[1][2:], ["p1", '["A", "B"]'])
        self.assertIn("g@g.us", calls[0])
        r = wa_send.vote("g@g.us", "p1", ["A"], cfg=cfg, run=run)
        self.assertEqual((r["ok"], "already voted" in r["error"], r.get("uncertain")), (False, True, None))
        self.assertEqual(wa_send.vote("g@g.us", "p1", [], cfg=cfg, run=run)["ok"], False)
        self.assertEqual(wa_send.vote("-x", "p1", ["A"], cfg=cfg, run=run)["ok"], False)


if __name__ == "__main__":
    unittest.main()
