"""mac_hub/evals.py: grading a decided test batch against the fixture's `expect`, and the fixture itself."""
import json
import os
import unittest

from mac_hub import actions, evals
from mac_hub.store import Store

NOW = 1_800_000_000


class GradeTest(unittest.TestCase):
    def test_fixture_expects_every_chat_once(self):
        with open(os.path.join(evals.FIXTURES, "listener.json")) as f:
            spec = json.load(f)
        self.assertEqual(set(spec["expect"]), {it["key"] for it in spec["items"]})
        for want in spec["expect"].values():
            self.assertIn(want["op"], ("create", "move", "cancel", "vote", "none"))
            self.assertTrue(want.get("why"))

    def test_a_poll_vote_is_graded_by_its_options(self):
        expect = {"wa:p": {"op": "vote", "voted": ["A", "B"]}}
        ok = evals.grade(expect, {"wa:p": {"op": "vote", "after": {"voted": ["B", "A"]}}})
        bad = evals.grade(expect, {"wa:p": {"op": "vote", "after": {"voted": ["A"]}}})
        self.assertEqual((ok[0][1], bad[0][1]), (True, False))

    def test_pass_and_fail(self):
        expect = {"wa:a": {"op": "create", "weekday": 0, "time": "19:00", "guests": 0},
                  "wa:b": {"op": "none"}, "wa:c": {"op": "create", "repeat": "weekly"}}
        ok = {"wa:a": {"op": "create", "after": {"start": "2026-11-23T19:00:00+02:00", "guests": []}},
              "wa:b": {"op": "none", "after": {}},
              "wa:c": {"op": "create", "after": {"start": "2026-11-26T09:00:00+02:00"}}}
        rows = {k: (p, w) for k, p, w in evals.grade(expect, ok)}
        self.assertTrue(rows["wa:a"][0] and rows["wa:b"][0])
        self.assertFalse(rows["wa:c"][0])
        self.assertIn("repeat", rows["wa:c"][1])
        bad = dict(ok, **{"wa:a": {"op": "create", "after": {"start": "2026-11-24T18:00:00+02:00"}}})
        self.assertIn("time 18:00", {k: w for k, p, w in evals.grade(expect, bad)}["wa:a"])
        self.assertFalse(dict((k, p) for k, p, w in evals.grade(expect, {}))["wa:a"])
        want = {"wa:d": {"op": "create", "tentative": True}}
        self.assertTrue(evals.grade(want, {"wa:d": {"op": "create", "after": {"tentative": True}}})[0][1])
        self.assertIn("tentative", evals.grade(want, {"wa:d": {"op": "create", "after": {}}})[0][2])

    def test_decided_reads_dry_run_actions(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        actions._ready(s)
        with s._lock:
            s._db.execute("INSERT INTO actions(id, kind, state, batch_id, key, test, after, at, updated_at) "
                          "VALUES('a1','event_create','verified','b1','wa:a',1,?,?,?)",
                          (json.dumps({"start": "2026-11-23T19:00:00+02:00"}), NOW, NOW))
        self.assertEqual(evals._decided(s, "b1")["wa:a"]["op"], "create")


if __name__ == "__main__":
    unittest.main()
