"""Look-ahead signals: the hub watches the week for what the owner would want to hear before it happens.

A port of hermes/apollo-gateway/apollo_gateway/lookahead (watchers, weather, inputs) onto the hub's own calendar items.
Once an hour `on_tick` reads the stored `cal:*` items (personal and Corp; Zohar's calendar and workingLocation events are
never inputs), runs three watchers and upserts one item per signal: source "lookahead", key "sig:<signal_id>",
fingerprint = sha1(level + facts). A new signal, a level that rises or facts that change put the item in the next
batch; the same facts and level again do not (facts carry bucketed numbers, never the days left, so a 1 % forecast
wiggle or a new day is not news).

Watchers:
  weather vs outdoor plans  an event with a place and an outdoor word, within 7 days: rain >= 40 %, >= 30 C, <= 15 C,
                            and wind >= 40 km/h for a beach plan, during the event's hours (all-day: 08:00-20:00).
                            level "severe" (thunderstorm, rain >= 80 %, wind >= 55 km/h at the beach) else "risk".
  clashes                   two timed events that overlap; tentative, all-day, workingLocation and 20 h+ (stay/trip)
                            events are not conflicts ("risk").
  trips                     an event of 20 h or more with a place, 2-21 days ahead ("plan"), and "gap" when a lodging
                            event overlaps the trip but leaves nights uncovered.
Not ported: birthdays/occasions, deadlines, documents, plan-not-confirmed, week-ahead. Birthdays came from Hermes's
context.json (the build-context job): to confirm on the Mac; until then they are left out (Google "Birthdays" via gws is
the fallback to build next). Forecast: Open-Meteo, no key, TLS through wake.ssl_context(). A forecast that cannot be
fetched marks source "lookahead" degraded in health(); it never raises.
Config keys: none. Record: docs/decisions/2026-11-10-lookahead-signals-in-the-hub.md.

Calendar-only mode (owner 2026-11-26, "weather on outdoor plans"): the hub stores no calendar items there, so the
hourly check reads both calendars directly (the next 7 days, read-only, the same Zohar filters) and runs ONLY the
weather watcher, and only its "severe" level becomes an item. One alert an event, ever: an event that already has a
signal item is skipped, so a forecast that keeps moving is not news twice. The clash and trip watchers stay off.
The geocoder (Open-Meteo, no key) is asked for the city only: of a place like "Cafe X, Some St 4, Ramat Gan, Israel"
it gets "ramat gan", never the street or the venue; a place with a single part is sent as it is.
"""
import hashlib
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import calendars
from .cli import subprocess_run

TZ = ZoneInfo("Asia/Jerusalem")
SOURCE = "lookahead"
EVERY_SECONDS = 3600
HORIZON_DAYS = 7
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
RAIN_PROB, SEVERE_RAIN_PROB = 40, 80   # %
HEAT_C, COLD_C = 30.0, 15.0
WIND_KMH, SEVERE_WIND_KMH = 40.0, 55.0
STORM_CODES = {95, 96, 99}
SKIP_WORDS = ("zohar", "זוהר")
HEBREW = re.compile(r"[֐-׿]")

OUTDOOR = ["picnic", "beach", "park", "hike", "hiking", "bbq", "barbecue", "outdoor", "run ", "running", "marathon", "bike",
           "cycling", "festival", "open-air", "garden", "camping", "trip", "tour", "market", "zoo", "football", "soccer",
           "tennis", "padel", "surf", "kayak", "sailing", "rooftop",
           "פיקניק", "חוף", "ים ", "פארק", "טיול", "על האש", "מנגל", "ריצה", "מרתון", "אופניים", "פסטיבל", "גינה",
           "קמפינג", "שוק", "גן חיות", "כדורגל", "טניס", "פאדל", "גלישה", "קיאק", "שייט", "סיור", "גג", "בחוץ"]
