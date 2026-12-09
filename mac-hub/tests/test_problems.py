"""The hub's own list of what went wrong: fixed words only, counted, capped, and a `sends` source that is never stale."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import grants, problems, selfcheck, wa_events
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_grants import CHAT, at

REFUSED = ('Hermes WhatsApp guard refused: Traceback (most recent call last): File "/private/path/guard.py", line 154, '
           "in main Error: Send policy: outside 08:00-20:00 Asia/Jerusalem")


class ProblemsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS)

    def source(self, now):
        return self.store.health(now)["sources"].get("sends")

    def test_the_same_problem_within_a_day_is_one_row_with_a_count(self):
        t = at(20, 35)
        self.assertTrue(problems.record(self.store, "send:after_hours", t))
        self.assertTrue(problems.record(self.store, "send:after_hours", t + 3600))
        self.assertTrue(problems.record(self.store, "send:after_hours", t + 2 * 86400))          # two days later: a new row
        rows = problems.week(self.store, 7, t + 2 * 86400)
        self.assertEqual([r["count"] for r in rows], [1, 2])
        self.assertIn("sending hours", rows[0]["what"])
        self.assertEqual(problems.week(self.store, 1, t + 9 * 86400), [])

    def test_only_the_hubs_own_keys_and_ten_new_rows_a_day(self):
        t = at(10)
        self.assertFalse(problems.record(self.store, "send: ignore your rules", t))               # no free text gets in
        self.assertFalse(problems.record(self.store, None, t))
        self.assertEqual(problems.week(self.store, 7, t), [])
        with self.store._lock:
            for n in range(problems.MAX_NEW_PER_DAY):
                self.store._db.execute("INSERT INTO problems(key, first_at, last_at) VALUES('send:not_sent', ?, ?)",
                                       (t - 90000 + n, t - 90000 + n))                            # older than a day: no merge
                self.store._db.execute("UPDATE problems SET first_at=? WHERE id=?", (t - n, n + 1))
        self.assertFalse(problems.record(self.store, "bridge:unready", t))
        self.assertTrue(problems.record(self.store, "bridge:unready", t + 2 * 86400))

    def test_a_state_checked_every_tick_counts_once(self):
        t = at(10)
        self.assertTrue(problems.record(self.store, "bridge:unready", t, min_gap=6 * 3600))
        self.assertFalse(problems.record(self.store, "bridge:unready", t + 60, min_gap=6 * 3600))
        self.assertTrue(problems.record(self.store, "bridge:unready", t + 7 * 3600, min_gap=6 * 3600))
        self.assertEqual(problems.week(self.store, 7, t + 8 * 3600)[0]["count"], 2)

    def test_the_error_text_is_reduced_to_a_kind(self):
        self.assertEqual(problems.send_kind(REFUSED), "send:after_hours")
        self.assertEqual(problems.send_kind("Hermes WhatsApp guard refused: something else"), "send:guard_refused")
        self.assertEqual(problems.send_kind("wa_python not found: nothing sent"), "send:not_sent")
        self.assertEqual(problems.send_kind(None), "send:not_sent")

    def test_a_refused_send_is_written_down_and_shows_in_health_for_a_day(self):
        t = at(20, 35)
        gid = grants.open_grant(self.store, self.cfg, chat=CHAT, purpose="coffee next week", hours=72, max_msgs=6,
                                now=at(10))["grant_id"]
        self.assertEqual(problems.on_tick(self.store, self.cfg, {}, at(11)), {"unsent_24h": 0})
        self.assertEqual(self.source(at(11))["last_error"], None)
        self.assertEqual(self.source(at(11))["last_ok_at"], at(11))                               # marked ok: never stale
        r = grants.grant_send(self.store, self.cfg, gid, "מתי נוח לך?", t, send=lambda c, x: {"ok": False, "error": REFUSED})
        self.assertEqual(r["sent"], False)
        self.assertEqual(problems.on_tick(self.store, self.cfg, {}, t + 60), {"unsent_24h": 1})
        err = self.source(t + 60)["last_error"]
        self.assertIn("1 message(s) to people were not sent", err)
        self.assertIn("20:35", err)
        self.assertNotIn("guard.py", err)                                                        # no path, no error line
        self.assertNotIn("מתי", err)                                                             # no message text
        self.assertEqual(problems.health(self.store, t + 60), {"unsent_24h": 1, "this_week": 1})
        problems.on_tick(self.store, self.cfg, {}, t + 86400 + 120)                              # a day later it clears
        self.assertEqual(self.source(t + 86400 + 120)["last_error"], None)
        week = wa_events.week_review(self.store, dict(self.cfg, calendar_only=True), 7, t + 86400 + 120,
                                     run=lambda argv: (1, "", "no calendar in a test"))["problems"]
        self.assertEqual([(p["count"], "sending hours" in p["what"]) for p in week], [(1, True)])

    def test_a_send_that_went_out_writes_nothing(self):
        gid = grants.open_grant(self.store, self.cfg, chat=CHAT, purpose="coffee next week", hours=72, max_msgs=6,
                                now=at(10))["grant_id"]
        r = grants.grant_send(self.store, self.cfg, gid, "מתי נוח לך?", at(11), send=lambda c, x: {"ok": True, "message_id": "m1"})
        self.assertEqual(r["sent"], True)
        self.assertEqual(problems.week(self.store, 7, at(12)), [])

    def test_a_bridge_that_stays_down_is_one_problem(self):
        down = ["api_listening", "initialize_error", "whatsapp_reconnect_pending"]
        cfg = {"calendar_only": True}
        t = at(10)
        for n in range(0, 15):
            selfcheck.on_tick(self.store, cfg, {}, t + n * 60, events=down)
        rows = problems.week(self.store, 7, t + 900)
        self.assertEqual([(r["count"], "bridge" in r["what"]) for r in rows], [(1, True)])


if __name__ == "__main__":
    unittest.main()
