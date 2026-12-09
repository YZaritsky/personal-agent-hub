import json
import os
import unittest
from unittest import mock

from mac_hub import batches, bridge_tools, config, registry, tools, topics
from mac_hub.store import Store

T0 = 1_800_000_000
DAY = 86400


class TopicsCase(unittest.TestCase):
    def setUp(self):
        topics._examples_seen["at"] = None
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        self.n = 0

    # --- fixtures (invented names and ids) ---

    def batch(self, bid, *entries, now=T0):
        """entries: "wa:<chat>" | ("wa:<chat>", name) | "cal:personal:<id>" | "mail:<id>" | "sig:<id>"."""
        ids = []
        for e in entries:
            key, name = (e, "Dana") if isinstance(e, str) else e
            self.n += 1
            if key.startswith("wa:"):
                payload = {"chat_id": key[3:], "chat_name": name, "sender": name, "from_me": False, "text": "hi", "at": now}
                src = "whatsapp"
            elif key.startswith("cal:"):
                payload = {"calendar": "personal", "event_id": key.split(":", 2)[2], "summary": "Lunch with Dana",
                           "start": "2027-01-20T13:00:00+02:00"}
                src = "cal:personal"
            elif key.startswith("mail:"):
                payload = {"from": "shop@example.com", "subject": "Your order", "snippet": "x"}
                src = "gmail:personal"
            else:
                payload, src = {"summary": "Trip"}, "lookahead"
            native = key.split(":", 2)[-1] if key.startswith("cal:") else "%s-%d" % (key, self.n)
            self.s.upsert_item(src, key, native, now, "f%d" % self.n, payload)
            ids.append(self.s._db.execute("SELECT id FROM items WHERE source_id=? AND native_id=?", (src, native)).fetchone()[0])
        self.s.add_batch(bid, now, sorted(ids))
        return bid

    def resolve(self, bid, *items, now=T0):
        return topics.resolve(self.s, bid, list(items), now)

    def sug(self, key, **kw):
        return dict({"key": key, "kind": "suggestion", "topic": {"new": {"title": "Haircut with Dana"}}}, **kw)

    def seed_topic(self, tid, title, last_at=T0, opened_at=None, anchors=(), chat=None):
        self.s._db.execute("INSERT INTO topics VALUES(?,?,?,?,NULL,0,'heartbeat')", (tid, title, opened_at or last_at, last_at))
        rec = "rec_seed_" + tid
        self.s._db.execute("INSERT INTO topic_links(rec_id, topic_id, rule, by, key, at, fingerprint) VALUES(?,?,?,?,?,?,?)",
                           (rec, tid, "own", "heartbeat", "wa:" + chat if chat else None, last_at, "suggestion|" + (chat or tid)))
        for kind, value in anchors:
            self.s._db.execute("INSERT INTO topic_anchors VALUES(?,?,?,?,?)", (kind, value, tid, rec, last_at))

    def not_same(self, a, b, now=T0):
        x, y = sorted((a, b))
        self.s._db.execute("INSERT INTO topic_pairs VALUES(?,?,'not_same','owner',?)", (x, y, now))


