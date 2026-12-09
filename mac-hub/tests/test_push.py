import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import push
from mac_hub.store import Store

T0 = 1_800_000_000
CFG = {"owner_mail": "owner@example.com"}


class PushTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(push.SCHEMA)
        self.sent = []

    def run_(self, argv):
        self.sent.append(argv)
        return 0, "", ""

    def test_failed_push_pauses(self):
        self.assertEqual(push.push_state(self.store)["state"], "ok")
        r = push.push_report(self.store, "failed", T0)
        self.assertEqual((r["state"], r["since"]), ("paused", T0))
        again = push.push_report(self.store, "failed", T0 + 100)
        self.assertEqual(again["since"], T0)   # the first failure's time stays
        self.assertEqual(push.push_report(self.store, "sent", T0 + 200)["state"], "paused")

    def test_confirmed_resumes(self):
        push.push_report(self.store, "failed", T0)
        r = push.push_report(self.store, "confirmed", T0 + 60)
        self.assertEqual((r["state"], r["since"]), ("ok", None))

    def test_report_rejects_unknown_status(self):
        with self.assertRaises(ValueError):
            push.push_report(self.store, "maybe", T0)

    def test_mail_only_to_owner(self):
        r = push.mail_owner(self.store, CFG, "Pushes fail", "Details", T0, self.run_)
        self.assertEqual(r["status"], "sent")
        raw = self.sent[0][-1]
        self.assertIn("To: owner@example.com", raw)
        self.assertEqual(self.sent[0][0], "himalaya")
        # no way to pick a recipient, by signature or by tool schema
        tool = [t for t in push.TOOLS if t["hub_name"] == "hub_mail_owner"][0]
        self.assertEqual(sorted(tool["inputSchema"]["properties"]), ["subject", "text"])
        with self.assertRaises(TypeError):
            push.mail_owner(self.store, CFG, "s", "t", T0, self.run_, to="x@example.com")
        # header injection through the subject
        with Store(":memory:") as other:
            push.mail_owner(other, CFG, "a\r\nBcc: x@example.com", "t", T0, self.run_)
        self.assertNotIn("\r\nBcc:", self.sent[-1][-1])

    def test_mail_refused_without_owner_mail_or_too_long(self):
        self.assertEqual(push.mail_owner(self.store, {}, "s", "t", T0, self.run_)["status"], "refused")
        self.assertEqual(push.mail_owner(self.store, CFG, "s", "x" * 2001, T0, self.run_)["status"], "refused")
        self.assertEqual(self.sent, [])
        self.assertEqual(push.mail_owner(self.store, CFG, "s", "x" * 2000, T0, self.run_)["status"], "sent")

    def test_mail_once_a_day(self):
        self.assertEqual(push.mail_owner(self.store, CFG, "s", "t", T0, self.run_)["status"], "sent")
        r = push.mail_owner(self.store, CFG, "s2", "t2", T0 + 3600, self.run_)
        self.assertEqual((r["status"], r["reason"]), ("refused", "already mailed today"))
        self.assertEqual(len(self.sent), 1)
        # the next Jerusalem day is allowed again
        self.assertEqual(push.mail_owner(self.store, CFG, "s3", "t3", T0 + 86400, self.run_)["status"], "sent")

    def test_failed_send_still_counts_for_the_day(self):
        r = push.mail_owner(self.store, CFG, "s", "t", T0, lambda argv: (1, "", "smtp down"))
        self.assertEqual(r["status"], "failed")
        self.assertEqual(push.mail_owner(self.store, CFG, "s", "t", T0 + 60, self.run_)["status"], "refused")

    def test_one_repair_attempt_a_day(self):
        self.assertFalse(push.repair_attempt(self.store, T0))   # pushes work: nothing to repair
        r = push.push_report(self.store, "failed", T0)
        self.assertTrue(r["repair_attempt"])
        self.assertFalse(push.repair_attempt(self.store, T0 + 600))
        self.assertFalse(push.push_report(self.store, "failed", T0 + 700)["repair_attempt"])
        self.assertTrue(push.repair_attempt(self.store, T0 + 86400))   # next day

    def test_tools_and_health(self):
        self.assertEqual(sorted(t["hub_name"] for t in push.TOOLS),
                         ["hub_mail_owner", "hub_push_report", "hub_push_state"])
        self.assertEqual(push.health(self.store, T0)["push"]["state"], "ok")


if __name__ == "__main__":
    unittest.main()
