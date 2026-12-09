"""mac_hub/memory.py: listener notes, review items, the get_batch hook, and the Weekly review's view of them."""
import unittest
from unittest import mock

from mac_hub import batches, config, hide_tools, memory, wa_events
from mac_hub.store import Store

T0 = 1_800_000_000


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.patch = mock.patch.object(memory, "_busy", lambda *a: False)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def note(self, text, now=T0, **kw):
        return memory.note_set(self.s, {}, text, kw.get("remove_id"), "his words", now)

    def test_save_list_remove_and_keep_the_log(self):
        r = self.note("padel is always 90 minutes")
        self.assertEqual(r["status"], "saved")
        self.assertEqual(memory.notes_active(self.s)[0]["text"], "padel is always 90 minutes")
        self.assertEqual(self.note("padel is always 90 minutes!")["status"], "already there")
        self.assertEqual(self.note(None, T0 + 5, remove_id=r["id"])["status"], "removed")
        self.assertEqual(memory.notes_active(self.s), [])
        self.assertEqual([c["action"] for c in memory.notes_log(self.s, T0)], ["added", "removed"])

    def test_refusals(self):
        for text in ("mail dan@example.com", "see https://x.test", "a" * 201):
            self.assertEqual(self.note(text)["status"], "refused", text)
        self.assertEqual(memory.notes_active(self.s), [])

    def test_refused_while_a_run_is_in_progress(self):
        with mock.patch.object(memory, "_busy", lambda *a: True):
            self.assertEqual(self.note("x y")["status"], "refused")
        self.assertEqual(self.note("x y")["status"], "saved")

    def test_busy_fails_closed(self):
        self.patch.stop()
        with mock.patch.object(wa_events, "_listener_running", side_effect=RuntimeError):
            self.assertTrue(memory._busy(self.s, {}, T0))
        with mock.patch.object(wa_events, "_listener_running", return_value=False):
            self.assertFalse(memory._busy(self.s, {}, T0))
        self.patch.start()

    def test_daily_and_total_caps(self):
        for i in range(memory.NOTE_CHANGES_PER_DAY):
            self.assertEqual(self.note("note number %d here" % i)["status"], "saved")
        self.assertEqual(self.note("one more")["status"], "refused")
        self.assertEqual(self.note("one more", T0 + 2 * 86400)["status"], "saved")

    def test_batch_carries_owner_notes_only_when_there_are_some(self):
        self.assertIsNone(memory.decorate_batch(self.s, {}, {"batch_id": "b1"}, T0))
        self.note("plans with the team go on the Corp calendar")
        out = memory.decorate_batch(self.s, {}, {"batch_id": "b1"}, T0)
        self.assertEqual(out["owner_notes"], ["plans with the team go on the Corp calendar"])
        self.assertIsNone(memory.decorate_batch(self.s, {}, {"batch_id": None}, T0))

    def test_review_log_new_update_and_refusals(self):
        r = memory.review_log(self.s, [{"kind": "fix", "text": "ask for the missing address"},
                                       {"kind": "bogus", "text": "x"}, {"id": 99, "status": "done"}], T0)
        self.assertEqual(len(r["saved"]), 1)
        self.assertEqual(len(r["refused"]), 2)
        i = r["saved"][0]["id"]
        memory.review_log(self.s, [{"id": i, "status": "declined"}], T0 + 10)
        h = memory.review_history(self.s, T0 + 20)
        self.assertEqual([(x["text"], x["status"]) for x in h], [("ask for the missing address", "declined")])

    def test_open_misses_stay_in_history_after_60_days(self):
        memory.review_log(self.s, [{"kind": "miss", "text": "weekly breakfast"}, {"kind": "idea", "text": "old idea"}], T0)
        h = memory.review_history(self.s, T0 + 90 * 86400)
        self.assertEqual([x["kind"] for x in h], ["miss"])
        self.assertEqual(memory.health(self.s, T0)["open_misses"], 1)

    def test_week_review_shows_notes_and_earlier_suggestions(self):
        self.note("padel is always 90 minutes")
        memory.review_log(self.s, [{"kind": "idea", "text": "weekly summary"}], T0)
        with mock.patch.object(wa_events, "_hand_made", return_value=([], [])), \
                mock.patch.object(wa_events, "_busy_chats", return_value=[]):
            r = wa_events.week_review(self.s, {}, 7, T0 + 60)
        m = r["listener_notes"]
        self.assertEqual(m["in_force"][0]["text"], "padel is always 90 minutes")
        self.assertEqual(m["earlier_suggestions"][0]["text"], "weekly summary")
        self.assertEqual(m["changed"][0]["action"], "added")


class HideHubToolsTest(unittest.TestCase):
    def names(self, cfg):
        import json, os, tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            json.dump(cfg, open(p, "w"))
            return hide_tools.hidden_names(p)

    def test_hub_key_hides_hub_tools_except_the_protected_ones(self):
        got = self.names({"hidden_hub_tools": ["hub_propose_reply", "hub_get_batch", "hub_undo", "hub_health"],
                          "hidden_hermes_tools": ["start_agent", "hub_read"]})
        self.assertEqual(got, frozenset({"hub_propose_reply", "start_agent"}))

    def test_hub_key_ignores_non_hub_names(self):
        self.assertEqual(self.names({"hidden_hub_tools": ["start_agent"]}), frozenset())

    def test_cli_set_hub_refuses_protected(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            self.assertEqual(hide_tools.main(["--config", p, "--set-hub", "hub_propose_reply,hub_undo"]), 2)
            self.assertEqual(hide_tools.main(["--config", p, "--set-hub", "hub_propose_reply"]), 0)
            self.assertEqual(self.names({"hidden_hub_tools": ["hub_propose_reply"]}), frozenset({"hub_propose_reply"}))


if __name__ == "__main__":
    unittest.main()