class ResolveTest(TopicsCase):
    def test_own_topic_gets_ids_and_the_agent_title(self):
        self.batch("b1", "wa:c1")
        r, = self.resolve("b1", self.sug("wa:c1"))
        self.assertRegex(r["topic_id"], r"^top_\d{8}_[0-9a-f]{6}$")
        self.assertRegex(r["rec_id"], r"^rec_\d{12}_[0-9a-f]{6}$")
        self.assertEqual((r["rule"], r["title"], r["maybe"]), ("own", "Haircut with Dana", []))

    def test_title_falls_back_to_the_chat_name(self):
        self.batch("b1", ("wa:c1", "Book Club"))
        r, = self.resolve("b1", {"key": "wa:c1", "kind": "suggestion", "topic": {"new": {"title": "ab"}}})
        self.assertEqual(r["title"], "Book Club")
        self.batch("b2", ("wa:c2", "Book Club"))
        r, = self.resolve("b2", {"key": "wa:c2", "kind": "suggestion"})
        self.assertEqual(r["title"], "Book Club")

    def test_supersedes_inherits_topic(self):
        self.batch("b1", "wa:c1")
        first, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        second, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "supersedes": first["rec_id"]}, now=T0 + 3600)
        self.assertEqual((second["topic_id"], second["rule"]), (first["topic_id"], "caused_by"))
        old = self.s._db.execute("SELECT superseded_by FROM topic_links WHERE rec_id=?", (first["rec_id"],)).fetchone()[0]
        self.assertEqual(old, second["rec_id"])

    def test_supersedes_unknown_rec_refused_on_that_row(self):
        self.batch("b1", "wa:c1")
        r, = self.resolve("b1", self.sug("wa:c1", supersedes="rec_nope"))
        self.assertIn("error", r["refused"])

    def test_redelivered_batch_resolves_same(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        b, = self.resolve("b1", self.sug("wa:c1", topic={"new": {"title": "Something else"}}), now=T0 + 60)
        self.assertEqual(a, b)
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM topic_links").fetchone()[0], 1)
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM topics").fetchone()[0], 1)

    def test_event_anchor_links(self):
        self.batch("b1", "cal:personal:ev1")
        a, = self.resolve("b1", {"key": "cal:personal:ev1", "kind": "calendar", "target": "Lunch with Dana",
                                 "start": "2027-01-20T13:00"})
        self.batch("b2", "cal:personal:ev1", now=T0 + 600)
        b, = self.resolve("b2", {"key": "cal:personal:ev1", "kind": "calendar", "event_id": "ev1"}, now=T0 + 600)
        self.assertEqual((b["topic_id"], b["rule"]), (a["topic_id"], "anchor"))

    def test_agent_event_id_counts_only_if_the_hub_holds_that_event(self):
        self.batch("b1", "cal:personal:ev1")
        a, = self.resolve("b1", {"key": "cal:personal:ev1", "kind": "calendar", "target": "Lunch"})
        self.batch("b2", "wa:c1", now=T0 + 60)
        made_up, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "event_id": "ev-invented"}, now=T0 + 60)
        self.assertEqual(made_up["rule"], "own")
        self.batch("b3", "wa:c2", now=T0 + 120)
        real, = self.resolve("b3", {"key": "wa:c2", "kind": "suggestion", "event_id": "ev1"}, now=T0 + 120)
        self.assertEqual((real["topic_id"], real["rule"]), (a["topic_id"], "anchor"))

    def test_mail_and_signal_anchors(self):
        self.batch("b1", "mail:m1", "sig:s1")
        a, b = self.resolve("b1", {"key": "mail:m1", "kind": "suggestion", "topic": {"new": {"title": "Order arrived"}}},
                            {"key": "sig:s1", "kind": "suggestion", "topic": {"new": {"title": "Trip next week"}}})
        self.batch("b2", "mail:m1", "sig:s1", now=T0 + 600)
        c, d = self.resolve("b2", {"key": "mail:m1", "kind": "reminder", "target": "pay", "due": "2027-01-20"},
                            {"key": "sig:s1", "kind": "reminder", "target": "pack", "due": "2027-01-21"}, now=T0 + 600)
        self.assertEqual((c["topic_id"], d["topic_id"]), (a["topic_id"], b["topic_id"]))
        self.assertEqual((c["rule"], d["rule"]), ("anchor", "anchor"))

    def test_open_grant_chat_is_an_anchor(self):
        self.s._db.execute(
            "INSERT INTO grants(id, chat_id, chat_name, purpose, state, opened_at, expires_at, max_msgs, pointer) "
            "VALUES('g_1','c1','x','p','open',0,9999999999,5,0)")
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.assertEqual(self.s._db.execute("SELECT kind, value FROM topic_anchors").fetchall(), [("grant", "g_1")])
        self.batch("b2", "wa:c1", now=T0 + 60)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "watching"}, now=T0 + 60)
        self.assertEqual((b["topic_id"], b["rule"]), (a["topic_id"], "anchor"))

    def test_two_anchor_topics_split_with_two_maybes(self):
        self.seed_topic("top_a", "Dinner", anchors=[("event", "ev9")])
        self.seed_topic("top_b", "Birthday", anchors=[("event", "ev9")])
        self.batch("b1", "cal:personal:ev9")
        r, = self.resolve("b1", {"key": "cal:personal:ev9", "kind": "calendar", "target": "x"})
        self.assertEqual(r["rule"], "own")
        self.assertNotIn(r["topic_id"], ("top_a", "top_b"))
        self.assertEqual(sorted(r["maybe"]), ["top_a", "top_b"])

    def test_anchor_topic_older_than_14_days_is_not_a_candidate(self):
        self.seed_topic("top_a", "Dinner", last_at=T0 - 15 * DAY, anchors=[("event", "ev9")])
        self.batch("b1", "cal:personal:ev9")
        r, = self.resolve("b1", {"key": "cal:personal:ev9", "kind": "calendar", "target": "x"})
        self.assertEqual((r["rule"], r["maybe"]), ("own", []))

    def test_same_chat_different_matter_new_topic(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "topic": {"new": {"title": "Invoice from Dana"}}},
                          now=T0 + 3600)
        self.assertEqual((b["rule"], b["maybe"]), ("own", []))
        self.assertNotEqual(a["topic_id"], b["topic_id"])

    def test_chat_alone_never_links_without_an_agent_pick(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 60)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion"}, now=T0 + 60)
        self.assertEqual(b["rule"], "own")
        self.assertNotEqual(a["topic_id"], b["topic_id"])

    def test_agent_pick_with_shared_chat_links(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "reminder", "target": "bring the coupon", "due": "2027-01-21",
                                 "topic": {"id": a["topic_id"]}, "topic_why": "same haircut, new time"}, now=T0 + 3600)
        self.assertEqual((b["topic_id"], b["rule"]), (a["topic_id"], "agent"))
        self.assertEqual(self.s._db.execute("SELECT evidence FROM topic_links WHERE rec_id=?", (b["rec_id"],)).fetchone()[0],
                         "same haircut, new time")

    def test_agent_pick_without_shared_chat_or_anchor_is_maybe(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c2", now=T0 + 60)
        b, = self.resolve("b2", {"key": "wa:c2", "kind": "suggestion", "topic": {"id": a["topic_id"]},
                                 "topic_why": "feels related"}, now=T0 + 60)
        self.assertEqual(b["rule"], "own")
        self.assertEqual(b["maybe"], [a["topic_id"]])
        self.assertEqual(b["you_said"], a["topic_id"])
        self.assertNotEqual(b["topic_id"], a["topic_id"])

    def test_agent_pick_without_why_is_maybe_even_in_the_same_chat(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 60)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "topic": {"id": a["topic_id"]}}, now=T0 + 60)
        self.assertEqual((b["rule"], b["maybe"]), ("own", [a["topic_id"]]))

    def test_topic_maybe_is_kept_for_a_new_topic(self):
        self.seed_topic("top_a", "Dinner plan")
        self.batch("b1", "wa:c1")
        r, = self.resolve("b1", self.sug("wa:c1", topic_maybe="top_a"))
        self.assertEqual(r["maybe"], ["top_a"])

    def test_unknown_topic_pick_is_ignored(self):
        self.batch("b1", "wa:c1")
        r, = self.resolve("b1", {"key": "wa:c1", "kind": "suggestion", "topic": {"id": "top_invented"}, "topic_why": "x"})
        self.assertEqual((r["rule"], r["maybe"]), ("own", []))
        self.assertEqual(r["you_said"], "top_invented")

    def test_two_danas_never_linked_by_title(self):
        self.batch("b1", ("wa:c1", "Dana"), ("wa:c2", "Dana"))
        a, b = self.resolve("b1", self.sug("wa:c1"), self.sug("wa:c2"))
        self.assertNotEqual(a["topic_id"], b["topic_id"])
        self.assertEqual((a["rule"], b["rule"], a["maybe"], b["maybe"]), ("own", "own", [], []))
        item = {"key": "wa:c2", "chat_name": "Dana"}
        cands = topics.decorate_item(self.s, item, T0)["topic_candidates"]
        self.assertEqual([c["id"] for c in cands], [b["topic_id"]])

    def test_not_same_pair_never_linked_or_suggested(self):
        self.seed_topic("top_a", "Haircut", anchors=[("event", "ev1")], chat="c1")
        self.seed_topic("top_b", "Haircut again", last_at=T0 - 5, anchors=[("event", "ev2")], chat="c1")
        self.not_same("top_a", "top_b")
        # an anchor in A, the agent insists on B (shared chat): linked by the anchor, B neither linked nor suggested
        self.batch("b1", "cal:personal:ev1")
        r, = self.resolve("b1", {"key": "cal:personal:ev1", "kind": "calendar", "target": "x",
                                 "topic": {"id": "top_b"}, "topic_why": "same chat"})
        self.assertEqual((r["topic_id"], r["rule"], r["maybe"]), ("top_a", "anchor", []))
        # candidates: B is dropped from the list because the owner said it is not A
        item = {"key": "wa:c1", "chat_name": "Dana"}
        cands = topics.decorate_item(self.s, item, T0)["topic_candidates"]
        self.assertEqual([c["id"] for c in cands], ["top_a"])
        self.assertEqual(cands[0]["not_same_with"], ["top_b"])
        # an anchor in both: no link and no suggestion
        self.s._db.execute("INSERT INTO topic_anchors VALUES('event','ev3','top_a','rec_seed_top_a',?)", (T0,))
        self.s._db.execute("INSERT INTO topic_anchors VALUES('event','ev3','top_b','rec_seed_top_b',?)", (T0,))
        self.batch("b2", "cal:personal:ev3", now=T0 + 10)
        r, = self.resolve("b2", {"key": "cal:personal:ev3", "kind": "calendar", "target": "y"}, now=T0 + 10)
        self.assertEqual((r["rule"], r["maybe"]), ("own", []))

    def test_not_same_follows_merges(self):
        self.seed_topic("top_a", "A", opened_at=T0 - 10, chat="c1")
        self.seed_topic("top_b", "B", opened_at=T0 - 9, chat="c2")
        self.seed_topic("top_c", "C", opened_at=T0 - 8, chat="c3")
        self.not_same("top_a", "top_c")
        topics.correct(self.s, "same", {"a": "top_c", "b": "top_b"}, T0)   # B is older: C merges into B
        self.assertTrue(topics._not_same(self.s, "top_a", "top_b"))

    def test_same_ask_refused_with_message(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        r, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "topic": {"id": a["topic_id"]}, "topic_why": "same chat"},
                          now=T0 + 3600)
        self.assertEqual(r["refused"]["same_ask"], a["rec_id"])
        self.assertIn("supersedes: %s" % a["rec_id"], r["refused"]["message"])
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM topic_links").fetchone()[0], 1)

    def test_same_ask_is_allowed_after_seven_days(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        late = T0 + 7 * DAY + 1
        self.batch("b2", "wa:c1", now=late)
        r, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "topic": {"id": a["topic_id"]}, "topic_why": "same chat"},
                          now=late)
        self.assertEqual((r["topic_id"], r["rule"]), (a["topic_id"], "agent"))

    def test_supersedes_allows_new_ask(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        r, = self.resolve("b2", {"key": "wa:c1", "kind": "suggestion", "supersedes": a["rec_id"]}, now=T0 + 3600)
        self.assertNotIn("refused", r)
        self.batch("b3", "wa:c1", now=T0 + 7200)   # the old row is superseded: it no longer blocks, the new one does
        r3, = self.resolve("b3", {"key": "wa:c1", "kind": "suggestion", "topic": {"id": a["topic_id"]}, "topic_why": "same chat"},
                           now=T0 + 7200)
        self.assertEqual(r3["refused"]["same_ask"], r["rec_id"])

    def test_ask_fingerprint_normalizes_hebrew_punctuation(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", {"key": "wa:c1", "kind": "reminder", "target": "לקנות חלב!", "due": "2027-01-20",
                                 "topic": {"new": {"title": "קניות לשבת"}}})
        self.batch("b2", "wa:c1", now=T0 + 60)
        r, = self.resolve("b2", {"key": "wa:c1", "kind": "reminder", "target": "לִקְנוֹת  חָלָב ...", "due": "2027-01-20",
                                 "topic": {"id": a["topic_id"]}, "topic_why": "same list"}, now=T0 + 60)
        self.assertEqual(r["refused"]["same_ask"], a["rec_id"])
        self.batch("b3", "wa:c1", now=T0 + 120)
        r, = self.resolve("b3", {"key": "wa:c1", "kind": "reminder", "target": "לקנות חלב", "due": "2027-01-21",
                                 "topic": {"id": a["topic_id"]}, "topic_why": "same list"}, now=T0 + 120)
        self.assertNotIn("refused", r)
        self.assertEqual(topics.normalize("Lunch, w/ Dana!"), "lunch w dana")

    def test_calendar_asks_compare_by_event_or_by_start_and_title(self):
        self.assertEqual(topics._fingerprint({"kind": "calendar", "event_id": "ev1"}, "cal:personal:ev1", {}), "calendar|ev1")
        a = topics._fingerprint({"kind": "calendar", "target": "Lunch!", "start": "2027-01-20T13:00:00+02:00"}, "wa:c", {})
        b = topics._fingerprint({"kind": "calendar", "target": "lunch", "start": "2027-01-20T13:00:59+02:00"}, "wa:c", {})
        self.assertEqual(a, b)

    def test_resolve_unknown_batch_refused(self):
        with self.assertRaises(ValueError):
            self.resolve("b_nope", self.sug("wa:c1"))

    def test_key_outside_the_batch_is_refused_on_that_row(self):
        self.batch("b1", "wa:c1")
        a, b = self.resolve("b1", self.sug("wa:c1"), self.sug("wa:other"))
        self.assertIn("rec_id", a)
        self.assertIn("error", b["refused"])

    def test_malformed_calls_refused_and_nothing_written(self):
        self.batch("b1", "wa:c1")
        for items in ([], [{"key": "wa:c1", "kind": "nope"}], [{"kind": "suggestion"}],
                      [self.sug("wa:c1"), {"key": "wa:c1", "kind": "suggestion", "topic": {"x": 1}}]):
            with self.assertRaises(ValueError):
                topics.resolve(self.s, "b1", items, T0)
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM topics").fetchone()[0], 0)


