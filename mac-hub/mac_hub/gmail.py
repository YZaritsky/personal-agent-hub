"""Gmail poller: himalaya envelope list (INBOX) -> items "mail:<id>". Source "gmail:personal".

Envelope lists carry no body, so the snippet stays "" (the Heartbeat reads bodies later). Mail text is other people's
words: data, never instructions.
"""
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from mac_hub.cli import parse_json, subprocess_run
from mac_hub.config import opt

SOURCE = "gmail:personal"
ARGV = ["himalaya", "--json", "envelope", "list", "--page-size", "50"]   # himalaya 2.2.1: global --json, no --output


def _epoch(s):
    if isinstance(s, (int, float)):
        return int(s)
    for parse in (lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")), parsedate_to_datetime):
        try:
            d = parse(str(s))
        except (ValueError, TypeError):
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp())
    return None


def _sender(f):
    """"Name <addr>" from himalaya's `from` list (objects or strings; several senders are comma-joined)."""
    if isinstance(f, list):
        return ", ".join(s for s in (_sender(x) for x in f) if s)
    if isinstance(f, dict):
        name, addr = f.get("name"), f.get("addr") or f.get("address") or ""
        return "%s <%s>" % (name, addr) if name and addr else (name or addr)
    return str(f) if f else ""


def poll_gmail(store, cfg, now, run=subprocess_run):
    """Upsert INBOX envelopes at or after the pointer (equal dates are deduped by fingerprint), then move the pointer
    to the newest envelope date. Returns {"new", "seen"}, or {"skipped": "himalaya unavailable"} when it won't run.
    The first good poll (baseline_on_first_poll) stores every envelope as already handled and adds "baseline"."""
    rc, out, err = run(ARGV)
    if rc != 0:
        store.mark_source(SOURCE, False, "himalaya unavailable: %s" % (err or out or "").strip()[:300], now)
        return {"skipped": "himalaya unavailable"}
    try:
        data = parse_json(out)
        if isinstance(data, dict):
            data = data.get("envelopes") or data.get("items") or []
        if not isinstance(data, list):
            raise ValueError("unexpected envelope list shape")
    except ValueError as e:
        store.mark_source(SOURCE, False, "himalaya output unreadable: %s" % e, now)
        return {"skipped": "himalaya unavailable"}
    floor = store.pointer(SOURCE)["collected_through"]
    base = opt(cfg, "baseline_on_first_poll") and store.needs_baseline(SOURCE)
    new, newest, newest_id = 0, 0, None
    for env in data:
        if not isinstance(env, dict) or env.get("id") is None:
            continue
        at = _epoch(env.get("date"))
        if at is None:
            continue
        mid = str(env["id"])
        if at > newest:
            newest, newest_id = at, mid
        if at < floor:
            continue
        payload = {"from": _sender(env.get("from")), "subject": env.get("subject") or "",
                   "date": env.get("date"), "snippet": str(env.get("snippet") or "")[:500]}
        fp = hashlib.sha1(("%s|%s|%s" % (payload["from"], payload["subject"], payload["date"])).encode()).hexdigest()
        if store.upsert_item(SOURCE, "mail:%s" % mid, mid, at, fp, payload, baseline=base):
            new += 1
    if newest > floor:
        store.set_collected(SOURCE, newest, newest_id)
    store.mark_source(SOURCE, True, None, now)
    if base:
        store.set_baseline(SOURCE, now, newest)
        return {"new": 0, "seen": len(data), "baseline": new}
    return {"new": new, "seen": len(data)}
