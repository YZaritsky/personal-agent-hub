import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, reminders
from mac_hub.store import Store
from track_a_fakes import CFG, T0, make_batch

DUE = "2027-01-15T18:00:00+02:00"


class FakeRemind:
    """An in-memory Reminders app behind remindctl argv."""

    def __init__(self):
        self.lists = {"Hermes": [], "Shopping": []}
        self.calls = []
        self.n = 0

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb = argv[0]
        if verb == "list":
            return 0, json.dumps(self.lists[argv[1]]), ""
        if verb == "add":
            opt = dict(zip(argv[1:-1:2], argv[2:-1:2]))
            self.n += 1
            item = {"id": "r%d" % self.n, "title": opt["--title"], "dueDate": opt.get("--due"), "isCompleted": False}
            self.lists[opt["--list"]].append(item)
            return 0, json.dumps(item), ""
        if verb == "complete":
            for items in self.lists.values():
                for x in items:
                    if x["id"] == argv[1]:
                        x["isCompleted"] = True
            return 0, "", ""
        if verb == "delete":
            for k in self.lists:
                self.lists[k] = [x for x in self.lists[k] if x["id"] != argv[1]]
            return 0, "", ""
        return 1, "", "unknown"

    def writes(self):
        return [c for c in self.calls if c[0] in ("add", "complete", "delete")]


class RemindersTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store._db.executescript(actions.SCHEMA)
        self.rm = FakeRemind()
        self.now = T0 + 600
        self.bid = make_batch(self.store, [("wa:c1", {"chat_id": "c1@s.whatsapp.net", "chat_name": "Dana", "text": "x"})])

    def add(self, **kw):
        r = {"batch_id": self.bid, "key": "wa:c1", "title": "Send Dana the file", "due": DUE, "list": "Hermes"}
        r.update(kw)
        return reminders.reminders_add(self.store, CFG, r, self.now, self.rm)

    def refused(self, reason, **kw):
        n = len(self.rm.writes())
        r = self.add(**kw)
        self.assertEqual((r["status"], r.get("reason")), ("refused", reason), r)
        self.assertEqual(len(self.rm.writes()), n)

    def test_add_writes_and_reads_back(self):
        r = self.add()
        self.assertEqual(r["status"], "done", r)
        self.assertEqual(self.rm.lists["Hermes"][0]["dueDate"], DUE)
        self.assertEqual(actions.get_action(self.store, r["action_id"])["state"], "verified")
        self.assertEqual(self.rm.calls[-1][0], "list")   # the read-back

    def test_reminder_exists_on_phone_refused(self):
        self.rm.lists["Hermes"].append({"id": "old", "title": "send  dana the FILE!", "dueDate": "2027-01-15T09:00:00+02:00",
                                        "isCompleted": False})
        self.refused("exists")
        # another day or a completed one is not a duplicate
        self.rm.lists["Hermes"][0]["dueDate"] = "2027-01-16T09:00:00+02:00"
        self.assertEqual(self.add()["status"], "done")

    def test_completed_reminder_is_not_a_duplicate(self):
        self.rm.lists["Hermes"].append({"id": "old", "title": "Send Dana the file", "dueDate": DUE, "isCompleted": True})
        self.assertEqual(self.add()["status"], "done")

    def test_only_hermes_and_shopping_lists(self):
        self.refused("list not allowed", list="Work")
        self.refused("list not allowed", list="Reminders")

    def test_hermes_list_needs_batch_evidence(self):
        self.refused("key not in this batch", key="wa:nope")
        self.refused("key not in this batch", batch_id=None)
        self.now = T0 + 2 * 3600 + 1
        self.refused("batch older than 2 hours")
        self.now = T0 + 600
        self.refused("date-time without an offset", due="2027-01-15T18:00:00")
        self.refused("a Hermes reminder needs a due time with an offset", due=None)

    def test_shopping_needs_meals_source(self):
        self.refused("shopping reminders need source meals", list="Shopping", batch_id=None, key=None, due=None)
        r = self.add(list="Shopping", batch_id=None, key=None, due=None, title="Tofu x2", source="meals")
        self.assertEqual(r["status"], "done", r)

    def test_shopping_cap_40_a_day(self):
        for i in range(40):
            self.assertEqual(self.add(list="Shopping", batch_id=None, key=None, due=None, title="Item %d" % i,
                                      source="meals")["status"], "done")
        self.refused("40 shopping reminders today already", list="Shopping", batch_id=None, key=None, due=None,
                     title="One more", source="meals")

    def test_cap_5_per_batch(self):
        for i in range(5):
            self.assertEqual(self.add(title="Promise number %d" % i)["status"], "done")
        self.refused("5 reminders in this batch already", title="Promise number 6")

    def test_never_lesson_blocks_reminders(self):
        actions.never_set(self.store, "reminder_add", "c1@s.whatsapp.net", "les1", True, T0)
        self.refused("never lesson")

    def test_zohar_refused(self):
        self.refused("zohar", title="Call Zohar about it")

    def test_undo_deletes_reminder(self):
        r = self.add()
        u = actions.undo(self.store, CFG, r["action_id"], self.now, self.rm)
        self.assertEqual(u["status"], "done", u)
        self.assertEqual(self.rm.lists["Hermes"], [])
        self.assertEqual(actions.get_action(self.store, r["action_id"])["state"], "undone")

    def test_complete_only_what_the_hub_made(self):
        r = self.add()
        self.rm.lists["Hermes"].append({"id": "mine", "title": "His own", "isCompleted": False})
        self.assertEqual(reminders.reminders_complete(self.store, CFG, "mine", self.now, self.rm)["status"], "refused")
        done = reminders.reminders_complete(self.store, CFG, r["reminder_id"], self.now, self.rm)
        self.assertEqual(done["status"], "done", done)
        self.assertTrue(self.rm.lists["Hermes"][0]["isCompleted"])

    def test_owner_note_not_a_tool(self):
        for t in reminders.TOOLS:
            self.assertNotIn("owner_note", t["name"] + t["hub_name"] + t["description"])
        self.assertEqual({t["hub_name"] for t in reminders.TOOLS}, {"hub_reminders_add", "hub_reminders_complete"})
        self.assertTrue(reminders.owner_note(CFG, "A note to myself", self.rm, now=T0))
        add = [c for c in self.rm.calls if c[0] == "add"][0]
        self.assertIn("Hermes", add)
        self.assertNotIn("batch", " ".join(add))
        self.assertEqual(self.rm.lists["Hermes"][0]["title"], "A note to myself")
        self.assertFalse(reminders.owner_note(CFG, "  ", self.rm))

    def test_test_batch_dry_run(self):
        tb = make_batch(self.store, [("wa:c1", {"chat_id": "c1@s.whatsapp.net", "text": "x"})], test=True)
        r = self.add(batch_id=tb)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(self.rm.calls, [])

    def test_remindctl_failure_is_failed_not_raised(self):
        r = reminders.reminders_add(self.store, CFG, {"batch_id": self.bid, "key": "wa:c1", "title": "X thing", "due": DUE,
                                                      "list": "Hermes"}, self.now, lambda argv: (1, "", "boom"))
        self.assertEqual(r["status"], "failed")


if __name__ == "__main__":
    unittest.main()
