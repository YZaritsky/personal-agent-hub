"""Receipts in his own chat, answered by a reaction: only his chat, only his reactions, one action per receipt."""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, birthdays, gcal_write, receipts, reply, wa_events
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_grants import at

ME = "100000009@lid"
OTHER = "100000002@c.us"
KEY = "wa:" + OTHER


class ReceiptsTest(unittest.TestCase):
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
        self.cfg = dict(DEFAULTS, receipts=True, owner_chat_id=ME, bridge_db=self.bridge, whatsapp_receipts=True)
        self.bdays = {"birthdays": [], "unread": []}
        patcher = mock.patch.object(birthdays, "upcoming", lambda store, cfg, now, run=None, days=2: self.bdays)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent, self.answer = [], {"ok": True}
        self.now = at(10)
        receipts.on_tick(self.store, self.cfg, {}, self.now, send=self.send)       # switched on at 10:00

    def send(self, chat, text):
        self.sent.append((chat, text))
        if self.answer.get("ok") and self.cache:   # the read-back fills the bridge's message cache, as on the Mac
            db = sqlite3.connect(self.bridge)
            db.execute("INSERT INTO messages VALUES(?,?,?,?,1,0,?)",
                       (chat, "true_%s_3EB0TEST%04d" % (chat, len(self.sent)), self.now, text, self.now))
            db.commit()
            db.close()
        return dict(self.answer)

    cache = True

    def action(self, kind="event_create", title="❓ Coffee with Test Friend Dana", when=None, key=KEY, test=False):
        ev = {"calendar": "personal", "summary": title, "start": "2026-11-17T19:00:00+02:00",
              "end": "2026-11-17T20:00:00+02:00", "location": "", "guests": [], "description": ""}
        before, after = (ev, {"cancelled": True}) if kind == "event_cancel" else (None, ev)
        aid = actions.new_action(self.store, kind, when or self.now, "b1", key, None, test, "ev1", before, after)
        actions.set_state(self.store, aid, "verified", when or self.now)
        return aid

    def tick(self, minutes=1):
        self.now += minutes * 60
        return receipts.on_tick(self.store, self.cfg, {}, self.now, send=self.send, run=self.no_run)

    def no_run(self, argv):
        raise AssertionError("no subprocess in a test")

    def react(self, emoji, text, chat=ME, from_me=1, n=[0], ago=0):
        """As the bridge stores it: the reacted-to text never arrives, the reacted-to message id is at the end."""
        n[0] += 1
        db = sqlite3.connect(self.bridge)
        r = db.execute("SELECT message_id FROM messages WHERE body=?", (text,)).fetchone()
        target = r[0].rsplit("_", 1)[-1] if r else "3EB0UNKNOWN0"
        db.execute("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,?)",
                   (chat, "react:r%d:%s" % (n[0], emoji), "OWNER" if from_me else "x", "me", self.now + 1 - ago,
                    "[reaction %s] to: «» msg:%s" % (emoji, target), from_me))
        db.commit()
        db.close()

    def row(self, aid):
        with self.store._lock:
            return self.store._db.execute("SELECT ref, state, reaction, result FROM receipts WHERE action_id=?", (aid,)).fetchone()

    def test_a_change_gets_one_receipt_in_his_own_chat_with_the_guide_last(self):
        aid = self.action()
        self.assertEqual({k: v for k, v in self.tick().items() if k in ("queued", "sent", "reactions")}, {"queued": 1, "sent": 1, "reactions": 0})
        chat, text = self.sent[0]
        ref = self.row(aid)[0]
        self.assertEqual(chat, ME)
        self.assertTrue(text.startswith("#%s \U0001F4C5 " % ref))                          # the reference comes first
        self.assertIn("17.11 19:00", text)
        self.assertEqual(text.split("\n")[-1], receipts.guide("event_create", True))        # the guide is the last line
        self.assertIn("\U0001F44D", text.split("\n")[-1])                                   # tentative: 👍 makes it final
        self.assertEqual({k: v for k, v in self.tick().items() if k in ("queued", "sent", "reactions")}, {"queued": 0, "sent": 0, "reactions": 0})
        self.assertEqual(len(self.sent), 1)

    def test_his_lid_id_is_used_to_send_whatever_the_order(self):
        cfg = dict(self.cfg, owner_chat_id=["100000009@c.us", ME])
        self.assertEqual(receipts.owner_chats(cfg)[0], ME)

    def test_nothing_goes_to_his_whatsapp_when_he_switched_it_off(self):
        self.cfg.pop("whatsapp_receipts")                                                   # the default: off
        self.action()
        self.tick()
        self.assertEqual(self.sent, [])

    def test_the_guide_lists_only_what_works_on_that_message(self):
        self.assertNotIn("\U0001F44D", receipts.guide("event_create", False))               # a final event: nothing to make final
        self.assertNotIn("\U0001F44D", receipts.guide("event_cancel", True))
        self.assertNotIn("\U0001F64F", receipts.guide("event_create", True))                # 🙏 does nothing here: not listed
        self.assertEqual(receipts.guide("event_move", False).count("·"), 3)

    def test_off_by_default_and_never_without_his_own_chat(self):
        for cfg in (dict(DEFAULTS), dict(DEFAULTS, receipts=True), dict(DEFAULTS, receipts=True, owner_chat_id="a group@g.us"),
                    dict(DEFAULTS, receipts="yes", owner_chat_id=ME), dict(DEFAULTS, owner_chat_id=ME)):
            self.assertIsNone(receipts.on_tick(self.store, cfg, {}, self.now, send=self.send))
        self.assertEqual(self.sent, [])

    def test_what_gets_no_receipt(self):
        self.action(when=self.now - 3600)                                                   # before receipts were switched on
        self.action(test=True)                                                              # a test run's change
        own = actions.new_action(self.store, "event_move", self.now, None, KEY, receipts.OWN + "abcd", False, "ev1", {}, {})
        actions.set_state(self.store, own, "verified", self.now)                            # a change made from a reaction
        aid = self.action()
        actions.set_state(self.store, aid, "undone", self.now)                              # undone before it was told
        self.assertEqual(self.tick()["sent"], 0)
        self.assertEqual(self.sent, [])

    def test_not_at_night_then_in_the_morning_and_dropped_after_a_day(self):
        self.now = at(23)
        a1 = self.action()
        self.assertEqual(self.tick()["sent"], 0)
        self.now = at(8, 5, day=(2026, 11, 12))
        self.assertEqual(self.tick()["sent"], 1)
        self.now = at(23, 0, day=(2026, 11, 12))
        a2 = self.action()
        self.tick()
        self.now = at(23, 30, day=(2026, 11, 13))                                           # more than a day later, still night
        self.tick()
        self.assertEqual((self.row(a1)[1], self.row(a2)[1]), ("sent", "expired"))

    def test_an_unknown_result_is_never_sent_again_and_a_refusal_stops_the_tick(self):
        a1, a2 = self.action(), self.action()
        self.answer = {"ok": False, "uncertain": True, "error": "timeout"}
        self.tick()
        self.answer = {"ok": True}
        self.tick()
        self.assertEqual(len([t for _, t in self.sent if t.startswith("#" + self.row(a1)[0])]), 1)
        self.assertEqual(self.row(a1)[1], "uncertain")
        a3, a4 = self.action(), self.action()
        self.answer = {"ok": False, "error": "Hermes WhatsApp guard refused: x"}
        n = len(self.sent)
        self.tick()
        self.assertEqual(len(self.sent), n + 1)                                             # the second one was not tried
        self.assertEqual(sorted([self.row(a3)[1], self.row(a4)[1]]), ["failed", "waiting"])

    def test_his_sad_face_undoes_the_change_once_and_closes_the_receipt(self):
        aid = self.action()
        self.tick()
        text = self.sent[0][1]
        calls = []
        with mock.patch.object(actions, "undo", lambda store, cfg, a, now, run=None: calls.append(a) or {"status": "done"}):
            self.react("\U0001F622", text)
            self.assertEqual(self.tick()["reactions"], 1)
            self.react("\U0001F622", text)                                                  # he reacts again: ignored
            self.react("\U0001F44D", text)                                                  # closed: nothing more acts
            self.react("\U0001F62E", text)
            self.assertEqual(self.tick()["reactions"], 0)
        self.assertEqual(calls, [aid])
        self.assertEqual(self.row(aid)[2:], ("undo", "undone"))
        self.assertTrue(self.sent[-1][1].startswith("#%s ↩" % self.row(aid)[0]))       # he is told, without a guide
        self.assertNotIn("\n", self.sent[-1][1])

    def test_only_his_own_reaction_in_his_own_chat_counts(self):
        aid = self.action()
        self.tick()
        text = self.sent[0][1]
        with mock.patch.object(actions, "undo", lambda *a, **k: self.fail("must not undo")):
            self.react("\U0001F622", text, chat=OTHER)                                      # another chat quoting the same words
            self.react("\U0001F622", text, from_me=0)                                       # someone else's reaction
            self.react("\U0001F622", "#zzzz not a reference")
            self.react("\U0001F622", "see #%s in the middle" % self.row(aid)[0])            # the reference is not first
            self.react("\U0001F525", text)                                                  # an emoji with no meaning
            self.assertEqual(self.tick()["reactions"], 0)
        self.assertEqual(self.row(aid)[2], None)

    def test_thumbs_up_makes_a_tentative_event_final(self):
        aid = self.action()
        self.tick()
        live = {"id": "ev1", "summary": "❓ Coffee with Test Friend Dana", "start": {"dateTime": "2026-11-17T19:00:00+02:00"},
                "end": {"dateTime": "2026-11-17T20:00:00+02:00"}}
        patched = []

        def patch(cfg, event_id, body, run=None, calendar="personal", send_updates="none"):
            patched.append((event_id, body, calendar, send_updates))
            live.update(body)
        with mock.patch.object(gcal_write, "get_event", lambda cfg, eid, run=None, calendar="personal": dict(live)), \
                mock.patch.object(gcal_write, "patch_event", patch):
            self.react("\U0001F44D", self.sent[0][1])
            self.tick()
        self.assertEqual(patched, [("ev1", {"summary": "Coffee with Test Friend Dana"}, "personal", "none")])
        self.assertEqual(self.row(aid)[2:], ("final", "final"))
        self.assertIn("✅", self.sent[-1][1])
        self.assertEqual(self.tick()["queued"], 0)                                          # the change it made gets no receipt
        opened = wa_events._open_events(self.store, KEY, self.now)                          # the listener now sees it as final
        self.assertEqual([(e["event_id"], e["tentative"]) for e in opened], [("ev1", False)])

    def test_thumbs_up_on_a_final_event_or_one_with_guests_changes_nothing(self):
        aid = self.action(title="Coffee with Test Friend Dana")
        self.tick()
        with mock.patch.object(gcal_write, "patch_event", lambda *a, **k: self.fail("must not write")):
            self.react("\U0001F44D", self.sent[0][1])
            self.tick()
            self.assertIn("not tentative", self.row(aid)[3])
            a2 = self.action()
            self.tick()
            live = {"summary": "❓ Coffee", "attendees": [{"email": "dana@example.com"}]}
            with mock.patch.object(gcal_write, "get_event", lambda *a, **k: dict(live)):
                self.react("\U0001F44D", self.sent[-1][1])
                self.tick()
            self.assertEqual(self.row(a2)[3], "has guests: not changed")

    def test_why_sends_the_runs_reason_without_links(self):
        aid = self.action()
        with self.store._lock:
            self.store._db.execute("INSERT INTO outcomes(batch_id, key, outcome, detail, at) VALUES(1, ?, 'calendar', ?, ?)",
                                   (KEY, "Dana proposed Tuesday 19:00 and he said yes https://example.com/x", self.now))
        self.tick()
        self.react("\U0001F62E", self.sent[0][1])
        self.tick()
        self.assertIn("Dana proposed Tuesday 19:00 and he said yes", self.sent[-1][1])
        self.assertNotIn("example.com", self.sent[-1][1])
        self.assertEqual(self.row(aid)[2:], ("why", "explained"))

    def test_he_can_change_his_reaction_and_a_late_row_is_not_skipped(self):
        aid = self.action()
        with self.store._lock:
            self.store._db.execute("INSERT INTO outcomes(batch_id, key, outcome, detail, at) VALUES(1, ?, 'calendar', ?, ?)",
                                   (KEY, "they agreed on Tuesday", self.now))
        self.tick()
        text = self.sent[0][1]
        calls = []
        with mock.patch.object(actions, "undo", lambda store, cfg, a, now, run=None: calls.append(a) or {"status": "done"}):
            self.react("\U0001F62E", text)                                                  # first: why?
            self.assertEqual(self.tick()["reactions"], 1)
            self.react("\U0001F62E", text)                                                  # the same kind again: once only
            self.react("\U0001F622", text, ago=7200)                                        # then undo; its timestamp is OLDER
            self.assertEqual(self.tick()["reactions"], 1)
        self.assertEqual(calls, [aid])
        self.assertEqual(self.row(aid)[2], "why,undo")
        self.assertEqual(receipts.week(self.store, 7, self.now)["answered"], {"why": 1, "undo": 1})

    def test_reactions_from_before_the_switch_on_never_count(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        self.react("\U0001F622", "#abcd an older message")
        receipts.on_tick(store, self.cfg, {}, self.now, send=self.send)                     # switched on after that row
        with store._lock:
            store._db.execute("INSERT INTO receipts(ref, action_id, made_at, state, sent_at, wa_id) VALUES('abcd', 'act_x', ?, 'sent', ?, '3EB0UNKNOWN0')",
                              (self.now, self.now))
        with mock.patch.object(actions, "undo", lambda *a, **k: self.fail("must not undo")):
            self.assertEqual(receipts.on_tick(store, self.cfg, {}, self.now + 60, send=self.send)["reactions"], 0)

    def test_an_unreadable_bridge_loses_nothing(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        gone = dict(self.cfg, bridge_db=os.path.join(self.tmp.name, "missing", "bridge.sqlite"))
        self.assertEqual(receipts.on_tick(store, gone, {}, self.now, send=self.send)["reactions"], 0)
        self.assertIsNone(receipts._meta(store, "seen_row"))                                # not started: nothing is skipped later

    def test_the_guide_says_when_an_undo_reaches_invited_people(self):
        ev = {"calendar": "personal", "summary": "Lunch with Test Friend Guy", "start": "2026-11-17T12:00:00+02:00",
              "end": "2026-11-17T13:00:00+02:00", "location": "", "guests": ["guy@example.com"], "description": ""}
        aid = actions.new_action(self.store, "event_create", self.now, "b1", KEY, None, False, "ev9", None, ev)
        actions.set_state(self.store, aid, "verified", self.now)
        self.tick()
        last = self.sent[-1][1].split("\n")[-1]
        self.assertIn(receipts.GUESTS_TOLD, last)
        self.assertNotIn(receipts.GUESTS_TOLD, receipts.guide("event_create", False))

    def test_heart_and_laugh_are_written_down_and_reach_the_weekly_review(self):
        a1, a2 = self.action(), self.action()
        self.tick()
        n = len(self.sent)
        self.react("❤️", self.sent[0][1])
        self.react("\U0001F602", self.sent[1][1])
        self.assertEqual(self.tick()["reactions"], 2)
        self.assertEqual(len(self.sent), n)                                                 # nothing more is written to him
        self.assertEqual(receipts.week(self.store, 7, self.now), {"sent": 2, "answered": {"good": 1, "ignore": 1}})

    def test_a_receipt_whose_id_shows_up_late_is_still_matched(self):
        aid = self.action()
        self.cache = False
        self.tick()
        self.assertIsNone(self.row_id(aid))
        db = sqlite3.connect(self.bridge)
        db.execute("INSERT INTO messages VALUES(?,?,?,?,1,0,?)", (ME, "true_%s_3EB0LATE0001" % ME, self.now, self.sent[0][1], self.now))
        db.commit()
        db.close()
        calls = []
        with mock.patch.object(actions, "undo", lambda store, cfg, a, now, run=None: calls.append(a) or {"status": "done"}):
            self.tick()
            self.assertEqual(self.row_id(aid), "3EB0LATE0001")
            self.react("\U0001F622", self.sent[0][1])
            self.tick()
        self.assertEqual(calls, [aid])

    def test_a_table_from_the_earlier_version_gets_the_id_column(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        store._receipts_ready = False   # as on the Mac today: a table made by the earlier version, without wa_id
        with store._lock:
            store._db.execute("DROP TABLE IF EXISTS receipts")
            store._db.execute("CREATE TABLE receipts(ref TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE, tentative INTEGER NOT NULL "
                              "DEFAULT 0, made_at INTEGER NOT NULL, state TEXT NOT NULL, sent_at INTEGER, reaction TEXT, "
                              "reacted_at INTEGER, result TEXT)")
        receipts.health(store, self.now)
        with store._lock:
            self.assertIn("wa_id", [c[1] for c in store._db.execute("PRAGMA table_info(receipts)")])

    def row_id(self, aid):
        with self.store._lock:
            return self.store._db.execute("SELECT wa_id FROM receipts WHERE action_id=?", (aid,)).fetchone()[0]

    def test_at_most_twenty_a_day(self):
        for _ in range(receipts.MAX_PER_DAY + 4):
            self.action()
        for _ in range(12):
            self.tick()
        self.assertEqual(len(self.sent), receipts.MAX_PER_DAY)

    def test_the_listener_never_reads_his_own_chat_while_receipts_are_on(self):
        why = wa_events._skip_reason(self.store, dict(self.cfg, calendar_only=True), "wa:" + ME, [], self.now)
        self.assertIn("his own chat", why)
        off = wa_events._skip_reason(self.store, dict(self.cfg, receipts=False, calendar_only=True), "wa:" + ME, [], self.now)
        self.assertNotIn("his own chat", off or "")


class ReplyTest(ReceiptsTest):
    """Drafted replies he approves with a thumbs-up in his own chat."""

    def setUp(self):
        super().setUp()
        self.replies = []
        self.store.upsert_item("whatsapp", KEY, "m1", self.now - 60, "f1",
                               {"chat_id": OTHER, "chat_name": "Test Friend Dana", "sender": "Test Friend Dana",
                                "from_me": False, "text": "are you free tomorrow at 19:00?", "at": self.now - 60})

    def tick(self, minutes=1):
        self.now += minutes * 60
        return receipts.on_tick(self.store, self.cfg, {}, self.now, send=self.send, run=self.no_run,
                                reply_send=lambda c, x: self.replies.append((c, x)) or {"ok": True})

    def propose(self, text="Yes, works for me", chat=OTHER):
        return reply.propose_reply(self.store, self.cfg, chat, text, "she asked if he is free; his calendar is empty then",
                                   self.now)["proposal_id"]

    def state(self, pid):
        with self.store._lock:
            return self.store._db.execute("SELECT state FROM reply_proposals WHERE id=?", (pid,)).fetchone()[0]

    def test_a_drafted_reply_is_shown_and_sent_only_on_his_thumbs_up(self):
        pid = self.propose()
        self.tick()
        chat, text = self.sent[0]
        self.assertEqual(chat, ME)
        lines = text.split("\n")
        self.assertIn("Test Friend Dana", lines[0])
        self.assertIn("are you free tomorrow", lines[0])
        self.assertIn("Yes, works for me", lines[1])
        self.assertEqual(lines[-1], receipts.REPLY_GUIDE)
        self.assertEqual(self.replies, [])                                                  # nothing goes out before he reacts
        self.react("\U0001F44D", text)
        self.tick()
        self.assertEqual(self.replies, [(OTHER, "Yes, works for me")])                      # the stored text, to her chat
        self.assertEqual(self.state(pid), "sent")
        self.assertIn("\u2705", self.sent[-1][1])
        self.react("\U0001F44D", text)                                                     # again: never twice
        self.tick()
        self.assertEqual(len(self.replies), 1)

    def test_a_sad_face_drops_it_for_good(self):
        pid = self.propose()
        self.tick()
        text = self.sent[0][1]
        self.react("\U0001F622", text)
        self.tick()
        self.react("\U0001F44D", text)
        self.tick()
        self.assertEqual(self.replies, [])
        self.assertEqual(self.state(pid), "declined")

    def test_why_tells_him_the_runs_reason(self):
        self.propose()
        self.tick()
        self.react("\U0001F62E", self.sent[0][1])
        self.tick()
        self.assertIn("his calendar is empty then", self.sent[-1][1])
        self.assertEqual(self.replies, [])

    def test_only_a_reply_shown_whole_to_one_person_is_ever_shown_or_sent(self):
        long_one = self.propose("x" * (receipts.SHOWN_MAX + 1))
        two_lines = self.propose("fine\nsee you")
        with self.store._lock:
            self.store._db.execute("INSERT INTO reply_proposals(id, chat_id, text, suggestion_ref, state, created_at, expires_at) "
                                   "VALUES('prop_b', 'status@broadcast', 'hi', 'r', 'proposed', ?, ?)", (self.now, self.now + 3600))
        self.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual((self.state(long_one), self.state(two_lines)), ("proposed", "proposed"))

    def test_a_text_changed_after_it_was_shown_is_not_sent(self):
        pid = self.propose()
        self.tick()
        with self.store._lock:
            self.store._db.execute("UPDATE reply_proposals SET text='Something else entirely' WHERE id=?", (pid,))
        self.react("\U0001F44D", self.sent[0][1])
        self.tick()
        self.assertEqual(self.replies, [])
        self.assertEqual(self.state(pid), "proposed")

    def test_a_group_reply_is_never_shown_or_sent(self):
        with self.store._lock:
            self.store._db.execute("INSERT INTO reply_proposals(id, chat_id, text, suggestion_ref, state, created_at, expires_at) "
                                   "VALUES('prop_x', 'friends@g.us', 'see you', 'r', 'proposed', ?, ?)", (self.now, self.now + 3600))
        self.tick()
        self.assertEqual(self.sent, [])

    def test_a_run_cannot_send_it_itself_while_receipts_are_on(self):
        pid = self.propose()

        class Hub:
            store, cfg = self.store, self.cfg

            def now(self):
                return 10 ** 10
        with self.assertRaises(ValueError):
            reply.tool_send(Hub(), {"proposal_id": pid})
        self.assertEqual(self.state(pid), "proposed")


class IdeaTest(unittest.TestCase):
    """New things the agent offers him, answered by reaction; nothing is built by a reaction."""

    setUp = ReceiptsTest.setUp
    send = ReceiptsTest.send
    react = ReceiptsTest.react
    tick = ReceiptsTest.tick
    no_run = ReceiptsTest.no_run
    cache = True

    def test_one_idea_is_shown_and_his_answer_reaches_the_weekly_review(self):
        r = receipts.suggest_idea(self.store, "Summarise every evening what was agreed today", "he asked twice this week", self.now)
        self.assertEqual(r["status"], "saved")
        self.tick()
        text = self.sent[0][1]
        self.assertIn("Summarise every evening", text)
        self.assertEqual(text.split("\n")[-1], receipts.IDEA_GUIDE)
        self.react("\U0001F44D", text)
        self.tick()
        self.assertEqual([(i["title"][:9], i["state"]) for i in receipts.ideas(self.store, self.now)], [("Summarise", "wanted")])
        week = wa_events.week_review(self.store, dict(self.cfg, calendar_only=True), 7, self.now,
                                     run=lambda argv: (1, "", "no calendar in a test"))
        self.assertEqual(week["ideas"][0]["state"], "wanted")

    def test_at_most_one_a_day_and_never_the_same_twice(self):
        self.assertEqual(receipts.suggest_idea(self.store, "Idea A", "why", self.now)["status"], "saved")
        self.assertIn("20 hours", receipts.suggest_idea(self.store, "Idea B", "why", self.now + 19 * 3600)["reason"])
        self.assertIn("already", receipts.suggest_idea(self.store, "idea a", "why", self.now + 7 * 86400)["reason"])
        self.assertEqual(receipts.suggest_idea(self.store, "Idea B", "why", self.now + 7 * 86400)["status"], "saved")

    def test_a_sad_face_declines_it(self):
        receipts.suggest_idea(self.store, "Idea A", "because", self.now)
        self.tick()
        self.react("\U0001F622", self.sent[0][1])
        self.tick()
        self.assertEqual(receipts.ideas(self.store, self.now)[0]["state"], "declined")


class NoteTest(unittest.TestCase):
    """Birthdays once a day and a warning for a message that was not sent, in his own chat."""

    setUp = ReceiptsTest.setUp
    send = ReceiptsTest.send
    react = ReceiptsTest.react
    tick = ReceiptsTest.tick
    no_run = ReceiptsTest.no_run
    cache = True

    def test_no_birthday_line_unless_switched_on(self):
        self.bdays = {"birthdays": [{"name": "Test Friend Dana", "in_days": 0}], "unread": []}
        self.cfg.pop("birthday_notes", None)
        self.now = at(9, 0, day=(2026, 11, 12))
        self.tick()
        self.assertEqual(self.sent, [])

    def test_birthdays_once_a_day_from_half_past_eight(self):
        self.cfg["birthday_notes"] = True
        self.bdays = {"birthdays": [{"name": "Test Friend Dana", "in_days": 0}, {"name": "Test Friend Tal", "in_days": 1}],
                      "unread": []}
        self.now = at(8, 0, day=(2026, 11, 12)) - 60
        self.tick()                                                                         # 08:00: not yet
        self.assertEqual(self.sent, [])
        self.now = at(8, 30, day=(2026, 11, 12)) - 60
        self.tick()
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0][1]
        self.assertIn("Test Friend Dana", text)
        self.assertIn("Test Friend Tal", text)
        self.assertEqual(text.split("\n")[-1], receipts.NOTE_GUIDE)
        self.tick(60)
        self.assertEqual(len(self.sent), 1)                                                 # once a day

    def test_no_line_on_a_day_without_birthdays_and_a_retry_when_unreadable(self):
        self.cfg["birthday_notes"] = True
        self.bdays = {"birthdays": [], "unread": ["personal calendar"]}
        self.now = at(9, 0, day=(2026, 11, 12))
        self.tick()
        self.assertNotEqual(receipts._meta(self.store, "birthday_day"), 20261112)           # not read: try again
        self.bdays = {"birthdays": [], "unread": []}
        self.tick()
        self.assertEqual(receipts._meta(self.store, "birthday_day"), 20261112)
        self.assertEqual(self.sent, [])

    def test_a_message_that_was_not_sent_is_told_with_the_reason(self):
        from mac_hub import grants
        gid = grants.open_grant(self.store, self.cfg, chat=OTHER, purpose="coffee next week", hours=72, max_msgs=6,
                                now=self.now)["grant_id"]
        self.store.upsert_item("whatsapp", KEY, "m1", self.now, "f1", {"chat_id": OTHER, "chat_name": "Test Friend Dana",
                               "sender": "Test Friend Dana", "from_me": False, "text": "hi", "at": self.now})
        self.tick()
        grants.grant_send(self.store, self.cfg, gid, "when works?", self.now,
                          send=lambda c, x: {"ok": False, "error": "Hermes WhatsApp guard refused: Send policy: outside 08:00-22:00"})
        self.tick()
        text = self.sent[-1][1]
        self.assertIn("Test Friend Dana", text)
        self.assertIn("\u05de\u05d7\u05d5\u05e5 \u05dc\u05e9\u05e2\u05d5\u05ea", text)       # "outside the hours"
        self.assertNotIn("when works", text)                                               # never the message itself
        self.react("\U0001F602", text)
        self.tick()
        self.assertEqual(receipts.week(self.store, 7, self.now)["answered"], {"ignore": 1})


if __name__ == "__main__":
    unittest.main()


class WhyNotSentTest(unittest.TestCase):
    """Owner 07.12.2026: a message that was not sent says why, never "unknown" when the hub has the error."""

    def test_each_known_error_has_its_reason(self):
        from mac_hub import receipts
        self.assertEqual(receipts.why_not_sent("Send policy: outside 08:00-22:00"), "מחוץ לשעות השליחה")
        self.assertEqual(receipts.why_not_sent("Hermes WhatsApp guard refused: Exact chat not found"), "השומר של וואטסאפ סירב")
        self.assertIn("לא מצאתי", receipts.why_not_sent("not found in chat"))
        self.assertIn("אישור", receipts.why_not_sent("could not open a one-message grant: TimeoutExpired"))
        self.assertIn("הרשאת שליחה קודמת", receipts.why_not_sent(
            "could not open a one-message grant: RuntimeError: Conversation already owned by another task"))
        self.assertEqual(receipts.why_not_sent(None), "לא ידוע למה")                     # only when there is no error

    def test_anything_else_is_shown_short_without_paths_or_numbers(self):
        from mac_hub import receipts
        why = receipts.why_not_sent("boom in /Users/x/.hermes/scripts/wa.py for 972500000000@c.us")
        self.assertTrue(why.startswith("סיבה: boom in"))
        self.assertNotIn("/Users", why)
        self.assertNotIn("972500000000", why)


class GuardReasonTest(unittest.TestCase):
    def test_the_guards_last_line_is_kept_not_the_middle_of_its_traceback(self):
        from mac_hub import wa_send
        tb = ("Traceback (most recent call last):\n  File \"x.py\", line 97, in <module>\n"
              "    call('open_task_chat', {'alias': al, 'chat_id': a.chat, 'display_name': a.display, 'expires': exp})\n"
              "    ~~~~^^^^^^^^^^^\nRuntimeError: Conversation already owned by another task\n")
        self.assertEqual(wa_send._last_line("", tb), "RuntimeError: Conversation already owned by another task")