BEACH = ["beach", "surf", "kayak", "sailing", "חוף", "ים ", "הים", "גלישה", "קיאק", "שייט"]
LODGING = ["hotel", "airbnb", "hostel", "check-in", "stay at", "מלון", "צימר", "אכסניה", "לינה", "צ'ק אין"]
PLACES = {  # fallback when the network is down: name (lower case) -> (lat, lon)
    "tel aviv": (32.0853, 34.7818), "תל אביב": (32.0853, 34.7818), "jerusalem": (31.7683, 35.2137), "ירושלים": (31.7683, 35.2137),
    "haifa": (32.7940, 34.9896), "חיפה": (32.7940, 34.9896), "herzliya": (32.1663, 34.8436), "הרצליה": (32.1663, 34.8436),
    "ramat gan": (32.0684, 34.8248), "רמת גן": (32.0684, 34.8248), "givatayim": (32.0717, 34.8106), "גבעתיים": (32.0717, 34.8106),
    "ra'anana": (32.1848, 34.8713), "רעננה": (32.1848, 34.8713), "kfar saba": (32.1782, 34.9076), "כפר סבא": (32.1782, 34.9076),
    "netanya": (32.3215, 34.8532), "נתניה": (32.3215, 34.8532), "rishon lezion": (31.9730, 34.7925), "ראשון לציון": (31.9730, 34.7925),
    "eilat": (29.5577, 34.9519), "אילת": (29.5577, 34.9519), "beer sheva": (31.2518, 34.7913), "באר שבע": (31.2518, 34.7913),
    "tiberias": (32.7922, 35.5312), "טבריה": (32.7922, 35.5312), "dead sea": (31.5, 35.5), "ים המלח": (31.5, 35.5),
    "caesarea": (32.5, 34.9), "קיסריה": (32.5, 34.9),
}
_STATE = {"last": None}
_GEO = {}   # place text -> (lat, lon) | None, for this process


def fetch_json(url, timeout=12):
    """Parsed JSON of a GET. TLS verification stays on (wake.ssl_context finds the macOS bundle)."""
    from .wake import ssl_context
    req = urllib.request.Request(url, headers={"user-agent": "mac-hub/1"})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as r:
        return json.loads(r.read().decode("utf-8"))


# --- inputs: the hub's own calendar items ---

def _when(text):
    """(aware UTC datetime, all_day) of a gws start/end text; all-day dates are Jerusalem midnight. (None, False) if bad."""
    if not isinstance(text, str) or not text:
        return None, False
    try:
        if len(text) == 10:
            d = datetime.fromisoformat(text)
            return d.replace(tzinfo=TZ).astimezone(timezone.utc), True
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, False
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc), False


def _zohar(*texts):
    return any(w in (t or "").lower() for t in texts for w in SKIP_WORDS)


def _event(source_id, p):
    """One calendar payload as the watchers' dict, or None when it is no input (cancelled, working location, Zohar)."""
    if p.get("status") == "cancelled" or p.get("eventType") == "workingLocation":
        return None
    if _zohar(p.get("summary"), p.get("calendar"), source_id):
        return None
    s, all_day = _when(p.get("start"))
    e, _ = _when(p.get("end"))
    if not s or not e or e <= s:
        return None
    return {"id": "%s:%s" % (source_id, p.get("event_id")), "title": str(p.get("summary") or "")[:200],
            "start": s, "end": e, "all_day": all_day, "location": str(p.get("location") or "").strip()[:200],
            "tentative": p.get("status") == "tentative"}


def events(store):
    """The upcoming calendar items as dicts (id, title, start, end, all_day, location, tentative), earliest first."""
    with store._lock:
        rows = store._db.execute("SELECT source_id, payload FROM items WHERE source_id LIKE 'cal:%'").fetchall()
    out = []
    for source_id, body in rows:
        try:
            p = json.loads(body)
        except ValueError:
            continue
        ev = _event(source_id, p)
        if ev:
            out.append(ev)
    return sorted(out, key=lambda ev: ev["start"])


