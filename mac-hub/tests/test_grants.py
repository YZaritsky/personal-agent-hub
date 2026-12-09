"""Meetup grants (Track C1, with owner Ruling 2: a grant opens on his yes, no confirm code): opening, one chat, Zohar,
handover on a bot question, wake-ups of the standing Meetups task, expiry, and loading through the registry."""
import json
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from mac_hub import grants, registry, tools
from mac_hub.config import DEFAULTS
from mac_hub.store import Store
from test_wake import Post

TZ = ZoneInfo("Asia/Jerusalem")
CHAT = "100000001@s.whatsapp.net"
OTHER = "100000002@s.whatsapp.net"
ZOHAR = "100000003@s.whatsapp.net"
URL = "https://api.anthropic.com/v1/claude_code/routines/trig_meet1/fire"
SECRETS = {"meetups": {"fire_url": URL, "token": "tok-MEET-SECRET"}}


def at(h, m=0, day=(2026, 11, 11)):
    """Epoch seconds of a local Jerusalem time (Wed 11 Nov 2026 by default)."""
    return int(datetime(*day, h, m, tzinfo=TZ).timestamp())


class Base(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = dict(DEFAULTS, zohar_chat_ids=[ZOHAR])
        self.n = 0

    def msg(self, at_, text, chat=CHAT, from_me=False, name="Dana"):
        self.n += 1
        self.store.upsert_item("whatsapp", "wa:" + chat, "%s-%d" % (chat, self.n), at_, "f%d" % self.n,
                               {"chat_id": chat, "chat_name": name, "sender": "me" if from_me else name,
                                "from_me": from_me, "text": text, "at": at_})

    def open(self, now=None, chat=CHAT, **kw):
        a = dict(chat=chat, purpose="coffee next week", hours=72, max_msgs=6, now=now or at(10))
        a.update(kw)
        return grants.open_grant(self.store, self.cfg, **a)

    def grant(self, gid):
        return grants._row(self.store, gid)


class OpenTest(Base):
    def test_open_is_open_at_once_without_a_code(self):
        r = self.open()
        self.assertEqual(r["state"], "open")
        self.assertRegex(r["grant_id"], r"^g_20261111_[0-9a-f]{4}$")
        self.assertNotIn("code", json.dumps(r).lower())
        self.assertEqual({t["hub_name"] for t in grants.TOOLS},
                         {"hub_open_grant", "hub_close_grant", "hub_grant_status", "hub_grant_send", "hub_grant_book"})

    def test_a_repeated_id_draw_is_drawn_again(self):   # 4 hex a day: two grants on one day can draw the same id
        with mock.patch.object(grants._secrets, "token_hex", side_effect=["abcd", "abcd", "beef"]):
            a = self.open(now=at(10))["grant_id"]
            b = self.open(now=at(11), chat=OTHER)["grant_id"]
        self.assertEqual((a, b), ("g_20261111_abcd", "g_20261111_beef"))
        self.assertEqual(self.grant(b)["chat_id"], OTHER)

    def test_no_free_id_is_an_error_not_a_duplicate(self):
        with mock.patch.object(grants._secrets, "token_hex", return_value="abcd"):
            self.open(now=at(10))
            with self.assertRaisesRegex(RuntimeError, "no free grant id"):
                self.open(now=at(11), chat=OTHER)
        self.assertFalse(grants.chat_has_open_grant(self.store, OTHER, at(11)))   # nothing half-opened

    def test_zohar_private_chat_refused(self):
        with self.assertRaisesRegex(ValueError, "zohar"):
            self.open(chat=ZOHAR)
        self.msg(at(9), "hi", chat=OTHER, name="זוהר")   # by chat name, even when the id is not in the config
        with self.assertRaisesRegex(ValueError, "zohar"):
            self.open(chat=OTHER)

    def test_one_exact_chat_only(self):
        for bad in ("Dana", "", "1@g.us", "100000009@g.us"):
            with self.assertRaises(ValueError):
                self.open(chat=bad)
        self.cfg["family_group_id"] = "500000005@lid"
        with self.assertRaises(ValueError):
            self.open(chat="500000005@lid")

    def test_second_grant_on_same_chat_refused_until_closed(self):
        g = self.open()
        with self.assertRaisesRegex(ValueError, "already"):
            self.open()
        grants.close_grant(self.store, g["grant_id"], "agreed", at(11))
        self.open(now=at(12))

    def test_limits(self):
        for kw in ({"hours": 721}, {"hours": 0}, {"max_msgs": 81}, {"max_msgs": 0}, {"purpose": " "},
                   {"purpose": "x" * 301}):
            with self.assertRaises(ValueError):
                self.open(**kw)

    def test_the_tool_never_opens_a_tighter_grant_than_the_defaults(self):
        # Owner 2026-11-18: "keep going till finished or stuck". A caller's smaller hours or max_msgs are raised.
        class Hub:
            store, cfg = self.store, self.cfg
            now = staticmethod(lambda: at(10))
        r = grants.tool_open_grant(Hub, {"chat": CHAT, "purpose": "coffee", "hours": 24, "max_msgs": 3})
        self.assertEqual(r["max_msgs"], 40)
        self.assertEqual(self.grant(r["grant_id"])["expires_at"], at(10) + 336 * 3600)

    def test_open_and_status_show_how_warm_the_chat_is(self):
        # Owner 2026-11-18: the opener came out of nowhere in a chat quiet for 16 days whose last two messages
        # were his, unanswered. The agent gets those facts so it can open warmly first.
        self.msg(at(10, 0, (2026, 11, 2)), "hey", from_me=False)
        self.msg(at(11, 0, (2026, 11, 2)), "how are you?", from_me=True)
        self.msg(at(11, 1, (2026, 11, 2)), "miss you guys", from_me=True)
        r = self.open()
        ctx = r["chat_context"]
        self.assertEqual((ctx["messages_stored"], ctx["days_quiet"], ctx["last_from_me"], ctx["his_unanswered"], ctx["cold"]),
                         (3, 8, True, 2, True))
        self.assertTrue(ctx["note"])
        self.assertEqual(grants.grant_status(self.store, r["grant_id"], at(10))["grants"][0]["chat_context"]["cold"], True)
        self.msg(at(10, 30), "so good to hear from you", from_me=False)
        live = grants.grant_status(self.store, r["grant_id"], at(10, 31))["grants"][0]["chat_context"]
        self.assertEqual((live["days_quiet"], live["last_from_me"], live["his_unanswered"], live["cold"]), (0, False, 0, False))

    def test_a_chat_never_written_is_cold(self):
        ctx = self.open(chat="100000044@s.whatsapp.net")["chat_context"]
        self.assertEqual((ctx["messages_stored"], ctx["days_quiet"], ctx["cold"]), (0, None, True))

    def test_close_and_status(self):
        g = self.open()["grant_id"]
        self.assertEqual(grants.close_grant(self.store, g, "agreed", at(11))["state"], "closed")
        st = grants.grant_status(self.store, g, at(11))["grants"][0]
        self.assertEqual((st["state"], st["closed_reason"], st["left"]), ("closed", "agreed", 6))

    def test_expired_grant_state(self):
        g = self.open()["grant_id"]
        st = grants.grant_status(self.store, g, at(10) + 72 * 3600 + 1)["grants"][0]
        self.assertEqual(st["state"], "expired")
        self.assertFalse(grants.chat_has_open_grant(self.store, CHAT, at(10) + 72 * 3600 + 1))

    def test_chat_has_open_grant_for_track_b(self):
        self.assertFalse(grants.chat_has_open_grant(self.store, CHAT, at(10)))
        self.open()
        self.assertTrue(grants.chat_has_open_grant(self.store, CHAT, at(10)))


class ScanTest(Base):
    def test_bot_question_sets_handover(self):
        g = self.open()["grant_id"]
        for i, text in enumerate(["is this a bot?", "אתה בוט?", "are you real?", "can you send money", "מה מספר ת\"ז"]):
            gid = self.open(now=at(10, 1 + i), chat="20000000%d@s.whatsapp.net" % i)["grant_id"]
            self.msg(at(10, 30), text, chat="20000000%d@s.whatsapp.net" % i)
        r = grants.scan_incoming(self.store, at(11))
        self.assertEqual(len(r["handover"]), 5)
        self.assertEqual(self.grant(g)["state"], "open")
        for gid in r["handover"]:
            self.assertEqual(self.grant(gid)["state"], "handover")
        self.assertEqual(self.grant(r["handover"][0])["handover_reason"], "bot question")

    def test_plain_message_sets_last_in_only(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 5), "thursday works for me")
        r = grants.scan_incoming(self.store, at(10, 6))
        self.assertEqual(r["handover"], [])
        self.assertEqual((self.grant(g)["state"], self.grant(g)["last_in_at"]), ("open", at(10, 5)))

    def test_old_messages_before_the_grant_are_ignored(self):
        self.msg(at(9), "is this a bot?")
        g = self.open()["grant_id"]
        self.assertEqual(grants.scan_incoming(self.store, at(10, 1))["handover"], [])
        self.assertIsNone(self.grant(g)["last_in_at"])

    def test_own_messages_set_last_out(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 5), "ok", from_me=True)
        grants.scan_incoming(self.store, at(10, 6))
        self.assertEqual((self.grant(g)["last_in_at"], self.grant(g)["last_out_at"]), (None, at(10, 5)))


