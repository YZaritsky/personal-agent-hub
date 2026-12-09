import json
import unittest

from mac_hub import calendars
from mac_hub.store import Store

NOW = 1_800_000_000


def ev(i, summary="Standup", start="2027-01-15T10:00:00+02:00", status="confirmed", updated="u1", **kw):
    d = {"id": i, "status": status, "summary": summary, "start": {"dateTime": start},
         "end": {"dateTime": "2027-01-15T10:30:00+02:00"}, "updated": updated,
         "organizer": {"email": "boss@example.com"}, "attendees": [{}, {}], "eventType": "default"}
    d.update(kw)
    return d


def fake(items_by_cal, calls=None):
    def run(argv):
        if calls is not None:
            calls.append(argv)
        for cal_id, items in items_by_cal.items():
            if '"calendarId": "%s"' % cal_id in " ".join(argv):
                if isinstance(items, tuple):
                    return items
                return 0, "Using keyring backend: file\n" + json.dumps({"items": items}), ""
        return 1, "", "unknown"
    return run


CFG = {"calendar_days": 14, "baseline_on_first_poll": False, "calendars": {"personal": {"calendar_id": "primary", "env": {}},
                                          "corp": {"calendar_id": "me@example.com",
                                                  "env": {"GOOGLE_WORKSPACE_CLI_CONFIG_DIR": "~/.config/gws-corp"}}}}


class CalendarsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def poll(self, items, cfg=CFG, calls=None):
        return calendars.poll_calendars(self.store, cfg, NOW, run=fake(items, calls))

    def test_new_event_is_item(self):
        calls = []
        r = self.poll({"primary": [ev("e1")], "me@example.com": []}, calls=calls)
        self.assertEqual(r["personal"], {"events": 1, "new": 1})
        groups = {g["key"]: g for g in self.store.pending_items(10)}
        pl = groups["cal:personal:e1"]["items"][0]["payload"]
        self.assertEqual((pl["summary"], pl["attendees"], pl["eventType"]), ("Standup", 2, "default"))
        self.assertEqual(self.store.pointer("cal:personal")["collected_through"], NOW)
        corp = [c for c in calls if "me@example.com" in " ".join(c)][0]
        self.assertTrue(any(a.startswith("GOOGLE_WORKSPACE_CLI_CONFIG_DIR=/") and a.endswith("/.config/gws-corp")
                            for a in corp))
        self.assertEqual(self.poll({"primary": [ev("e1")], "me@example.com": []})["personal"]["new"], 0)

    def test_moved_event_changes_fingerprint(self):
        self.poll({"primary": [ev("e1")], "me@example.com": []})
        r = self.poll({"primary": [ev("e1", start="2027-01-15T11:00:00+02:00", updated="u2")], "me@example.com": []})
        self.assertEqual(r["personal"]["new"], 1)

    def test_cancelled_event_is_a_change(self):
        # Like Google: cancelled stubs are returned only when showDeleted is requested.
        live = {"on": True}
        stub = {"id": "e1", "status": "cancelled", "updated": "u2"}
        seen = []

        def run(argv):
            params = json.loads(argv[argv.index("--params") + 1])
            seen.append(params)
            if params["calendarId"] != "primary":
                return 0, json.dumps({"items": []}), ""
            items = [ev("e1")] if live["on"] else ([stub] if params.get("showDeleted") else [])
            return 0, json.dumps({"items": items}), ""
        calendars.poll_calendars(self.store, CFG, NOW, run=run)
        live["on"] = False
        r = calendars.poll_calendars(self.store, CFG, NOW, run=run)
        self.assertEqual(r["personal"]["new"], 1)
        self.assertTrue(all(p["showDeleted"] is True and p["singleEvents"] is True for p in seen))

    def test_cancelled_zohar_event_never_appears(self):
        zohar = ev("n1", organizer={"email": "zohar@example.com"})
        self.poll({"primary": [zohar], "me@example.com": []})
        self.poll({"primary": [{"id": "n1", "status": "cancelled", "updated": "u2"}], "me@example.com": []})
        self.assertEqual(self.store.pending_items(10), [])

    def test_zohar_calendar_and_event_skipped(self):
        cfg = {"calendar_days": 14, "baseline_on_first_poll": False, "calendars": {"Zohar": {"calendar_id": "primary", "env": {}},
                                                  "corp": CFG["calendars"]["corp"]}}
        evs = [ev("a", organizer={"email": "ZOHAR@example.com"}), ev("b", organizer={"displayName": "זוהר בדיקה"}),
               ev("c")]
        r = calendars.poll_calendars(self.store, cfg, NOW, run=fake({"primary": evs, "me@example.com": evs}))
        self.assertEqual(r["Zohar"], {"skipped": "zohar"})
        self.assertEqual(r["corp"], {"events": 3, "new": 1})

    def test_cli_failure_marks_degraded(self):
        r = self.poll({"primary": (1, "", "boom"), "me@example.com": [ev("w1")]})
        self.assertIn("error", r["personal"])
        h = self.store.health(NOW)["sources"]
        self.assertIsNotNone(h["cal:personal"]["degraded_since"])
        self.assertEqual(r["corp"]["new"], 1)
        self.assertIsNone(h["cal:corp"]["degraded_since"])

    def test_follows_pages_up_to_five(self):
        n = []

        def run(argv):
            n.append(argv)
            return 0, json.dumps({"items": [ev("e%d" % len(n))], "nextPageToken": "t"}), ""
        calendars.poll_calendars(self.store, {"calendar_days": 14, "calendars": {"p": CFG["calendars"]["personal"]}},
                                 NOW, run=run)
        self.assertEqual(len(n), 5)
        self.assertIn("pageToken", n[1][-1])


    def test_first_poll_baselines_each_calendar(self):
        cfg = dict(CFG, baseline_on_first_poll=True)
        r = calendars.poll_calendars(self.store, cfg, NOW, run=fake({"primary": [ev("e1"), ev("e2")],
                                                                     "me@example.com": (1, "", "boom")}))
        self.assertEqual(r["personal"], {"events": 2, "new": 0, "baseline": 2})
        self.assertEqual(self.store.pending_items(10), [])
        self.assertGreater(self.store.pointer("cal:personal")["handled_through"], 0)
        r = calendars.poll_calendars(self.store, cfg, NOW + 60, run=fake({
            "primary": [ev("e1"), ev("e2", start="2027-01-15T12:00:00+02:00", updated="u2"), ev("e3")],
            "me@example.com": [ev("w1")]}))
        self.assertEqual(r["personal"]["new"], 2)            # the moved e2 and the new e3
        self.assertEqual(r["corp"], {"events": 1, "new": 0, "baseline": 1})   # its first good poll
        self.assertEqual({g["key"] for g in self.store.pending_items(10)}, {"cal:personal:e2", "cal:personal:e3"})


if __name__ == "__main__":
    unittest.main()
