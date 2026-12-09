"""Live bug 2026-11-10 13:31-13:51: with a backlog of unacked batches the poller fired the Heartbeat task once a minute
(one batch per run, 20 runs). Fix: a minimum gap between fires of one task, and one merged claim for a backlog."""
import json
import unittest

from mac_hub import batches, config, loop, wake
from mac_hub.store import Store
from test_wake import NOW, SECRETS, Post

MIN = 60


def batch_ids_of(post):
    return [json.loads(c[2])["text"] for c in post.calls]


class FireGapTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.cfg = dict(config.DEFAULTS)
        self.post = Post()

    def fire(self, now, cfg=None):
        return wake.fire(self.s, cfg or self.cfg, SECRETS, "heartbeat", "batch b_1", now, post=self.post)

    def test_default_gap_is_900_seconds(self):
        self.assertEqual(config.DEFAULTS["min_fire_gap_seconds"], 900)

    def test_second_fire_inside_the_gap_is_refused_and_records_nothing(self):
        self.assertTrue(self.fire(NOW)["fired"])
        r = self.fire(NOW + 899)
        self.assertFalse(r["fired"])
        self.assertIn("gap", r["reason"])
        self.assertEqual(len(self.post.calls), 1)
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM fires").fetchone()[0], 1)
        self.assertEqual(self.s.count_fires("heartbeat", NOW - 1), 1)
        self.assertTrue(self.fire(NOW + 900)["fired"])

    def test_a_failed_request_does_not_start_the_gap(self):
        bad = Post(status=500)
        wake.fire(self.s, self.cfg, SECRETS, "heartbeat", "x", NOW, post=bad)
        self.assertTrue(self.fire(NOW + 60)["fired"])

    def test_gap_is_per_task(self):
        self.fire(NOW)
        r = wake.fire(self.s, self.cfg, SECRETS, "other", "x", NOW + 1, post=self.post)
        self.assertTrue(r["fired"])

    def test_hourly_cap_still_works_with_gap_off(self):
        cfg = dict(self.cfg, min_fire_gap_seconds=0, max_fires_per_hour=20)
        results = [self.fire(NOW + i, cfg)["fired"] for i in range(25)]
        self.assertEqual(results.count(True), 20)
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM fires WHERE status='capped'").fetchone()[0], 5)

    def test_gap_refusals_do_not_use_up_the_hourly_cap(self):
        for i in range(30):   # a fire attempt every minute for 30 minutes: only 2 pass the gap
            self.fire(NOW + i * MIN)
        self.assertEqual(len(self.post.calls), 2)
        self.assertEqual(self.s.count_fires("heartbeat", NOW - 1), 2)


class BacklogTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.cfg = dict(config.DEFAULTS, batch_minutes=0)
        self.post = Post()

    def backlog(self, n=5, at=NOW):
        """n batches of one chat each, cut one minute apart."""
        bids = []
        for i in range(n):
            self.s.upsert_item("whatsapp", "wa:c%d" % i, "m%d" % i, at + i * MIN, "f%d" % i,
                               {"chat_id": "c%d" % i, "chat_name": "C%d" % i, "sender": "x", "from_me": False,
                                "text": "t%d" % i, "at": at + i * MIN})
            bids.append(batches.cut_batch(self.s, self.cfg, at + i * MIN))
        self.assertEqual(len(set(bids)), n)
        return bids

    def tick(self, now):
        q = lambda *a, **k: {"new": 0}
        orig = (loop.poll_whatsapp, loop.poll_calendars, loop.poll_gmail)
        loop.poll_whatsapp = loop.poll_calendars = loop.poll_gmail = q
        try:
            return loop.tick(self.s, self.cfg, SECRETS, now, run=lambda a: (0, "[]", ""), post=self.post)
        finally:
            loop.poll_whatsapp, loop.poll_calendars, loop.poll_gmail = orig

    def ack_all(self, got, now):
        keys = [i["key"] for i in got["items"]]
        return batches.ack_batch(self.s, got["batch_id"], [{"key": k, "outcome": "watching"} for k in keys], now)

    def test_backlog_of_five_fires_once_per_15_minutes(self):
        self.backlog(5)
        start = NOW + 40 * MIN   # every batch is old enough to be redelivered; nobody claims in this test
        for m in range(15):      # a tick a minute for 15 minutes: one fire (before the fix: one per minute)
            self.tick(start + m * MIN)
        self.assertEqual(len(self.post.calls), 1)
        self.tick(start + 15 * MIN)   # the gap is over: the next old batch may wake a run
        self.assertEqual(len(self.post.calls), 2)
        for m in range(16, 30):
            self.tick(start + m * MIN)
        self.assertEqual(len(self.post.calls), 2)

    def test_first_claim_merges_oldest_first_and_ack_clears_them(self):
        bids = self.backlog(5)
        got = batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        self.assertEqual(got["batch_id"], bids[0])
        self.assertEqual(got["merged_batches"], bids[1:])
        self.assertEqual([i["key"] for i in got["items"]], ["wa:c%d" % i for i in range(5)])
        self.assertEqual(batches.get_batch(self.s, self.cfg, None, NOW + 41 * MIN)["batch_id"], None)  # all claimed
        r = self.ack_all(got, NOW + 42 * MIN)
        self.assertEqual(r, {"acked": 5, "missing_keys": [], "unknown_keys": []})
        self.assertEqual(self.s.health(NOW + 43 * MIN)["open_batches"], 0)
        self.assertEqual(self.s.pointer("whatsapp")["handled_through"], NOW + 4 * MIN)
        self.assertEqual(batches.get_batch(self.s, self.cfg, None, NOW + 90 * MIN)["batch_id"], None)
        self.assertEqual(len(self.s.pending_items(-1)), 0)

    def test_merge_stops_at_the_key_cap_and_the_rest_waits(self):
        self.cfg["max_keys_per_batch"] = 3
        bids = self.backlog(5)
        got = batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        self.assertEqual([i["key"] for i in got["items"]], ["wa:c0", "wa:c1", "wa:c2"])
        self.assertEqual(got["merged_batches"], bids[1:3])
        self.ack_all(got, NOW + 41 * MIN)
        nxt = batches.get_batch(self.s, self.cfg, None, NOW + 42 * MIN)   # the next claim starts at the next oldest
        self.assertEqual(nxt["batch_id"], bids[3])
        self.assertEqual([i["key"] for i in nxt["items"]], ["wa:c3", "wa:c4"])

    def test_merge_stops_at_the_character_cap(self):
        self.cfg["max_batch_chars"] = 4   # "t0" + "t1" = 4 characters
        bids = self.backlog(5)
        got = batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        self.assertEqual([i["key"] for i in got["items"]], ["wa:c0", "wa:c1"])

    def test_missing_keys_ack_changes_nothing_and_partial_state_survives(self):
        bids = self.backlog(3)
        got = batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        some = [{"key": "wa:c0", "outcome": "watching"}, {"key": "wa:c2", "outcome": "watching"}]
        r = batches.ack_batch(self.s, bids[0], some, NOW + 41 * MIN)
        self.assertEqual(r, {"acked": 0, "missing_keys": ["wa:c1"], "unknown_keys": []})
        self.assertEqual(self.s.health(NOW + 42 * MIN)["open_batches"], 3)
        again = batches.get_batch(self.s, self.cfg, bids[0], NOW + 42 * MIN)   # re-read keeps the merged content
        self.assertEqual([i["key"] for i in again["items"]], ["wa:c0", "wa:c1", "wa:c2"])
        r = self.ack_all(got, NOW + 43 * MIN)
        self.assertEqual(r["acked"], 3)

    def test_unacked_merged_claim_is_redelivered_as_a_whole_then_fails_as_a_whole(self):
        bids = self.backlog(3)
        t = NOW + 40 * MIN
        first = batches.get_batch(self.s, self.cfg, None, t)
        self.assertEqual(first["merged_batches"], bids[1:])
        again = batches.get_batch(self.s, self.cfg, None, t + 31 * MIN)   # claim expired
        self.assertEqual(again["batch_id"], bids[0])
        self.assertEqual([i["key"] for i in again["items"]], ["wa:c0", "wa:c1", "wa:c2"])
        batches.get_batch(self.s, self.cfg, None, t + 62 * MIN)
        self.assertIsNone(batches.get_batch(self.s, self.cfg, None, t + 93 * MIN)["batch_id"])
        self.assertEqual(sorted(f["batch_id"] for f in self.s.health(t + 94 * MIN)["failed_batches"]), sorted(bids))

    def test_a_fire_counts_as_an_offer_of_the_whole_claim(self):
        bids = self.backlog(2)
        batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        self.s.record_fire(NOW + 41 * MIN, "heartbeat", 200, "ok", True, bids[0])
        offers = [r[0] for r in self.s._db.execute("SELECT offers FROM batches ORDER BY id")]
        self.assertEqual(offers, [2, 2])

    def test_acked_member_is_not_redelivered_and_a_single_batch_is_unchanged(self):
        bids = self.backlog(1)
        got = batches.get_batch(self.s, self.cfg, None, NOW + 40 * MIN)
        self.assertNotIn("merged_batches", got)
        self.assertEqual(got["batch_id"], bids[0])


if __name__ == "__main__":
    unittest.main()
