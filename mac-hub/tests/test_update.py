"""The hub's self-update (mac_hub/update.py). No test runs git or kill for real: `run`, `kill` and `spawn` are injected."""
import io
import json
import os
import signal
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from mac_hub import registry, update
from mac_hub.store import Store

SHA = "a" * 40
PREV = "b" * 40
NOW = 1_800_000_000
PY = "PY"
DEPLOY_KEY = "show origin/master:mac-hub/DEPLOY"


class FakeRun:
    """Answers argv lists by the first matching key (a substring of the joined argv); records every call."""

    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.calls = []

    def __call__(self, argv, timeout=60, cwd=None):
        line = " ".join(argv)
        self.calls.append((line, cwd, timeout))
        for key, ans in self.answers.items():
            if key in line:
                return ans
        return 0, "", ""

    def lines(self):
        return [c[0] for c in self.calls]

    def ran(self, text):
        return any(text in l for l in self.lines())


def ok(out=""):
    return 0, out, ""


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.state = os.path.join(t.name, "state")
        self.repo = os.path.join(t.name, "repo")
        os.makedirs(self.state)
        os.makedirs(self.repo)
        self.killed = []
        self.kill = lambda pid, sig: self.killed.append((pid, sig))

    def good(self, **extra):
        a = {"rev-parse HEAD": ok(PREV + "\n"), "diff --name-only": ok("mac-hub/mac_hub/tools.py\n"),
             "pgrep": ok("4242\n")}
        a.update(extra)
        return FakeRun(a)

    def deploy(self, run, sha=SHA):
        return update.deploy(self.repo, sha, self.state, NOW, run=run, kill=self.kill, py=PY)

    def write_state(self, **kw):
        s = {"current": SHA, "previous": PREV, "at": NOW - 100, "confirmed": False, "starts": 0, "failed": []}
        s.update(kw)
        with open(os.path.join(self.state, "deploy.json"), "w") as f:
            json.dump(s, f)

    def read_state(self):
        with open(os.path.join(self.state, "deploy.json")) as f:
            return json.load(f)

    def live_checkouts(self, run):
        return [l for l in run.lines() if "-C %s checkout --detach" % self.repo in l]


