import json
import os
import sqlite3
import tempfile
import unittest

from mac_hub import loop
from mac_hub.batches import get_batch
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_wake import NOW, SECRETS, URL, Post
from test_whatsapp import make_bridge


def run(argv):   # fake gws/himalaya: nothing there
    return 0, "[]" if argv[0] == "himalaya" else json.dumps({"items": []}), ""


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS)
        self.post = Post()

    def tick(self, now, **pollers):
        orig = {k: getattr(loop, k) for k in pollers}
        for k, v in pollers.items():
            setattr(loop, k, v)
        try:
            return loop.tick(self.store, self.cfg, SECRETS, now, run=run, post=self.post)
        finally:
            for k, v in orig.items():
                setattr(loop, k, v)

    def item(self, native, at=NOW):
        self.store.upsert_item("wa", "wa:chat1", native, at, "fp" + native, {"text": "hi", "chat_name": "C"})

    def quiet(self):
        q = lambda *a, **k: {"new": 0}
        return dict(poll_whatsapp=q, poll_calendars=q, poll_gmail=q)

    def test_tick_fires_once_per_new_batch(self):
        self.item("1")
        r = self.tick(NOW, **self.quiet())
        self.assertTrue(r["batch"])
        self.assertEqual(len(self.post.calls), 1)
        self.assertEqual(json.loads(self.post.calls[0][2]), {"text": "batch " + r["batch"]})
        r2 = self.tick(NOW + 60, **self.quiet())
        self.assertIsNone(r2["batch"])
        self.assertEqual(len(self.post.calls), 1)

    def test_one_source_failing_doesnt_stop_others(self):
        def boom(*a, **k):
            raise RuntimeError("bridge exploded")
        pollers = self.quiet()
        pollers["poll_whatsapp"] = boom
        seen = []
        pollers["poll_gmail"] = lambda *a, **k: seen.append(1) or {"new": 0}
        self.item("1")
        r = self.tick(NOW, **pollers)
        self.assertEqual(seen, [1])
        self.assertIn("error", r["polled"]["whatsapp"])
        self.assertTrue(r["batch"])

    def test_missed_wakeup_is_redelivered_once_per_window(self):
        self.item("1")
        r = self.tick(NOW, **self.quiet())
        bid = r["batch"]
        self.assertEqual(len(self.post.calls), 1)
        self.tick(NOW + 29 * 60, **self.quiet())
        self.assertEqual(len(self.post.calls), 1)
        r = self.tick(NOW + 30 * 60, **self.quiet())
        self.assertEqual(r["redelivered"], bid)
        self.assertEqual(json.loads(self.post.calls[1][2]), {"text": "batch " + bid})
        self.tick(NOW + 31 * 60, **self.quiet())
        self.assertEqual(len(self.post.calls), 2)

    def test_claimed_batch_is_not_redelivered_until_claim_expires(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]
        self.store.claim_batch(NOW + 120, 1800)
        self.tick(NOW + 31 * 60, **self.quiet())
        self.assertEqual(len(self.post.calls), 1)
        r = self.tick(NOW + 32 * 60, **self.quiet())
        self.assertEqual(r["redelivered"], bid)

    def test_acked_batch_not_redelivered(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]
        self.store.ack_batch_row(bid, NOW + 10, [("wa:chat1", "watching", None)])
        self.tick(NOW + 3600, **self.quiet())
        self.assertEqual(len(self.post.calls), 1)

    def test_post_failure_doesnt_raise(self):
        self.post = Post(exc=OSError("down"))
        self.item("1")
        r = self.tick(NOW, **self.quiet())
        self.assertFalse(r["fire"]["fired"])


    # --- final review fixes (2026-11-09) ---

    def test_first_tick_on_old_history_cuts_no_batch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bridge = os.path.join(tmp.name, "bridge.sqlite")
        make_bridge(bridge, messages=[("m1", "c@g.us", 1_577_836_800, "from 2020", 0),
                                      ("m2", "c@g.us", NOW - 3600, "an hour ago", 1)],
                    inbox=[("m1", "c@g.us", "Club", "Dana", 1_577_836_800, "from 2020", 0)])
        self.cfg["bridge_db"] = bridge
        r = loop.tick(self.store, self.cfg, SECRETS, NOW, run=run, post=self.post)
        self.assertIsNone(r["batch"])
        self.assertEqual(self.post.calls, [])
        db = sqlite3.connect(bridge)
        db.execute("INSERT INTO messages VALUES('m3','c@g.us',?,'new after install',0)", (NOW + 30,))
        db.commit()
        db.close()
        r = loop.tick(self.store, self.cfg, SECRETS, NOW + 60, run=run, post=self.post)
        self.assertTrue(r["batch"])
        got = get_batch(self.store, self.cfg, r["batch"], NOW + 60)
        self.assertEqual([[m["text"] for m in i["messages"]] for i in got["items"]], [["new after install"]])

    def test_poller_health_recovers_after_a_good_poll(self):
        def boom(*a, **k):
            raise RuntimeError("database is locked")
        pollers = self.quiet()
        pollers["poll_whatsapp"] = boom
        self.tick(NOW, **pollers)
        h = self.store.health(NOW)["sources"]["poller:whatsapp"]
        self.assertEqual(h["degraded_since"], NOW)
        self.tick(NOW + 60, **self.quiet())
        h = self.store.health(NOW + 60)["sources"]["poller:whatsapp"]
        self.assertEqual(h, {"last_ok_at": NOW + 60, "last_error": None, "degraded_since": None})
        self.assertNotIn("poller:gmail", self.store.health(NOW + 60)["sources"])   # never failed: no entry

    def test_failed_batch_is_not_redelivered(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]
        for k in range(3):
            self.store.claim_batch(NOW + 60 + k * 1860, 1800)
        r = self.tick(NOW + 60 + 3 * 1860, **self.quiet())
        self.assertIsNone(r["redelivered"])
        self.assertEqual(len(self.post.calls), 1)
        self.assertEqual([f["batch_id"] for f in self.store.health(NOW)["failed_batches"]], [bid])

    # --- Task 8b: fires count as offers (2026-11-09) ---

    def day(self, start_minute=0, post=None):
        for m in range(start_minute, 24 * 60):
            self.tick(NOW + m * 60, **self.quiet())

    def test_unclaimed_batch_fires_at_most_three_times_in_24_hours_then_fails(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]
        self.assertTrue(bid)
        self.day(1)
        self.assertEqual(len(self.post.calls), 3)
        self.assertEqual({json.loads(c[2])["text"] for c in self.post.calls}, {"batch " + bid})
        h = self.store.health(NOW + 86400)
        self.assertEqual([f["batch_id"] for f in h["failed_batches"]], [bid])
        self.assertEqual(h["open_batches"], 0)
        # H2: the next wake's claim offers it again (a retry), but the retry never fired by itself above.
        self.assertEqual(get_batch(self.store, self.cfg, None, NOW + 86400)["batch_id"], bid)

    def test_fires_and_claims_both_count_but_the_woken_run_still_gets_its_batch(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]                       # fire 1
        self.assertEqual(get_batch(self.store, self.cfg, None, NOW + 60)["batch_id"], bid)   # claim 2, run dies
        r = self.tick(NOW + 32 * 60, **self.quiet())                        # fire 3
        self.assertEqual(r["redelivered"], bid)
        self.assertEqual(get_batch(self.store, self.cfg, None, NOW + 33 * 60)["batch_id"], bid)   # woken run claims
        self.day(34)
        self.assertEqual(len(self.post.calls), 2)
        self.assertEqual([f["batch_id"] for f in self.store.health(NOW)["failed_batches"]], [bid])

    def test_a_live_claim_is_never_failed_under_its_run(self):
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]                       # fire 1
        get_batch(self.store, self.cfg, None, NOW + 60)                      # claim 2, run dies
        self.assertEqual(get_batch(self.store, self.cfg, None, NOW + 40 * 60)["batch_id"], bid)   # claim 3
        self.tick(NOW + 41 * 60, **self.quiet())
        self.assertEqual(self.store.health(NOW)["failed_batches"], [])      # its run is still working
        self.tick(NOW + 70 * 60, **self.quiet())
        self.assertEqual([f["batch_id"] for f in self.store.health(NOW)["failed_batches"]], [bid])

    def test_a_fire_that_was_not_accepted_does_not_count(self):
        self.post = Post(status=500)
        self.item("1")
        bid = self.tick(NOW, **self.quiet())["batch"]
        for m in range(1, 3 * 60):
            self.tick(NOW + m * 60, **self.quiet())
        self.assertEqual(len(self.post.calls), 6)                           # every 30 min, nothing woken
        self.assertEqual(self.store.health(NOW)["failed_batches"], [])
        self.post.status = 200
        for m in range(3 * 60, 6 * 60):
            self.tick(NOW + m * 60, **self.quiet())
        self.assertEqual(len(self.post.calls), 9)                           # 3 accepted fires, then failed
        self.assertEqual([f["batch_id"] for f in self.store.health(NOW)["failed_batches"]], [bid])