def live_events(cfg, now, run):
    """The next HORIZON_DAYS of his calendars read directly with gws (calendar-only mode keeps no calendar items).
    Zohar's calendar and events she organizes are left out. Raises RuntimeError when a calendar cannot be read."""
    out = []
    for name, spec in (cfg.get("calendars") or {}).items():
        if calendars._zohar(name, spec.get("calendar_id"), spec.get("summary")):
            continue
        for g in calendars._fetch(spec, calendars._iso(now), calendars._iso(now + HORIZON_DAYS * 86400), run):
            org = g.get("organizer") or {}
            if not g.get("id") or calendars._zohar(org.get("email"), org.get("displayName")):
                continue
            start, end = g.get("start") or {}, g.get("end") or {}
            ev = _event("cal:" + name, {"calendar": name, "event_id": g["id"], "summary": g.get("summary") or "",
                                        "start": start.get("dateTime") or start.get("date"),
                                        "end": end.get("dateTime") or end.get("date"), "location": g.get("location") or "",
                                        "status": g.get("status"), "eventType": g.get("eventType")})
            if ev:
                out.append(ev)
    return sorted(out, key=lambda ev: ev["start"])


def is_alert(payload):
    """True for the one kind of signal that reaches a run in calendar-only mode: severe weather on an outdoor plan."""
    return isinstance(payload, dict) and payload.get("watcher") == "weather_vs_plans" and payload.get("level") == "severe"


def _has(text, words):
    t = " " + (text or "").lower() + " "
    return any(w in t for w in words)


