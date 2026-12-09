"""bridge_patch.sh against a temp HOME: a fake ~/.hermes/bridge/server.py, a fake .venv/bin/python (a symlink to this
Python) and stub launchctl / curl on PATH. Nothing real is touched."""
import glob
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from mac_hub import registry


def setUpModule():   # these tests pin the core's seven tools: no track module may add to them
    os.environ[registry.ONLY_ENV] = ""


def tearDownModule():
    os.environ.pop(registry.ONLY_ENV, None)


HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(HUB_DIR, "bridge_patch.sh")
ANCHOR = "    mcp = FastMCP('Hermes', auth=auth, middleware=[ToolsListAudit()], instructions=G.INSTRUCTIONS)\n"
# Mirrors the real server.py's shape (probe 09.11 22:33): the anchor inside build(), then the /healthz route, then
# an existing add-on loaded the same way (apollo_store).
SERVER = ("import os\n"
          "import types\n"
          "from fastmcp import FastMCP\n"
          "from starlette.responses import PlainTextResponse\n"
          "\n"
          "RO = {'readOnlyHint': True, 'openWorldHint': False}\n"
          "G = types.SimpleNamespace(INSTRUCTIONS='x')\n"
          "\n"
          "\n"
          "class ToolsListAudit:\n"
          "    pass\n"
          "\n"
          "\n"
          "def build(local_test):\n"
          "    auth = None\n"
          + ANCHOR +
          "\n"
          "    @mcp.custom_route('/healthz', methods=['GET'])\n"
          "    async def healthz(request):\n"
          "        return PlainTextResponse('ok')\n"
          "\n"
          "    import apollo_store as _AS\n"
          "    _AS.install(mcp)\n"
          "\n"
          "    @mcp.tool(annotations=RO)\n"
          "    def ping() -> str:\n"
          "        return 'pong'\n"
          "    return mcp\n")
LINES = ["    try: import mac_hub_tools; mac_hub_tools.register(mcp)  # mac-hub tools\n",
         "    except Exception as _e: print(\"mac-hub tools not loaded:\", _e, file=__import__(\"sys\").stderr)"
         "  # mac-hub tools\n"]
# A stand-in for the fastmcp package, so the patched fake server.py can really be run.
FAKE_FASTMCP = ("class FastMCP:\n"
                "    def __init__(self, *a, **k):\n"
                "        self.names = []\n"
                "    def tool(self, name=None, description=None, annotations=None):\n"
                "        def deco(fn):\n"
                "            self.names.append(name or fn.__name__)\n"
                "            return fn\n"
                "        return deco\n"
                "    def custom_route(self, path, methods=None):\n"
                "        return lambda fn: fn\n")


class BridgePatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.bridge = os.path.join(self.home, ".hermes", "bridge")
        os.makedirs(os.path.join(self.bridge, ".venv", "bin"))
        os.symlink(os.path.realpath(sys.executable), os.path.join(self.bridge, ".venv", "bin", "python"))
        self.server = os.path.join(self.bridge, "server.py")
        self.write_server(SERVER)
        with open(os.path.join(self.bridge, "config.json"), "w") as f:
            f.write('{"github_id": 1}\n')
        with open(os.path.join(self.bridge, "apollo_store.py"), "w") as f:
            f.write("def install(mcp):\n    mcp.tool(name='apollo_store')(lambda: None)\n")
        self.stubs = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.stubs)
        self.log = os.path.join(self.tmp.name, "launchctl.log")
        self.stub("launchctl", 'printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                               'n=$(grep -c kickstart "$STUB_LOG")\n'
                               'if [[ "$n" -le "${KICKSTART_FAILS:-0}" ]]; then exit 113; fi\n')
        self.curl_file = os.path.join(self.tmp.name, "curl_code")
        # CURL state: 401 = up (GET /healthz -> ok, POST /mcp -> 401); healthz-only = /healthz ok but /mcp 500;
        # anything else = down (no body, that code).
        self.stub("curl", 'state="${CURL_CODE:-401}"; if [[ -f "$CURL_FILE" ]]; then state="$(cat "$CURL_FILE")"; fi\n'
                          'if [[ "$*" == *"/healthz"* ]]; then\n'
                          '  if [[ "$state" == 401 || "$state" == healthz-only ]]; then printf ok; fi\n'
                          'elif [[ "$state" == healthz-only ]]; then printf 500; else printf "%s" "$state"; fi\n')

    def stub(self, name, body):
        path = os.path.join(self.stubs, name)
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def write_server(self, text):
        with open(self.server, "wb") as f:
            f.write(text.encode())

    def read(self, path=None):
        with open(path or self.server, "rb") as f:
            return f.read().decode()

    def env(self, curl="401", wait="3", **extra):
        return dict(os.environ, HOME=self.home, PATH=self.stubs + os.pathsep + os.environ["PATH"],
                    STUB_LOG=self.log, CURL_CODE=curl, CURL_FILE=self.curl_file, BRIDGE_PATCH_WAIT=wait, **extra)

    def run_patch(self, *args, curl="401", wait="3", **extra):
        return subprocess.run(["bash", SCRIPT, *args], env=self.env(curl, wait, **extra), capture_output=True,
                              text=True, timeout=120)

    def run_server(self, with_bridge_dir):
        """Run the (patched) fake server.py's build() with a stand-in fastmcp; returns (build ok, tools, stderr)."""
        stub_dir = os.path.join(self.tmp.name, "pkgs")
        os.makedirs(os.path.join(stub_dir, "starlette"), exist_ok=True)
        with open(os.path.join(stub_dir, "fastmcp.py"), "w") as f:
            f.write(FAKE_FASTMCP)
        for name, text in (("__init__.py", ""), ("responses.py", "class PlainTextResponse(str):\n    pass\n")):
            with open(os.path.join(stub_dir, "starlette", name), "w") as f:
                f.write(text)
        path = [stub_dir] + ([self.bridge] if with_bridge_dir else [])
        code = ("import runpy, sys; sys.path[:0] = sys.argv[2:]; m = runpy.run_path(sys.argv[1]);"
                " mcp = m['build'](False); print(sorted(mcp.names))")
        r = subprocess.run([sys.executable, "-I", "-B", "-c", code, self.server, *path], capture_output=True,
                           text=True, cwd=self.tmp.name)
        return r.returncode == 0, r.stdout.strip(), r.stderr

    def restarts(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [l for l in f.read().splitlines() if l.startswith("kickstart")]

    def backups(self):
        return glob.glob(self.server + ".bak-machub-*")

    def shim(self):
        return os.path.join(self.bridge, "mac_hub_tools.py")

    def test_apply_inserts_two_lines_after_the_anchor_once(self):
        r = self.run_patch()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(), SERVER.replace(ANCHOR, ANCHOR + "".join(LINES)))
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.read(self.backups()[0]), SERVER)
        self.assertIn(repr(HUB_DIR), self.read(self.shim()))
        self.assertEqual(self.restarts(), ["kickstart -k gui/%d/com.owner.hermes-bridge" % os.getuid()])
        r = self.run_patch("--apply")                                   # idempotent
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read().count("# mac-hub tools"), 2)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.read(os.path.join(self.bridge, "config.json")), '{"github_id": 1}\n')
        self.assertEqual(sorted(os.listdir(self.bridge)),
                         sorted([".venv", "apollo_store.py", "config.json", "mac_hub_tools.py", "server.py",
                                 os.path.basename(self.backups()[0])]))

    def test_patched_server_runs_and_registers_the_seven_tools(self):
        self.assertEqual(self.run_patch().returncode, 0)
        ok, tools, err = self.run_server(with_bridge_dir=True)
        self.assertTrue(ok, err)
        self.assertEqual(tools, str(sorted(["ping", "apollo_store", "hub_get_batch", "hub_ack_batch", "hub_read", "hub_search",
                                            "hub_list_chats", "hub_free_busy", "hub_health"])))
        self.assertIn("mac-hub tools: registered 7 tools", err)

    def test_guarded_import_keeps_the_server_up_when_the_shim_is_missing(self):
        self.assertEqual(self.run_patch().returncode, 0)
        self.assertEqual(subprocess.run([sys.executable, "-I", "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())",
                                         self.server]).returncode, 0)
        os.remove(self.shim())
        ok, tools, err = self.run_server(with_bridge_dir=True)
        self.assertTrue(ok, err)
        self.assertEqual(tools, "['apollo_store', 'ping']")                # build() still returns, other tools there
        self.assertIn("mac-hub tools not loaded:", err)

    def test_server_py_is_replaced_atomically_keeping_its_mode(self):
        os.chmod(self.server, 0o640)
        ino = os.stat(self.server).st_ino
        self.assertEqual(self.run_patch().returncode, 0)
        st = os.stat(self.server)
        self.assertNotEqual(st.st_ino, ino)                               # a new file renamed into place
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual([n for n in os.listdir(self.bridge) if "tmp" in n], [])
        ino = st.st_ino
        self.assertEqual(self.run_patch("--revert").returncode, 0)
        self.assertNotEqual(os.stat(self.server).st_ino, ino)
        self.assertEqual(self.read(), SERVER)

    def test_symlinked_server_py_stays_a_symlink(self):
        real = os.path.join(self.tmp.name, "real_server.py")
        os.rename(self.server, real)
        os.symlink(real, self.server)
        self.assertEqual(self.run_patch().returncode, 0)
        self.assertTrue(os.path.islink(self.server))
        self.assertIn("# mac-hub tools", self.read(real))
        self.assertEqual(self.run_patch("--revert").returncode, 0)
        self.assertTrue(os.path.islink(self.server))
        self.assertEqual(self.read(real), SERVER)

    def test_kickstart_failure_restores_server_py_and_restarts(self):
        r = self.run_patch(KICKSTART_FAILS="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.read(), SERVER)
        self.assertFalse(os.path.exists(self.shim()))
        self.assertEqual(len(self.restarts()), 2)                         # the failed one + the rollback restart

    def test_ctrl_c_during_the_wait_restores_server_py_and_restarts(self):
        self.interrupt_during_wait(lambda p: os.killpg(p.pid, signal.SIGINT))   # what Ctrl-C sends

    def test_sigterm_during_the_wait_restores_server_py_and_restarts(self):
        self.interrupt_during_wait(lambda p: os.kill(p.pid, signal.SIGTERM))

    def interrupt_during_wait(self, send):
        with open(self.curl_file, "w") as f:
            f.write("000")
        p = subprocess.Popen(["bash", SCRIPT], env=self.env(wait="30"), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            deadline = time.time() + 60
            while not self.restarts() and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(self.restarts()), 1)
            self.assertIn("# mac-hub tools", self.read())
            time.sleep(1.5)                                                # inside wait_401
            send(p)
            with open(self.curl_file, "w") as f:                           # the old server answers again
                f.write("401")
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.read(), SERVER)
        self.assertFalse(os.path.exists(self.shim()))
        self.assertEqual(len(self.restarts()), 2)
        self.assertIn("rolled back: the Hermes connector is up again", out)

    def test_refuses_when_the_anchor_is_missing(self):
        self.write_server(SERVER.replace(ANCHOR, "    mcp = make_server()\n"))
        before = self.read()
        r = self.run_patch()
        self.assertEqual(r.returncode, 1)
        self.assertIn("found 0 times", r.stderr)
        self.assertEqual(self.read(), before)
        self.assertEqual((self.backups(), os.path.exists(self.shim()), self.restarts()), ([], False, []))

    def test_refuses_when_the_anchor_appears_twice(self):
        self.write_server(SERVER + "\n\ndef build2():\n" + ANCHOR + "    return mcp\n")
        before = self.read()
        r = self.run_patch()
        self.assertEqual(r.returncode, 1)
        self.assertIn("found 2 times", r.stderr)
        self.assertEqual(self.read(), before)
        self.assertEqual((self.backups(), os.path.exists(self.shim()), self.restarts()), ([], False, []))

    def test_revert_restores_the_original_bytes(self):
        self.assertEqual(self.run_patch().returncode, 0)
        r = self.run_patch("--revert")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(), SERVER)
        self.assertFalse(os.path.exists(self.shim()))
        self.assertEqual(len(self.restarts()), 2)
        r = self.run_patch("--revert")                                  # nothing left: no restart
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(self.restarts()), 2)

    def test_parse_failure_restores_the_backup_without_a_restart(self):
        broken = SERVER.replace(ANCHOR, "    mcp = FastMCP('Hermes',\n        auth=auth)\n")
        self.write_server(broken)
        r = self.run_patch()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read(), broken)
        self.assertFalse(os.path.exists(self.shim()))
        self.assertEqual(self.restarts(), [])

    def test_no_401_rolls_back_restarts_again_and_fails(self):
        t0 = time.time()
        r = self.run_patch(curl="000", wait="2")
        self.assertLess(time.time() - t0, 12)                              # two bounded waits, not 2 x tries x 3 s
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read(), SERVER)
        self.assertFalse(os.path.exists(self.shim()))
        self.assertEqual(len(self.restarts()), 2)

    def test_healthz_without_the_oauth_401_rolls_back(self):
        r = self.run_patch(curl="healthz-only", wait="2")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read(), SERVER)
        self.assertEqual(len(self.restarts()), 2)

    def test_done_message_does_not_claim_the_tools(self):
        r = self.run_patch()
        self.assertIn("open claude.ai", r.stdout)
        self.assertNotIn("now also has", r.stdout)

    def test_unknown_option(self):
        r = self.run_patch("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read(), SERVER)


if __name__ == "__main__":
    unittest.main()