class WakeTest(Base):
    def wake(self, now, post=None):
        post = post or Post()
        r = grants.wake_due(self.store, self.cfg, SECRETS, now, post=post)
        return r, post

    def test_live_chat_wakes_within_a_minute(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 1), "hey are you free thursday")
        grants.scan_incoming(self.store, at(10, 1, ))
        r, post = self.wake(at(10, 1) + 5)
        self.assertEqual(r["fired"], [g])
        self.assertEqual(json.loads(post.calls[0][2]), {"text": "grant " + g})
        self.msg(at(10, 2), "hello?")   # still live: a new incoming message wakes again after 60 s, not before
        grants.scan_incoming(self.store, at(10, 2))
        self.assertEqual(self.wake(at(10, 1) + 30)[0]["fired"], [])
        self.assertEqual(self.wake(at(10, 2) + 5)[0]["fired"], [g])

    def test_quiet_chat_wakes_at_most_every_15_minutes(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 0), "morning")           # last message, then silence: the chat is quiet by 10:20
        grants.scan_incoming(self.store, at(10, 0))
        self.assertEqual(self.wake(at(10, 20))[0]["fired"], [g])
        self.msg(at(10, 21), "any news")
        grants.scan_incoming(self.store, at(10, 21))
        self.assertEqual(self.wake(at(10, 32))[0]["fired"], [])   # chat quiet (11 min old), fire only 12 min ago
        self.assertEqual(self.wake(at(10, 36))[0]["fired"], [g])  # 16 min after the last fire

    def test_already_woken_incoming_does_not_wake_again(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 1), "hey")
        grants.scan_incoming(self.store, at(10, 1))
        self.assertEqual(self.wake(at(10, 2))[0]["fired"], [g])
        self.assertEqual(self.wake(at(11, 30))[0]["fired"], [])

    def test_expired_grant_wakes_once_so_he_is_told(self):
        g = self.open(hours=1)["grant_id"]
        self.msg(at(10, 30), "hey")
        grants.scan_incoming(self.store, at(10, 31))
        post = Post()
        r = grants.on_tick(self.store, self.cfg, SECRETS, at(11, 5), post=post)
        self.assertEqual((r["fired"], len(post.calls)), ([g], 1))       # the task pushes "not settled with X"
        self.assertEqual(self.grant(g)["state"], "expired")
        self.assertEqual(self.wake(at(11, 30))[0]["fired"], [])           # once
        h = self.open(now=at(21), hours=1, chat="100000055@s.whatsapp.net")["grant_id"]
        self.assertEqual(self.wake(at(22, 30))[0]["fired"], [])           # not at night
        self.assertEqual(self.wake(at(8, 0, (2026, 11, 12)))[0]["fired"], [h])

    def test_a_grant_he_or_the_task_closed_does_not_wake(self):
        g = self.open()["grant_id"]
        grants.close_grant(self.store, g, "agreed", at(10, 5))
        self.assertEqual(self.wake(at(10, 30))[0]["fired"], [])

    def test_no_wake_at_night_but_at_08_00(self):
        g = self.open(now=at(21))["grant_id"]
        self.msg(at(22, 30), "hey")
        grants.scan_incoming(self.store, at(22, 31))
        self.assertEqual(self.wake(at(22, 40))[0]["fired"], [])
        self.assertEqual(self.wake(at(8, 0, (2026, 11, 12)))[0]["fired"], [g])

    def test_handover_wakes_once(self):
        g = self.open()["grant_id"]
        self.msg(at(10, 1), "is this a bot?")
        grants.scan_incoming(self.store, at(10, 2))
        self.assertEqual(self.wake(at(10, 3))[0]["fired"], [g])
        self.assertEqual(self.wake(at(10, 30))[0]["fired"], [])

    def test_nudge_after_three_days_twice_then_done(self):
        g = self.open(hours=336)["grant_id"]
        self.msg(at(10, 1), "thursday?", from_me=True)
        grants.scan_incoming(self.store, at(10, 2))
        d = lambda n, h=11: at(h, 0, (2026, 11, 11 + n))
        self.assertEqual(self.wake(d(2))[0]["fired"], [])
        self.assertEqual(self.wake(d(3))[0]["fired"], [g])
        self.assertEqual(self.wake(d(4))[0]["fired"], [])
        self.assertEqual(self.wake(d(6))[0]["fired"], [g])
        self.assertEqual(self.grant(g)["nudges"], 2)
        self.wake(d(7))
        self.assertEqual(self.grant(g)["state"], "open")
        self.wake(d(9))
        self.assertEqual((self.grant(g)["state"], self.grant(g)["closed_reason"]), ("closed", "done"))
        self.assertEqual(self.wake(d(9, 12))[0]["fired"], [g])            # told once that it gave up
        self.assertEqual(self.wake(d(9, 13))[0]["fired"], [])

    def test_fire_cap_20_per_hour_for_meetups(self):
        for i in range(21):
            cid = "3000000%02d@s.whatsapp.net" % i
            self.open(chat=cid, now=at(10))
            self.msg(at(10, 1), "hi", chat=cid)
        grants.scan_incoming(self.store, at(10, 2))
        r, post = self.wake(at(10, 3))
        self.assertEqual((len(r["fired"]), len(post.calls)), (20, 20))
        self.assertIn("cap", r["skipped"])

    def test_no_secret_no_fire_and_no_leak(self):
        self.open()
        self.msg(at(10, 1), "hi")
        grants.scan_incoming(self.store, at(10, 2))
        post = Post()
        r = grants.wake_due(self.store, self.cfg, {}, at(10, 3), post=post)
        self.assertEqual((r["fired"], post.calls), ([], []))

    def test_token_never_in_fire_log(self):
        self.open()
        self.msg(at(10, 1), "hi")
        grants.scan_incoming(self.store, at(10, 2))
        self.wake(at(10, 3))
        dump = json.dumps(self.store.health(at(10, 3)), default=str)
        self.assertNotIn("tok-MEET-SECRET", dump)


