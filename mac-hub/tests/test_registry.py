"""The registry seam (mac_hub/registry.py) and the small shared changes Track 0 made for tracks A-D: module tools on
the Hermes connector and the door, module SCHEMA / on_start / on_tick / decorate_item / health, lessons_read on
ack_batch and health, hidden_tools in health, and test batches that never move a pointer."""
import asyncio
import inspect
import io
import json
import os
import sqlite3
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from unittest import mock

from mac_hub import batches, bridge_tools, config, hide_tools, loop, registry, tools
from mac_hub.store import Store
from test_bridge_tools import FakeMCP
from test_wake import NOW, SECRETS, Post

T0 = 1_800_000_000
MIN = 60
OUT = [{"key": "wa:c1", "outcome": "watching", "ref": None, "reason": None}]


def echo(hub, args):
    return {"echo": args.get("text"), "read_tool": hub.read_tool}


def fake(**attrs):
    return types.SimpleNamespace(**attrs)


class RegistryCase(unittest.TestCase):
    """Replaces the module list: `self.use(name=module, ...)`; a name given as None fails to import."""

    def use(self, **mods):
        def imp(name):
            m = mods[name]
            if m is None:
                raise ModuleNotFoundError("No module named %r" % name)
            return m
        for p in (mock.patch.object(registry, "MODULES", list(mods)), mock.patch.object(registry, "_import", imp),
                  mock.patch.object(registry, "_warned", set())):
            p.start()
            self.addCleanup(p.stop)

    def store(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        return s

    def wa(self, s, n, at, chat="c1"):
        s.upsert_item("whatsapp", "wa:" + chat, "%s-m%d" % (chat, n), at, "f%d" % n,
                      {"chat_id": chat, "chat_name": "Dana", "sender": "Dana", "from_me": False, "text": "hi", "at": at})


class RegistryTest(RegistryCase):
    def test_modules_list_is_the_agreed_one(self):
        self.assertEqual(registry.MODULES, ["notes", "reply", "topics", "actions", "reminders", "push", "grants",
                                            "update", "extras", "lookahead", "work_calendar", "wa_events", "memory",
                                            "polls", "media", "selfcheck", "circle", "birthdays", "problems",
                                            "prompts", "receipts", "plancheck", "suggest", "people", "automove", "owner_change"])

    def test_missing_module_skipped(self):
        self.use(nope=None, good=fake(SCHEMA="CREATE TABLE IF NOT EXISTS g(x)"))
        err = io.StringIO()
        with redirect_stderr(err):
            names = [n for n, _ in registry.modules()]
            registry.modules()   # a second look (every tick) adds no second line
        self.assertEqual(names, ["good"])
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertIn("nope", err.getvalue())
        self.assertEqual(registry.schemas(), ["CREATE TABLE IF NOT EXISTS g(x)"])

    def test_module_tool_with_an_argument_called_name(self):   # live bug 10.11: hub_test_batch(name=...) crashed
        named = {"name": "named", "hub_name": "hub_named", "fn": lambda hub, a: {"got": a["name"]},
                 "description": "Mac hub: named.", "annotations": {"readOnlyHint": True},
                 "inputSchema": {"type": "object", "required": ["name"], "additionalProperties": False,
                                 "properties": {"name": {"type": "string"}}}}
        self.use(extra=fake(TOOLS=[named]))
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w") as f:
                json.dump({"calendars": {}}, f)
            mcp = FakeMCP()
            bridge_tools.register(mcp, store_path=os.path.join(d, "s.sqlite"), config_path=cfg_path)
            self.assertEqual(asyncio.run(mcp.tools["hub_named"]["fn"](name="acceptance")), {"got": "acceptance"})

    def test_module_tools_reach_bridge_with_hub_names(self):
        ping = {"name": "ping", "hub_name": "hub_ping", "fn": echo, "description": "Mac hub: ping.",
                "annotations": {"readOnlyHint": False, "openWorldHint": False},
                "inputSchema": {"type": "object", "required": ["text"], "additionalProperties": False,
                                "properties": {"text": {"type": "string"}, "n": {"type": "integer"}}}}
        bad = {"name": "bad", "hub_name": "nope_bad", "fn": echo, "description": "d", "inputSchema": {}}
        clash = dict(ping, name="read", hub_name="hub_clash")
        self.use(extra=fake(TOOLS=[ping, bad, clash]))
        self.assertEqual([t["name"] for t in registry.all_tools()][-1], "ping")
        self.assertEqual(len(registry.all_tools()), 8)   # seven core, ping; bad and clash skipped
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w") as f:
                json.dump({"calendars": {}}, f)
            mcp = FakeMCP()
            names = bridge_tools.register(mcp, store_path=os.path.join(d, "s.sqlite"), config_path=cfg_path)
            self.assertEqual(names[-1], "hub_ping")
            self.assertEqual(len(names), 8)
            t = mcp.tools["hub_ping"]
            self.assertEqual(t["description"], "Mac hub: ping.")
            self.assertEqual(t["annotations"], {"readOnlyHint": False, "openWorldHint": False})
            sig = inspect.signature(t["fn"])
            self.assertEqual([(p.name, p.annotation, p.default) for p in sig.parameters.values()],
                             [("text", str, inspect.Parameter.empty), ("n", int | None, None)])
            self.assertEqual(asyncio.run(t["fn"](text="x")), {"echo": "x", "read_tool": "hub_read"})
            with self.assertRaises(Exception) as cm:
                asyncio.run(t["fn"](n=2))   # missing required text: our own short refusal
            self.assertIn("text", str(cm.exception))
        self.assertEqual(bridge_tools.TOOL_OF["hub_ping"], "ping")
        self.assertIn("hub_ping", bridge_tools.DESCRIPTIONS)

    def test_module_schema_created(self):
        self.use(extra=fake(SCHEMA="CREATE TABLE IF NOT EXISTS extra_things(id INTEGER PRIMARY KEY, v TEXT)"),
                 broken=fake(SCHEMA="CREATE TABLE ((("))
        err = io.StringIO()
        with redirect_stderr(err):
            s = self.store()   # a broken SCHEMA is skipped; the store still opens
        s._db.execute("INSERT INTO extra_things(v) VALUES('a')")
        self.assertEqual(s._db.execute("SELECT v FROM extra_things").fetchone(), ("a",))
        self.assertIn("broken", err.getvalue())

    def test_on_start_exit_stops_loop(self):
        self.use(upd=fake(on_start=lambda cfg: "exit"))
        cfg = dict(config.DEFAULTS, state_db=":memory:")
        with mock.patch.object(loop.config, "load", return_value=cfg), \
                mock.patch.object(loop, "step", side_effect=AssertionError("ticked")):
            self.assertEqual(loop.main(), 0)

    def test_on_start_none_or_failure_lets_loop_run(self):
        def boom(cfg):
            raise RuntimeError("x")
        self.use(a=fake(on_start=lambda cfg: None), b=fake(on_start=boom))
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(registry.on_start({}))

    def test_on_tick_failure_does_not_stop_tick(self):
        seen = []

        def boom(store, cfg, secrets, now):
            raise RuntimeError("secret text")

        def good(store, cfg, secrets, now):
            seen.append(now)
            return {"did": 1}
        self.use(bad=fake(on_tick=boom), good=fake(on_tick=good), quiet=fake(on_tick=lambda *a: None))
        s = self.store()
        self.wa(s, 1, NOW)
        q = lambda *a, **k: {"new": 0}
        with mock.patch.multiple(loop, poll_whatsapp=q, poll_calendars=q, poll_gmail=q), redirect_stderr(io.StringIO()) as err:
            out = loop.tick(s, dict(config.DEFAULTS), SECRETS, NOW, run=lambda a: (0, "[]", ""), post=Post())
        self.assertEqual(seen, [NOW])
        self.assertEqual(out["modules"], {"bad": {"error": "RuntimeError"}, "good": {"did": 1}})
        self.assertNotIn("secret text", err.getvalue())
        self.assertTrue(out["batch"])   # the core still cut its batch
        self.assertFalse(s.health(NOW)["sources"]["module:bad"]["last_ok_at"])
        self.assertEqual(s.health(NOW)["sources"]["module:bad"]["last_error"], "RuntimeError")

    def test_decorate_item_fields_in_get_batch(self):
        def deco(store, item, now):
            return {"topic": "t1", "key": "hijack", "who": item["whatsapp_id"]}

        def boom(store, item, now):
            raise ValueError("x")
        self.use(topics=fake(decorate_item=deco), bad=fake(decorate_item=boom))
        s = self.store()
        self.wa(s, 1, T0)
        cfg = config.load("/nonexistent/config.json")
        bid = batches.cut_batch(s, cfg, T0)
        with redirect_stderr(io.StringIO()):
            item = batches.get_batch(s, cfg, bid, T0 + 1)["items"][0]
        self.assertEqual((item["topic"], item["who"]), ("t1", "c1"))
        self.assertEqual(item["key"], "wa:c1")   # a module never overwrites a core field

    def test_health_merges_module_health_and_lists_hidden_tools(self):
        self.use(topics=fake(health=lambda store, now: {"open": 2}), bad=fake(health=lambda s, n: 1 / 0))
        s = self.store()
        hub = tools.Hub(s, dict(config.DEFAULTS), None, clock=lambda: T0)
        with mock.patch.object(hide_tools, "hidden_names", return_value=frozenset({"whatsapp_send", "calendar_change"})), \
                redirect_stderr(io.StringIO()):
            h = tools.tool_health(hub, {})
        self.assertEqual(h["hidden_tools"], ["calendar_change", "whatsapp_send"])
        self.assertEqual(h["topics"], {"open": 2})
        self.assertNotIn("bad", h)
        self.assertEqual(h["lessons_read"], {})
        self.assertTrue(h["ok"])

    def test_health_hidden_tools_empty_when_nothing_hidden(self):
        hub = tools.Hub(self.store(), dict(config.DEFAULTS), None, clock=lambda: T0)
        with mock.patch.object(hide_tools, "hidden_names", return_value=frozenset()):
            self.assertEqual(tools.tool_health(hub, {})["hidden_tools"], [])

    def test_config_defaults_for_the_tracks(self):
        self.assertEqual(config.DEFAULTS["zohar_chat_ids"], [])
        self.assertIsNone(config.DEFAULTS["owner_mail"])
        self.assertIsNone(config.DEFAULTS["family_group_id"])


class LessonsReadTest(RegistryCase):
    def setUp(self):
        self.use()
        self.s = self.store()
        self.cfg = config.load("/nonexistent/config.json")
        self.wa(self.s, 1, T0)
        self.bid = batches.cut_batch(self.s, self.cfg, T0)

    def rows(self):
        return self.s._db.execute("SELECT lesson_id, batch_id, at FROM lesson_reads ORDER BY lesson_id").fetchall()

    def test_ack_records_lessons_read(self):
        r = batches.ack_batch(self.s, self.bid, OUT, T0 + 5, lessons_read=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
        self.assertEqual(r["acked"], 1)
        self.assertEqual(self.rows(), [("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", self.bid, T0 + 5), ("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", self.bid, T0 + 5)])
        hub = tools.Hub(self.s, self.cfg, None, clock=lambda: T0 + 9)
        self.assertEqual(tools.tool_health(hub, {})["lessons_read"], {"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": T0 + 5, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": T0 + 5})

    def test_lessons_read_window_is_30_days(self):
        batches.ack_batch(self.s, self.bid, OUT, T0, lessons_read=["cccccccccccccccccccccccccccccccc"])
        self.assertEqual(self.s.lessons_read(T0 + 30 * 86400), {"cccccccccccccccccccccccccccccccc": T0})
        self.assertEqual(self.s.lessons_read(T0 + 30 * 86400 + 1), {})

    def test_lessons_read_last_at_wins(self):
        self.s._db.execute("INSERT INTO lesson_reads VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','x',?)", (T0 - 100,))
        batches.ack_batch(self.s, self.bid, OUT, T0, lessons_read=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
        self.assertEqual(self.s.lessons_read(T0), {"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": T0})

    def test_nothing_recorded_when_ack_changes_nothing(self):
        r = batches.ack_batch(self.s, self.bid, [], T0 + 1, lessons_read=["L1"])   # missing keys
        self.assertEqual(r["acked"], 0)
        self.assertEqual(self.rows(), [])
        batches.ack_batch(self.s, self.bid, OUT, T0 + 2)
        batches.ack_batch(self.s, self.bid, OUT, T0 + 3, lessons_read=["L9"])      # already acked: a no-op
        self.assertEqual(self.rows(), [])

    def test_lessons_read_limits(self):
        for bad in (["x" * 65], ["a%d" % i for i in range(61)], [1], "L1"):
            with self.assertRaises(ValueError):
                batches.ack_batch(self.s, self.bid, OUT, T0 + 1, lessons_read=bad)
        self.assertEqual(batches.ack_batch(self.s, self.bid, OUT, T0 + 2,
                                           lessons_read=["a%d" % i for i in range(60)] )["acked"], 1)
        self.assertEqual(len(self.rows()), 60)

    def test_tool_and_bridge_accept_lessons_read(self):
        ack = next(t for t in tools.TOOLS if t["name"] == "ack_batch")
        tools.check_args(ack["inputSchema"], {"batch_id": self.bid, "outcomes": OUT, "lessons_read": ["L1"]})
        with self.assertRaises(ValueError):
            tools.check_args(ack["inputSchema"], {"batch_id": self.bid, "outcomes": OUT, "lessons_read": [3]})
        hub = tools.Hub(self.s, self.cfg, None, clock=lambda: T0 + 4)
        tools.tool_ack_batch(hub, {"batch_id": self.bid, "outcomes": OUT, "lessons_read": ["L1"]})
        self.assertEqual(self.rows(), [("L1", self.bid, T0 + 4)])


class TestBatchTest(RegistryCase):
    def setUp(self):
        self.use()
        self.s = self.store()
        self.cfg = config.load("/nonexistent/config.json")

    def test_test_batch_ack_keeps_pointers(self):
        self.wa(self.s, 1, T0)
        real = batches.cut_batch(self.s, self.cfg, T0)
        self.wa(self.s, 2, T0 + 10, chat="c2")
        self.s.add_batch("b_test_0001", T0 + 20, [], test=True)
        self.assertTrue(self.s.is_test_batch("b_test_0001"))
        self.assertFalse(self.s.is_test_batch(real))
        self.assertFalse(self.s.is_test_batch("nope"))
        # a test batch that (wrongly) names a real item still must not move or pin anything
        ids = [i["id"] for g in self.s.pending_items(-1, exclude_open=True) for i in g["items"]]
        self.s.add_batch("b_test_0002", T0 + 30, ids, test=True)
        r = batches.ack_batch(self.s, "b_test_0002", [{"key": "wa:c2", "outcome": "watching"}], T0 + 40)
        self.assertEqual(r["acked"], 1)
        self.assertEqual(self.s.pointer("whatsapp")["handled_through"], 0)
        batches.ack_batch(self.s, real, OUT, T0 + 50)   # the real batch is unaffected by the test ones
        self.assertEqual(self.s.pointer("whatsapp")["handled_through"], T0)

    def test_test_batch_is_never_claimed_cut_around_or_counted_open(self):
        self.s.add_batch("b_test_0003", T0, [], test=True)
        self.assertEqual(batches.get_batch(self.s, self.cfg, None, T0 + 1), {"batch_id": None, "items": []})
        self.assertIsNone(self.s.last_batch_at())
        self.assertEqual(self.s.health(T0)["open_batches"], 0)
        self.assertIsNone(self.s.redeliverable_batch(T0 + 99999, 60, "heartbeat"))
        self.assertEqual(batches.get_batch(self.s, self.cfg, "b_test_0003", T0 + 1)["batch_id"], "b_test_0003")

    def test_existing_database_gets_the_test_column(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.sqlite")
            db = sqlite3.connect(p)
            db.executescript("CREATE TABLE batches(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, "
                             "offered_at INTEGER, acked_at INTEGER, item_ids TEXT NOT NULL DEFAULT '[]', bid TEXT);"
                             "INSERT INTO batches(created_at, bid) VALUES(1, 'old');")
            db.close()
            with Store(p) as s:
                self.assertFalse(s.is_test_batch("old"))


if __name__ == "__main__":
    unittest.main()
