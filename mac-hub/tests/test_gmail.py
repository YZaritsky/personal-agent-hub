import json
import unittest

from mac_hub import gmail
from mac_hub.store import Store

NOW = 1_800_000_000


def env(i, date, subject="Hi", frm=None):
    """An envelope as himalaya 2.2.1 prints it (hyphenated keys, `from` is a list)."""
    return {"id": i, "message-id": "<m%s@example.com>" % i, "in-reply-to": [], "flags": ["Seen"], "subject": subject,
            "from": frm or [{"name": "Ann", "addr": "ann@example.com"}], "to": [{"name": None, "addr": "me@example.com"}],
            "date": date, "size": 1234, "has-attachment": None}


class GmailTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def poll(self, envs, rc=0, err="", cfg=None, wrap=True):
        body = {"queued": 0, "envelopes": envs} if wrap else envs
        self.argv = None

        def run(argv):
            self.argv = argv
            return rc, "banner\n" + json.dumps(body), err
        return gmail.poll_gmail(self.store, cfg or {"baseline_on_first_poll": False}, NOW, run=run)

    def test_argv_is_himalaya_2_2_1_json(self):
        self.poll([])
        self.assertEqual(self.argv, ["himalaya", "--json", "envelope", "list", "--page-size", "50"])

    def test_bare_list_still_accepted(self):
        self.assertEqual(self.poll([env("1", "2027-01-15T09:00:00Z")], wrap=False)["new"], 1)

    def test_sender_shapes(self):
        for frm, want in (([{"name": "Ann", "addr": "ann@example.com"}], "Ann <ann@example.com>"),
                          ([{"name": None, "addr": "x@example.com"}], "x@example.com"),
                          (["Bob <b@example.com>"], "Bob <b@example.com>"),
                          ([{"name": "A", "addr": "a@e.com"}, "c@e.com"], "A <a@e.com>, c@e.com"),
                          ([], ""), (None, "")):
            with self.subTest(frm=frm):
                self.store = Store(":memory:")
                self.addCleanup(self.store.close)
                self.poll([dict(env("1", "2027-01-15T09:00:00Z"), **{"from": frm})])
                pl = self.store.pending_items(10)[0]["items"][0]["payload"]
                self.assertEqual(pl["from"], want)

    def test_gmail_newer_than_pointer(self):
        r = self.poll([env("2", "2027-01-15T10:00:00Z"), env("1", "2027-01-15T09:00:00Z")])
        self.assertEqual(r["new"], 2)
        p = self.store.pointer("gmail:personal")
        self.assertEqual(p["collected_id"], "2")
        r = self.poll([env("3", "2027-01-15T11:00:00Z"), env("2", "2027-01-15T10:00:00Z"),
                       env("1", "2027-01-15T09:00:00Z")])
        self.assertEqual(r["new"], 1)
        self.assertGreater(self.store.pointer("gmail:personal")["collected_through"], p["collected_through"])

    def test_string_sender_and_snippet_empty(self):
        self.poll([env("1", "2027-01-15T09:00:00Z", frm=["Bob <b@example.com>"])])
        pl = self.store.pending_items(10)[0]["items"][0]["payload"]
        self.assertEqual((pl["from"], pl["snippet"]), ("Bob <b@example.com>", ""))

    def test_himalaya_unavailable_degrades(self):
        r = self.poll([], rc=127, err="not found")
        self.assertEqual(r, {"skipped": "himalaya unavailable"})
        self.assertIsNotNone(self.store.health(NOW)["sources"]["gmail:personal"]["degraded_since"])


    def test_first_poll_baselines_inbox(self):
        cfg = {"baseline_on_first_poll": True}
        r = self.poll([env("2", "2026-01-15T10:00:00Z"), env("1", "2025-01-15T09:00:00Z")], cfg=cfg)
        self.assertEqual((r["new"], r["baseline"]), (0, 2))
        self.assertEqual(self.store.pending_items(10), [])
        p = self.store.pointer("gmail:personal")
        self.assertEqual(p["collected_through"], p["handled_through"])
        self.assertEqual(p["collected_id"], "2")
        r = self.poll([env("3", "2027-01-15T11:00:00Z"), env("2", "2026-01-15T10:00:00Z")], cfg=cfg)
        self.assertEqual(r["new"], 1)
        self.assertEqual([g["key"] for g in self.store.pending_items(10)], ["mail:3"])

    def test_failed_first_poll_does_not_baseline(self):
        cfg = {"baseline_on_first_poll": True}
        self.poll([], rc=127, err="not found", cfg=cfg)
        self.assertEqual(self.poll([env("1", "2025-01-15T09:00:00Z")], cfg=cfg)["baseline"], 1)
        self.assertEqual(self.store.pending_items(10), [])


if __name__ == "__main__":
    unittest.main()
