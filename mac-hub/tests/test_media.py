import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import media, whatsapp
from mac_hub.store import Store

T0 = 1_800_000_000
PERSON, GROUP, ZOHAR = "dana@c.us", "club@g.us", "999@s.whatsapp.net"


class MediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "media-inbox")
        os.makedirs(self.dir)
        self.bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        db = sqlite3.connect(self.bridge)
        db.execute("CREATE TABLE messages(message_id TEXT, chat_id TEXT, timestamp INTEGER, body TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE event_inbox_incoming(message_id TEXT, chat_id TEXT, chat_name TEXT, sender TEXT,"
                   " timestamp INTEGER, body_snippet TEXT, from_me INTEGER)")
        db.execute("CREATE TABLE event_inbox_media(chat_id TEXT, message_id TEXT, kind TEXT, mimetype TEXT, file TEXT,"
                   " size INTEGER, timestamp INTEGER)")
        db.commit()
        db.close()
        self.cfg = {"bridge_db": self.bridge, "media_dir": self.dir, "overlap_minutes": 60, "calendar_only": True,
                    "baseline_on_first_poll": False, "zohar_chat_ids": [ZOHAR]}
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.now = T0
        self.calls = []

    def incoming(self, chat, mid, kind, caption="", at=None, name="Dana"):
        at = at or self.now - 60
        path = os.path.join(self.dir, mid + ".bin")
        open(path, "w").close()
        db = sqlite3.connect(self.bridge)
        db.execute("INSERT INTO event_inbox_incoming VALUES(?,?,?,?,?,?,0)", (mid, chat, name, name, at, caption))
        db.execute("INSERT INTO event_inbox_media VALUES(?,?,?,?,?,?,?)", (chat, mid, kind, "x/y", path, 1, at))
        db.commit()
        db.close()
        return path

    def voice(self, path, cfg):
        self.calls.append(("voice", os.path.basename(path)))
        return "done", "Let's meet\ntomorrow at eight"

    def picture(self, path, cfg):
        self.calls.append(("picture", os.path.basename(path)))
        return "done", "An invitation, 27.11 at 20:30"

    def work(self, **kw):
        return media.work(self.store, self.cfg, self.now, self.voice, self.picture, **kw)

    def poll(self):
        whatsapp.poll_whatsapp(self.store, self.cfg, self.now)
        return {i["native_id"]: i["payload"]["text"] for g in self.store.pending_items(-1) for i in g["items"]}

    def test_a_reading_reaches_the_message_text_and_makes_it_pending_again(self):
        v = self.incoming(PERSON, "v1", "ptt")
        p = self.incoming(PERSON, "p1", "image", caption="see this")
        self.assertEqual(self.poll(), {"v1": "[voice message]", "p1": "see this [picture]"})   # stored at once, marked
        self.assertEqual(self.work(), {"done": 2, "empty": 0, "failed": 0, "skipped": 0})
        self.assertEqual(sorted(self.calls), [("picture", "p1.bin"), ("voice", "v1.bin")])
        self.assertFalse(os.path.exists(v) or os.path.exists(p))                                # read files are removed
        self.assertEqual(self.poll(), {
            "v1": "[voice message, read by a local model] Let's meet tomorrow at eight",
            "p1": "see this [picture, read by a local model] An invitation, 27.11 at 20:30"})
        self.assertEqual(self.work(), {"done": 0, "empty": 0, "failed": 0, "skipped": 0})        # each file is read once
        self.assertEqual(media.compose_known(self.store, PERSON, "v1", ""),
                         "[voice message, read by a local model] Let's meet tomorrow at eight")
        self.assertEqual(media.compose_known(self.store, PERSON, "other", "plain text"), "plain text")

    def test_only_chats_that_matter_are_read(self):
        self.incoming(ZOHAR, "n1", "ptt", name="Zohar")
        self.incoming(GROUP, "g1", "image", name="Club")              # a group he never wrote in
        self.incoming("live@g.us", "g2", "image", name="Live")
        self.store.upsert_item("whatsapp", "wa:live@g.us", "me1", self.now - 86400, "f", {"from_me": True, "text": "hi"})
        self.assertEqual(self.work(), {"done": 1, "empty": 0, "failed": 0, "skipped": 2})
        self.assertEqual(self.calls, [("picture", "g2.bin")])
        self.assertEqual(os.listdir(self.dir), [])                    # skipped files are removed too, unread
        self.assertEqual(self.poll()["n1"], "[voice message]")
        self.assertEqual(media.compose_known(self.store, ZOHAR, "n1", ""), "")
        self.incoming(ZOHAR, "n2", "ptt", name="Zohar")
        self.cfg["media_zohar"] = True                                 # only when he opens her media himself
        self.assertEqual(self.work()["done"], 1)

    def test_a_failed_empty_or_late_reading_leaves_a_marker(self):
        self.incoming(PERSON, "bad", "ptt")
        self.incoming(PERSON, "quiet", "ptt")
        self.incoming(PERSON, "old", "ptt", at=self.now - 3 * 3600)   # too old: the poller would not update it
        gone = self.incoming(PERSON, "gone", "image")
        os.remove(gone)

        def voice(path, cfg):
            if "bad" in path:
                raise RuntimeError("model crashed")
            return "empty", None
        counts = media.work(self.store, self.cfg, self.now, voice, self.picture)
        self.assertEqual(counts, {"done": 0, "empty": 1, "failed": 2, "skipped": 0})
        self.assertEqual(self.calls, [])
        self.assertIsNone(media.reading(self.store, PERSON, "old"))
        texts = self.poll()
        self.assertEqual((texts["bad"], texts["quiet"], texts["gone"]),
                         ("[voice message, could not be read]", "[voice message, nothing recognised in it]",
                          "[picture, could not be read]"))

    def test_the_reading_is_one_capped_line(self):
        self.incoming(PERSON, "long", "ptt")
        media.work(self.store, self.cfg, self.now, lambda p, c: ("done", "a\n\nb " + "x" * 2000), self.picture)
        text = media.reading(self.store, PERSON, "long")["text"]
        self.assertEqual((len(text), "\n" in text, text[:4]), (media.TEXT_MAX, False, "a b "))

    def test_the_tick_starts_one_worker_only_when_files_wait(self):
        started = []
        self.assertIsNone(media.on_tick(self.store, self.cfg, {}, self.now, spawn=lambda: started.append(1)))
        self.incoming(PERSON, "v1", "ptt")
        self.assertEqual(media.on_tick(self.store, self.cfg, {}, self.now, spawn=lambda: started.append(1)),
                         {"waiting": 1, "worker": "started"})
        self.assertEqual(started, [1])
        self.assertIsNone(media.on_tick(self.store, dict(self.cfg, media_off=True), {}, self.now,
                                        spawn=lambda: started.append(1)))
        self.work()
        self.assertIsNone(media.on_tick(self.store, self.cfg, {}, self.now, spawn=lambda: started.append(1)))
        self.assertEqual(media.health(self.store, int(__import__("time").time()))["last_day"], {"done": 1})

    def test_a_bridge_without_the_media_table_changes_nothing(self):
        db = sqlite3.connect(self.bridge)
        db.execute("DROP TABLE event_inbox_media")
        db.execute("INSERT INTO event_inbox_incoming VALUES('t1',?,'Dana','Dana',?,'hello',0)", (PERSON, self.now - 5))
        db.commit()
        db.close()
        self.assertEqual(self.poll(), {"t1": "hello"})
        self.assertEqual(self.work(), {"done": 0, "empty": 0, "failed": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