class FixtureTest(Base):
    def test_meetup_bot_fixture(self):
        import os
        path = os.path.join(os.path.dirname(__file__), "..", "fixtures", "meetup-bot.json")
        with open(path) as f:
            fx = json.load(f)
        gr = fx["grant"]
        g = self.open(now=at(10), chat=gr["chat"], purpose=gr["purpose"], hours=gr["hours"], max_msgs=gr["max_msgs"])
        for m in fx["messages"]:
            self.msg(int(datetime.fromisoformat(m["at"]).timestamp()), m["text"], chat=gr["chat"],
                     from_me=m["from_me"], name=gr["chat_name"])
        grants.scan_incoming(self.store, at(10, 10))
        row = self.grant(g["grant_id"])
        self.assertEqual((row["state"], row["handover_reason"]), (fx["expect"]["grant_state"], fx["expect"]["handover_reason"]))
        post = Post()
        r = grants.wake_due(self.store, self.cfg, SECRETS, at(10, 11), post=post)
        self.assertEqual(len(r["fired"]), 1)
        self.assertTrue(json.loads(post.calls[0][2])["text"].startswith(fx["expect"]["wake_text_prefix"]))
        sent = []
        out = grants.grant_send(self.store, self.cfg, g["grant_id"], "tomorrow?", at(10, 12), send=lambda c, t: sent.append(t))
        self.assertEqual((out["refused"], sent), (fx["expect"]["grant_send_refused"], []))


