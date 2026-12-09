"""Look-ahead signals (mac_hub/lookahead.py), ported from hermes/apollo-gateway/tests/test_lookahead.py onto the hub's
calendar items. The forecast is a fake `fetch_json`: no test touches the network. Names and places are invented."""
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

from mac_hub import lookahead, registry
from mac_hub.store import Store

NOW_DT = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
NOW = int(NOW_DT.timestamp())


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def forecast(by_hour=None):
    by_hour = by_hour or {}
    """A fake fetch_json for 16 days from NOW_DT: dry and mild unless an hour key (days, hour) overrides it."""
    def fetch(url, timeout=12):
        if "geocoding" in url:
            return {"results": [{"latitude": 32.0, "longitude": 34.8}]}
        times, prob, temp, wind, code = [], [], [], [], []
        t = NOW_DT.replace(hour=0)
        for i in range(16 * 24):
            h = t + timedelta(hours=i)
            o = by_hour.get((i // 24, h.hour), {})
            times.append(h.strftime("%Y-%m-%dT%H:%M"))
            prob.append(o.get("prob", 0))
            temp.append(o.get("temp", 22))
            wind.append(o.get("wind", 5))
            code.append(o.get("code", 0))
        return {"hourly": {"time": times, "precipitation_probability": prob, "temperature_2m": temp,
                           "wind_speed_10m": wind, "weather_code": code}}
    return fetch


class Case(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        lookahead._reset()
        self.addCleanup(lookahead._reset)
        self.n = 0

    def event(self, title, start, end, location="Tel Aviv", cal="personal", **extra):
        self.n += 1
        p = {"calendar": cal, "event_id": "e%d" % self.n, "summary": title, "start": iso(start) if isinstance(start, datetime) else start,
             "end": iso(end) if isinstance(end, datetime) else end, "location": location, "attendees": 0, "status": "confirmed",
             "updated": "u", "eventType": "default"}
        p.update(extra)
        self.store.upsert_item("cal:" + cal, "cal:%s:%s" % (cal, p["event_id"]), p["event_id"], NOW, "fp%d" % self.n, p)

    def signals(self, fetch):
        with mock.patch.object(lookahead, "fetch_json", fetch):
            return lookahead.signals(self.store, NOW)


class WeatherTests(Case):
    def plan(self, title="Picnic at the park", day=2, **kw):
        s = NOW_DT.replace(hour=10) + timedelta(days=day)
        self.event(title, s, s + timedelta(hours=3), **kw)

    def test_rain_on_outdoor_plan_is_signal(self):
        self.plan()
        sigs, fc = self.signals(forecast({(2, 11): {"prob": 55}}))
        self.assertEqual([(s["watcher"], s["level"]) for s in sigs], [("weather_vs_plans", "risk")])
        self.assertIn("rain", sigs[0]["facts"]["kinds"])
        self.assertFalse(fc.failed)

    def test_thresholds_per_the_plan(self):
        cases = [({"prob": 39}, None), ({"prob": 40}, "rain"), ({"temp": 29}, None), ({"temp": 30}, "heat"),
                 ({"temp": 15}, "cold"), ({"temp": 16}, None)]
        for over, kind in cases:
            self.store._db.execute("DELETE FROM items")
            lookahead._reset()
            self.plan()
            sigs, _ = self.signals(forecast({(2, 11): over}))
            self.assertEqual([k for s in sigs for k in s["facts"]["kinds"]], [kind] if kind else [], over)

    def test_wind_counts_only_for_a_beach_plan(self):
        self.plan("Picnic at the park")
        self.assertEqual(self.signals(forecast({(2, 11): {"wind": 45}}))[0], [])
        self.plan("Beach day", day=3, location="Netanya beach")
        sigs, _ = self.signals(forecast({(3, 11): {"wind": 45}}))
        self.assertEqual([s["facts"]["kinds"] for s in sigs], [["wind"]])

    def test_storm_and_heavy_rain_are_severe(self):
        self.plan()
        sigs, _ = self.signals(forecast({(2, 10): {"code": 95}}))
        self.assertEqual(sigs[0]["level"], "severe")

    def test_indoor_or_placeless_plans_and_tentative_ones_are_ignored(self):
        self.plan("Team meeting")
        self.plan("Picnic", day=3, location="")
        self.plan("Picnic tentative", day=4, status="tentative")
        self.assertEqual(self.signals(forecast({(2, 11): {"prob": 90}}))[0], [])

    def test_beyond_a_week_is_not_a_signal(self):
        s = NOW_DT + timedelta(days=9)
        self.event("Picnic", s, s + timedelta(hours=2))
        self.assertEqual(self.signals(forecast({(9, 11): {"prob": 90}, (9, 12): {"prob": 90}}))[0], [])

    def test_rise_changes_fingerprint(self):
        self.plan()
        a = self.signals(forecast({(2, 11): {"prob": 55}}))[0][0]
        b = self.signals(forecast({(2, 11): {"prob": 55}, (2, 12): {"code": 99}}))[0][0]
        self.assertEqual((a["level"], b["level"]), ("risk", "severe"))
        self.assertNotEqual(lookahead.fingerprint(a), lookahead.fingerprint(b))

    def test_small_wiggle_and_a_new_day_keep_the_fingerprint(self):
        self.plan()
        a = self.signals(forecast({(2, 11): {"prob": 52}}))[0][0]
        b = self.signals(forecast({(2, 11): {"prob": 58}}))[0][0]
        self.assertEqual(lookahead.fingerprint(a), lookahead.fingerprint(b))

    def test_forecast_failure_marks_degraded(self):
        self.plan()

        def down(url, timeout=12):
            raise OSError("no network")

        with mock.patch.object(lookahead, "fetch_json", down):
            r = lookahead.on_tick(self.store, {}, {}, NOW)
        self.assertTrue(r["degraded"])
        src = self.store.health(NOW)["sources"]["lookahead"]
        self.assertEqual(src["last_error"], "forecast unavailable")
        self.assertIsNotNone(src["degraded_since"])
        with mock.patch.object(lookahead, "fetch_json", forecast()):
            lookahead._reset()
            lookahead.on_tick(self.store, {}, {}, NOW + 7200)
        self.assertIsNone(self.store.health(NOW)["sources"]["lookahead"]["last_error"])

    def test_all_day_event_uses_daytime_hours(self):
        d = (NOW_DT + timedelta(days=2)).date().isoformat()
        end = (NOW_DT + timedelta(days=3)).date().isoformat()
        self.event("Beach", d, end, location="Haifa")
        rain_at_night = forecast({(2, 1): {"prob": 90}})   # 01:00 UTC is 03:00 local: outside 08:00-20:00
        self.assertEqual(self.signals(rain_at_night)[0], [])
        rain_at_noon = forecast({(2, 10): {"prob": 90}})
        self.assertEqual(len(self.signals(rain_at_noon)[0]), 1)


class ClashTests(Case):
    def at(self, h, m=0):
        return NOW_DT.replace(hour=h, minute=m) + timedelta(days=1)

    def test_overlap_is_a_clash(self):
        self.event("Dentist", self.at(9), self.at(10), location="")
        self.event("Planning", self.at(9, 30), self.at(10, 30), location="", cal="corp")
        sigs, _ = self.signals(forecast())
        self.assertEqual([(s["watcher"], s["level"]) for s in sigs], [("clashes", "risk")])
        self.assertEqual(sigs[0]["facts"]["overlap_minutes"], 30)

    def test_tentative_is_not_clash(self):
        self.event("Dentist", self.at(9), self.at(10), location="")
        self.event("Maybe lunch", self.at(9, 30), self.at(10, 30), location="", status="tentative")
        self.assertEqual(self.signals(forecast())[0], [])

    def test_working_location_all_day_and_back_to_back_are_not_clashes(self):
        self.event("Dentist", self.at(9), self.at(10), location="")
        self.event("Office", self.at(0), self.at(23), location="", eventType="workingLocation")
        self.event("Holiday", (NOW_DT + timedelta(days=1)).date().isoformat(), (NOW_DT + timedelta(days=2)).date().isoformat(),
                   location="")
        self.event("Next", self.at(10), self.at(11), location="")
        self.assertEqual(self.signals(forecast())[0], [])

    def test_cancelled_and_zohar_events_are_not_inputs(self):
        self.event("Dentist", self.at(9), self.at(10), location="")
        self.event("Cancelled", self.at(9), self.at(10), location="", status="cancelled")
        self.event("Lunch with Zohar", self.at(9), self.at(10), location="")
        self.event("Anything", self.at(9), self.at(10), location="", cal="zohar-private")
        self.assertEqual(self.signals(forecast())[0], [])


class TripTests(Case):
    def test_trip_and_lodging_gap(self):
        s = NOW_DT.replace(hour=8) + timedelta(days=5)
        self.event("Eilat weekend", s, s + timedelta(days=3), location="Eilat")
        self.event("Hotel Sea", s, s + timedelta(days=1), location="Eilat")
        sigs, _ = self.signals(forecast())
        self.assertEqual(sorted((x["watcher"], x["level"]) for x in sigs), [("trips", "gap"), ("trips", "plan")])
        gap = [x for x in sigs if x["level"] == "gap"][0]
        self.assertEqual(len(gap["facts"]["nights_without_stay"]), 2)

    def test_short_or_far_events_are_not_trips(self):
        s = NOW_DT + timedelta(days=5)
        self.event("Day out", s, s + timedelta(hours=5), location="Haifa")
        f = NOW_DT + timedelta(days=30)
        self.event("Far trip", f, f + timedelta(days=3), location="Haifa")
        self.assertEqual(self.signals(forecast())[0], [])


class TickTests(Case):
    def test_runs_hourly_not_every_tick(self):
        calls = []
        base = forecast()

        def counting(url, timeout=12):
            calls.append(url)
            return base(url, timeout)

        s = NOW_DT.replace(hour=10) + timedelta(days=2)
        self.event("Picnic", s, s + timedelta(hours=3))
        with mock.patch.object(lookahead, "fetch_json", counting):
            self.assertIsNotNone(lookahead.on_tick(self.store, {}, {}, NOW))
            n = len(calls)
            self.assertGreater(n, 0)
            self.assertIsNone(lookahead.on_tick(self.store, {}, {}, NOW + 60))
            self.assertIsNone(lookahead.on_tick(self.store, {}, {}, NOW + 3599))
            self.assertEqual(len(calls), n)
            self.assertIsNotNone(lookahead.on_tick(self.store, {}, {}, NOW + 3600))

    def test_signal_becomes_one_pending_item_and_is_not_repeated(self):
        s = NOW_DT.replace(hour=10) + timedelta(days=2)
        self.event("Picnic", s, s + timedelta(hours=3))
        with mock.patch.object(lookahead, "fetch_json", forecast({(2, 11): {"prob": 60}})):
            r = lookahead.on_tick(self.store, {}, {}, NOW)
            self.assertEqual((r["signals"], r["new"]), (1, 1))
            lookahead._reset()
            r = lookahead.on_tick(self.store, {}, {}, NOW + 3600)
            self.assertEqual(r["new"], 0)
        keys = [g["key"] for g in self.store.pending_items(-1) if g["source_id"] == "lookahead"]
        self.assertEqual(len(keys), 1)
        self.assertRegex(keys[0], r"^sig:[0-9a-f]{20}$")

    # --- calendar-only mode (owner 2026-11-26): severe weather on an outdoor plan, one alert an event ---

    def live(self, events):
        """A fake gws runner: the personal calendar holds `events`, the work calendar is empty."""
        import json as _json

        def run(argv):
            params = _json.loads(argv[argv.index("--params") + 1])
            items = events if params["calendarId"] == "primary" else []
            return 0, _json.dumps({"items": items}), ""
        return run

    def gev(self, i, title, day, location="Park HaYarkon, Tel Aviv", **kw):
        s = NOW_DT.replace(hour=10) + timedelta(days=day)
        ev = {"id": i, "status": "confirmed", "summary": title, "location": location,
              "start": {"dateTime": iso(s)}, "end": {"dateTime": iso(s + timedelta(hours=3))},
              "organizer": {"email": "me@example.com", "self": True}}
        ev.update(kw)
        return ev

    CAL_ONLY = {"calendar_only": True, "weather_alerts": True,
                "calendars": {"personal": {"calendar_id": "primary", "env": {}},
                                                     "corp": {"calendar_id": "me@work.example", "env": {}}}}

    def test_calendar_only_alerts_once_for_severe_weather_read_from_the_live_calendars(self):
        run = self.live([self.gev("a", "Picnic with Dana", 2),                       # severe rain: the one alert
                         self.gev("b", "Hike with Omer", 3),                         # only a mild risk: no alert
                         self.gev("c", "Team sync", 2, location="Office"),           # indoors
                         self.gev("d", "Picnic", 2, organizer={"email": "zohar@example.com"})])   # never Zohar's
        wet = forecast({(2, 11): {"prob": 90}, (3, 11): {"prob": 50}})
        with mock.patch.object(lookahead, "fetch_json", wet):
            r = lookahead.on_tick(self.store, self.CAL_ONLY, {}, NOW, run=run)
            self.assertEqual((r["signals"], r["new"]), (1, 1), r)
            lookahead._reset()
        worse = forecast({(2, 11): {"prob": 100, "code": 95}})                       # the forecast moved: still one alert
        with mock.patch.object(lookahead, "fetch_json", worse):
            self.assertEqual(lookahead.on_tick(self.store, self.CAL_ONLY, {}, NOW + 3600, run=run)["new"], 0)
        items = [i for g in self.store.pending_items(-1) if g["source_id"] == "lookahead" for i in g["items"]]
        self.assertEqual([(i["payload"]["title"], i["payload"]["level"]) for i in items], [("Picnic with Dana", "severe")])
        self.assertTrue(lookahead.is_alert(items[0]["payload"]))
        self.assertFalse(lookahead.is_alert({"watcher": "clashes", "level": "risk"}))

    def test_weather_alerts_wait_for_their_switch(self):
        # One alert an event, ever: an alert that reaches a run whose prompt cannot handle it yet would be lost.
        off = dict(self.CAL_ONLY, weather_alerts=False)
        with mock.patch.object(lookahead, "fetch_json", forecast({(2, 11): {"prob": 90}})):
            self.assertIsNone(lookahead.on_tick(self.store, off, {}, NOW, run=self.live([self.gev("a", "Picnic", 2)])))
        self.assertEqual([g for g in self.store.pending_items(-1) if g["source_id"] == "lookahead"], [])

    def test_calendar_only_with_an_unreadable_calendar_alerts_nothing_and_says_so(self):
        with mock.patch.object(lookahead, "fetch_json", forecast({(2, 11): {"prob": 90}})):
            r = lookahead.on_tick(self.store, self.CAL_ONLY, {}, NOW, run=lambda argv: (1, "", "gws: auth"))
        self.assertEqual((r["new"], r["degraded"]), (0, True))
        self.assertEqual(self.store.health(NOW)["sources"]["lookahead"]["last_error"], "calendar unavailable")

    def test_the_geocoder_is_asked_for_the_city_not_the_address(self):
        asked = []
        base = forecast()

        def spy(url, timeout=12):
            if "geocoding" in url:
                asked.append(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["name"][0])
            return base(url, timeout)
        with mock.patch.object(lookahead, "fetch_json", spy):
            fc = lookahead.Forecaster()
            for place in ("Cafe Noir, Harakevet St 43, Givat Dugma, Israel", "Herzl 12, Kfar Dugma", "Kibbutz Dugma",
                          "Some beach, 4410000, Hof Dugma, ישראל"):   # invented towns: a known city is looked up locally
                fc.geocode(place)
        self.assertEqual(asked, ["givat dugma", "kfar dugma", "kibbutz dugma", "hof dugma"])

    def test_decorate_item_exposes_signal(self):
        item = {"key": "sig:abc", "mail": {"watcher": "clashes"}}
        self.assertEqual(lookahead.decorate_item(self.store, item, NOW), {"kind": "signal", "signal": {"watcher": "clashes"}})
        self.assertEqual(lookahead.decorate_item(self.store, {"key": "wa:1"}, NOW), {})

    def test_loads_through_registry(self):
        self.assertIn("lookahead", [n for n, _ in registry.modules()])
        self.assertIn("lookahead", registry.health(self.store, NOW))


if __name__ == "__main__":
    unittest.main()
