import os
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from mac_hub import voice

T0 = 1_800_000_000
GROUP = "120363000000000001@g.us"
ZOHAR = "972500000002@s.whatsapp.net"
ONE = "972500000001@s.whatsapp.net"


def make_bridge(path, messages, inbox=()):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE messages(message_id TEXT, chat_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER)")
    db.execute("CREATE TABLE event_inbox_incoming(message_id TEXT, chat_id TEXT, chat_name TEXT, sender TEXT,"
               " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
    db.executemany("INSERT INTO messages VALUES(?,?,?,?,?)", messages)
    db.executemany("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,?)", inbox)
    db.commit()
    db.close()


class VoiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        self.approved = os.path.join(self.tmp.name, "voice-approved.md")
        self.out = os.path.join(self.tmp.name, "out", "voice.md")

    def build(self, **kw):
        return voice.build(self.bridge, self.approved, self.out, T0, **kw)

    def text(self):
        with open(self.out, encoding="utf-8") as f:
            return f.read()

    def test_voice_reads_only_own_messages(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "מתי נוח לך?", 1), ("m2", GROUP, T0 + 1, "their words here", 0),
                                  ("m3", GROUP, T0 + 2, "עוד אחד שלי", 1)])
        r = self.build()
        body = self.text()
        self.assertEqual(r["messages_read"], 2)
        self.assertIn("- מתי נוח לך?", body)
        self.assertIn("- עוד אחד שלי", body)
        self.assertNotIn("their words here", body)
        self.assertLess(body.index("מתי נוח לך?"), body.index("עוד אחד שלי"))   # oldest first

    def test_voice_leaves_out_zohar_links_numbers_and_duplicates(self):
        make_bridge(self.bridge,
                    [("m1", ZOHAR, T0, "private note", 1), ("m2", ONE, T0 + 1, "named chat", 1),
                     ("m3", GROUP, T0 + 2, "see https://example.com/x", 1), ("m4", GROUP, T0 + 3, "call 0501234567", 1),
                     ("m5", GROUP, T0 + 4, "אוקיי", 1), ("m6", GROUP, T0 + 5, "אוקיי", 1), ("m7", GROUP, T0 + 6, "x", 1)],
                    inbox=[("i1", ONE, "Zohar Test", "Zohar", T0, "hi", 0)])
        self.build(exclude_chat_ids=[ZOHAR])
        body = self.text()
        self.assertEqual(body.count("- אוקיי"), 1)
        for gone in ("private note", "named chat", "example.com", "0501234567", "- x\n"):
            self.assertNotIn(gone, body)

    def test_voice_includes_approved_verbatim(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "בסדר גמור", 1)])
        approved = "Short. No greeting.\n  Two thoughts, two bubbles.\n"
        with open(self.approved, "w", encoding="utf-8") as f:
            f.write(approved)
        self.build()
        body = self.text()
        self.assertIn("## Owner-approved voice\n\n" + approved.strip() + "\n", body)
        self.assertLess(body.index("Owner-approved voice"), body.index("בסדר גמור"))

    def test_voice_without_an_approved_file_says_so(self):
        make_bridge(self.bridge, [])
        r = self.build()
        self.assertEqual(r["messages_read"], 0)
        self.assertIn("(nothing approved yet)", self.text())

    def test_voice_write_is_atomic_0600(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "בסדר גמור", 1)])
        os.makedirs(os.path.dirname(self.out))
        with open(self.out, "w") as f:
            f.write("old")
        os.chmod(self.out, 0o644)
        r = self.build()
        self.assertEqual(stat.S_IMODE(os.stat(self.out).st_mode), 0o600)
        self.assertEqual(os.listdir(os.path.dirname(self.out)), ["voice.md"])   # no temp file left
        self.assertEqual(r["bytes"], os.path.getsize(self.out))
        # a failure while writing leaves the old file whole and no temp file behind
        with open(self.out, "w") as f:
            f.write("old")
        with mock.patch.object(voice.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.build()
        with open(self.out) as f:
            self.assertEqual(f.read(), "old")
        self.assertEqual(os.listdir(os.path.dirname(self.out)), ["voice.md"])

    def test_voice_bridge_is_opened_read_only(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "בסדר גמור", 1)])
        self.build()
        db = sqlite3.connect(self.bridge)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
        db.close()
        with mock.patch.object(voice, "connect_ro", wraps=voice.connect_ro) as ro:
            self.build()
        ro.assert_called_once()

    def test_voice_file_stays_under_the_notes_cap(self):
        make_bridge(self.bridge, [("m%d" % i, GROUP, T0 + i, ("הודעה %d " % i) + "א" * 250, 1) for i in range(300)])
        r = self.build()
        self.assertLessEqual(r["bytes"], voice.MAX_FILE_BYTES)
        self.assertLess(r["messages_read"], 300)
        self.assertIn("הודעה 299", self.text())   # the newest stay, the oldest went

    def make_state(self, grant_sends=(), replies=()):
        path = os.path.join(self.tmp.name, "state.sqlite")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE grant_sends(id INTEGER PRIMARY KEY, grant_id TEXT, chat_id TEXT, at INTEGER, text TEXT,"
                   " state TEXT, message_id TEXT, error TEXT)")
        db.execute("CREATE TABLE reply_proposals(id TEXT, chat_id TEXT, text TEXT, suggestion_ref TEXT, state TEXT,"
                   " created_at INTEGER, expires_at INTEGER, sent_at INTEGER, message_id TEXT, error TEXT)")
        db.executemany("INSERT INTO grant_sends(grant_id, chat_id, at, text, state, message_id) VALUES('g',?,?,?,?,?)",
                       grant_sends)
        db.executemany("INSERT INTO reply_proposals(id, chat_id, text, suggestion_ref, state, created_at, expires_at,"
                       " message_id) VALUES('r',?,?,'x',?,0,0,?)", replies)
        db.commit()
        db.close()
        return path

    def test_voice_leaves_out_what_the_hub_sent_for_him(self):
        make_bridge(self.bridge, [("m1", ONE, T0, "אני כתבתי את זה", 1),
                                  ("m2", ONE, T0 + 1, "קצת מוקדם לי", 1),            # a grant send, matched by id
                                  ("m3", ONE, T0 + 2, "סבבה   נדבר\nמחר", 1),        # an approved reply, by chat + text
                                  ("m4", GROUP, T0 + 3, "intent only", 1)])           # a send still in 'intent'
        state = self.make_state(grant_sends=[(ONE, T0, "something else", "sent", "m2"),
                                             (GROUP, T0, "intent only", "intent", None)],
                                replies=[(ONE, "סבבה נדבר מחר", "sent", None)])
        r = self.build(state_db=state)
        body = self.text()
        self.assertEqual(r["messages_read"], 1)
        self.assertIn("- אני כתבתי את זה", body)
        for gone in ("קצת מוקדם לי", "נדבר", "intent only"):
            self.assertNotIn(gone, body)

    def test_voice_same_text_in_another_chat_is_his(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "סבבה", 1)])
        state = self.make_state(grant_sends=[(ONE, T0, "סבבה", "sent", "other")])
        self.assertEqual(self.build(state_db=state)["messages_read"], 1)

    def test_voice_without_state_tables_still_builds(self):
        make_bridge(self.bridge, [("m1", GROUP, T0, "בסדר גמור", 1)])
        empty = os.path.join(self.tmp.name, "empty.sqlite")
        sqlite3.connect(empty).close()
        self.assertEqual(self.build(state_db=empty)["messages_read"], 1)
        self.assertEqual(self.build(state_db=os.path.join(self.tmp.name, "missing.sqlite"))["messages_read"], 1)

    def test_voice_plans_section_shows_how_he_proposes(self):
        make_bridge(self.bridge, [("m1", ONE, T0, "חחח אחלה", 1), ("m2", ONE, T0 + 1, "אולי אצלי ב-20:00?", 1),
                                  ("m3", ONE, T0 + 2, "יאללה חמישי?", 1)])
        r = self.build()
        body = self.text()
        plans = body[body.index("## When he makes plans"):body.index("## His recent messages")]
        self.assertEqual(r["plans"], 2)
        self.assertIn("- אולי אצלי ב-20:00?", plans)
        self.assertIn("- יאללה חמישי?", plans)
        self.assertNotIn("חחח", plans)

    def test_main_leaves_out_his_own_chat(self):
        own = "972500000009@s.whatsapp.net"
        make_bridge(self.bridge, [("m1", own, T0, "🗺️ Planner note to him", 1), ("m2", GROUP, T0 + 1, "שלי", 1)])
        cfg = {"bridge_db": self.bridge, "owner_chat_id": own, "state_db": os.path.join(self.tmp.name, "none.sqlite")}
        with mock.patch("mac_hub.config.load", return_value=cfg), \
                mock.patch.object(voice, "OUT_DEFAULT", self.out), mock.patch.object(voice, "APPROVED_DEFAULT", self.approved), \
                mock.patch("sys.stdout"):
            self.assertEqual(voice.main([]), 0)
        body = self.text()
        self.assertIn("- שלי", body)
        self.assertNotIn("Planner note", body)


if __name__ == "__main__":
    unittest.main()
