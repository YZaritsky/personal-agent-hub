"""Hiding unused Hermes tools from the connector (mac_hub/hide_tools.py): the FastMCP middleware bridge_tools.register
installs, and the `python3 -m mac_hub.hide_tools` CLI that edits ~/.mac-hub/config.json.

The middleware tests run twice: against a small stand-in fastmcp (always), and against the real fastmcp when the
Python running the suite has it (e.g. a scratch venv with fastmcp 4.1.x or 2.12.x)."""
import asyncio
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from unittest import mock

from mac_hub import bridge_tools, hide_tools
from mac_hub import registry


def setUpModule():   # these tests pin the core's seven tools: no track module may add to them
    os.environ[registry.ONLY_ENV] = ""


def tearDownModule():
    os.environ.pop(registry.ONLY_ENV, None)


HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HUB_NAMES = ["hub_get_batch", "hub_ack_batch", "hub_read", "hub_search", "hub_list_chats", "hub_free_busy",
             "hub_health"]

try:
    import fastmcp as _real_fastmcp   # noqa: F401
    HAVE_FASTMCP = True
except Exception:
    HAVE_FASTMCP = False


# ---- a stand-in fastmcp: the parts the middleware uses, dispatched the way FastMCP does ----------------------------

def stub_fastmcp_modules():
    class NotFoundError(Exception):
        pass

    class ToolError(Exception):
        pass

    class Middleware:
        async def on_list_tools(self, context, call_next):
            return await call_next(context)

        async def on_call_tool(self, context, call_next):
            return await call_next(context)

    root = types.ModuleType("fastmcp")
    server = types.ModuleType("fastmcp.server")
    middleware = types.ModuleType("fastmcp.server.middleware")
    exceptions = types.ModuleType("fastmcp.exceptions")
    middleware.Middleware = Middleware
    exceptions.NotFoundError = NotFoundError
    exceptions.ToolError = ToolError
    root.server, root.exceptions, server.middleware = server, exceptions, middleware
    return {"fastmcp": root, "fastmcp.server": server, "fastmcp.server.middleware": middleware,
            "fastmcp.exceptions": exceptions}


class StubMCP:
    """tool() + add_middleware(); list_names() / call() run the middleware chain like FastMCP (first added = outer)."""

    def __init__(self, modules):
        self.modules = modules
        self.tools = {}
        self.middleware = []

    def tool(self, name=None, description=None, annotations=None):
        def deco(fn):
            self.tools[name or fn.__name__] = fn
            return fn
        return deco

    def add_middleware(self, mw):
        self.middleware.append(mw)

    async def _chain(self, hook, context, handler):
        chain = handler
        for mw in reversed(self.middleware):
            chain = (lambda mw, nxt: (lambda ctx: getattr(mw, hook)(ctx, nxt)))(mw, chain)
        return await chain(context)

    def list_names(self):
        async def handler(ctx):
            return [types.SimpleNamespace(name=n) for n in self.tools]
        ctx = types.SimpleNamespace(method="tools/list", message=types.SimpleNamespace(method="tools/list"))
        return sorted(t.name for t in asyncio.run(self._chain("on_list_tools", ctx, handler)))

    def call(self, name):
        """(is_error, text) as the client would see it."""
        async def handler(ctx):
            fn = self.tools.get(ctx.message.name)
            if fn is None:
                raise self.modules["fastmcp.exceptions"].NotFoundError("Unknown tool: %r" % ctx.message.name)
            r = fn()
            return await r if asyncio.iscoroutine(r) else r
        ctx = types.SimpleNamespace(method="tools/call", message=types.SimpleNamespace(name=name, arguments={}))
        try:
            return False, str(asyncio.run(self._chain("on_call_tool", ctx, handler)))
        except Exception as e:
            return True, str(e)


# ---- the scenarios, for both servers ---------------------------------------------------------------------------------

