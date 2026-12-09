"""H2 (2026-11-11): a failed batch is not lost. Each failed_batches entry has a `reason` and `retries`; a failed batch
is offered again by the next wake's hub_get_batch() (claim) once its failure is redeliver_minutes old, at most
`failed_retries` (2) times, each retry worth one more offer. A retried batch never wakes the Heartbeat by itself."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import config
from mac_hub.batches import ack_batch, cut_batch, get_batch
from mac_hub.store import Store

T0 = 1_800_000_000
MIN = 60
W = [{"key": "wa:c1", "outcome": "watching"}]


class FailedRetryTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.cfg = config.load("/nonexistent/config.json")

    def wa(self, n, at, chat="c1"):
        self.s.upsert_item("whatsapp", f"wa:{chat}", f"{chat}-m{n}", at, f"f{n}", {
            "chat_id": chat, "chat_name": "Dana", "sender": "Dana", "from_me": False, "text": f"msg {n}", "at": at})

    def fail_one(self):
        """A batch claimed 3 times and never acked: failed at T0 + 93 min (the forced test failure)."""
        self.wa(1, T0)
        b = cut_batch(self.s, self.cfg, T0)
        for k in range(3):
            get_batch(self.s, self.cfg, None, T0 + k * 31 * MIN)
        self.assertIsNone(get_batch(self.s, self.cfg, None, T0 + 93 * MIN)["batch_id"])
        return b

    def test_failed_entry_has_reason_and_retries(self):
        b = self.fail_one()
        [f] = self.s.health(T0 + 93 * MIN)["failed_batches"]
        self.assertEqual((f["batch_id"], f["items"], f["failed_at"], f["retries"]), (b, 1, T0 + 93 * MIN, 0))
        self.assertIn("claimed", f["reason"])
        self.assertIn("never acked", f["reason"])

    def test_unclaimed_batch_reason_says_no_run_claimed_it(self):
        self.wa(1, T0)
        b = cut_batch(self.s, self.cfg, T0)
        for k in range(3):
            self.s.record_fire(T0 + k * 31 * MIN, "heartbeat", 200, "batch " + b, True, b)
        self.s.fail_exhausted(T0 + 93 * MIN, 30 * MIN, 3)
        [f] = self.s.health(T0 + 93 * MIN)["failed_batches"]
        self.assertIn("never claimed", f["reason"])

    def test_refused_ack_is_in_the_reason(self):
        self.wa(1, T0, chat="c1")
        self.wa(1, T0 + 1, chat="c2")
        b = cut_batch(self.s, self.cfg, T0 + 10)
        for k in range(3):
            get_batch(self.s, self.cfg, None, T0 + 10 + k * 31 * MIN)
        ack_batch(self.s, b, W, T0 + 70 * MIN)   # wa:c2 missing: nothing acked
        self.s.fail_exhausted(T0 + 200 * MIN, 30 * MIN, 3)
        [f] = self.s.health(T0 + 200 * MIN)["failed_batches"]
        self.assertIn("missing_keys", f["reason"])

    def test_forced_failure_is_offered_again_on_the_next_wake(self):
        b = self.fail_one()
        self.assertIsNone(get_batch(self.s, self.cfg, None, T0 + 100 * MIN)["batch_id"])   # failure too fresh
        got = get_batch(self.s, self.cfg, None, T0 + 123 * MIN)                            # next wake
        self.assertEqual(got["batch_id"], b)
        self.assertEqual([m["text"] for m in got["items"][0]["messages"]], ["msg 1"])
        self.assertEqual(self.s.health(T0 + 123 * MIN)["failed_batches"], [])
        self.assertEqual(ack_batch(self.s, b, W, T0 + 124 * MIN)["acked"], 1)
        self.assertEqual(self.s.pointer("whatsapp")["handled_through"], T0)

    def test_at_most_two_retries_then_failed_for_good(self):
        b = self.fail_one()
        t = T0 + 123 * MIN
        for retry in (1, 2):
            self.assertEqual(get_batch(self.s, self.cfg, None, t)["batch_id"], b)          # one more offer
            self.assertIsNone(get_batch(self.s, self.cfg, None, t + 31 * MIN)["batch_id"])  # failed again
            [f] = self.s.health(t + 31 * MIN)["failed_batches"]
            self.assertEqual(f["retries"], retry)
            t += 62 * MIN
        self.assertIsNone(get_batch(self.s, self.cfg, None, t + 600 * MIN)["batch_id"])
        self.assertEqual([f["batch_id"] for f in self.s.health(t)["failed_batches"]], [b])

    def test_retried_batch_does_not_wake_by_itself(self):
        b = self.fail_one()
        get_batch(self.s, self.cfg, None, T0 + 123 * MIN)                                  # retry claimed, run dies
        self.assertIsNone(self.s.redeliverable_batch(T0 + 200 * MIN, 30 * MIN, "heartbeat"))
        self.assertEqual(self.s.health(T0 + 124 * MIN)["open_batches"], 1)
        self.assertTrue(b)

    def test_retried_merged_batches_come_back_together(self):
        for i in range(2):
            self.wa(i, T0 + i * 16 * MIN, chat=f"c{i}")
            cut_batch(self.s, self.cfg, T0 + i * 16 * MIN)
        t = T0 + 40 * MIN
        first = get_batch(self.s, self.cfg, None, t)
        self.assertEqual(len(first["merged_batches"]), 1)
        for k in (1, 2):
            get_batch(self.s, self.cfg, None, t + k * 31 * MIN)
        get_batch(self.s, self.cfg, None, t + 93 * MIN)
        failed = self.s.health(t + 93 * MIN)["failed_batches"]
        self.assertEqual(len(failed), 2)
        self.assertIn("merged into " + first["batch_id"], failed[1]["reason"])
        again = get_batch(self.s, self.cfg, None, t + 124 * MIN)
        self.assertEqual(again["batch_id"], first["batch_id"])
        self.assertEqual([i["key"] for i in again["items"]], ["wa:c0", "wa:c1"])


class LegacyFailedTest(unittest.TestCase):
    def test_batches_failed_before_h2_get_unknown_reason_and_one_retry(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "state.sqlite")
        Store(path).close()
        db = sqlite3.connect(path)   # a pre-H2 database: drop the new columns' effect by building the old table
        db.execute("DROP TABLE batches")
        db.execute("CREATE TABLE batches(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, "
                   "offered_at INTEGER, acked_at INTEGER, item_ids TEXT NOT NULL DEFAULT '[]', bid TEXT, "
                   "offers INTEGER NOT NULL DEFAULT 0, failed_at INTEGER, last_offer_at INTEGER, "
                   "test INTEGER NOT NULL DEFAULT 0, merged_into TEXT)")
        db.execute("INSERT INTO batches(created_at, offered_at, item_ids, bid, offers, failed_at, last_offer_at) "
                   "VALUES(?, ?, '[]', 'b_202611101723_2c24', 3, ?, ?)", (T0, T0, T0 + 90 * MIN, T0 + 60 * MIN))
        db.commit()
        db.close()
        s = Store(path)
        self.addCleanup(s.close)
        [f] = s.health(T0 + 91 * MIN)["failed_batches"]
        self.assertEqual((f["batch_id"], f["retries"]), ("b_202611101723_2c24", 1))
        self.assertTrue(f["reason"].startswith("unknown"))
        Store(path).close()   # reopening changes nothing
        self.assertEqual(s.health(T0 + 91 * MIN)["failed_batches"][0]["retries"], 1)


if __name__ == "__main__":
    unittest.main()
