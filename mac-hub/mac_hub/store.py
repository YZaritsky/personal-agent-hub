"""The hub's SQLite state: read pointers, collected items, batches, outcomes, fires, source health.

Times are epoch seconds (UTC). One connection per Store (so ":memory:" works in tests); file stores use WAL.

Baseline: a source's first good poll stores what it sees with `items.baseline = 1` (never pending, never batched) and
sets `sources.baseline_at`, so the install does not turn the whole history into a live batch.

Offers (Task 8b): every claim and every accepted wake fire (HTTP 2xx) of a batch adds one to `batches.offers` and sets
`batches.last_offer_at`. Once a batch has `max_offers` offers and its last offer is `redeliver_minutes` old without an
ack, it gets `failed_at`: never claimed or fired again, its items stay out of new batches, and it is listed in
health()["failed_batches"]. A run woken by the last fire may still claim the batch while that fire is fresh.

Failed batches (H2, 2026-11-11): each failure records `fail_reason` (never claimed / claimed but never acked / the
last refused ack's missing_keys / merged into a failed claim). The next claim after a failure is `redeliver_minutes`
old revives it (failed_at cleared, one offer left, `retries` + 1) up to `failed_retries` times, so it is offered again
by the next wake's get_batch; a retried batch never wakes the Heartbeat by itself (redeliverable_batch skips it).

Lesson keys (H1, 2026-11-11): lesson_key() turns any id a run sends (dashed uuid, bare hex, Notion URL) into one key:
the last path segment without dashes, lowercased, only if exactly 32 hex characters. Rows written before H1 keep
their raw text and are merged when read; ids that are no lesson key (test ids, cut-off URLs) are lessons_read_other().
"""
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from . import registry

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  source_id TEXT PRIMARY KEY,
  collected_through INTEGER NOT NULL DEFAULT 0, collected_id TEXT, handled_through INTEGER NOT NULL DEFAULT 0,
  last_ok_at INTEGER, last_error TEXT, degraded_since INTEGER);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, key TEXT NOT NULL, native_id TEXT NOT NULL,
  at INTEGER NOT NULL, fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
  UNIQUE(source_id, native_id));
CREATE INDEX IF NOT EXISTS items_key ON items(key, at);
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, offered_at INTEGER, acked_at INTEGER,
  item_ids TEXT NOT NULL DEFAULT '[]', bid TEXT);