class HideScenarios:
    """A server where the hub add-on is registered first and the other tools (a, b, hub_x) only after it, as in the
    real build(). Subclasses provide new_server(), add_later(server), list_names(server), call(server, name)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "config.json")
        hide_tools._reset_log_state()
        self.addCleanup(hide_tools._reset_log_state)
        self.err = io.StringIO()
        with redirect_stderr(self.err):
            self.server = self.new_server()
            names = bridge_tools.register(self.server, store_path=os.path.join(self.tmp.name, "s.sqlite"),
                                          config_path=self.cfg)
        self.assertEqual(names, HUB_NAMES)
        self.assertIn("Hermes tool filter on", self.err.getvalue())
        self.add_later(self.server)      # registered after the add-on, like every other Hermes tool

    def write_cfg(self, obj=None, raw=None):
        with open(self.cfg, "w") as f:
            f.write(raw if raw is not None else json.dumps(obj))

    def everything(self, *extra):
        return sorted(HUB_NAMES + list(extra))

    def test_hidden_tool_is_not_listed(self):
        self.write_cfg({"hidden_hermes_tools": ["a"], "batch_minutes": 15})
        self.assertEqual(self.list_names(self.server), self.everything("b", "hub_x"))

    def test_calling_a_hidden_tool_is_an_unknown_tool_error_with_no_data(self):
        self.write_cfg({"hidden_hermes_tools": ["a"]})
        is_error, text = self.call(self.server, "a")
        self.assertTrue(is_error)
        self.assertIn("Unknown tool", text)
        self.assertNotIn("secret-a", text)
        self.assertEqual(self.call(self.server, "b"), (False, "result-b"))

    def test_missing_config_hides_nothing(self):
        self.assertFalse(os.path.exists(self.cfg))
        self.assertEqual(self.list_names(self.server), self.everything("a", "b", "hub_x"))
        self.assertEqual(self.call(self.server, "a"), (False, "secret-a"))

    def test_config_without_the_key_hides_nothing(self):
        self.write_cfg({"batch_minutes": 15})
        self.assertEqual(self.list_names(self.server), self.everything("a", "b", "hub_x"))

    def test_malformed_config_hides_nothing_never_raises_and_logs_one_line(self):
        for raw in ("{not json", json.dumps(["a"]), json.dumps({"hidden_hermes_tools": "a"}),
                    json.dumps({"hidden_hermes_tools": ["a", 3]})):
            hide_tools._reset_log_state()
            self.write_cfg(raw=raw)
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(self.list_names(self.server), self.everything("a", "b", "hub_x"), raw)
                self.assertEqual(self.call(self.server, "a"), (False, "secret-a"), raw)
                self.list_names(self.server)
            lines = err.getvalue().strip().splitlines()
            self.assertEqual(len(lines), 1, (raw, lines))
            self.assertIn("nothing hidden", lines[0])

    def test_broken_stderr_and_malformed_config_still_lets_calls_through(self):
        class BrokenStderr:
            def write(self, *a):
                raise ValueError("I/O operation on closed file.")

            def flush(self):
                raise ValueError("I/O operation on closed file.")

        self.write_cfg(raw="{not json")
        with mock.patch.object(sys, "stderr", BrokenStderr()):
            self.assertEqual(self.call(self.server, "b"), (False, "result-b"))
            self.assertEqual(self.call(self.server, "a"), (False, "secret-a"))
            self.assertEqual(self.list_names(self.server), self.everything("a", "b", "hub_x"))
            self.write_cfg({"hidden_hermes_tools": ["a"]})          # fixed: hiding works again
            self.assertTrue(self.call(self.server, "a")[0])
            self.assertEqual(self.call(self.server, "b"), (False, "result-b"))

    def test_hub_tools_are_never_hidden(self):
        self.write_cfg({"hidden_hermes_tools": ["hub_x", "hub_health", "hub_get_batch", "a"]})
        self.assertEqual(self.list_names(self.server), self.everything("b", "hub_x"))
        self.assertEqual(self.call(self.server, "hub_x"), (False, "result-hub_x"))

    def test_the_list_is_read_live_on_every_call(self):
        self.write_cfg({"hidden_hermes_tools": ["a"]})
        self.assertNotIn("a", self.list_names(self.server))
        self.write_cfg({"hidden_hermes_tools": ["b"]})
        self.assertEqual(self.list_names(self.server), self.everything("a", "hub_x"))
        self.assertEqual(self.call(self.server, "a"), (False, "secret-a"))
        self.assertTrue(self.call(self.server, "b")[0])
        os.remove(self.cfg)
        self.assertEqual(self.list_names(self.server), self.everything("a", "b", "hub_x"))


def _later_tools():
    def a() -> str:
        return "secret-a"

    def b() -> str:
        return "result-b"

    def hub_x() -> str:
        return "result-hub_x"
    return [a, b, hub_x]


class StubFastMCPTest(HideScenarios, unittest.TestCase):
    def setUp(self):
        self.modules = stub_fastmcp_modules()
        patcher = mock.patch.dict(sys.modules, self.modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def new_server(self):
        return StubMCP(self.modules)

    def add_later(self, server):
        for fn in _later_tools():
            server.tool(name=fn.__name__)(fn)

    def list_names(self, server):
        return server.list_names()

    def call(self, server, name):
        return server.call(name)


@unittest.skipUnless(HAVE_FASTMCP, "fastmcp is not installed for this Python")
class RealFastMCPTest(HideScenarios, unittest.TestCase):
    def new_server(self):
        from fastmcp import FastMCP
        return FastMCP("Hermes")

    def add_later(self, server):
        for fn in _later_tools():
            server.tool(name=fn.__name__)(fn)

    def _client(self, server, op):
        from fastmcp import Client

        async def run():
            async with Client(server) as c:
                return await op(c)
        return asyncio.run(run())

    def list_names(self, server):
        async def op(c):
            return sorted(t.name for t in await c.list_tools())
        return self._client(server, op)

    def call(self, server, name):
        async def op(c):
            r = await c.call_tool(name, {}, raise_on_error=False)
            is_error = getattr(r, "is_error", None)
            if is_error is None:
                is_error = r.isError
            return bool(is_error), " ".join(getattr(x, "text", "") for x in r.content)
        return self._client(server, op)


# ---- install failure, hidden_names -----------------------------------------------------------------------------------

class InstallTest(unittest.TestCase):
    def test_a_server_without_middleware_support_still_gets_the_seven_tools(self):
        class OldMCP:
            def __init__(self):
                self.tools = []

            def tool(self, name=None, description=None, annotations=None):
                return lambda fn: self.tools.append(name) or fn

        mcp, err = OldMCP(), io.StringIO()
        with tempfile.TemporaryDirectory() as d, redirect_stderr(err):
            names = bridge_tools.register(mcp, store_path=os.path.join(d, "s"), config_path=os.path.join(d, "c"))
        self.assertEqual(names, HUB_NAMES)
        self.assertEqual(mcp.tools, HUB_NAMES)
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("Hermes tool filter off", lines[0])

    def test_fastmcp_not_importable_still_gets_the_seven_tools(self):
        mcp, err = StubMCP({}), io.StringIO()
        with tempfile.TemporaryDirectory() as d, redirect_stderr(err), \
                mock.patch.dict(sys.modules, {"fastmcp": None, "fastmcp.server": None,
                                              "fastmcp.server.middleware": None}):
            names = bridge_tools.register(mcp, store_path=os.path.join(d, "s"), config_path=os.path.join(d, "c"))
        self.assertEqual(names, HUB_NAMES)
        self.assertEqual(mcp.middleware, [])
        self.assertIn("Hermes tool filter off", err.getvalue())


class HiddenNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "config.json")
        hide_tools._reset_log_state()
        self.addCleanup(hide_tools._reset_log_state)

    def test_reads_the_list_and_drops_hub_names(self):
        with open(self.cfg, "w") as f:
            json.dump({"hidden_hermes_tools": ["ask_hermes", "hub_read", "hermes_chat"]}, f)
        self.assertEqual(hide_tools.hidden_names(self.cfg), frozenset({"ask_hermes", "hermes_chat"}))

    def test_null_means_none(self):
        with open(self.cfg, "w") as f:
            json.dump({"hidden_hermes_tools": None}, f)
        self.assertEqual(hide_tools.hidden_names(self.cfg), frozenset())

    def test_unreadable_config_hides_nothing(self):
        os.mkdir(self.cfg)   # a directory where the file should be
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(hide_tools.hidden_names(self.cfg), frozenset())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_logging_never_raises(self):
        with open(self.cfg, "w") as f:
            f.write("{bad")
        broken = mock.Mock(write=mock.Mock(side_effect=OSError("closed")), flush=mock.Mock(side_effect=OSError("x")))
        with mock.patch.object(sys, "stderr", broken):
            self.assertEqual(hide_tools.hidden_names(self.cfg), frozenset())
        broken.write.assert_called()

    def test_a_fixed_config_logs_again_on_the_next_problem(self):
        err = io.StringIO()
        with redirect_stderr(err):
            with open(self.cfg, "w") as f:
                f.write("{bad")
            hide_tools.hidden_names(self.cfg)
            hide_tools.hidden_names(self.cfg)
            with open(self.cfg, "w") as f:
                json.dump({"hidden_hermes_tools": ["a"]}, f)
            self.assertEqual(hide_tools.hidden_names(self.cfg), frozenset({"a"}))
            with open(self.cfg, "w") as f:
                f.write("{bad")
            hide_tools.hidden_names(self.cfg)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 2)


# ---- the CLI ---------------------------------------------------------------------------------------------------------

class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        os.mkdir(self.home)
        self.cfg = os.path.join(self.home, ".mac-hub", "config.json")

    def cli(self, *args):
        env = dict(os.environ, HOME=self.home)
        return subprocess.run([sys.executable, "-E", "-B", "-m", "mac_hub.hide_tools", *args], cwd=HUB_DIR, env=env,
                              capture_output=True, text=True, timeout=60)

    def read(self):
        with open(self.cfg) as f:
            return json.load(f)

    def mode(self):
        return stat.S_IMODE(os.stat(self.cfg).st_mode)

    def seed(self, obj, mode):
        os.makedirs(os.path.dirname(self.cfg), exist_ok=True)
        with open(self.cfg, "w") as f:
            json.dump(obj, f)
        os.chmod(self.cfg, mode)

    def test_set_then_show_round_trip_keeps_mode_and_other_keys(self):
        self.seed({"batch_minutes": 10, "calendars": {}}, 0o640)
        ino = os.stat(self.cfg).st_ino
        r = self.cli("--set", "ask_hermes, hermes_chat,ask_hermes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read(), {"batch_minutes": 10, "calendars": {}, "hidden_hermes_tools":
                                       ["ask_hermes", "hermes_chat"]})
        self.assertEqual(self.mode(), 0o640)
        self.assertNotEqual(os.stat(self.cfg).st_ino, ino)            # replaced by rename, not rewritten in place
        self.assertEqual(os.listdir(os.path.dirname(self.cfg)), ["config.json"])   # no temp file left
        r = self.cli("--show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[0]), ["ask_hermes", "hermes_chat"])

    def test_set_creates_a_missing_config_0600(self):
        r = self.cli("--set", "hermes_brief")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read(), {"hidden_hermes_tools": ["hermes_brief"]})
        self.assertEqual(self.mode(), 0o600)

    def test_set_empty_unhides_everything(self):
        self.seed({"hidden_hermes_tools": ["a"]}, 0o600)
        r = self.cli("--set", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read(), {"hidden_hermes_tools": []})
        self.assertEqual(json.loads(self.cli("--show").stdout.strip().splitlines()[0]), [])

    def test_show_without_a_config_is_an_empty_list(self):
        r = self.cli("--show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[0]), [])

    def test_hub_names_and_bad_names_are_refused_and_change_nothing(self):
        self.seed({"hidden_hermes_tools": ["a"]}, 0o600)
        for value in ("a,hub_read", "a,b c", "a;rm"):
            r = self.cli("--set", value)
            self.assertNotEqual(r.returncode, 0, value)
            self.assertEqual(self.read(), {"hidden_hermes_tools": ["a"]}, value)

    def test_a_malformed_config_is_never_overwritten(self):
        os.makedirs(os.path.dirname(self.cfg))
        with open(self.cfg, "w") as f:
            f.write("{oops")
        r = self.cli("--set", "a")
        self.assertNotEqual(r.returncode, 0)
        with open(self.cfg) as f:
            self.assertEqual(f.read(), "{oops")
        self.assertNotEqual(self.cli("--show").returncode, 0)

    def test_a_symlinked_config_stays_a_symlink(self):
        real = os.path.join(self.tmp.name, "real-config.json")
        with open(real, "w") as f:
            json.dump({"port": 1}, f)
        os.chmod(real, 0o600)
        os.makedirs(os.path.dirname(self.cfg))
        os.symlink(real, self.cfg)
        self.assertEqual(self.cli("--set", "a").returncode, 0)
        self.assertTrue(os.path.islink(self.cfg))
        with open(real) as f:
            self.assertEqual(json.load(f), {"port": 1, "hidden_hermes_tools": ["a"]})

    def test_needs_exactly_one_of_set_or_show(self):
        self.assertNotEqual(self.cli().returncode, 0)
        self.assertNotEqual(self.cli("--show", "--set", "a").returncode, 0)


if __name__ == "__main__":
    unittest.main()
