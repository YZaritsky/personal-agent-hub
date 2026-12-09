"""H1 (2026-11-11): one key per lesson in lessons_read. The brief saw one lesson under four key shapes (dashed uuid,
bare hex, two Notion URLs) plus malformed and test keys. A lesson id is the last path segment without dashes,
lowercased, and only exactly 32 hex characters count; anything else is kept apart in lessons_read_other."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import config, tools
from mac_hub.batches import ack_batch, cut_batch
from mac_hub.store import Store, lesson_key

T0 = 1_800_000_000
HEX = "1a2b3c4d5e6f70819a0bc1d2e3f4a5b6"
SHAPES = ["1a2b3c4d-5e6f-7081-9a0b-c1d2e3f4a5b6", HEX, "https://app.notion.com/" + HEX,
          "https://app.notion.com/p/" + HEX]
BAD = ["https://app.notion.com/1a2b3c4d5e6f81798", "1a2b3c4d-5e6f-81d1-b01d-56d7e3f9717", "les_acc_1"]


class LessonKeyTest(unittest.TestCase):
    def test_every_shape_of_one_lesson_is_one_key(self):
        self.assertEqual({lesson_key(s) for s in SHAPES}, {HEX})
        self.assertEqual(lesson_key(HEX.upper()), HEX)
        self.assertEqual(lesson_key("https://app.notion.com/p/" + HEX + "/?pvs=4#x"), HEX)

    def test_malformed_and_test_ids_are_not_lesson_keys(self):
        for s in BAD + ["", "/", "https://app.notion.com/p/Title-" + HEX]:
            self.assertIsNone(lesson_key(s), s)


class LessonsReadTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.cfg = config.load("/nonexistent/config.json")

    def ack(self, at, lessons):
        self.s.upsert_item("whatsapp", "wa:c1", "m%d" % at, at, "f%d" % at, {"chat_id": "c1", "text": "x", "at": at})
        b = cut_batch(self.s, self.cfg, at)
        ack_batch(self.s, b, [{"key": "wa:c1", "outcome": "watching"}], at, lessons_read=lessons)

    def test_ack_stores_the_normalized_key_once(self):
        self.ack(T0, SHAPES)
        self.assertEqual(self.s._db.execute("SELECT lesson_id FROM lesson_reads").fetchall(), [(HEX,)])
        self.assertEqual(self.s.lessons_read(T0), {HEX: T0})

    def test_old_rows_in_any_shape_merge_newest_time_wins(self):
        for i, k in enumerate(SHAPES + BAD):   # rows written before H1, as on the Air
            self.s._db.execute("INSERT INTO lesson_reads VALUES(?, 'b_old', ?)", (k, T0 - 100 + i))
        self.assertEqual(self.s.lessons_read(T0), {HEX: T0 - 100 + 3})
        self.assertEqual(self.s.lessons_read_other(T0), {k: T0 - 100 + 4 + i for i, k in enumerate(BAD)})
        self.ack(T0, ["https://app.notion.com/p/" + HEX])
        self.assertEqual(self.s.lessons_read(T0), {HEX: T0})

    def test_test_ids_kept_apart_not_lost(self):
        self.ack(T0, ["les_acc_1", HEX])
        self.assertEqual(self.s.lessons_read(T0), {HEX: T0})
        self.assertEqual(self.s.lessons_read_other(T0), {"les_acc_1": T0})

    def test_health_reports_before_and_after_counts(self):
        for i, k in enumerate(SHAPES + BAD):
            self.s._db.execute("INSERT INTO lesson_reads VALUES(?, 'b_old', ?)", (k, T0 + i))
        h = tools.tool_health(tools.Hub(self.s, self.cfg, None, clock=lambda: T0 + 9), {})
        self.assertEqual(list(h["lessons_read"]), [HEX])
        self.assertEqual(sorted(h["lessons_read_other"]), sorted(BAD))
        self.assertEqual(h["lessons_read_keys"], {"stored": 7, "lessons": 1, "other": 3})


if __name__ == "__main__":
    unittest.main()