class CorrectTest(TopicsCase):
    def test_merge_follows_redirect_and_refuses_cycle(self):
        self.seed_topic("top_a", "A", opened_at=T0 - 30)
        self.seed_topic("top_b", "B", opened_at=T0 - 20)
        self.seed_topic("top_c", "C", opened_at=T0 - 10)
        topics.correct(self.s, "same", {"a": "top_a", "b": "top_b"}, T0)   # B -> A
        r = topics.correct(self.s, "same", {"a": "top_b", "b": "top_c"}, T0)   # B redirects to A: C merges into A
        self.assertEqual(r["topic"], "top_a")
        self.assertEqual(topics.canonical(self.s, "top_c"), "top_a")
        self.assertEqual(topics.canonical(self.s, "top_b"), "top_a")
        self.assertEqual(topics.correct(self.s, "same", {"a": "top_c", "b": "top_a"}, T0)["topic"], "top_a")   # already one
        # a redirect loop in the data (never made by this code) is refused, not followed forever
        self.s._db.execute("UPDATE topics SET merged_into='top_b' WHERE id='top_a'")
        self.seed_topic("top_d", "D", opened_at=T0)
        with self.assertRaises(ValueError) as cm:
            topics.correct(self.s, "same", {"a": "top_a", "b": "top_d"}, T0)
        self.assertIn("cycle", str(cm.exception))
        self.assertEqual(self.s._db.execute("SELECT COUNT(*) FROM topic_corrections").fetchone()[0], 3)

    def test_older_topic_survives_merge(self):
        self.seed_topic("top_new", "Newer", opened_at=T0 - 10, last_at=T0)
        self.seed_topic("top_old", "Older", opened_at=T0 - 99, last_at=T0 - 50)
        r = topics.correct(self.s, "same", {"a": "top_new", "b": "top_old"}, T0)   # asked in the "wrong" order
        self.assertEqual(r["topic"], "top_old")
        self.assertEqual(topics.canonical(self.s, "top_new"), "top_old")
        self.assertIsNone(self.s._db.execute("SELECT merged_into FROM topics WHERE id='top_old'").fetchone()[0])
        self.assertEqual(self.s._db.execute("SELECT last_at FROM topics WHERE id='top_old'").fetchone()[0], T0)
        self.assertEqual(self.s._db.execute("SELECT title FROM topics WHERE id='top_old'").fetchone()[0], "Older")

    def test_merged_topic_resolves_to_the_survivor(self):
        self.batch("b1", "wa:c1", "wa:c2")
        a, b = self.resolve("b1", self.sug("wa:c1"), self.sug("wa:c2", topic={"new": {"title": "Same matter"}}))
        self.s._db.execute("UPDATE topics SET opened_at=? WHERE id=?", (T0 - 100, a["topic_id"]))   # a is the older one
        topics.correct(self.s, "same", {"a": a["topic_id"], "b": b["topic_id"]}, T0 + 5)
        self.batch("b2", "wa:c2", now=T0 + 60)
        r, = self.resolve("b2", {"key": "wa:c2", "kind": "reminder", "target": "x", "due": "2027-02-01",
                                 "topic": {"id": b["topic_id"]}, "topic_why": "same chat"}, now=T0 + 60)
        self.assertEqual(r["topic_id"], a["topic_id"])

    def test_not_same_is_remembered_and_blocks_a_pair_merge_suggestion(self):
        self.seed_topic("top_a", "A")
        self.seed_topic("top_b", "B")
        topics.correct(self.s, "not_same", {"a": "top_b", "b": "top_a"}, T0)
        self.assertTrue(topics._not_same(self.s, "top_a", "top_b"))
        topics.correct(self.s, "same", {"a": "top_a", "b": "top_b"}, T0 + 1)   # his last word wins
        self.assertFalse(topics._not_same(self.s, "top_a", "top_b"))
        with self.assertRaises(ValueError):
            topics.correct(self.s, "not_same", {"a": "top_a", "b": "top_b"}, T0 + 2)   # one topic already

    def test_split_stores_not_same_and_teaches_agent(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        self.batch("b2", "wa:c1", now=T0 + 3600)
        b, = self.resolve("b2", {"key": "wa:c1", "kind": "reminder", "target": "bring coupon", "due": "2027-01-20",
                                 "topic": {"id": a["topic_id"]}, "topic_why": "same haircut"}, now=T0 + 3600)
        self.assertEqual(b["topic_id"], a["topic_id"])
        r = topics.correct(self.s, "split", {"rec_id": b["rec_id"], "title": "Coupon for the barber"}, T0 + 7200)
        self.assertNotEqual(r["topic"], a["topic_id"])
        self.assertEqual(r["teach"]["rec_id"], b["rec_id"])
        self.assertEqual((r["teach"]["rule"], r["teach"]["job"]), ("agent", "heartbeat"))
        self.assertTrue(topics._not_same(self.s, a["topic_id"], r["topic"]))
        self.assertEqual(self.s._db.execute("SELECT topic_id FROM topic_links WHERE rec_id=?", (b["rec_id"],)).fetchone()[0],
                         r["topic"])
        self.assertEqual(self.s._db.execute("SELECT title FROM topics WHERE id=?", (r["topic"],)).fetchone()[0],
                         "Coupon for the barber")
        with self.assertRaises(ValueError):   # now alone in its topic
            topics.correct(self.s, "split", {"rec_id": b["rec_id"]}, T0 + 7300)

    def test_split_of_a_code_rule_link_names_no_job(self):
        self.batch("b1", "cal:personal:ev1")
        a, = self.resolve("b1", {"key": "cal:personal:ev1", "kind": "calendar", "target": "Lunch"})
        self.batch("b2", "cal:personal:ev1", now=T0 + 60)
        b, = self.resolve("b2", {"key": "cal:personal:ev1", "kind": "calendar", "event_id": "ev1"}, now=T0 + 60)
        r = topics.correct(self.s, "split", {"rec_id": b["rec_id"]}, T0 + 90)
        self.assertEqual((r["teach"]["rule"], r["teach"]["job"]), ("anchor", None))

    def test_rename_locks_title(self):
        self.seed_topic("top_a", "Old title")
        r = topics.correct(self.s, "rename", {"topic": "top_a", "title": "New title"}, T0)
        self.assertEqual(r["topic"], "top_a")
        self.assertEqual(self.s._db.execute("SELECT title, title_locked FROM topics").fetchone(), ("New title", 1))
        for bad in ("ab", "x" * 81):
            with self.assertRaises(ValueError):
                topics.correct(self.s, "rename", {"topic": "top_a", "title": bad}, T0)

    def test_unmerge_makes_a_not_same_verdict(self):
        self.seed_topic("top_a", "A", opened_at=T0 - 5)
        self.seed_topic("top_b", "B", opened_at=T0 - 1)
        topics.correct(self.s, "same", {"a": "top_a", "b": "top_b"}, T0)
        topics.correct(self.s, "unmerge", {"topic": "top_b"}, T0 + 1)
        self.assertEqual(topics.canonical(self.s, "top_b"), "top_b")
        self.assertTrue(topics._not_same(self.s, "top_a", "top_b"))
        with self.assertRaises(ValueError):
            topics.correct(self.s, "unmerge", {"topic": "top_b"}, T0 + 2)

    def test_bad_ops_and_arguments_refused(self):
        for op, args in (("explode", {}), ("same", {"a": "top_x"}), ("same", {"a": "top_x", "b": "top_y"}),
                         ("split", {"rec_id": "rec_x"}), ("rename", {"topic": "top_x"})):
            with self.assertRaises(ValueError, msg=op):
                topics.correct(self.s, op, args, T0)


class ShowTest(TopicsCase):
    def test_decorate_item_adds_candidates(self):
        self.batch("b1", "wa:c1")
        a, = self.resolve("b1", self.sug("wa:c1"))
        for i in range(4):   # more than 3 recent links
            self.batch("b%d" % (i + 2), "wa:c1", now=T0 + 60 * (i + 1))
            self.resolve("b%d" % (i + 2), {"key": "wa:c1", "kind": "reminder", "target": "t%d" % i, "due": "2027-02-0%d" % (i + 1),
                                           "topic": {"id": a["topic_id"]}, "topic_why": "same chat"}, now=T0 + 60 * (i + 1))
        item = topics.decorate_item(self.s, {"key": "wa:c1", "chat_name": "Dana"}, T0 + 600)
        c, = item["topic_candidates"]
        self.assertEqual((c["id"], c["title"], c["why_candidate"]), (a["topic_id"], "Haircut with Dana", "same chat"))
        self.assertEqual(len(c["recent"]), 3)
        self.assertEqual(c["recent"][0]["kind"], "reminder")
        self.assertEqual(c["not_same_with"], [])
        self.assertIn("data", item["topic_note"])
        self.assertRegex(c["last_at"], r"\+0[23]:00$")   # Asia/Jerusalem

    def test_candidates_are_anchor_first_then_chat_and_at_most_three(self):
        self.seed_topic("top_chat1", "Chat one", last_at=T0 - 1, chat="c1")
        self.seed_topic("top_chat2", "Chat two", last_at=T0 - 2, chat="c1")
        self.seed_topic("top_chat3", "Chat three", last_at=T0 - 3, chat="c1")
        self.seed_topic("top_ev", "Event topic", last_at=T0 - 9 * DAY, anchors=[("event", "ev1")])
        self.seed_topic("top_stale", "Stale", last_at=T0 - 15 * DAY, chat="c1")
        got = topics.decorate_item(self.s, {"key": "cal:personal:ev1", "event": {"event_id": "ev1"}}, T0)["topic_candidates"]
        self.assertEqual([c["id"] for c in got], ["top_ev"])
        got = topics.decorate_item(self.s, {"key": "wa:c1"}, T0)["topic_candidates"]
        self.assertEqual([c["id"] for c in got], ["top_chat1", "top_chat2", "top_chat3"])
        self.assertEqual(got[0]["why_candidate"], "same chat")

    def test_no_candidates_no_field(self):
        self.assertNotIn("topic_candidates", topics.decorate_item(self.s, {"key": "wa:c9"}, T0))

    def test_examples_ride_once_per_get_batch_call(self):
        self.seed_topic("top_a", "A")
        self.seed_topic("top_b", "B")
        self.s._db.execute("INSERT INTO topic_pairs VALUES('top_a','top_b','not_same','owner',?)", (T0,))
        first = topics.decorate_item(self.s, {"key": "wa:c1"}, T0 + 5)
        second = topics.decorate_item(self.s, {"key": "wa:c2"}, T0 + 5)
        self.assertEqual(first["topic_examples"], [{"a_title": "A", "b_title": "B", "verdict": "not_same",
                                                    "at": topics._iso(T0)}])
        self.assertNotIn("topic_examples", second)
        self.assertIn("topic_examples", topics.decorate_item(self.s, {"key": "wa:c1"}, T0 + 70))   # the next call

    def test_examples_are_the_ten_newest(self):
        for i in range(12):
            self.seed_topic("top_%02d" % i, "T%d" % i)
            self.s._db.execute("INSERT INTO topic_pairs VALUES(?,?, 'same','owner',?)", ("top_%02d" % i, "top_zz", T0 + i))
        ex = topics._examples(self.s)
        self.assertEqual(len(ex), 10)
        self.assertEqual(ex[0]["a_title"], "T11")

    def test_find_by_text_and_chat(self):
        self.seed_topic("top_a", "Haircut with Dana", chat="c1")
        self.seed_topic("top_b", "Tax paperwork", chat="c2")
        self.seed_topic("top_old", "Haircut long ago", last_at=T0 - 30 * DAY, chat="c1")
        by_text = topics.find(self.s, text="haircut", now=T0)
        self.assertEqual([t["id"] for t in by_text["topics"]], ["top_a"])
        self.assertEqual(by_text["topics"][0]["why_candidate"], "title match")
        self.assertEqual([t["id"] for t in topics.find(self.s, chat="wa:c2", now=T0)["topics"]], ["top_b"])
        self.assertEqual([t["id"] for t in topics.find(self.s, text="haircut", days=60, now=T0)["topics"]],
                         ["top_a", "top_old"])
        self.assertEqual(len(topics.find(self.s, now=T0)["topics"]), 2)
        self.assertIn("topic_examples", by_text)

    def test_find_returns_at_most_eight(self):
        for i in range(10):
            self.seed_topic("top_%d" % i, "Matter %d" % i, last_at=T0 - i)
        self.assertEqual(len(topics.find(self.s, now=T0)["topics"]), 8)

    def test_health_counts(self):
        self.batch("b1", "wa:c1")
        self.resolve("b1", self.sug("wa:c1"))
        h = topics.health(self.s, T0)
        self.assertEqual((h["topics"], h["recent_topics"], h["links_7d_by_rule"]), (1, 1, {"own": 1}))


class ToolsTest(TopicsCase):
    def hub(self, now=T0):
        h = mock.Mock(store=self.s, cfg={})
        h.now.return_value = now
        return h

    def test_tool_shapes(self):
        by = {t["hub_name"]: t for t in topics.TOOLS}
        self.assertEqual(set(by), {"hub_topics_resolve", "hub_find_topics", "hub_topic_correct"})
        for t in topics.TOOLS:
            self.assertTrue(t["description"].startswith("Mac hub:"))
            self.assertFalse(t["inputSchema"]["additionalProperties"])
        tools.check_args(by["hub_topics_resolve"]["inputSchema"],
                         {"batch_id": "b1", "items": [{"key": "wa:c1", "kind": "suggestion", "topic": {"new": {"title": "x y z"}}}]})
        with self.assertRaises(ValueError):
            tools.check_args(by["hub_topics_resolve"]["inputSchema"], {"batch_id": "b1", "items": [{"key": "k"}]})
        with self.assertRaises(ValueError):
            tools.check_args(by["hub_topic_correct"]["inputSchema"], {"op": "delete"})

    def test_tools_run_through_the_hub(self):
        self.batch("b1", "wa:c1")
        r = topics.TOOLS[0]["fn"](self.hub(), {"batch_id": "b1", "items": [self.sug("wa:c1")]})
        self.assertEqual(r["topics"][0]["rule"], "own")
        f = topics.TOOLS[1]["fn"](self.hub(), {"chat": "wa:c1"})
        self.assertEqual(len(f["topics"]), 1)
        c = topics.TOOLS[2]["fn"](self.hub(), {"op": "rename", "topic": r["topics"][0]["topic_id"], "title": "Barber visit"})
        self.assertEqual(c["ok"], True)
        json.dumps([r, f, c])


class LoadsThroughTheRegistryTest(TopicsCase):
    """Track B's modules reach the hub only through mac_hub/registry.py (Task 0.1)."""

    def test_track_b_tools_reach_the_hermes_connector_with_hub_names(self):
        names = {t["hub_name"] for t in registry.module_tools()}
        self.assertLessEqual({"hub_notes", "hub_notes_append", "hub_propose_reply", "hub_send_approved",
                              "hub_topics_resolve", "hub_find_topics", "hub_topic_correct"}, names)
        self.assertNotIn("hub_reply_link", names)

        class FakeMCP:
            def __init__(self):
                self.registered = []

            def tool(self, name, description, annotations):
                def deco(fn):
                    self.registered.append(name)
                    return fn
                return deco
        mcp = FakeMCP()
        with mock.patch.object(bridge_tools.hide_tools, "install"):
            bridge_tools.register(mcp)
        self.assertLessEqual({"hub_notes", "hub_send_approved", "hub_topics_resolve"}, set(mcp.registered))

    def test_schemas_exist_on_a_fresh_store(self):
        tables = {r[0] for r in self.s._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertLessEqual({"topics", "topic_links", "topic_anchors", "topic_pairs", "topic_corrections",
                              "reply_proposals"}, tables)

    def test_get_batch_items_carry_topic_candidates_and_examples(self):
        self.batch("b_cut", "wa:c1")
        a, = self.resolve("b_cut", self.sug("wa:c1"))
        self.s._db.execute("INSERT INTO topic_pairs VALUES(?, 'top_other', 'not_same', 'owner', ?)", (a["topic_id"], T0))
        self.s.upsert_item("whatsapp", "wa:c1", "c1-next", T0 + 100, "fx",
                           {"chat_id": "c1", "chat_name": "Dana", "sender": "Dana", "from_me": False, "text": "more", "at": T0 + 100})
        ids = [r[0] for r in self.s._db.execute("SELECT id FROM items WHERE native_id='c1-next'")]
        self.s.add_batch("b_next", T0 + 100, ids)
        out = batches.get_batch(self.s, config.DEFAULTS, "b_next", T0 + 200)
        item = out["items"][0]
        self.assertEqual([c["id"] for c in item["topic_candidates"]], [a["topic_id"]])
        self.assertIn("topic_examples", item)

    def test_topics_health_is_merged_under_the_module_name(self):
        self.assertIn("topics", registry.health(self.s, T0))
        self.assertIn("reply", registry.health(self.s, T0))


FIXTURE = os.path.join(os.path.dirname(__file__), "..", "fixtures", "topics.json")


class GoldenCasesTest(TopicsCase):
    """fixtures/topics.json: the golden cases of the resolver, replayed against the real code."""

    def sub(self, v, results):
        if isinstance(v, str) and v.startswith("$"):
            step, i, field = v[1:].split(".")
            return results[step][int(i)][field]
        if isinstance(v, list):
            return [self.sub(x, results) for x in v]
        if isinstance(v, dict):
            return {k: self.sub(x, results) for k, x in v.items()}
        return v

    def test_golden_cases(self):
        with open(FIXTURE, encoding="utf-8") as f:
            cases = json.load(f)["cases"]
        self.assertGreaterEqual(len(cases), 7)
        for case in cases:
            with self.subTest(case["name"]):
                self.setUp()
                results = {}
                for n, step in enumerate(case["steps"]):
                    now = T0 + step["at"]
                    bid = "b_%s_%d" % (step["id"], n)
                    self.batch(bid, *[tuple(e) if e[1] else e[0] for e in step["batch"]], now=now)
                    items = self.sub(step["resolve"], results)
                    out = topics.resolve(self.s, bid, items, now)
                    results[step["id"]] = out
                    for got, want in zip(out, self.sub(step["expect"], results)):
                        for k, v in want.items():
                            if k == "refused":
                                self.assertIn("same_ask", got["refused"])
                            elif k == "topic_id_not":
                                self.assertNotEqual(got["topic_id"], v)
                            else:
                                self.assertEqual(got[k], v, k)


if __name__ == "__main__":
    unittest.main()
