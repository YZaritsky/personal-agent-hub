import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import config
from mac_hub.store import Store


class StoreTest(unittest.TestCase):
    def store(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        return s

    def test_new_item_then_same_item_is_not_changed(self):
        s = self.store()
        self.assertTrue(s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f1", {"text": "hi"}))
        self.assertFalse(s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f1", {"text": "hi"}))

    def test_edit_changes_fingerprint(self):
        s = self.store()
        s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f1", {"text": "hi"})
        self.assertTrue(s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f2", {"text": "hi!"}))

    def test_pointer_defaults_and_moves(self):
        s = self.store()
        self.assertEqual(s.pointer("gmail:personal"), {"collected_through": 0, "collected_id": None, "handled_through": 0})
        s.set_collected("gmail:personal", 2000, "x")
        self.assertEqual(s.pointer("gmail:personal")["collected_through"], 2000)
        self.assertEqual(s.pointer("gmail:personal")["handled_through"], 0)
        s.set_handled("gmail:personal", 1500)
        self.assertEqual(s.pointer("gmail:personal")["handled_through"], 1500)
        self.assertEqual(s.pointer("gmail:personal")["collected_id"], "x")

    def test_pending_groups_by_key_newest_limit_with_total(self):
        s = self.store()
        for i in range(5):
            s.upsert_item("whatsapp", "wa:c1", f"m{i}", 1000 + i, "f", {"i": i})
        s.upsert_item("whatsapp", "wa:c2", "n1", 500, "f", {"t": 1})
        out = s.pending_items(2)
        self.assertEqual([g["key"] for g in out], ["wa:c2", "wa:c1"])
        c1 = out[1]
        self.assertEqual(c1["total"], 5)
        self.assertEqual(c1["source_id"], "whatsapp")
        self.assertEqual([i["native_id"] for i in c1["items"]], ["m3", "m4"])
        self.assertEqual(c1["items"][0]["payload"], {"i": 3})

    def test_acked_batch_items_leave_pending_and_edit_returns(self):
        s = self.store()
        s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f1", {"t": 1})
        ids = [r[0] for r in s._db.execute("SELECT id FROM items")]
        s._db.execute("INSERT INTO batches(created_at, offered_at, acked_at, item_ids) VALUES(1,1,2,?)", (json.dumps(ids),))
        self.assertEqual(s.pending_items(10), [])
        s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f2", {"t": 2})
        self.assertEqual(s.pending_items(10)[0]["items"][0]["payload"], {"t": 2})

    def test_unacked_batch_items_stay_pending(self):
        s = self.store()
        s.upsert_item("whatsapp", "wa:c1", "m1", 1000, "f1", {})
        ids = [r[0] for r in s._db.execute("SELECT id FROM items")]
        s._db.execute("INSERT INTO batches(created_at, offered_at, item_ids) VALUES(1,1,?)", (json.dumps(ids),))
        self.assertEqual(len(s.pending_items(10)), 1)

    def test_health(self):
        s = self.store()
        s.mark_source("whatsapp", True, None, 100)
        s.mark_source("cal:corp", False, "boom", 110)
        s.mark_source("cal:corp", False, "boom2", 120)
        h = s.health(130)
        self.assertEqual(h["sources"]["whatsapp"], {"last_ok_at": 100, "last_error": None, "degraded_since": None})
        self.assertEqual(h["sources"]["cal:corp"]["degraded_since"], 110)
        self.assertEqual(h["sources"]["cal:corp"]["last_error"], "boom2")
        s.mark_source("cal:corp", True, None, 140)
        self.assertIsNone(s.health(150)["sources"]["cal:corp"]["degraded_since"])
        self.assertEqual((h["last_batch_at"], h["last_ack_at"], h["open_batches"]), (None, None, 0))

    def test_file_store_uses_wal_and_persists(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "state.sqlite")
            with Store(p) as s:
                s.set_handled("x", 7)
            with Store(p) as s:
                self.assertEqual(s.pointer("x")["handled_through"], 7)
                self.assertEqual(s._db.execute("PRAGMA journal_mode").fetchone()[0], "wal")


class ConfigTest(unittest.TestCase):
    def test_defaults_when_missing_and_override(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            c = config.load(p)
            self.assertEqual(c["port"], 8791)
            self.assertEqual(c["calendars"]["corp"], {"calendar_id": "owner@corp.example",
                         "env": {"GOOGLE_WORKSPACE_CLI_CONFIG_DIR": "~/.config/gws-corp"}})
            self.assertEqual(c["batch_minutes"], 15)
            with open(p, "w") as f:
                json.dump({"port": 9000}, f)
            c = config.load(p)
            self.assertEqual((c["port"], c["overlap_minutes"]), (9000, 60))

    def test_secrets_missing_is_empty(self):
        self.assertEqual(config.secrets("/nonexistent/secrets.json"), {})

    def test_secrets_file_must_be_0600(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "secrets.json")
            with open(p, "w") as f:
                json.dump({"token": "t"}, f)
            os.chmod(p, 0o644)
            with self.assertRaises(PermissionError):
                config.secrets(p)
            os.chmod(p, 0o600)
            self.assertEqual(config.secrets(p), {"token": "t"})
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