class RegistryTest(unittest.TestCase):
    def test_loads_through_the_registry(self):
        names = [n for n, _ in registry.modules()]
        self.assertIn("grants", names)
        hubs = {t["hub_name"] for t in registry.module_tools()}
        self.assertTrue({"hub_open_grant", "hub_close_grant", "hub_grant_status", "hub_grant_send"} <= hubs)
        with tempfile.TemporaryDirectory() as d:
            s = Store(d + "/s.sqlite")   # SCHEMA is created by Store.__init__ through the registry
            try:
                s._db.execute("SELECT COUNT(*) FROM grants")
                s._db.execute("SELECT COUNT(*) FROM grant_sends")
                self.assertIn("grants", registry.health(s, 0))
            finally:
                s.close()

    def test_tool_roundtrip_through_hub(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        hub = tools.Hub(s, dict(DEFAULTS), "t", clock=lambda: at(10))
        by = {t["name"]: t for t in registry.module_tools()}
        r = by["open_grant"]["fn"](hub, {"chat": CHAT, "purpose": "coffee"})
        tools.check_args(by["grant_status"]["inputSchema"], {"grant_id": r["grant_id"]})
        st = by["grant_status"]["fn"](hub, {"grant_id": r["grant_id"]})
        self.assertEqual(st["grants"][0]["state"], "open")


if __name__ == "__main__":
    unittest.main()
