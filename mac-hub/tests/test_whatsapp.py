import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from mac_hub import whatsapp
from mac_hub.store import Store

T0 = 1_800_000_000


def make_bridge(path, messages=(), inbox=()):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE messages(message_id TEXT, chat_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER)")
    db.execute("CREATE TABLE event_inbox_incoming(message_id TEXT, chat_id TEXT, chat_name TEXT, sender TEXT,"
               " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
    db.executemany("INSERT INTO messages VALUES(?,?,?,?,?)", messages)
    db.executemany("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,?)", inbox)
    db.commit()
    db.close()


class WhatsappTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "bridge.sqlite")
        self.cfg = {"bridge_db": self.path, "overlap_minutes": 60, "baseline_on_first_poll": False}
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def items(self):
        return self.store.pending_items(-1)

    def test_new_messages_become_items_with_from_me(self):
        make_bridge(self.path,
                    messages=[("m1", "g1@g.us", T0, "hello team", 0), ("m2", "g1@g.us", T0 + 5, "my reply", 1),
                              ("m3", "p2@s.whatsapp.net", T0 + 9, "lunch?", 0)],
                    inbox=[("m1", "g1@g.us", "Book Club", "Dana", T0, "hello", 0),
                           ("m3", "p2@s.whatsapp.net", "Noam", "Noam", T0 + 9, "lunch?", 0)])
        r = whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 100)
        self.assertEqual(r, {"chats": 2, "new": 3})
        groups = {g["key"]: g for g in self.items()}
        self.assertEqual(set(groups), {"wa:g1@g.us", "wa:p2@s.whatsapp.net"})
        first = groups["wa:g1@g.us"]["items"][0]
        self.assertEqual(first["native_id"], "m1")
        self.assertEqual(first["payload"], {"chat_id": "g1@g.us", "chat_name": "Book Club", "sender": "Dana",
                                            "from_me": False, "text": "hello team", "at": T0})
        self.assertEqual(self.store.pointer("whatsapp"), {"collected_through": T0 + 9, "collected_id": "m3",
                                                          "handled_through": 0})
        self.assertIsNone(self.store.health(T0)["sources"]["whatsapp"]["last_error"])
        self.assertEqual(self.store.health(T0)["sources"]["whatsapp"]["last_ok_at"], T0 + 100)

    def test_own_messages_kept(self):
        make_bridge(self.path, messages=[("m1", "c@g.us", T0, "mine", 1)])
        self.assertEqual(whatsapp.poll_whatsapp(self.store, self.cfg, T0)["new"], 1)
        self.assertTrue(self.items()[0]["items"][0]["payload"]["from_me"])

    def test_snippet_used_when_only_inbox_has_the_message(self):
        make_bridge(self.path, inbox=[("m1", "c@g.us", "Club", "Dana", T0, "snip", 0)])
        whatsapp.poll_whatsapp(self.store, self.cfg, T0)
        self.assertEqual(self.items()[0]["items"][0]["payload"]["text"], "snip")

    def test_overlap_rereads_without_duplicates(self):
        make_bridge(self.path, messages=[("m1", "c@g.us", T0, "a", 0), ("m2", "c@g.us", T0 + 60, "b", 0)])
        self.assertEqual(whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 100)["new"], 2)
        r = whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 200)
        self.assertEqual(r, {"chats": 1, "new": 0})
        self.assertEqual(self.items()[0]["total"], 2)

    def test_pointer_never_moves_back(self):
        make_bridge(self.path, messages=[("m1", "c@g.us", T0, "a", 0)])
        self.store.set_collected("whatsapp", T0 + 5000, "zz")
        whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 6000)
        self.assertEqual(self.store.pointer("whatsapp")["collected_through"], T0 + 5000)

    def test_edit_changes_fingerprint(self):
        make_bridge(self.path, messages=[("m1", "c@g.us", T0, "first", 0)])
        whatsapp.poll_whatsapp(self.store, self.cfg, T0)
        db = sqlite3.connect(self.path)
        db.execute("UPDATE messages SET body='edited' WHERE message_id='m1'")
        db.commit()
        db.close()
        self.assertEqual(whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 10)["new"], 1)
        g = self.items()[0]
        self.assertEqual(g["total"], 1)
        self.assertEqual(g["items"][0]["payload"]["text"], "edited")

    def test_locked_db_marks_degraded_and_keeps_pointer(self):
        make_bridge(self.path, messages=[("m1", "c@g.us", T0, "a", 0)])
        self.store.set_collected("whatsapp", T0 - 1, "old")
        lock = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(whatsapp, "BUSY_TIMEOUT", 0.05):
            r = whatsapp.poll_whatsapp(self.store, self.cfg, T0 + 50)
        self.assertEqual(r, {"chats": 0, "new": 0})
        s = self.store.health(T0)["sources"]["whatsapp"]
        self.assertIn("locked", s["last_error"])
        self.assertEqual(s["degraded_since"], T0 + 50)
        self.assertEqual(self.store.pointer("whatsapp")["collected_through"], T0 - 1)
        self.assertEqual(self.items(), [])

    def test_missing_db_is_degraded_not_a_crash(self):
        r = whatsapp.poll_whatsapp(self.store, self.cfg, T0)
        self.assertEqual(r, {"chats": 0, "new": 0})
        self.assertIsNotNone(self.store.health(T0)["sources"]["whatsapp"]["degraded_since"])


    # --- first poll baseline (final review Critical 1) ---

    def test_first_poll_baselines_history(self):
        cfg = dict(self.cfg, baseline_on_first_poll=True)
        make_bridge(self.path,
                    messages=[("m1", "c@g.us", T0 - 400 * 86400, "from 2025", 0), ("m2", "c@g.us", T0 - 60, "mine", 1)],
                    inbox=[("m1", "c@g.us", "Club", "Dana", T0 - 400 * 86400, "from", 0)])
        r = whatsapp.poll_whatsapp(self.store, cfg, T0)
        self.assertEqual(r, {"chats": 1, "new": 0, "baseline": 2})
        self.assertEqual(self.items(), [])
        p = self.store.pointer("whatsapp")
        self.assertEqual((p["collected_through"], p["handled_through"]), (T0 - 60, T0 - 60))
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO messages VALUES('m3','c@g.us',?,'new one',0)", (T0 + 30,))
        db.commit()
        db.close()
        r = whatsapp.poll_whatsapp(self.store, cfg, T0 + 60)
        self.assertEqual(r["new"], 1)
        self.assertEqual([i["native_id"] for g in self.items() for i in g["items"]], ["m3"])

    def test_empty_first_poll_is_the_baseline(self):
        cfg = dict(self.cfg, baseline_on_first_poll=True)
        make_bridge(self.path)
        whatsapp.poll_whatsapp(self.store, cfg, T0)
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO messages VALUES('m1','c@g.us',?,'hi',0)", (T0 + 30,))
        db.commit()
        db.close()
        self.assertEqual(whatsapp.poll_whatsapp(self.store, cfg, T0 + 60)["new"], 1)
        self.assertEqual(len(self.items()), 1)

    def test_failed_first_poll_does_not_baseline(self):
        cfg = dict(self.cfg, baseline_on_first_poll=True)
        whatsapp.poll_whatsapp(self.store, cfg, T0)          # no database yet
        make_bridge(self.path, messages=[("m1", "c@g.us", T0 - 86400, "old", 0)])
        self.assertEqual(whatsapp.poll_whatsapp(self.store, cfg, T0 + 60)["baseline"], 1)
        self.assertEqual(self.items(), [])


if __name__ == "__main__":
    unittest.main()
