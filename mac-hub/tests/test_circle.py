import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import circle
from mac_hub.store import Store

T0 = 1_800_000_000
DAY = 86400


class CircleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        db = sqlite3.connect(self.bridge)
        db.execute("CREATE TABLE messages(message_id TEXT, chat_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE event_inbox_incoming(message_id TEXT, chat_id TEXT, chat_name TEXT, sender TEXT,"
                   " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
        db.commit()
        db.close()
        self.cfg = {"bridge_db": self.bridge, "zohar_chat_ids": ["999@s.whatsapp.net"], "redeliver_minutes": 30}
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.now = T0

    def said(self, chat, days_ago, table="event_inbox_incoming"):
        db = sqlite3.connect(self.bridge)
        at = self.now - days_ago * DAY
        if table == "messages":
            db.execute("INSERT INTO messages VALUES(?,?,?,?,1)", ("m%s%d" % (chat, days_ago), chat, at, "hi"))
        else:
            db.execute("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,0)",
                       ("i%s%d" % (chat, days_ago), chat, "x", "x", at, "hi"))
        db.commit()
        db.close()

    def add(self, name, chat, **kw):
        return circle.circle_set(self.store, self.cfg, name, chat, kw.pop("touch_days", 30), kw.pop("greet", None),
                                 False, self.now, **kw)

    def names(self):
        return [p["name"] for p in circle.fading(self.store, self.cfg, self.now)]

    def test_the_most_faded_person_is_offered_once_then_rests_four_weeks(self):
        self.assertEqual(self.add("Test Friend Omer", "omer@c.us")["status"], "saved")
        self.add("Test Friend Tal", "tal@c.us", touch_days=14)
        self.add("Test Friend Gil", "gil@c.us")
        self.said("omer@c.us", 45)
        self.said("omer@c.us", 80, table="messages")          # an older message of his own does not count as newer
        self.said("tal@c.us", 20, table="messages")           # his own message 20 days ago: over Tal's 14 days
        self.said("gil@c.us", 3)                              # in touch
        got = circle.fading(self.store, self.cfg, self.now)
        self.assertEqual([(p["name"], p["days_without_whatsapp"]) for p in got], [("Test Friend Omer", 45)])
        self.assertEqual(circle.fading(self.store, self.cfg, self.now)[0]["name"], "Test Friend Omer")   # reading marks nothing
        self.assertEqual(circle.suggested(self.store, "test friend omer", self.now)["status"], "saved")
        self.assertEqual(self.names(), ["Test Friend Tal"])                     # the next one
        circle.suggested(self.store, "Test Friend Tal", self.now)
        self.assertEqual(self.names(), [])
        self.now += 29 * DAY
        self.assertEqual(self.names(), ["Test Friend Omer"])                    # four weeks later he may come up again
        self.assertEqual(circle.suggested(self.store, "nobody", self.now)["status"], "not found")

    def test_a_second_chat_id_of_the_same_person_counts(self):
        # WhatsApp shows one person under two ids (a phone id and a @lid one): a message under either is contact.
        self.add("Test Friend Omer", "omer@c.us")
        self.said("omer@c.us", 50)
        db = sqlite3.connect(self.bridge)
        db.execute("INSERT INTO event_inbox_incoming VALUES('x1','777@lid','Test Friend Omer','777@lid',?,'hi',0)",
                   (self.now - 2 * DAY,))
        db.execute("INSERT INTO event_inbox_incoming VALUES('x2','club@g.us','Test Friend Omer','p',?,'hi',0)",
                   (self.now - DAY,))                         # a GROUP that happens to carry his name is not him
        db.commit()
        db.close()
        self.assertEqual(self.names(), [])
        self.now += 40 * DAY
        self.assertEqual([p["days_without_whatsapp"] for p in circle.fading(self.store, self.cfg, self.now)], [42])

    def test_a_person_never_seen_in_whatsapp_is_offered_without_a_number(self):
        self.add("Test Friend Noa", "noa@c.us")
        got = circle.fading(self.store, self.cfg, self.now)
        self.assertEqual((got[0]["name"], got[0]["days_without_whatsapp"]), ("Test Friend Noa", None))

    def test_the_list_is_guarded_in_code(self):
        r = lambda **kw: circle.circle_set(self.store, self.cfg, kw.get("name", "Test Friend A"), kw.get("chat", "a@c.us"),
                                           kw.get("days", 30), kw.get("greet"), kw.get("remove", False), self.now)
        self.assertEqual(r(name="Zohar")["reason"], "zohar")
        self.assertEqual(r(chat="999@s.whatsapp.net")["reason"], "zohar")
        self.assertEqual(r(chat="family@g.us")["reason"], "whatsapp_id must be one person's chat, not a group")
        self.assertEqual(r(chat=None)["reason"], "whatsapp_id must be one person's chat, not a group")
        self.assertEqual(r(days=2)["reason"], "touch_days is 7 to 365")
        with self.assertRaises(ValueError):
            r(name="  ")
        self.assertEqual(r(greet=True)["status"], "saved")
        self.assertEqual(circle.circle_list(self.store)[0]["greet"], True)
        self.assertEqual(r(days=60)["status"], "saved")                          # a change keeps what was not passed
        self.assertEqual((circle.circle_list(self.store)[0]["touch_days"], circle.circle_list(self.store)[0]["greet"]), (60, True))
        self.assertEqual(r(remove=True)["status"], "removed")
        self.assertEqual(circle.circle_list(self.store), [])
        self.assertEqual(r(remove=True)["status"], "not found")
        for n in range(circle.MAX_CHANGES_PER_DAY - 3):
            self.assertEqual(r(name="Test Friend %d" % n, chat="f%d@c.us" % n)["status"], "saved")
        self.assertIn("changes today", r(name="Test Friend Z", chat="z@c.us")["reason"])
        self.assertEqual(len(circle.changes(self.store, 0)), circle.MAX_CHANGES_PER_DAY)

    def test_nothing_is_saved_while_a_run_reads_other_peoples_messages(self):
        self.store.upsert_item("whatsapp", "wa:x@c.us", "m1", self.now, "f", {"text": "hi"})
        item = self.store._db.execute("SELECT id FROM items").fetchone()[0]
        self.store.add_batch("b1", self.now, [item])
        self.store._db.execute("UPDATE batches SET offered_at=? WHERE bid='b1'", (self.now,))
        self.assertIn("a listener run is in progress", self.add("Test Friend A", "a@c.us")["reason"])


if __name__ == "__main__":
    unittest.main()