CREATE TABLE IF NOT EXISTS outcomes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, key TEXT, outcome TEXT NOT NULL, detail TEXT,
  at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fires(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, reason TEXT, ok INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS lesson_reads(lesson_id TEXT NOT NULL, batch_id TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS lesson_reads_at ON lesson_reads(at);
"""
LESSONS_WINDOW = 30 * 86400   # health()["lessons_read"] looks back this far
LEGACY_FAIL_REASON = "unknown (failed before 11.11, when reasons were first recorded)"
_HEX32 = re.compile(r"[0-9a-f]{32}")
_TZ = ZoneInfo("Asia/Jerusalem")


def lesson_key(raw):
    """The one key of a Notion lesson id in any shape, or None when it is not one (test ids, cut-off URLs)."""
    seg = str(raw).split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    key = seg.replace("-", "").lower()
    return key if _HEX32.fullmatch(key) else None


def _hm(epoch):
    return datetime.fromtimestamp(epoch, _TZ).strftime("%d.%m %H:%M %Z") if epoch else "?"


class Store:
    def __init__(self, path):
        if path != ":memory:":
            path = os.path.expanduser(path)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        # Migration: `batches.bid` (the public "b_<time>_<hex>" id) was added in Task 6.
        if "bid" not in [r[1] for r in self._db.execute("PRAGMA table_info(batches)")]:
            self._db.execute("ALTER TABLE batches ADD COLUMN bid TEXT")
        # Migration: `fires` gained task / status / batch in Task 7.
        have = [r[1] for r in self._db.execute("PRAGMA table_info(fires)")]
        for col in ("task", "status", "batch"):
            if col not in have:
                self._db.execute("ALTER TABLE fires ADD COLUMN %s TEXT" % col)
        self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS batches_bid ON batches(bid)")
        # Migration (final review, 2026-11-09): first-poll baseline and failed batches.
        legacy_failed = False
        for table, col, decl in (("items", "baseline", "INTEGER NOT NULL DEFAULT 0"), ("sources", "baseline_at", "INTEGER"),
                                 ("batches", "offers", "INTEGER NOT NULL DEFAULT 0"), ("batches", "failed_at", "INTEGER"),
                                 # Task 8b: the time of the last claim or accepted fire (fires count as offers too).
                                 ("batches", "last_offer_at", "INTEGER"),
                                 # Track 0: a test batch (hub_test_batch) never moves a pointer and is never claimed.
                                 ("batches", "test", "INTEGER NOT NULL DEFAULT 0"),
                                 # 2026-11-10: a backlog is claimed as ONE merged claim; the absorbed batches point
                                 # at the primary one (the id the run sees) and follow it: claim, offers, ack, failure.
                                 ("batches", "merged_into", "TEXT"),
                                 # H2 (2026-11-11): why a batch failed, how often it was revived, the last refused ack.
                                 ("batches", "fail_reason", "TEXT"), ("batches", "retries", "INTEGER NOT NULL DEFAULT 0"),
                                 ("batches", "ack_refused", "TEXT")):
            if col not in [r[1] for r in self._db.execute("PRAGMA table_info(%s)" % table)]:
                self._db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))
                legacy_failed = legacy_failed or col == "fail_reason"
        if legacy_failed:   # batches failed before reasons existed: say so, and allow them one retry
            self._db.execute("UPDATE batches SET fail_reason=?, retries=1 WHERE failed_at IS NOT NULL AND acked_at IS NULL",
                             (LEGACY_FAIL_REASON,))
        for name, schema in registry.module_schemas():   # the track modules' tables; a broken one is skipped
            try:
                self._db.executescript(schema)
            except sqlite3.Error as e:
                print("mac-hub registry: SCHEMA of module %s skipped (%s)" % (name, type(e).__name__),
                      file=sys.stderr, flush=True)

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- pointers ---

    def pointer(self, source_id):
        with self._lock:
            r = self._db.execute(
                "SELECT collected_through, collected_id, handled_through FROM sources WHERE source_id=?",
                (source_id,)).fetchone()
        if r is None:
            return {"collected_through": 0, "collected_id": None, "handled_through": 0}
        return {"collected_through": r[0], "collected_id": r[1], "handled_through": r[2]}

    def _ensure(self, source_id):
        self._db.execute("INSERT OR IGNORE INTO sources(source_id) VALUES(?)", (source_id,))

    def set_collected(self, source_id, through, last_id):
        with self._lock:
            self._ensure(source_id)
            self._db.execute("UPDATE sources SET collected_through=?, collected_id=? WHERE source_id=?",
                             (through, last_id, source_id))

    def set_handled(self, source_id, through):
        with self._lock:
            self._ensure(source_id)
            self._db.execute("UPDATE sources SET handled_through=? WHERE source_id=?", (through, source_id))

    def needs_baseline(self, source_id):
        """True on a source's first good poll: no baseline yet, no collected pointer and no items."""
        with self._lock:
            r = self._db.execute("SELECT baseline_at, collected_through FROM sources WHERE source_id=?",
                                 (source_id,)).fetchone()
            if r is not None and (r[0] is not None or r[1]):
                return False
            return self._db.execute("SELECT 1 FROM items WHERE source_id=? LIMIT 1", (source_id,)).fetchone() is None

    def set_baseline(self, source_id, now, through):
        """Record the first good poll; handled_through moves to `through` (the newest item seen), never backwards."""
        with self._lock:
            self._ensure(source_id)
            self._db.execute("UPDATE sources SET baseline_at=?, handled_through=MAX(handled_through, ?) WHERE source_id=?",
                             (now, through or 0, source_id))

    # --- items ---

    def upsert_item(self, source_id, key, native_id, at, fingerprint, payload, baseline=False):
        """True when the item is new or its fingerprint changed; False for an identical native_id+fingerprint.
        A changed item gets a fresh row id, so it is pending again even if its old version was in an acked batch.
        `baseline=True` stores it as already handled (the first poll): it is never pending."""
        body = json.dumps(payload, sort_keys=True)
        with self._lock:
            r = self._db.execute("SELECT fingerprint FROM items WHERE source_id=? AND native_id=?",
                                 (source_id, native_id)).fetchone()
            if r is not None and r[0] == fingerprint:
                return False
            self._db.execute("BEGIN")
            try:
                if r is not None:
                    self._db.execute("DELETE FROM items WHERE source_id=? AND native_id=?", (source_id, native_id))
                self._db.execute(
                    "INSERT INTO items(source_id, key, native_id, at, fingerprint, payload, baseline) VALUES(?,?,?,?,?,?,?)",
                    (source_id, key, native_id, at, fingerprint, body, 1 if baseline else 0))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return True

    def has_item(self, source_id, native_id):
        with self._lock:
            return self._db.execute("SELECT 1 FROM items WHERE source_id=? AND native_id=?",
                                    (source_id, native_id)).fetchone() is not None

    def pending_items(self, limit_per_key, exclude_open=False):
        """Items not yet included in any ACKED batch, grouped by `key`.

        Returns a list of {key, source_id, total, items: [{native_id, at, fingerprint, payload}]}.
        `items` holds the newest `limit_per_key` of that key (oldest first within the key); `total` counts all of
        the key's pending items, so a batch can report `skipped = total - len(items)`. Groups are ordered by their
        oldest pending item first. An item in a batch that was offered but not acked is still pending, unless
        `exclude_open=True` (used when cutting a batch: items already in an open batch are not offered twice).
        Each item also carries its row `id`. Baseline items, items of failed batches and items of a test batch are
        never pending."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, source_id, key, native_id, at, fingerprint, payload FROM items WHERE baseline=0 "
                "ORDER BY at, id").fetchall()
            acked = set()
            # The items of a test batch belong to that batch only: they are never pending for a real one
            # (2026-11-16: a fixture cut with hub_test_batch reached the Heartbeat as a real chat and made an event).
            q = "SELECT item_ids FROM batches WHERE test=1 OR " + (
                "1=1" if exclude_open else "acked_at IS NOT NULL OR failed_at IS NOT NULL")
            for (ids,) in self._db.execute(q):
                acked.update(json.loads(ids))
        groups = {}
        for id_, source_id, key, native_id, at, fp, payload in rows:
            if id_ in acked:
                continue
            g = groups.setdefault(key, {"key": key, "source_id": source_id, "items": []})
            g["items"].append({"id": id_, "native_id": native_id, "at": at, "fingerprint": fp, "payload": json.loads(payload)})
        out = []
        for g in groups.values():   # dict order = order of each key's oldest item
            g["total"] = len(g["items"])
            if limit_per_key >= 0:
                g["items"] = g["items"][-limit_per_key:] if limit_per_key else []
            out.append(g)
        return out

    # --- batches ---

    def add_batch(self, bid, created_at, item_ids, test=False):
        """A test batch is read by id only: never claimed, redelivered, counted open or cut around, and its ack
        moves no pointer."""
        with self._lock:
            self._db.execute("INSERT INTO batches(created_at, item_ids, bid, test) VALUES(?,?,?,?)",
                             (created_at, json.dumps(item_ids), bid, 1 if test else 0))

    def is_test_batch(self, bid):
        with self._lock:
            r = self._db.execute("SELECT test FROM batches WHERE bid=?", (bid,)).fetchone()
        return bool(r and r[0])

    def last_batch_at(self):
        with self._lock:
            return self._db.execute("SELECT MAX(created_at) FROM batches WHERE test=0").fetchone()[0]

    def get_batch_row(self, bid=None):
        """The batch with public id `bid`, or (None) the oldest unacked one, as a dict; None if there is none.
        `item_ids` also holds the items of the batches merged into it (still open, not failed), `merged` their ids."""
        with self._lock:
            if bid is None:
                r = self._db.execute("SELECT bid, created_at, offered_at, acked_at, item_ids FROM batches "
                                     "WHERE acked_at IS NULL AND test=0 AND merged_into IS NULL "
                                     "ORDER BY id LIMIT 1").fetchone()
            else:
                r = self._db.execute("SELECT bid, created_at, offered_at, acked_at, item_ids FROM batches "
                                     "WHERE bid=?", (bid,)).fetchone()
            if r is None:
                return None
            ids, merged = json.loads(r[4]), []
            for mb, mids in self._db.execute("SELECT bid, item_ids FROM batches WHERE merged_into=? AND acked_at IS NULL "
                                             "AND failed_at IS NULL ORDER BY id", (r[0],)):
                merged.append(mb)
                ids = ids + json.loads(mids)
        return {"bid": r[0], "created_at": r[1], "offered_at": r[2], "acked_at": r[3], "item_ids": sorted(set(ids)),
                "merged": merged}

    def claimable_batches(self, now, redeliver_seconds, exclude):
        """[(bid, item_ids)] oldest first: open batches (not test, failed or merged) never claimed or whose claim is
        at least `redeliver_seconds` old, other than `exclude`."""
        with self._lock:
            rows = self._db.execute(
                "SELECT bid, item_ids FROM batches WHERE acked_at IS NULL AND failed_at IS NULL AND test=0 "
                "AND merged_into IS NULL AND bid!=? AND (offered_at IS NULL OR offered_at<=?) ORDER BY id",
                (exclude, now - redeliver_seconds)).fetchall()
        return [(b, json.loads(ids)) for b, ids in rows]

    def absorb(self, primary, bids, now):
        """Merge `bids` into the claim of `primary`: they count one claim now and follow it from here on."""
        with self._lock:
            self._db.executemany(
                "UPDATE batches SET merged_into=?, offered_at=?, last_offer_at=?, offers=offers+1 WHERE bid=? "
                "AND acked_at IS NULL AND failed_at IS NULL AND merged_into IS NULL",
                [(primary, now, now, b) for b in bids])

    def fail_exhausted(self, now, redeliver_seconds, max_offers):
        """Mark failed every unacked batch with `max_offers` offers (claims + accepted fires) whose last offer is at
        least `redeliver_seconds` old, with its `fail_reason`. Returns how many it marked. Batches merged into a failed
        one fail with it."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, bid, offers, offered_at, last_offer_at, ack_refused FROM batches WHERE acked_at IS NULL "
                "AND failed_at IS NULL AND test=0 AND offers>=? AND COALESCE(last_offer_at, offered_at, created_at)<=? "
                "ORDER BY merged_into IS NOT NULL, id", (max_offers, now - redeliver_seconds)).fetchall()   # claims first
            n = 0
            for id_, bid, offers, offered_at, last_offer_at, refused in rows:
                if offered_at is None:
                    why = "woken %d times, never claimed (no run called hub_get_batch); last fire %s" % (
                        offers, _hm(last_offer_at))
                else:
                    why = "offered %d times, last claimed %s, never acked" % (offers, _hm(offered_at))
                    why += " (last ack refused: %s)" % refused if refused else " (no hub_ack_batch call reached the hub)"
                n += self._db.execute("UPDATE batches SET failed_at=?, fail_reason=? WHERE id=? AND failed_at IS NULL",
                                      (now, why, id_)).rowcount   # already failed with its claim: keeps that reason
                n += self._db.execute("UPDATE batches SET failed_at=?, fail_reason=? WHERE merged_into=? AND acked_at IS NULL "
                                      "AND failed_at IS NULL", (now, "merged into %s, which failed: %s" % (bid, why), bid)).rowcount
            return n

    def revive_failed(self, now, redeliver_seconds, max_offers, max_retries):
        """Give every failed, unacked batch whose failure is at least `redeliver_seconds` old and that has fewer than
        `max_retries` retries one more offer: failed_at cleared, offers = max_offers - 1, retries + 1, no longer
        merged (the claim merges again). Returns the revived bids, oldest first."""
        with self._lock:
            bids = [r[0] for r in self._db.execute(
                "SELECT bid FROM batches WHERE failed_at IS NOT NULL AND failed_at<=? AND acked_at IS NULL AND test=0 "
                "AND retries<? ORDER BY id", (now - redeliver_seconds, max_retries))]
            self._db.executemany(
                "UPDATE batches SET failed_at=NULL, merged_into=NULL, offers=?, retries=retries+1 WHERE bid=?",
                [(max(max_offers - 1, 0), b) for b in bids])
            return bids

    def note_refused_ack(self, bid, now, missing):
        """An ack that changed nothing (keys missing): kept so a later failure can say why."""
        with self._lock:
            self._db.execute("UPDATE batches SET ack_refused=? WHERE bid=?",
                             ("%s missing_keys %d (%s)" % (_hm(now), len(missing), ", ".join(missing[:3])[:200]), bid))

    def claim_batch(self, now, redeliver_seconds, max_offers=3, max_retries=0):
        """Atomically claim the oldest unacked, not failed batch that was never claimed or was claimed at least
        `redeliver_seconds` ago (offered_at = last_offer_at = now, offers + 1). A batch whose `max_offers` offers
        (claims + accepted fires) are all expired is marked failed instead; a failed one may first be revived
        (revive_failed, up to `max_retries`). Returns its bid, or None."""
        cutoff = now - redeliver_seconds
        with self._lock:
            self.fail_exhausted(now, redeliver_seconds, max_offers)
            if max_retries:
                self.revive_failed(now, redeliver_seconds, max_offers, max_retries)
            r = self._db.execute(
                "SELECT bid FROM batches WHERE acked_at IS NULL AND failed_at IS NULL AND test=0 AND merged_into IS NULL "
                "AND (offered_at IS NULL OR offered_at<=?) ORDER BY id LIMIT 1", (cutoff,)).fetchone()
            if r is None:
                return None
            cur = self._db.execute(
                "UPDATE batches SET offered_at=?, last_offer_at=?, offers=offers+1 WHERE bid=? AND acked_at IS NULL "
                "AND failed_at IS NULL AND (offered_at IS NULL OR offered_at<=?)", (now, now, r[0], cutoff))
            if cur.rowcount != 1:
                return None
            self._db.execute("UPDATE batches SET offered_at=?, last_offer_at=?, offers=offers+1 WHERE merged_into=? "
                             "AND acked_at IS NULL AND failed_at IS NULL", (now, now, r[0]))
            return r[0]

    def items_by_ids(self, ids):
        """Rows still in the store for these ids (an edited item's old row is gone), oldest first."""
        if not ids:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT id, source_id, key, native_id, at, fingerprint, payload FROM items WHERE id IN (%s) "
                "ORDER BY at, id" % ",".join("?" * len(ids)), list(ids)).fetchall()
        return [{"id": r[0], "source_id": r[1], "key": r[2], "native_id": r[3], "at": r[4], "fingerprint": r[5],
                 "payload": json.loads(r[6])} for r in rows]

    def ack_batch_row(self, bid, now, outcomes, lessons_read=()):
        """Atomically: mark acked, record outcomes [(key, outcome, detail)], and advance handled pointers.
        Per source, handled_through = newest `at` among items of acked batches that is older than the oldest item
        still in an unacked batch (never backwards; a failed batch pins nothing). False (nothing changes) if already
        acked or unknown. A late ack of a failed batch is accepted. `lessons_read` ids are recorded with it. A test batch
        is marked acked and its outcomes kept, but no pointer moves and no real batch is counted differently."""
        with self._lock:
            r = self._db.execute("SELECT id, acked_at, test FROM batches WHERE bid=?", (bid,)).fetchone()
            if r is None or r[1] is not None:
                return False
            self._db.execute("BEGIN")
            try:
                self._db.execute("UPDATE batches SET acked_at=? WHERE id=?", (now, r[0]))
                self._db.execute("UPDATE batches SET acked_at=? WHERE merged_into=? AND acked_at IS NULL "
                                 "AND failed_at IS NULL", (now, bid))   # the batches merged into this claim
                for key, outcome, detail in outcomes:
                    self._db.execute("INSERT INTO outcomes(batch_id, key, outcome, detail, at) VALUES(?,?,?,?,?)",
                                     (r[0], key, outcome, detail, now))
                for lesson in lessons_read:
                    self._db.execute("INSERT INTO lesson_reads(lesson_id, batch_id, at) VALUES(?,?,?)", (lesson, bid, now))
                acked, unacked = set(), set()
                for ids, acked_at, failed_at in self._db.execute(
                        "SELECT item_ids, acked_at, failed_at FROM batches WHERE test=0"):
                    if acked_at is not None:
                        acked.update(json.loads(ids))
                    elif failed_at is None:
                        unacked.update(json.loads(ids))
                at = {i: (src, a) for i, src, a in self._db.execute("SELECT id, source_id, at FROM items")}
                floor = {}
                for i in (unacked if not r[2] else ()):
                    if i in at:
                        src, a = at[i]
                        floor[src] = min(floor.get(src, a), a)
                handled = {}
                for i in (acked if not r[2] else ()):
                    if i in at:
                        src, a = at[i]
                        if a < floor.get(src, a + 1):
                            handled[src] = max(handled.get(src, 0), a)
                for source_id, through in handled.items():
                    self._ensure(source_id)
                    self._db.execute("UPDATE sources SET handled_through=MAX(handled_through, ?) WHERE source_id=?",
                                     (through, source_id))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return True

    # --- fires (wake-ups) ---

    def record_fire(self, at, task, status, reason, ok, batch=None):
        """Log one wake-up attempt. `status` is the HTTP code, an error name, or "capped". Never holds a secret.
        An accepted fire (ok) for a batch counts as one offer of it (offers + 1, last_offer_at = at): a fire that
        starts a run costs plan usage whether or not the run claims, so it counts toward `max_offers`."""
        with self._lock:
            self._db.execute("INSERT INTO fires(at, task, status, reason, ok, batch) VALUES(?,?,?,?,?,?)",
                             (at, task, str(status), reason, 1 if ok else 0, batch))
            if ok and batch:
                self._db.execute("UPDATE batches SET offers=offers+1, last_offer_at=? WHERE (bid=? OR merged_into=?) "
                                 "AND acked_at IS NULL AND failed_at IS NULL", (at, batch, batch))

    def last_ok_fire_at(self, task):
        """The time of the newest accepted (HTTP 2xx) fire of `task`, or None."""
        with self._lock:
            return self._db.execute("SELECT MAX(at) FROM fires WHERE task=? AND ok=1", (task,)).fetchone()[0]

    def count_fires(self, task, since):
        """Requests actually sent for `task` at or after `since` (refusals by the cap are not counted)."""
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM fires WHERE task=? AND at>=? AND status!='capped'",
                                    (task, since)).fetchone()[0]

    def redeliverable_batch(self, now, redeliver_seconds, task):
        """Bid of the oldest unacked batch cut at least `redeliver_seconds` ago whose claim is absent or expired and
        that was not fired for `task` within the last `redeliver_seconds`; else None."""
        cutoff = now - redeliver_seconds
        with self._lock:
            r = self._db.execute(
                "SELECT bid FROM batches WHERE acked_at IS NULL AND failed_at IS NULL AND test=0 AND merged_into IS NULL AND retries=0 "
                "AND created_at<=? "
                "AND (offered_at IS NULL OR offered_at<=?) "
                "AND NOT EXISTS (SELECT 1 FROM fires WHERE fires.batch=batches.bid AND fires.task=? "
                "AND fires.at>? AND fires.status!='capped') ORDER BY id LIMIT 1",
                (cutoff, cutoff, task, cutoff)).fetchone()
        return r[0] if r else None

    # --- health ---

    def mark_source(self, source_id, ok, error, now, create=True):
        """Record a good (ok) or failed poll. create=False only updates an existing entry (never adds one)."""
        with self._lock:
            if create:
                self._ensure(source_id)
            if ok:
                self._db.execute(
                    "UPDATE sources SET last_ok_at=?, last_error=NULL, degraded_since=NULL WHERE source_id=?",
                    (now, source_id))
            else:
                self._db.execute(
                    "UPDATE sources SET last_error=?, degraded_since=COALESCE(degraded_since, ?) WHERE source_id=?",
                    (error, now, source_id))

    def health(self, now):
        with self._lock:
            sources = {
                r[0]: {"last_ok_at": r[1], "last_error": r[2], "degraded_since": r[3]}
                for r in self._db.execute("SELECT source_id, last_ok_at, last_error, degraded_since FROM sources")}
            last_batch, last_ack, open_batches = self._db.execute(
                "SELECT MAX(created_at), MAX(acked_at), COALESCE(SUM(acked_at IS NULL AND failed_at IS NULL), 0) "
                "FROM batches WHERE test=0").fetchone()
            failed = [{"batch_id": b, "items": len(json.loads(ids)), "failed_at": f,
                       "reason": why or LEGACY_FAIL_REASON, "retries": n}
                      for b, ids, f, why, n in self._db.execute(
                          "SELECT bid, item_ids, failed_at, fail_reason, retries FROM batches WHERE failed_at IS NOT NULL "
                          "AND acked_at IS NULL ORDER BY id")]
        return {"sources": sources, "last_batch_at": last_batch, "last_ack_at": last_ack,
                "open_batches": open_batches, "failed_batches": failed}

    def _lesson_rows(self, now):
        with self._lock:
            return self._db.execute("SELECT lesson_id, MAX(at) FROM lesson_reads WHERE at>=? GROUP BY lesson_id",
                                    (now - LESSONS_WINDOW,)).fetchall()

    def lessons_read(self, now):
        """{lesson key: newest read time} for the last 30 days (set by ack_batch(lessons_read=...)); every stored shape
        of one lesson (dashed, URL, older rows) is merged under lesson_key(), newest time wins."""
        out = {}
        for raw, at in self._lesson_rows(now):
            k = lesson_key(raw)
            if k:
                out[k] = max(out.get(k, at), at)
        return out

    def lessons_read_other(self, now):
        """{raw id: newest read time} for read ids that are no lesson key (test ids such as les_acc_1, cut-off URLs)."""
        return {raw: at for raw, at in self._lesson_rows(now) if lesson_key(raw) is None}

    def lessons_read_counts(self, now):
        """Distinct stored ids (before H1's merge), lessons (after) and other ids, for the last 30 days."""
        rows = self._lesson_rows(now)
        keys = {lesson_key(r) for r, _ in rows}
        return {"stored": len(rows), "lessons": len(keys - {None}), "other": sum(lesson_key(r) is None for r, _ in rows)}

    def chat_name(self, key):
        """The newest non-null chat_name among all stored items of `key` (acked and baseline ones too), or None."""
        with self._lock:
            rows = self._db.execute("SELECT payload FROM items WHERE key=? ORDER BY at DESC, id DESC", (key,)).fetchall()
        for (payload,) in rows:
            name = json.loads(payload).get("chat_name")
            if name:
                return name
        return None
