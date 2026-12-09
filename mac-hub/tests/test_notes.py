import os
import tempfile
import unittest
from unittest import mock

from mac_hub import notes

T0 = 1_800_000_000   # 2027-01-15 ~10:40 Asia/Jerusalem


class NotesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        p = mock.patch.dict(os.environ, {"HOME": self.home})
        p.start()
        self.addCleanup(p.stop)

    def put(self, rel, text="x"):
        p = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_unknown_name_refused(self):
        with self.assertRaises(ValueError):
            notes.read_note("secrets", T0)
        with self.assertRaises(ValueError):
            notes.read_note("../../etc/passwd", T0)

    def test_no_path_argument_in_schema(self):
        for t in notes.TOOLS:
            props = t["inputSchema"]["properties"]
            self.assertFalse({"path", "file", "filename"} & set(props))
            self.assertFalse(t["inputSchema"]["additionalProperties"])
        read = next(t for t in notes.TOOLS if t["hub_name"] == "hub_notes")
        self.assertEqual(sorted(read["inputSchema"]["properties"]["name"]["enum"]),
                         ["finance_plan", "finance_review", "voice", "voice_approved"])
        app = next(t for t in notes.TOOLS if t["hub_name"] == "hub_notes_append")
        self.assertEqual(app["inputSchema"]["properties"]["name"]["enum"], ["finance_review"])

    def test_dead_sea_handoff_is_not_in_the_list(self):
        paths = " ".join(p for ps in notes.NOTES.values() for p in ps).lower()
        self.assertNotIn("dead", paths)
        self.assertNotIn("handoff", paths)

    def test_first_existing_path_wins(self):
        self.put(".hermes/voice.md", "old")
        self.assertEqual(notes.read_note("voice", T0)["text"], "old")
        self.put(".mac-hub/voice.md", "new")
        r = notes.read_note("voice", T0)
        self.assertEqual(r["text"], "new")
        self.assertFalse(r["truncated"])
        self.assertEqual(r["bytes"], 3)
        self.assertIn("data", r["note"])

    def test_missing_note_is_an_error(self):
        with self.assertRaises(ValueError):
            notes.read_note("finance_plan", T0)

    def test_cap_truncates_at_64000_bytes(self):
        self.put(".mac-hub/voice.md", "a" * 70000)
        r = notes.read_note("voice", T0)
        self.assertTrue(r["truncated"])
        self.assertEqual(len(r["text"].encode()), 64000)
        self.assertEqual(r["bytes"], 70000)

    def test_cap_never_splits_a_character(self):
        self.put(".mac-hub/voice.md", "א" * 40000)   # 2 bytes each
        r = notes.read_note("voice", T0)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["text"], "א" * 32000)

    def test_symlink_outside_home_dirs_refused(self):
        outside = self.put("elsewhere.txt", "secret")
        os.makedirs(os.path.join(self.home, ".mac-hub"))
        os.symlink(outside, os.path.join(self.home, ".mac-hub", "voice.md"))
        with self.assertRaises(ValueError) as cm:
            notes.read_note("voice", T0)
        self.assertIn("outside", str(cm.exception))
        self.assertNotIn("secret", str(cm.exception))

    def test_symlink_inside_home_dirs_allowed(self):
        real = self.put(".hermes/real-voice.md", "ok")
        os.makedirs(os.path.join(self.home, ".mac-hub"), exist_ok=True)
        os.symlink(real, os.path.join(self.home, ".mac-hub", "voice.md"))
        self.assertEqual(notes.read_note("voice", T0)["text"], "ok")

    FR = ".hermes/state/task-agents/agent-finance-review.md"

    def test_append_only_finance_review(self):
        self.put(".mac-hub/voice.md", "v\n")
        for name in ("voice", "voice_approved", "finance_plan", "nope"):
            with self.assertRaises(ValueError):
                notes.append_note(name, "hello", T0)
        with open(os.path.join(self.home, ".mac-hub/voice.md")) as f:
            self.assertEqual(f.read(), "v\n")

    def test_append_refuses_newline_and_301_chars(self):
        self.put(self.FR, "log\n")
        for bad in ("a\nb", "a\rb", "a\x00b", "a b", "", "   ", "x" * 301):
            with self.assertRaises(ValueError, msg=repr(bad)):
                notes.append_note("finance_review", bad, T0)
        notes.append_note("finance_review", "x" * 300, T0)
        with open(os.path.join(self.home, self.FR)) as f:
            self.assertEqual(f.read(), "log\n2027-01-15 " + "x" * 300 + "\n")

    def test_append_writes_jerusalem_date(self):
        self.put(self.FR, "log")   # no trailing newline: one is added first
        # 2027-01-14 22:30 UTC is already 2027-01-15 00:30 in Jerusalem
        r = notes.append_note("finance_review", "Q1: rates flat", 1799965800)
        self.assertEqual(r, {"appended": "2027-01-15 Q1: rates flat"})
        with open(os.path.join(self.home, self.FR)) as f:
            self.assertEqual(f.read(), "log\n2027-01-15 Q1: rates flat\n")

    def test_append_never_creates_file(self):
        with self.assertRaises(ValueError):
            notes.append_note("finance_review", "hello", T0)
        self.assertFalse(os.path.exists(os.path.join(self.home, self.FR)))

    def test_tool_functions_use_the_hub_clock(self):
        self.put(self.FR, "")
        hub = mock.Mock()
        hub.now.return_value = T0
        r = notes.TOOLS[1]["fn"](hub, {"name": "finance_review", "line": "Q1: ok"})
        self.assertEqual(r["appended"], "2027-01-15 Q1: ok")


if __name__ == "__main__":
    unittest.main()
