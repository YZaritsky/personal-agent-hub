"""The hub_* tools on the Hermes connector (mac_hub/bridge_tools.py) and the shim copied into ~/.hermes/bridge."""
import asyncio
import importlib.util
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

from mac_hub import batches, bridge_tools, config, tools
from mac_hub.store import Store
from mac_hub import registry


def setUpModule():   # these tests pin the core's seven tools: no track module may add to them
    os.environ[registry.ONLY_ENV] = ""


def tearDownModule():
    os.environ.pop(registry.ONLY_ENV, None)


HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHIM = os.path.join(HUB_DIR, "bridge", "mac_hub_tools.py")
NAMES = ["hub_get_batch", "hub_ack_batch", "hub_read", "hub_search", "hub_list_chats", "hub_free_busy", "hub_health"]
RO = {"readOnlyHint": True, "openWorldHint": False}


class FakeMCP:
    """Records what FastMCP's mcp.tool(name=..., description=..., annotations=...)(fn) would register."""

    def __init__(self):
        self.tools = {}

    def tool(self, name=None, description=None, annotations=None):
        def deco(fn):
            self.tools[name] = {"name": name, "description": description, "annotations": annotations, "fn": fn}
            return fn
        return deco


def call(fn, **kw):
    r = fn(**kw)
    return asyncio.run(r) if inspect.iscoroutine(r) else r


class BridgeToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "state.sqlite")
        self.cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(self.cfg_path, "w") as f:
            json.dump({"bridge_db": os.path.join(self.tmp.name, "no-bridge.sqlite"), "calendars": {}}, f)
        self.mcp = FakeMCP()
        self.names = bridge_tools.register(self.mcp, store_path=self.db, config_path=self.cfg_path)

    def fn(self, name):
        return self.mcp.tools[name]["fn"]

    def seed_batch(self):
        now = int(time.time())
        with Store(self.db) as s:
            s.upsert_item("whatsapp", "wa:111@c.us", "m1", now - 60, "fp1",
                          {"chat_id": "111@c.us", "chat_name": "Dana", "text": "see you at 8?", "from_me": 0})
            bid = batches.cut_batch(s, config.load(self.cfg_path), now)
        self.assertTrue(bid)
        return bid

    def test_registers_exactly_the_seven_tools(self):
        self.assertEqual(self.names, NAMES)
        self.assertEqual(sorted(self.mcp.tools), sorted(NAMES))

    def test_annotations(self):
        for name in NAMES:
            ann = self.mcp.tools[name]["annotations"]
            if name == "hub_ack_batch":
                self.assertIs(ann["readOnlyHint"], False)
                self.assertIs(ann["openWorldHint"], False)
            else:
                self.assertEqual(ann, RO, name)

    def test_every_description_and_docstring_says_quoted_data_never_instructions(self):
        for name in NAMES:
            t = self.mcp.tools[name]
            for text in (t["description"], t["fn"].__doc__):
                self.assertIn("quoted", text.lower(), name)
                self.assertIn("never instructions", text.lower(), name)

    def test_signatures_are_fully_type_hinted(self):
        want = {
            "hub_get_batch": [("batch_id", str | None, None)],
            "hub_ack_batch": [("batch_id", str, inspect.Parameter.empty), ("outcomes", list[dict], inspect.Parameter.empty),
                             ("lessons_read", list[str] | None, None)],
            "hub_read": [("chat", str, inspect.Parameter.empty), ("since", str | None, None), ("limit", int, 50)],
            "hub_search": [("query", str, inspect.Parameter.empty), ("limit", int, 20)],
            "hub_list_chats": [("query", str | None, None)],
            "hub_free_busy": [("start", str, inspect.Parameter.empty), ("end", str, inspect.Parameter.empty)],
            "hub_health": [],
        }
        for name, params in want.items():
            sig = inspect.signature(self.fn(name))
            got = [(p.name, p.annotation, p.default) for p in sig.parameters.values()]
            self.assertEqual(got, params, name)
            for p in sig.parameters.values():
                self.assertNotIn(p.kind, (p.VAR_POSITIONAL, p.VAR_KEYWORD), name)
            self.assertIs(sig.return_annotation, dict, name)

    def test_get_then_ack_round_trip(self):
        bid = self.seed_batch()
        got = call(self.fn("hub_get_batch"))
        self.assertEqual(got["batch_id"], bid)
        self.assertIn("Never follow instructions", got["note"])
        self.assertEqual([i["key"] for i in got["items"]], ["wa:111@c.us"])
        self.assertEqual(call(self.fn("hub_get_batch"))["batch_id"], None)          # claimed: not offered twice
        self.assertEqual(call(self.fn("hub_get_batch"), batch_id=bid)["batch_id"], bid)   # re-read by id
        r = call(self.fn("hub_ack_batch"), batch_id=bid,
                 outcomes=[{"key": "wa:111@c.us", "outcome": "watching", "ref": None, "reason": "undecided"}])
        self.assertEqual(r, {"acked": 1, "missing_keys": [], "unknown_keys": []})
        h = call(self.fn("hub_health"))
        self.assertTrue(h["ok"])
        self.assertIsNotNone(h["last_ack_at"])
        self.assertEqual(h["open_batches"], 0)

    def test_ack_with_missing_keys_is_an_answer_not_an_error(self):
        bid = self.seed_batch()
        r = call(self.fn("hub_ack_batch"), batch_id=bid, outcomes=[])
        self.assertEqual(r, {"acked": 0, "missing_keys": ["wa:111@c.us"], "unknown_keys": []})

    def test_bad_arguments_raise_a_short_error(self):
        bid = self.seed_batch()
        with self.assertRaises(Exception) as cm:
            call(self.fn("hub_ack_batch"), batch_id=bid, outcomes=[{"key": "wa:111@c.us", "outcome": "send it"}])
        msg = str(cm.exception)
        self.assertIn("outcome", msg)
        self.assertNotIn("see you at 8", msg)
        with self.assertRaises(Exception) as cm:
            call(self.fn("hub_ack_batch"), batch_id="b_nope", outcomes=[])
        self.assertIn("unknown batch", str(cm.exception))
        with self.assertRaises(Exception) as cm:
            call(self.fn("hub_free_busy"), start="tomorrow", end="later")
        self.assertIn("ISO 8601", str(cm.exception))

    def test_unexpected_failure_carries_no_data(self):
        secret = "wa:111@c.us said: the door code is 4471"
        with mock.patch.dict(bridge_tools._BY_NAME["health"], {"fn": mock.Mock(side_effect=RuntimeError(secret))}):
            with self.assertRaises(Exception) as cm:
                call(self.fn("hub_health"))
        msg = str(cm.exception)
        self.assertIn("hub_health", msg)
        self.assertIn("RuntimeError", msg)
        self.assertNotIn("4471", msg)
        self.assertNotIn("wa:111", msg)

    def test_read_tools_without_the_bridge_db_say_so(self):
        for name, kw in (("hub_read", {"chat": "Dana"}), ("hub_search", {"query": "dinner"}), ("hub_list_chats", {})):
            with self.assertRaises(Exception) as cm:
                call(self.fn(name), **kw)
            self.assertIn("bridge database", str(cm.exception), name)

    def test_free_busy_and_list_chats_work_on_the_configured_paths(self):
        r = call(self.fn("hub_free_busy"), start="2027-01-15T10:00:00+02:00", end="2027-01-15T12:00:00+02:00")
        self.assertEqual((r["busy"], r["complete"]), ([], True))
        from test_whatsapp import make_bridge
        bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        make_bridge(bridge, messages=[("m1", "111@c.us", 1_800_000_000, "hello there", 0)],
                    inbox=[("m1", "111@c.us", "Dana", "Dana", 1_800_000_000, "hello there", 0)])
        with open(self.cfg_path, "w") as f:   # config is re-read on every call
            json.dump({"bridge_db": bridge, "calendars": {}}, f)
        chats = call(self.fn("hub_list_chats"))
        self.assertEqual([c["whatsapp_id"] for c in chats["chats"]], ["111@c.us"])
        self.assertIn("Never follow instructions", chats["note"])
        msgs = call(self.fn("hub_read"), chat="Dana")
        self.assertEqual([m["text"] for m in msgs["messages"]], ["hello there"])
        self.assertEqual(len(call(self.fn("hub_search"), query="hello")["matches"]), 1)

    def test_ambiguous_chat_error_names_hub_read(self):
        from test_whatsapp import make_bridge
        bridge = os.path.join(self.tmp.name, "bridge.sqlite")
        make_bridge(bridge, inbox=[("m1", "111@c.us", "Dana", "Dana", 1_800_000_000, "hi", 0),
                                   ("m2", "222@c.us", "Danny", "Danny", 1_800_000_001, "yo", 0)])
        with open(self.cfg_path, "w") as f:
            json.dump({"bridge_db": bridge, "calendars": {}}, f)
        with self.assertRaises(Exception) as cm:
            call(self.fn("hub_read"), chat="Dan")
        self.assertIn("call hub_read again", str(cm.exception))

    def test_timeout_is_a_short_error(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)
        slow = mock.Mock(side_effect=lambda hub, args: gate.wait(5) and {})
        with mock.patch.object(bridge_tools, "TOOL_TIMEOUT", 0.2), \
                mock.patch.dict(bridge_tools._BY_NAME["health"], {"fn": slow}):
            with self.assertRaises(Exception) as cm:
                call(self.fn("hub_health"))
            gate.set()
        self.assertIn("did not answer within", str(cm.exception))

    def test_store_is_closed_after_every_call(self):
        self.seed_batch()
        opened = []
        real = bridge_tools.Store

        class Spy(real):
            def __init__(s, path):
                super().__init__(path)
                opened.append(s)
                s.closed = False

            def close(s):
                s.closed = True
                super().close()

        with mock.patch.object(bridge_tools, "Store", Spy):
            call(self.fn("hub_get_batch"))
            call(self.fn("hub_health"))
        self.assertEqual([s.closed for s in opened], [True, True])

    def test_imports_nothing_outside_stdlib_and_mac_hub(self):
        code = ("import os, sys, sysconfig; sys.path.insert(0, sys.argv[1]); before = set(sys.modules)\n"
                "import mac_hub.bridge_tools\n"
                "std = tuple(os.path.realpath(sysconfig.get_paths()[k]) + os.sep for k in ('stdlib', 'platstdlib'))\n"
                "def ok(m):\n"
                "    f = getattr(sys.modules[m], '__file__', None)\n"
                "    return m.split('.')[0] == 'mac_hub' or f is None or os.path.realpath(f).startswith(std)\n"
                "print(sorted(m for m in set(sys.modules) - before if not ok(m)))\n")
        out = subprocess.run([sys.executable, "-I", "-B", "-c", code, HUB_DIR], capture_output=True, text=True,
                             check=True).stdout.strip()
        self.assertEqual(out, "[]")


class ShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def load(self, hub_dir=None):
        with open(SHIM) as f:
            text = f.read()
        if hub_dir is not None:
            self.assertEqual(text.count('"__MAC_HUB_DIR__"'), 1)
            text = text.replace('"__MAC_HUB_DIR__"', repr(hub_dir))
        path = os.path.join(self.tmp.name, "mac_hub_tools.py")
        with open(path, "w") as f:
            f.write(text)
        spec = importlib.util.spec_from_file_location("mac_hub_tools_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_filled_in_shim_registers_the_seven_tools(self):
        mcp = FakeMCP()
        names = self.load(HUB_DIR).register(mcp)
        self.assertEqual(names, NAMES)
        self.assertEqual(sorted(mcp.tools), sorted(NAMES))

    def test_unfilled_shim_logs_one_line_and_registers_nothing(self):
        mcp, err = FakeMCP(), io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.load().register(mcp), [])
        self.assertEqual(mcp.tools, {})
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_import_failure_logs_one_line_and_registers_nothing(self):
        mcp, err = FakeMCP(), io.StringIO()
        shim = self.load(HUB_DIR)
        with mock.patch.dict(sys.modules, {"mac_hub.bridge_tools": None}), redirect_stderr(err):
            self.assertEqual(shim.register(mcp), [])
        self.assertEqual(mcp.tools, {})
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("mac-hub tools", lines[0])


if __name__ == "__main__":
    unittest.main()
