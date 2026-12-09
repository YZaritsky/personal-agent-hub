"""Extras inside the poller (mac_hub/extras.py): schedules in Asia/Jerusalem, one child per job, timeouts, health.
No test starts a real child: `extras.popen` is replaced by a fake."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from mac_hub import extras, registry
from mac_hub.store import Store

TZ = ZoneInfo("Asia/Jerusalem")


def ts(y, mo, d, h=0, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp())


class FakeProc:
    def __init__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        self.rc = None
        self.killed = False

    def poll(self):
        return self.rc

    def kill(self):
        self.killed = True
        self.rc = -9

    def wait(self, timeout=None):
        return self.rc


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = t.name
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.procs = []

        def popen(argv, **kw):
            p = FakeProc(argv, **kw)
            self.procs.append(p)
            return p

        for p in (mock.patch.object(extras, "popen", popen), mock.patch.dict(extras._RUNNING, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.jobs_file = os.path.join(self.tmp, "extras.json")
        self.cfg = {"extras_file": self.jobs_file, "extras_bin_dir": os.path.join(self.tmp, "bin"),
                    "extras_log_dir": os.path.join(self.tmp, "logs")}

    def jobs(self, *jobs):
        with open(self.jobs_file, "w") as f:
            json.dump(list(jobs), f)

    def tick(self, now):
        return extras.on_tick(self.store, self.cfg, {}, now)

    def runs(self, name=None):
        q = "SELECT name, started_at, ended_at, rc FROM extras_runs" + (" WHERE name=?" if name else "") + " ORDER BY started_at"
        with self.store._lock:
            return self.store._db.execute(q, (name,) if name else ()).fetchall()


def daily(name="d", at="03:00", **kw):
    return dict({"name": name, "schedule": {"daily": at}, "argv": ["run.sh"], "timeout_s": 60}, **kw)


class DueTests(unittest.TestCase):
    def test_daily_due_once_per_day(self):
        job = daily(at="03:00")
        self.assertFalse(extras.due(job, ts(2026, 11, 10, 3, 1), ts(2026, 11, 10, 12)))   # ran after today's slot
        self.assertTrue(extras.due(job, ts(2026, 11, 9, 3, 1), ts(2026, 11, 10, 3, 0)))   # yesterday's run, slot reached
        self.assertFalse(extras.due(job, ts(2026, 11, 9, 3, 1), ts(2026, 11, 10, 2, 59)))  # slot not yet reached

    def test_missed_slot_runs_once(self):
        job = daily(at="03:00")
        last = ts(2026, 11, 9, 3, 0)
        woke = ts(2026, 11, 10, 9, 0)   # the Mac slept through 03:00
        self.assertTrue(extras.due(job, last, woke))
        self.assertFalse(extras.due(job, woke, woke + 60))

    def test_weekly_uses_jerusalem_weekday(self):
        job = {"name": "w", "schedule": {"weekly": "fri 14:30"}, "argv": ["x"], "timeout_s": 5}
        fri = ts(2026, 11, 13, 14, 30)   # a Friday
        self.assertTrue(extras.due(job, fri - 7 * 86400, fri))
        self.assertFalse(extras.due(job, fri - 7 * 86400, fri - 60))
        self.assertFalse(extras.due(job, fri, fri + 86400 * 3))

    def test_every_minutes(self):
        job = {"name": "m", "schedule": {"every_minutes": 5}, "argv": ["x"], "timeout_s": 5}
        self.assertFalse(extras.due(job, 1000, 1000 + 299))
        self.assertTrue(extras.due(job, 1000, 1000 + 300))

    def test_schedule_follows_jerusalem_across_dst(self):
        job = daily(at="03:00")   # Israel leaves DST on Sunday 2026-10-25: 03:00 is 00:00 UTC before and 01:00 UTC after
        before = ts(2026, 10, 24, 3, 0)
        after = ts(2026, 10, 25, 3, 0)
        self.assertEqual(datetime.fromtimestamp(after, TZ).hour, 3)
        self.assertTrue(extras.due(job, before, after))
        self.assertFalse(extras.due(job, before, after - 60))

    def test_malformed_schedule_is_never_due(self):
        for sched in ({}, {"daily": "25:99"}, {"weekly": "someday 10:00"}, {"every_minutes": 0}, {"daily": 5}, "x"):
            job = {"name": "bad", "schedule": sched, "argv": ["x"], "timeout_s": 5}
            self.assertFalse(extras.due(job, 0, ts(2026, 11, 10, 12)), sched)


class TickTests(Case):
    def test_first_sight_starts_the_clock_and_does_not_run(self):
        self.jobs(daily(at="03:00"))
        self.tick(ts(2026, 11, 10, 12))
        self.assertEqual(self.procs, [])
        self.tick(ts(2026, 11, 11, 3, 0))
        self.assertEqual(len(self.procs), 1)

    def test_one_instance_per_job(self):
        self.jobs({"name": "m", "schedule": {"every_minutes": 1}, "argv": ["run.sh"], "timeout_s": 3600})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        self.assertEqual(len(self.procs), 1)
        self.procs[0].rc = 0
        self.tick(t + 120)
        self.assertEqual(len(self.procs), 2)

    def test_child_gets_argv_in_bin_dir_and_a_log(self):
        self.jobs({"name": "m", "schedule": {"every_minutes": 1}, "argv": ["tool.py", "--x"], "timeout_s": 60})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        p = self.procs[0]
        self.assertEqual(p.argv, [os.path.join(self.tmp, "bin", "tool.py"), "--x"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "logs", "extra-m.log")))

    def test_python_module_job_runs_with_this_python_from_the_hub_folder(self):
        self.jobs({"name": "voice", "schedule": {"every_minutes": 1}, "argv": ["python3", "-m", "mac_hub.voice"], "timeout_s": 60})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        p = self.procs[0]
        self.assertEqual(p.argv[1:], ["-m", "mac_hub.voice"])
        self.assertEqual(p.kw["cwd"], extras.HUB_DIR)

    def test_path_escape_is_refused(self):
        self.jobs({"name": "evil", "schedule": {"every_minutes": 1}, "argv": ["../../bin/sh"], "timeout_s": 60})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        self.assertEqual(self.procs, [])

    def test_timeout_kills_child(self):
        self.jobs({"name": "slow", "schedule": {"every_minutes": 1}, "argv": ["run.sh"], "timeout_s": 30})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        self.assertEqual(len(self.procs), 1)
        self.tick(t + 60 + 29)
        self.assertFalse(self.procs[0].killed)
        self.tick(t + 60 + 31)
        self.assertTrue(self.procs[0].killed)
        row = self.runs("slow")[0]
        self.assertEqual((row[2], row[3]), (t + 60 + 31, 124))

    def test_finished_child_is_recorded(self):
        self.jobs(daily())
        self.tick(ts(2026, 11, 10, 12))
        self.tick(ts(2026, 11, 11, 3, 0))
        self.procs[0].rc = 0
        self.tick(ts(2026, 11, 11, 3, 1))
        self.assertEqual(self.runs("d"), [("d", ts(2026, 11, 11, 3, 0), ts(2026, 11, 11, 3, 1), 0)])

    def test_failure_in_health(self):
        self.jobs(daily())
        self.tick(ts(2026, 11, 10, 12))
        self.tick(ts(2026, 11, 11, 3, 0))
        self.procs[0].rc = 3
        self.tick(ts(2026, 11, 11, 3, 1))
        h = extras.health(self.store, ts(2026, 11, 11, 4), cfg=self.cfg)
        self.assertEqual(h["jobs"]["d"]["last_rc"], 3)
        self.assertFalse(h["jobs"]["d"]["ok"])
        self.assertEqual(h["failing"], ["d"])

    def test_child_that_cannot_start_is_a_failure_not_a_crash(self):
        self.jobs({"name": "m", "schedule": {"every_minutes": 1}, "argv": ["missing.sh"], "timeout_s": 60})

        def boom(argv, **kw):
            raise FileNotFoundError(argv[0])

        t = ts(2026, 11, 10, 12)
        with mock.patch.object(extras, "popen", boom):
            self.tick(t)
            self.tick(t + 60)
        self.assertEqual(self.runs("m")[0][3], 127)

    def test_orphan_run_of_a_dead_poller_is_closed_on_start(self):
        self.jobs(daily())
        self.tick(ts(2026, 11, 10, 12))
        self.tick(ts(2026, 11, 11, 3, 0))   # started, never finished: the poller died
        extras._RUNNING.clear()
        self.tick(ts(2026, 11, 11, 3, 5))
        self.assertEqual(self.runs("d")[0][3], -2)

    def test_unconfirmed_job_never_runs(self):
        self.jobs(daily(confirm_on_mac=True))
        self.tick(ts(2026, 11, 10, 12))
        self.tick(ts(2026, 11, 11, 3, 0))
        self.assertEqual(self.procs, [])
        h = extras.health(self.store, ts(2026, 11, 11, 4), cfg=self.cfg)
        self.assertEqual(h["unconfirmed"], ["d"])

    def test_missing_or_broken_extras_file_is_not_fatal(self):
        self.assertIsNone(self.tick(ts(2026, 11, 10, 12)))
        with open(self.jobs_file, "w") as f:
            f.write("{not json")
        self.assertIsNone(self.tick(ts(2026, 11, 10, 12, 1)))

    def test_bad_entries_are_skipped_good_ones_still_run(self):
        self.jobs("nope", {"name": "../x", "schedule": {"every_minutes": 1}, "argv": ["a"], "timeout_s": 5},
                  {"name": "ok", "schedule": {"every_minutes": 1}, "argv": ["a"], "timeout_s": 5})
        t = ts(2026, 11, 10, 12)
        self.tick(t)
        self.tick(t + 60)
        self.assertEqual(len(self.procs), 1)


class ShippedFileTests(unittest.TestCase):
    def setUp(self):
        with open(extras.DEFAULT_JOBS_FILE) as f:
            self.jobs = json.load(f)

    def test_voice_is_first_and_runs_the_hub_module(self):
        self.assertEqual(self.jobs[0]["name"], "voice")
        self.assertEqual(self.jobs[0]["argv"], ["python3", "-m", "mac_hub.voice"])

    def test_every_entry_parses_and_the_mac_scripts_are_live(self):   # confirmed on the Mac 10.11 (wrappers in extras/bin)
        for j in self.jobs:
            self.assertIsNotNone(extras._normalize(j), j["name"])
        self.assertEqual({j["name"] for j in self.jobs if j.get("confirm_on_mac")}, set())
        names = {j["name"] for j in self.jobs}
        for n in ("notion-hub-backup", "bridge-watchdog"):
            self.assertIn(n, names)


class RegistryTests(Case):
    def test_loads_through_registry_and_schema_is_created(self):
        self.assertIn("extras", [n for n, _ in registry.modules()])
        s = Store(":memory:")
        self.addCleanup(s.close)
        with s._lock:
            s._db.execute("SELECT name, started_at, ended_at, rc FROM extras_runs").fetchall()
        self.assertIn("extras", registry.health(s, 1))


if __name__ == "__main__":
    unittest.main()