class DeployTests(Case):
    def test_refuses_sha_not_on_branch(self):
        run = self.good(**{"merge-base": (1, "", "")})
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["stage"]), (False, "refused"))
        self.assertEqual(self.live_checkouts(run), [])
        self.assertFalse(run.ran("unittest"))
        self.assertEqual(self.killed, [])

    def test_refuses_malformed_sha_without_running_anything(self):
        for bad in ("abc", "g" * 40, SHA.upper(), SHA + "0", "--help", ""):
            run = self.good()
            r = self.deploy(run, sha=bad)
            self.assertEqual((r["ok"], r["stage"]), (False, "refused"), bad)
            self.assertEqual(run.calls, [], bad)

    def test_fetch_happens_before_ancestor_check(self):
        run = self.good()
        self.deploy(run)
        lines = run.lines()
        i = next(i for i, l in enumerate(lines) if " fetch " in l)
        j = next(i for i, l in enumerate(lines) if "merge-base --is-ancestor " + SHA + " origin/master" in l)
        self.assertLess(i, j)

    def test_failing_tests_leave_live_checkout_untouched(self):
        run = self.good(unittest=(1, "", "FAILED (failures=2)"))
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["stage"]), (False, "tests"))
        self.assertIn("FAILED", r["error"])
        self.assertEqual(self.live_checkouts(run), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "deploy.json")) and self.read_state().get("current") == SHA)
        self.assertEqual(self.killed, [])

    def test_tests_run_in_the_staging_worktree_not_the_live_one(self):
        run = self.good()
        self.deploy(run)
        tests = [c for c in run.calls if "unittest" in c[0]]
        self.assertEqual(len(tests), 1)
        self.assertEqual(tests[0][1], os.path.join(self.state, "staging", "mac-hub"))
        self.assertEqual(tests[0][2], 600)
        self.assertIn("-W error::ResourceWarning", tests[0][0])

    def test_import_check_failure_refuses_to_switch(self):
        run = self.good(**{"import mac_hub.loop": (1, "", "ImportError")})
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["stage"]), (False, "tests"))
        self.assertEqual(self.live_checkouts(run), [])

    def test_switch_writes_pointer_file_and_checks_out(self):
        run = self.good()
        r = self.deploy(run)
        self.assertTrue(r["ok"])
        self.assertEqual((r["stage"], r["sha"], r["previous"]), ("switched", SHA, PREV))
        st = self.read_state()
        self.assertEqual((st["current"], st["previous"], st["confirmed"], st["starts"]), (SHA, PREV, False, 0))
        self.assertEqual(self.live_checkouts(run), ["git -C %s checkout --detach %s" % (self.repo, SHA)])

    def test_switch_kills_bridge_only_when_bridge_code_changed(self):
        r = self.deploy(self.good())
        self.assertTrue(r["bridge_restarted"])
        self.assertEqual(self.killed, [(4242, signal.SIGTERM)])
        self.killed.clear()
        run = self.good(**{"diff --name-only": ok("")})   # only docs / tests / update.sh changed
        r = self.deploy(run)
        self.assertTrue(r["ok"])
        self.assertFalse(r["bridge_restarted"])
        self.assertEqual(self.killed, [])
        self.assertFalse(run.ran("pgrep"))

    def test_diff_is_limited_to_bridge_imported_code(self):
        run = self.good()
        self.deploy(run)
        d = [l for l in run.lines() if "diff --name-only" in l][0]
        self.assertTrue(d.endswith("-- mac-hub/mac_hub mac-hub/bridge"), d)
        self.assertIn(PREV + " " + SHA, d)

    def test_no_bridge_process_is_not_an_error(self):
        run = self.good(pgrep=(1, "", ""))
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["bridge_restarted"]), (True, False))

    def test_never_kills_itself_or_a_non_numeric_line(self):
        run = self.good(pgrep=ok("%d\nnotapid\n77\n" % os.getpid()))
        r = self.deploy(run)
        self.assertEqual(self.killed, [(77, signal.SIGTERM)])
        self.assertTrue(r["bridge_restarted"])

    def test_failed_checkout_restores_pointer_file(self):
        self.write_state(current=PREV, previous=None, confirmed=True)
        run = self.good(**{"-C %s checkout --detach" % self.repo: (1, "", "local changes would be overwritten")})
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["stage"]), (False, "tests"))
        self.assertEqual(self.read_state()["current"], PREV)
        self.assertEqual(self.killed, [])

    def test_failed_sha_never_redeployed(self):
        self.write_state(failed=[SHA], confirmed=True)
        run = self.good()
        r = self.deploy(run)
        self.assertEqual((r["ok"], r["stage"]), (False, "refused"))
        self.assertFalse(run.ran("unittest"))
        # and the pointer check never spawns it either
        out = update.check_pointer(self.repo, self.state, NOW, run=self.good(**{DEPLOY_KEY: ok(SHA + "\n")}),
                                   spawn=lambda *a: self.fail("spawned"), py=PY)
        self.assertEqual(out["action"], "none")

    def test_second_deploy_refused_while_lock_is_held(self):
        with open(os.path.join(self.state, "deploy.lock"), "w") as f:
            json.dump({"pid": 1, "at": NOW - 10}, f)
        r = self.deploy(self.good())
        self.assertEqual((r["ok"], r["stage"]), (False, "refused"))
        self.assertIn("another deploy", r["error"])

    def test_stale_lock_is_taken_over_and_lock_released_after(self):
        with open(os.path.join(self.state, "deploy.lock"), "w") as f:
            json.dump({"pid": 1, "at": NOW - 99999}, f)
        self.assertTrue(self.deploy(self.good())["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.state, "deploy.lock")))

    def test_refusal_records_last_error_for_health(self):
        self.deploy(self.good(unittest=(1, "", "boom")))
        h = update.health(None, NOW + 5, state_dir=self.state)
        self.assertIn("boom", h["last_error"])


class StartupTests(Case):
    def cfg(self):
        return {"update_repo": self.repo, "update_state_dir": self.state, update.LIVE_KEY: True}

    def start(self, run):
        return update.on_start(self.cfg(), run=run, py=PY)

    def test_start_counts_and_confirmed_state_is_left_alone(self):
        self.write_state(confirmed=True)
        self.assertIsNone(self.start(self.good()))
        self.assertEqual(self.read_state()["starts"], 1)

    def test_no_state_file_is_a_noop(self):
        self.assertIsNone(self.start(self.good()))

    def test_three_unconfirmed_starts_roll_back(self):
        self.write_state()
        run = self.good()
        results = [self.start(run) for _ in range(3)]
        self.assertEqual(results, [None, None, None])
        self.assertEqual(self.start(run), "exit")   # the 4th start, still unconfirmed
        st = self.read_state()
        self.assertEqual((st["current"], st["previous"], st["failed"], st["confirmed"]), (PREV, None, [SHA], True))
        self.assertEqual(self.live_checkouts(run), ["git -C %s checkout --detach %s" % (self.repo, PREV)])

    def test_rollback_without_previous_keeps_running(self):
        self.write_state(previous=None, starts=3)
        run = self.good()
        self.assertIsNone(self.start(run))
        self.assertEqual(self.live_checkouts(run), [])

    def test_failed_rollback_checkout_is_recorded_not_raised(self):
        self.write_state(starts=3)
        run = self.good(**{"checkout --detach": (1, "", "no")})
        self.assertIsNone(self.start(run))
        self.assertIn("rollback", update.health(None, NOW, state_dir=self.state)["last_error"])


class TickTests(Case):
    def setUp(self):
        super().setUp()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        update._reset()
        self.addCleanup(update._reset)
        self.root = os.path.join(self.repo, "mac-hub")
        os.makedirs(os.path.join(self.root, "mac_hub"))
        os.makedirs(os.path.join(self.root, "bridge"))
        self.cfg = {"update_repo": self.repo, "update_state_dir": self.state, "update_root": self.root,
                    update.LIVE_KEY: True}
        self.sig = []

    def tick(self, now=NOW, run=None):
        return update.on_tick(self.store, self.cfg, {}, now, run=run or self.good(),
                              kill=lambda pid, s: self.sig.append((pid, s)),
                              spawn=lambda argv, cwd: self.sig.append(("spawn", argv)), py=PY)

    def touch(self, rel, body="x"):
        with open(os.path.join(self.root, rel), "w") as f:
            f.write(body)

    def spawns(self):
        return [x for x in self.sig if x[0] == "spawn"]

    def test_first_good_tick_confirms(self):
        self.write_state()
        update.on_start(self.cfg, run=self.good(), py=PY)
        self.tick()
        self.assertFalse(self.read_state()["confirmed"])   # the first tick's own poll result is not known yet
        self.tick(NOW + 60)
        self.assertTrue(self.read_state()["confirmed"])
        self.assertEqual(self.read_state()["starts"], 0)

    def test_poller_error_blocks_confirmation(self):
        self.write_state()
        update.on_start(self.cfg, run=self.good(), py=PY)
        self.store.mark_source("poller:gmail", False, "RuntimeError", NOW)
        self.tick()
        self.tick(NOW + 60)
        self.assertFalse(self.read_state()["confirmed"])

    def test_exit_when_code_fingerprint_changes(self):
        self.touch("mac_hub/a.py")
        self.write_state(confirmed=True)
        update.on_start(self.cfg, run=self.good(), py=PY)
        self.assertIsNone(self.tick())
        self.touch("mac_hub/a.py", "changed and longer")
        r = self.tick(NOW + 60)
        self.assertEqual(r, {"exit": "code changed"})
        self.assertEqual(self.sig, [(os.getpid(), signal.SIGTERM)])

    def test_fingerprint_ignores_non_code_and_changes_with_bridge_code(self):
        self.touch("mac_hub/a.py")
        f1 = update.code_fingerprint(self.root)
        self.touch("README.md")
        self.touch("mac_hub/notes.txt")
        self.assertEqual(update.code_fingerprint(self.root), f1)
        self.touch("bridge/shim.py")
        self.assertNotEqual(update.code_fingerprint(self.root), f1)

    def test_pointer_equal_to_head_is_noop(self):
        run = self.good(**{DEPLOY_KEY: ok("# comment\n%s\n" % PREV)})
        out = update.check_pointer(self.repo, self.state, NOW, run=run, spawn=lambda *a: self.fail("spawned"), py=PY)
        self.assertEqual(out["action"], "none")

    def test_pointer_that_differs_spawns_a_deploy(self):
        run = self.good(**{DEPLOY_KEY: ok("# c\n%s\n" % SHA)})
        spawned = []
        out = update.check_pointer(self.repo, self.state, NOW, run=run,
                                   spawn=lambda argv, cwd: spawned.append((argv, cwd)), py=PY)
        self.assertEqual(out, {"action": "deploy", "sha": SHA})
        self.assertEqual(spawned[0][0][:5], [PY, "-m", "mac_hub.update", "--sha", SHA])

    def test_garbage_pointer_is_noop(self):
        for body in ("", "# nothing yet\n", "not-a-sha\n", "abc123\n"):
            run = self.good(**{DEPLOY_KEY: ok(body)})
            out = update.check_pointer(self.repo, self.state, NOW, run=run, spawn=lambda *a: self.fail("spawned"), py=PY)
            self.assertEqual(out["action"], "none", body)

    def test_sha_refused_at_tests_is_not_retried_every_ten_minutes(self):
        self.deploy(self.good(unittest=(1, "", "boom")))
        run = self.good(**{DEPLOY_KEY: ok(SHA + "\n")})
        out = update.check_pointer(self.repo, self.state, NOW, run=run, spawn=lambda *a: self.fail("spawned"), py=PY)
        self.assertEqual(out["action"], "none")

    def test_pointer_checked_every_ten_minutes_not_every_tick(self):
        run = self.good(**{DEPLOY_KEY: ok(SHA + "\n")})
        self.tick(NOW, run=run)
        self.tick(NOW + 60, run=run)
        self.assertEqual(len(self.spawns()), 1)
        self.tick(NOW + 601, run=run)
        self.assertEqual(len(self.spawns()), 2)

    def test_pointer_check_failure_never_raises(self):
        run = FakeRun({"fetch": (128, "", "no network")})
        self.assertIsNone(self.tick(run=run))
        self.assertIn("fetch", update.health(None, NOW, state_dir=self.state)["last_error"])


class NotLivePollerTests(Case):
    """A test run in a dev checkout calls loop.tick with the real registry: the updater must do nothing there."""

    tick = TickTests.tick
    touch = TickTests.touch

    def setUp(self):
        super().setUp()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        update._reset()
        self.addCleanup(update._reset)
        self.root = os.path.join(self.repo, "mac-hub")
        os.makedirs(os.path.join(self.root, "mac_hub"))
        os.makedirs(os.path.join(self.root, "bridge"))
        self.cfg = {"update_repo": self.repo, "update_state_dir": self.state, "update_root": self.root}   # not live
        self.sig = []
        self.touch("mac_hub/a.py")
        self.write_state(starts=3)   # unconfirmed and due for a rollback if on_start ran for real
        self.before = self.read_state()
        self.run_ = self.good(**{DEPLOY_KEY: ok(SHA + "\n")})

    def assert_untouched(self):
        self.assertEqual(self.run_.calls, [])
        self.assertEqual(self.sig, [])   # no kill, no spawn
        self.assertEqual(self.read_state(), self.before)
        self.assertEqual(sorted(os.listdir(self.state)), ["deploy.json"])

    def test_on_start_and_on_tick_are_noops(self):
        self.assertIsNone(update.on_start(self.cfg, run=self.run_, py=PY))
        self.assertEqual(update._S, {})
        update._S.update(start_fp="not the real fingerprint", ticks=0, last_check=None)   # would SIGTERM if live
        for n in range(3):
            self.assertIsNone(self.tick(NOW + n * 601, run=self.run_))
        self.assert_untouched()

    def test_truthy_but_not_true_is_not_live(self):
        for v in ("1", 1, "true"):
            self.cfg[update.LIVE_KEY] = v
            self.assertIsNone(self.tick(NOW, run=self.run_))
        self.assert_untouched()

    def test_registry_tick_never_reaches_pointer_kill_or_state(self):
        boom = mock.Mock(side_effect=AssertionError("updater ran outside the live poller"))
        with mock.patch.object(update, "check_pointer", boom), mock.patch.object(update, "code_fingerprint", boom), \
                mock.patch.object(update, "load_state", boom), mock.patch.object(update, "save_state", boom), \
                mock.patch.object(registry, "modules", return_value=[("update", update)]):
            self.assertIsNone(registry.on_start(self.cfg))
            self.assertEqual(registry.on_tick(self.store, self.cfg, {}, NOW), {})
        boom.assert_not_called()

    def test_loop_main_marks_its_cfg_live(self):
        from mac_hub import loop
        seen = []
        with mock.patch.object(loop.config, "load", return_value={"state_db": ":memory:"}), \
                mock.patch.object(loop.registry, "on_start", side_effect=lambda cfg: seen.append(dict(cfg)) or "exit"):
            self.assertEqual(loop.main(), 0)
        self.assertIs(seen[0][update.LIVE_KEY], True)


class HealthAndRegistryTests(Case):
    def test_health_shape(self):
        self.write_state(confirmed=True)
        h = update.health(None, NOW, state_dir=self.state)
        self.assertEqual(set(h), {"sha", "confirmed", "last_deploy_at", "last_error"})
        self.assertEqual((h["sha"], h["confirmed"], h["last_deploy_at"]), (SHA, True, NOW - 100))

    def test_health_without_state_file(self):
        h = update.health(None, NOW, state_dir=self.state)
        self.assertEqual((h["sha"], h["confirmed"]), (None, None))

    def test_loads_through_registry(self):
        self.assertIn("update", [n for n, _ in registry.modules()])
        store = Store(":memory:")
        self.addCleanup(store.close)
        with mock.patch.object(update, "DEFAULT_STATE_DIR", self.state):
            self.assertIn("update", registry.health(store, NOW))


class CliTests(Case):
    def test_status_prints_json(self):
        self.write_state(confirmed=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = update.main(["--status", "--state-dir", self.state])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["current"], SHA)

    def test_sha_exit_code_follows_ok(self):
        for result, code in (({"ok": True, "stage": "switched"}, 0), ({"ok": False, "stage": "tests"}, 1)):
            with mock.patch.object(update, "deploy", return_value=result), redirect_stdout(io.StringIO()):
                self.assertEqual(update.main(["--sha", SHA, "--repo", self.repo, "--state-dir", self.state]), code)


if __name__ == "__main__":
    unittest.main()