def _hours(ev):
    """The hours an event covers; an all-day event 08:00-20:00 Jerusalem on each day."""
    if not ev["all_day"]:
        return ev["start"], ev["end"]
    s = ev["start"].astimezone(TZ).replace(hour=8, minute=0, second=0, microsecond=0)
    e = (ev["end"] - timedelta(seconds=1)).astimezone(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    return s, e


def _facts(ev):
    return {"event_id": ev["id"], "title": ev["title"], "start": ev["start"].isoformat(), "end": ev["end"].isoformat(),
            "location": ev["location"], "all_day": ev["all_day"]}


# --- weather ---

COUNTRIES = ("israel", "ישראל", "il")


def _city(place):
    """The city of a comma-separated place: the last part that is not a country and holds no digit (a street number,
    a postal code). The street and the venue are never sent to the geocoder. One part only: that part."""
    parts = [p.strip() for p in (place or "").lower().split(",") if p.strip()]
    for p in reversed(parts[1:] if len(parts) > 1 else parts):
        if p not in COUNTRIES and not any(ch.isdigit() for ch in p):
            return p
    if len(parts) > 1:
        return ""   # no clean city part: nothing from a street address leaves the Mac (security review 07.12)
    first = parts[0] if parts else ""
    return "" if any(ch.isdigit() for ch in first) else first


class Forecaster:
    """Geocoding and hourly forecasts through `fetch_json` (looked up at call time, so tests can replace it)."""

    def __init__(self):
        self.failed = False
        self._fc = {}

    def geocode(self, place):
        key = (place or "").strip().lower()
        if not key:
            return None
        if key in _GEO:
            return _GEO[key]
        for name, coord in PLACES.items():
            if name in key:
                return coord
        first = _city(key)
        try:
            data = fetch_json(GEOCODE_URL + "?" + urllib.parse.urlencode({"name": first, "count": 1, "language": "he"}))
            res = (data or {}).get("results") or []
            coord = (float(res[0]["latitude"]), float(res[0]["longitude"])) if res else None
        except Exception:   # not cached, so the next hour retries; the forecast step marks the run degraded
            self.failed = True
            return None
        _GEO[key] = coord
        return coord

    def hourly(self, coord):
        """{"YYYY-MM-DDTHH" (UTC): {prob, temp, wind, code}} or {} when unavailable."""
        if not coord:
            return {}
        k = "%.2f,%.2f" % coord
        if k in self._fc:
            return self._fc[k]
        q = {"latitude": "%.4f" % coord[0], "longitude": "%.4f" % coord[1], "forecast_days": 16, "timezone": "UTC",
             "hourly": "precipitation_probability,temperature_2m,wind_speed_10m,weather_code"}
        try:
            h = fetch_json(FORECAST_URL + "?" + urllib.parse.urlencode(q))["hourly"]
            out = {t[:13]: {"prob": h["precipitation_probability"][i], "temp": h["temperature_2m"][i],
                            "wind": h["wind_speed_10m"][i], "code": h["weather_code"][i]} for i, t in enumerate(h["time"])}
        except Exception:
            self.failed = True
            out = {}
        self._fc[k] = out
        return out


def _hour_keys(start, end):
    t = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    while t < end:
        yield t.strftime("%Y-%m-%dT%H")
        t += timedelta(hours=1)


def risk(hourly, start, end, beach):
    """None, or {"level", "kinds", "worst"} for the hours [start, end)."""
    rows = [hourly[h] for h in _hour_keys(start, end) if h in hourly]
    if not rows:
        return None

    def nums(key):
        return [r[key] for r in rows if isinstance(r.get(key), (int, float))]

    prob, hot, cold, wind = max(nums("prob"), default=None), max(nums("temp"), default=None), min(nums("temp"), default=None), \
        max(nums("wind"), default=None)
    storm = any(r.get("code") in STORM_CODES for r in rows)
    kinds = (["storm"] if storm else []) + (["rain"] if prob is not None and prob >= RAIN_PROB else []) \
        + (["heat"] if hot is not None and hot >= HEAT_C else []) + (["cold"] if cold is not None and cold <= COLD_C else []) \
        + (["wind"] if beach and wind is not None and wind >= WIND_KMH else [])
    if not kinds:
        return None
    severe = storm or (prob or 0) >= SEVERE_RAIN_PROB or (beach and (wind or 0) >= SEVERE_WIND_KMH)
    worst = {"rain_prob": None if prob is None else int(prob // 10 * 10), "max_temp_c": None if hot is None else round(hot),
             "min_temp_c": None if cold is None else round(cold),
             "wind_kmh": None if wind is None or not beach else int(wind // 5 * 5), "storm": storm}
    return {"level": "severe" if severe else "risk", "kinds": kinds, "worst": worst}


# --- watchers ---

def _signal(watcher, subject, level, title, facts, days_ahead):
    return {"watcher": watcher, "subject": subject, "level": level, "title": title[:200], "facts": facts,
            "hebrew": bool(HEBREW.search(title or "")), "days_ahead": round(days_ahead, 1)}


def weather_vs_plans(evs, now_dt, fc):
    out = []
    for ev in evs:
        d = (ev["start"] - now_dt).total_seconds() / 86400
        if d < 0 or d > HORIZON_DAYS or not ev["location"] or ev["tentative"]:
            continue
        if not (_has(ev["title"], OUTDOOR) or _has(ev["location"], OUTDOOR)):
            continue
        s, e = _hours(ev)
        r = risk(fc.hourly(fc.geocode(ev["location"])), s, e, _has(ev["title"], BEACH) or _has(ev["location"], BEACH))
        if r:
            out.append(_signal("weather_vs_plans", ev["id"], r["level"], ev["title"], dict(_facts(ev), kinds=r["kinds"],
                                                                                          worst=r["worst"]), d))
    return out


def clashes(evs, now_dt):
    week = [ev for ev in evs if 0 <= (ev["start"] - now_dt).total_seconds() / 86400 <= HORIZON_DAYS
            and not ev["all_day"] and not ev["tentative"]
            and (ev["end"] - ev["start"]) < timedelta(hours=20)]   # a stay or a trip overlaps its own plans
    out = []
    for i, a in enumerate(week):
        for b in week[i + 1:]:
            if b["start"] < a["end"]:
                out.append(_signal("clashes", "overlap:%s|%s" % (a["id"], b["id"]), "risk", "%s / %s" % (a["title"], b["title"]),
                                   {"first": _facts(a), "second": _facts(b),
                                    "overlap_minutes": int((min(a["end"], b["end"]) - b["start"]).total_seconds() // 60)},
                                   (a["start"] - now_dt).total_seconds() / 86400))
    return out


def trips(evs, now_dt):
    lodging = [ev for ev in evs if _has(ev["title"], LODGING)]
    out = []
    for ev in evs:
        d = (ev["start"] - now_dt).total_seconds() / 86400
        if (ev["end"] - ev["start"]) < timedelta(hours=20) or not ev["location"] or ev["tentative"] or not 2 <= d <= 21 \
                or ev in lodging:
            continue
        facts = _facts(ev)
        out.append(_signal("trips", ev["id"], "plan", ev["title"], facts, d))
        covered = set()
        mine = [st for st in lodging if st["start"] < ev["end"] and st["end"] > ev["start"]]
        for st in mine:
            n = st["start"].astimezone(TZ).date()
            while n < st["end"].astimezone(TZ).date():
                covered.add(n)
                n += timedelta(days=1)
        nights, day = [], ev["start"].astimezone(TZ).date()
        while day < ev["end"].astimezone(TZ).date():
            nights.append(day)
            day += timedelta(days=1)
        missing = [n.isoformat() for n in nights if n not in covered]
        if mine and missing:
            out.append(_signal("trips", ev["id"] + ":lodging", "gap", ev["title"],
                               dict(facts, gap="lodging", nights_without_stay=missing), d))
    return out


def signals(store, now, fc=None):
    """All current signals (dicts) and the Forecaster used (its `failed` says whether a fetch failed)."""
    fc = fc or Forecaster()
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    evs = [ev for ev in events(store) if ev["end"] > now_dt]
    return weather_vs_plans(evs, now_dt, fc) + clashes(evs, now_dt) + trips(evs, now_dt), fc


def signal_id(watcher, subject):
    return hashlib.sha1(("%s|%s" % (watcher, subject)).encode("utf-8")).hexdigest()[:20]


def fingerprint(sig):
    return hashlib.sha1((sig["level"] + "|" + json.dumps(sig["facts"], sort_keys=True, ensure_ascii=False)).encode("utf-8")).hexdigest()


# --- registry hooks ---

def _weather_only(store, cfg, now, run):
    """Calendar-only mode: severe weather on an outdoor plan, read from the live calendars, one item an event."""
    try:
        evs = live_events(cfg, now, run)
    except RuntimeError:
        store.mark_source(SOURCE, False, "calendar unavailable", now)
        return {"signals": 0, "new": 0, "degraded": True}
    fc = Forecaster()
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    sigs = [s for s in weather_vs_plans([ev for ev in evs if ev["end"] > now_dt], now_dt, fc) if is_alert(s)]
    new = 0
    for s in sigs:
        sid = signal_id(s["watcher"], s["subject"])
        if store.has_item(SOURCE, sid):   # one alert an event: a forecast that moves again is not news twice
            continue
        store.upsert_item(SOURCE, "sig:" + sid, sid, now, fingerprint(s), s)
        new += 1
    store.mark_source(SOURCE, not fc.failed, "forecast unavailable" if fc.failed else None, now)
    return {"signals": len(sigs), "new": new, "degraded": fc.failed}


def on_tick(store, cfg, secrets, now, run=None):
    """Hourly (not every tick): upsert the signals as items; mark the source degraded when a forecast failed."""
    if _STATE["last"] is not None and now - _STATE["last"] < EVERY_SECONDS:
        return None
    _STATE["last"] = now
    if cfg.get("calendar_only"):
        if not cfg.get("weather_alerts"):   # off until the listener's prompt can turn the item into a push:
            return None                      # an event is alerted once, ever, so an unhandled item would be lost
        return _weather_only(store, cfg, now, run or subprocess_run)
    sigs, fc = signals(store, now)
    new = 0
    for s in sigs:
        sid = signal_id(s["watcher"], s["subject"])
        if store.upsert_item(SOURCE, "sig:" + sid, sid, now, fingerprint(s), s):
            new += 1
    if fc.failed:
        store.mark_source(SOURCE, False, "forecast unavailable", now)
    else:
        store.mark_source(SOURCE, True, None, now)
    return {"signals": len(sigs), "new": new, "degraded": fc.failed}


def decorate_item(store, item, now):
    """A signal item shows its payload as `signal` (the core's else-branch files it under `mail`)."""
    if str(item.get("key", "")).startswith("sig:") and isinstance(item.get("mail"), dict):
        return {"kind": "signal", "signal": item["mail"]}
    return {}


def health(store, now):
    s = store.health(now)["sources"].get(SOURCE) or {}
    return {"last_ok_at": s.get("last_ok_at"), "last_error": s.get("last_error"), "degraded_since": s.get("degraded_since")}


def _reset():
    _STATE["last"] = None
    _GEO.clear()

