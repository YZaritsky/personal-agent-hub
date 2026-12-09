"""Grade a test batch against the `expect` block of a fixture (fixtures/<name>.json). Read-only, offline.

    python3 -m mac_hub.evals listener <batch_id>

A decided test batch leaves, per chat key, an outcome (`calendar`, `none`, `watching`, `already_handled`) and, for a
change, a dry-run action (kind event_create / event_move / event_cancel, test=1) whose `after` holds the event. `expect`
per key: op (create | move | cancel | vote | none), voted (the options of a poll vote), optional date "MM-DD", weekday (0 = Monday), time "HH:MM" (Israel time),
repeat, tentative (true: agreed but not final), guests (number invited), why (the reason the chat is in the fixture; for a miss, the date it was found).
Every confirmed miss becomes one more chat in the fixture with its `expect`; the review logs it with hub_review_log
(kind miss) and sets it done once this grader passes with the new chat.
"""
import json
import os
import sys
from datetime import datetime

from mac_hub import actions
from mac_hub.actions import TZ

FIXTURES = actions.FIXTURES
OPS = {"event_create": "create", "event_move": "move", "event_cancel": "cancel", "poll_vote": "vote"}


def load_expect(name):
    with open(os.path.join(FIXTURES, name + ".json")) as f:
        return json.load(f).get("expect") or {}


def _decided(store, batch_id):
    """{key: {"op", "after"}} for a batch: its dry-run actions, else "none"."""
    with store._lock:
        acts = store._db.execute("SELECT kind, key, after FROM actions WHERE batch_id=? AND test=1 ORDER BY at, rowid",
                                 (batch_id,)).fetchall()
        outs = store._db.execute("SELECT o.key, o.outcome FROM outcomes o JOIN batches b ON b.id=o.batch_id WHERE b.bid=?", (batch_id,)).fetchall()
    res = {k: {"op": "none", "after": {}, "outcome": o} for k, o in outs}
    for kind, key, after in acts:
        if kind in OPS:
            res[key] = {"op": OPS[kind], "after": json.loads(after) if after else {}, "outcome": "calendar"}
    return res


def grade(expect, decided):
    """[(key, ok, what)] for each expected chat."""
    rows = []
    for key, want in sorted(expect.items()):
        got = decided.get(key)
        if got is None:
            rows.append((key, False, "no outcome for this chat"))
            continue
        problems = []
        if got["op"] != want["op"]:
            problems.append("op %s, expected %s" % (got["op"], want["op"]))
        else:
            after = got["after"] or {}
            start = None
            if after.get("start"):
                start = datetime.fromisoformat(after["start"]).astimezone(TZ)
            if "time" in want and (start is None or start.strftime("%H:%M") != want["time"]):
                problems.append("time %s, expected %s" % (start and start.strftime("%H:%M"), want["time"]))
            if "weekday" in want and (start is None or start.weekday() != want["weekday"]):
                problems.append("weekday %s, expected %s" % (start and start.weekday(), want["weekday"]))
            if "date" in want and (start is None or start.strftime("%m-%d") != want["date"]):
                problems.append("date %s, expected %s" % (start and start.strftime("%m-%d"), want["date"]))
            if "repeat" in want and after.get("repeat") != want["repeat"]:
                problems.append("repeat %s, expected %s" % (after.get("repeat"), want["repeat"]))
            if "tentative" in want and bool(after.get("tentative")) != want["tentative"]:
                problems.append("tentative %s, expected %s" % (bool(after.get("tentative")), want["tentative"]))
            if "voted" in want and sorted(after.get("voted") or []) != sorted(want["voted"]):
                problems.append("voted %s, expected %s" % (after.get("voted"), want["voted"]))
            if "guests" in want and len(after.get("guests") or []) != want["guests"]:
                problems.append("%d guests, expected %d" % (len(after.get("guests") or []), want["guests"]))
        rows.append((key, not problems, "; ".join(problems) or "ok"))
    return rows


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python3 -m mac_hub.evals <fixture> <batch_id>", file=sys.stderr)
        return 2
    from mac_hub.store import Store
    store = Store(os.path.expanduser("~/.mac-hub/state.sqlite"))
    rows = grade(load_expect(argv[0]), _decided(store, argv[1]))
    for key, ok, what in rows:
        print("%s  %s  %s" % ("PASS" if ok else "FAIL", key, what))
    print("%d/%d passed" % (sum(1 for _, ok, _ in rows if ok), len(rows)))
    return 0 if all(ok for _, ok, _ in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