class SecretsTest(unittest.TestCase):
    """The poll loop re-reads secrets.json every tick; a bad or missing secret is a health line, never a crash."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "secrets.json")
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS)
        self.post = Post()
        self.n = 0

    def write(self, text, mode=0o600):
        with open(self.path, "w") as f:
            f.write(text)
        os.chmod(self.path, mode)

    def step(self, now):
        self.n += 1
        self.store.upsert_item("wa", "wa:chat1", "n%d" % self.n, now, "fp%d" % self.n, {"text": "hi"})
        q = lambda *a, **k: {"new": 0}
        orig = (loop.poll_whatsapp, loop.poll_calendars, loop.poll_gmail)
        loop.poll_whatsapp = loop.poll_calendars = loop.poll_gmail = q
        try:
            return loop.step(self.store, self.cfg, now, secrets_path=self.path, run=run, post=self.post)
        finally:
            loop.poll_whatsapp, loop.poll_calendars, loop.poll_gmail = orig

    def wake(self, now):
        return self.store.health(now)["sources"]["wake"]

    def test_secret_added_after_start_is_used_next_tick(self):
        r = self.step(NOW)                                 # no secrets.json yet
        self.assertEqual(r["fire"], {"fired": False, "reason": "no valid heartbeat secret"})
        self.assertEqual(self.wake(NOW)["last_error"], "no valid heartbeat secret")
        self.write(json.dumps(SECRETS))
        r = self.step(NOW + 15 * 60)
        self.assertTrue(r["fire"]["fired"])
        self.assertEqual(len(self.post.calls), 1)
        self.assertIsNone(self.wake(NOW)["last_error"])

    def test_bad_secrets_are_a_health_line_not_an_exception(self):
        bad = ["{not json", json.dumps({"heartbeat": {"fire_url": URL}}),
               json.dumps({"heartbeat": {"fire_url": "https://evil.example.com/fire", "token": "t"}}),
               json.dumps({"heartbeat": {"fire_url": URL, "token": ""}}), json.dumps({"heartbeat": "x"}),
               json.dumps(["heartbeat"])]
        for i, text in enumerate(bad):
            self.write(text)
            r = self.step(NOW + i * 15 * 60)
            self.assertFalse(r["fire"]["fired"], text)
            self.assertEqual(self.wake(NOW)["last_error"], "no valid heartbeat secret", text)
        self.write(json.dumps(SECRETS), mode=0o644)          # readable by others: refused, still no crash
        r = self.step(NOW + 20 * 15 * 60)
        self.assertFalse(r["fire"]["fired"])
        self.assertEqual(self.post.calls, [])


if __name__ == "__main__":
    unittest.main()
