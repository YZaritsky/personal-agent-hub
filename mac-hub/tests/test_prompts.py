"""hub_prompt: a task's instructions come from a file in the installed repo, by name only, read-only, never silently."""
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import prompts, registry
from mac_hub.store import Store

T0 = 1_800_000_000


class PromptsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "tasks")
        os.makedirs(os.path.join(self.dir, "served"))
        self.cfg = {"prompts_dir": self.dir}
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.write("calendar-listener.md", "Step 1: read the batch.\n")

    def write(self, rel, text):
        with open(os.path.join(self.dir, rel), "w", encoding="utf-8") as f:
            f.write(text)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_the_text_and_its_fingerprint_come_back(self):
        sha = hashlib.sha256(b"Step 1: read the batch.\n").hexdigest()
        r = prompts.serve(self.store, self.cfg, "listener", T0)
        self.assertEqual((r["text"], r["sha"]), ("Step 1: read the batch.\n", sha[:12]))
        self.assertIn("quoted data", r["note"])

    def test_a_task_that_holds_the_current_text_gets_no_text(self):
        sha = hashlib.sha256(b"Step 1: read the batch.\n").hexdigest()
        r = prompts.serve(self.store, self.cfg, "listener", T0, have=sha[:12])
        self.assertEqual((r.get("same"), "text" in r), (True, False))
        self.assertIn("text", prompts.serve(self.store, self.cfg, "listener", T0, have="0" * 12))   # another text: served
        self.assertIn("text", prompts.serve(self.store, self.cfg, "listener", T0, have=sha[:4]))    # too short to trust
        self.write("calendar-listener.md", "Step 1: read the batch twice.\n")
        self.assertIn("text", prompts.serve(self.store, self.cfg, "listener", T0 + 60, have=sha[:12]))

    def test_a_change_is_never_silent(self):
        old = prompts.serve(self.store, self.cfg, "listener", T0)["sha"]
        self.assertEqual(prompts.health(self.store, T0 + 60)["listener"]["changed_in_last_24h"], False)   # the first text is no change
        new = self.write("calendar-listener.md", "Step 1: something else.\n")[:12]
        prompts.serve(self.store, self.cfg, "listener", T0 + 3600)
        h = prompts.health(self.store, T0 + 7200)["listener"]
        self.assertEqual((h["sha"], h["previous"], h["changed_in_last_24h"]), (new, old, True))
        self.assertEqual(prompts.health(self.store, T0 + 3600 + 90000)["listener"]["changed_in_last_24h"], False)

    def test_only_a_name_from_the_list_and_only_a_file_inside_the_folder(self):
        for bad in ("../secret", "calendar-listener.md", "", None, 5, ["listener"]):
            with self.assertRaises(ValueError):
                prompts.read(self.cfg, bad)
        with self.assertRaises(ValueError):                           # listed, but the file is not there
            prompts.read(self.cfg, "weekly_review_extra")
        outside = os.path.join(self.tmp.name, "outside.md")
        with open(outside, "w") as f:
            f.write("not his prompt")
        os.symlink(outside, os.path.join(self.dir, "served", "weekly-review-extra.md"))
        with self.assertRaises(ValueError):                           # a link that leaves the folder is refused
            prompts.read(self.cfg, "weekly_review_extra")
        self.write("served/morning-brief-extra.md", "x" * (prompts.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            prompts.read(self.cfg, "morning_brief_extra")
        self.write("calendar-listener.md", "  \n")
        with self.assertRaises(ValueError):
            prompts.read(self.cfg, "listener")

    def test_the_tool_answers_an_error_instead_of_raising_and_takes_no_path(self):
        class Hub:
            store, cfg = self.store, self.cfg

            def now(self):
                return T0
        tool = prompts.TOOLS[0]
        self.assertNotIn("enum", tool["inputSchema"]["properties"]["name"])            # a stale cached schema must not refuse a new name
        for name in prompts.PROMPTS:
            self.assertIn(name, tool["description"])
        self.assertEqual(tool["annotations"]["readOnlyHint"], True)
        r = tool["fn"](Hub(), {"name": "weekly_review_extra"})
        self.assertEqual(r["error"], "prompt file not found")
        self.assertIn("saved in the task", r["note"])
        self.assertIn("text", tool["fn"](Hub(), {"name": "listener"}))
        self.assertIn("hub_prompt", [t.get("hub_name") for t in registry.module_tools()])

    def test_every_served_name_has_its_file_in_this_repo(self):
        # The deploy runs the tests in a full checkout: a name that would serve nothing must stop the deploy.
        for name in prompts.PROMPTS:
            text, sha = prompts.read({}, name)
            self.assertTrue(text.strip(), name)
            self.assertEqual(len(sha), 64)


if __name__ == "__main__":
    unittest.main()
