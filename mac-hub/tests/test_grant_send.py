"""grant_send (Track C2) and the WhatsApp send adapter: every guard is code (design §13 case 12), and wa_send's contract
(ok / definitely not sent / uncertain) that Track B's hub_send_approved relies on."""
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from mac_hub import grants, wa_send
from test_grants import CHAT, ZOHAR, Base, at


class Sender:
    def __init__(self, result=None, exc=None, store=None):
        self.calls, self.result, self.exc, self.store, self.intent_seen = [], result, exc, store, None

    def __call__(self, chat, text):
        self.calls.append((chat, text))
        if self.store is not None:
            self.intent_seen = self.store._db.execute("SELECT state, text FROM grant_sends").fetchall()
        if self.exc:
            raise self.exc
        return self.result or {"ok": True, "message_id": "wamid.%d" % len(self.calls)}


class GrantSendTest(Base):
    def setUp(self):
        super().setUp()
        self.g = self.open(now=at(10))["grant_id"]

    def send(self, text, now=None, sender=None, gid=None):
        sender = sender or Sender()
        r = grants.grant_send(self.store, self.cfg, gid or self.g, text, now or at(11), send=sender)
        return r, sender

    def refused(self, text, reason, **kw):
        r, s = self.send(text, **kw)
        self.assertEqual((r["sent"], r["refused"]), (False, reason), text)
        self.assertEqual(s.calls, [], text)   # a refusal never reaches the bridge

    def test_sends_a_short_text_in_an_open_grant(self):
        r, s = self.send("thursday 18:30 works?")
        self.assertEqual((r["sent"], r["left"]), (True, 5))
        self.assertEqual(s.calls, [(CHAT, "thursday 18:30 works?")])
        self.assertEqual(self.grant(self.g)["sent"], 1)
        self.assertEqual(self.grant(self.g)["pointer"], at(11))

    def test_hebrew_text_sends(self):
        self.assertTrue(self.send("חמישי בשש וחצי מתאים?")[0]["sent"])

    def test_closed_expired_and_unknown_grant_refused(self):
        grants.close_grant(self.store, self.g, "agreed", at(11))
        self.refused("ok", "grant not open")
        g2 = self.open(now=at(12), hours=1)["grant_id"]
        self.refused("ok", "grant not open", now=at(13, 1), gid=g2)
        self.refused("ok", "no such grant", gid="g_nope")

    def test_handover_grant_refused(self):
        self.msg(at(10, 30), "is this a bot?")
        grants.scan_incoming(self.store, at(10, 31))
        self.refused("ok", "grant not open")

    def test_outside_window_refused(self):
        self.refused("ok", "outside 08:00–22:00", now=at(22, 1))
        self.refused("ok", "outside 08:00–22:00", now=at(7, 59, (2026, 11, 12)))
        self.assertTrue(self.send("ok", now=at(8, 0, (2026, 11, 12)))[0]["sent"])

    def test_send_window_jerusalem_across_dst(self):
        # Sunday 25 Oct 2026: Israel clocks go back at 02:00, so the same wall time is an hour later in UTC than the day before.
        g = self.open(now=at(9, 0, (2026, 10, 25)), chat="100000077@s.whatsapp.net", hours=24)["grant_id"]
        self.refused("ok", "outside 08:00–22:00", now=at(22, 1, (2026, 10, 25)), gid=g)
        r, _ = self.send("ok", now=at(21, 59, (2026, 10, 25)), gid=g)
        self.assertTrue(r["sent"])
        from datetime import datetime, timezone
        utc = lambda e: datetime.fromtimestamp(e, timezone.utc).strftime("%H:%M")
        self.assertEqual(utc(at(21, 59, (2026, 10, 25))), "19:59")   # +02:00 after the change
        self.assertEqual(utc(at(21, 59, (2026, 10, 24))), "18:59")   # +03:00 the day before

    def test_budget_spent(self):
        g = self.open(now=at(10), chat="100000078@s.whatsapp.net", max_msgs=2)["grant_id"]
        for _ in range(2):
            self.assertTrue(self.send("ok", gid=g)[0]["sent"])
        self.refused("ok", "stuck: handed over to him", gid=g)   # not a silent stop: he is told (owner 2026-11-18)
        row = self.grant(g)
        self.assertEqual((row["state"], row["handover_reason"]), ("handover", "stuck: 2 messages and no agreement"))
        self.refused("ok", "grant not open", gid=g)

    def test_sent_counts_against_budget(self):
        g = self.open(now=at(10), chat="100000079@s.whatsapp.net", max_msgs=3)["grant_id"]
        self.assertEqual(self.send("one", gid=g)[0]["left"], 2)
        self.assertEqual(self.send("two", gid=g)[0]["left"], 1)
        self.assertEqual(grants.grant_status(self.store, g, at(11))["grants"][0]["left"], 1)

    def test_more_than_60_words(self):
        self.assertTrue(self.send(" ".join(["word"] * 60))[0]["sent"])
        self.refused(" ".join(["word"] * 61), "more than 60 words")

    def test_links(self):
        for t in ("see https://x.example/a", "go to www.site", "wa.me/972", "mail me at foo.com", "try site.co.il"):
            self.refused(t, "link")

    def test_six_digit_numbers(self):
        for t in ("call 0501234567", "my number 050-123 456", "code 123456", "972 50 123 4567"):
            self.refused(t, "6+ digit number")
        self.assertTrue(self.send("19:00 on the 12.11")[0]["sent"])

    def test_dates_times_and_day_numbers_pass_the_digit_guard(self):
        for i, t in enumerate(("יום ה׳ 12.11 ב-19:00", "18:00\u201320:00", "18-20", "12/11", "12.11.26", "12.11.2026", "12/11/2026",
                  "thursday 7:30", "ב-9:15 או 18:30", "the 12th or the 15", "ביום 12.11 או 15.11 ב-18:00",
                  "see you in 2027", "12.11 19:00", "19:00 12.11")):
            gid = self.open(now=at(10), chat="1000010%02d@c.us" % i)["grant_id"]   # a fresh budget each
            r, s = self.send(t, gid=gid)
            self.assertTrue(r["sent"], t)

    def test_phones_codes_and_ids_still_refused(self):
        for t in ("050-123-4567", "0501234567", "1 2 3 4 5 6 7", "קוד 482913", "my id 31234567", "972 50 123 4567",
                  "call 050.123.4567", "050/123/4567", "year 2031 ok", "pin 1234", "12:30 and 0501234567",
                  "123456", "1 2 3 4 5 6", "12.11.2031", "050-18-20-45", "ת\"ז 0 1 2 3 4 5 6 7 8"):
            self.refused(t, "6+ digit number")

    def test_payment_words(self):
        for t in ("I will pay you", "100 ₪", "bit me", "שלח כסף", "תשלום בביט", "send $5", "my credit card"):
            self.refused(t, "payment words")

    def test_agent_words(self):
        for t in ("I am a bot", "talk to my AI", "my agent says", "אני בוט", "סוכן של אלכס", "Claude here"):
            self.refused(t, "agent words")
        self.assertTrue(self.send("both of us are free")[0]["sent"])   # "both" is not "bot"

    def test_empty_text(self):
        self.refused("  ", "empty message")

    def test_zohar_private_chat_refused_even_inside_a_grant(self):
        # A grant that predates the config entry: the guard re-checks at send time.
        g = self.open(now=at(10), chat="100000080@s.whatsapp.net")["grant_id"]
        self.cfg["zohar_chat_ids"].append("100000080@s.whatsapp.net")
        self.refused("ok", "zohar", gid=g)
        g2 = self.open(now=at(10), chat="100000081@s.whatsapp.net")["grant_id"]
        self.msg(at(10, 1), "hi", chat="100000081@s.whatsapp.net", name="Zohar Z")
        self.refused("ok", "zohar", gid=g2)

    def test_intent_row_before_sending_and_text_stays_in_db(self):
        out, err = io.StringIO(), io.StringIO()
        s = Sender(store=self.store)
        with redirect_stdout(out), redirect_stderr(err):
            self.send("hello there", sender=s)
        self.assertEqual(s.intent_seen, [("intent", "hello there")])
        self.assertEqual(self.store._db.execute("SELECT state FROM grant_sends").fetchall(), [("sent",)])
        self.assertNotIn("hello there", out.getvalue() + err.getvalue())

    def test_uncertain_blocks_until_reconciled(self):
        r, _ = self.send("see you", sender=Sender({"ok": False, "uncertain": True, "error": "timeout"}))
        self.assertEqual(r["refused"], "earlier delivery uncertain")
        self.assertEqual(self.grant(self.g)["sent"], 0)
        s = Sender()
        self.refused("see you again", "earlier delivery uncertain", sender=s)
        # the poller has not seen it yet and has not read since: still blocked
        grants.reconcile(self.store, at(11, 20))
        self.refused("see you again", "earlier delivery uncertain", sender=s)
        # found in the chat as his own message: it was delivered, counted, and the block lifts (never resent)
        self.msg(at(11, 1), "see you", from_me=True)
        self.assertEqual(grants.reconcile(self.store, at(11, 20)), {"sent": 1, "failed": 0})
        self.assertEqual(self.grant(self.g)["sent"], 1)
        self.assertTrue(self.send("see you again", now=at(11, 21))[0]["sent"])

    def test_uncertain_failed_only_when_poller_confirms_absence(self):
        self.send("hi", sender=Sender(exc=TimeoutError("boom")))
        self.store.mark_source("whatsapp", True, None, at(11, 10))   # read OK 10 min after the intent
        self.assertEqual(grants.reconcile(self.store, at(11, 20)), {"sent": 0, "failed": 1})
        self.assertTrue(self.send("hi", now=at(11, 21))[0]["sent"])
        self.assertEqual(self.grant(self.g)["sent"], 1)

    def test_definite_failure_is_not_counted_and_not_blocking(self):
        r, _ = self.send("hi", sender=Sender({"ok": False, "error": "bridge unreachable"}))
        self.assertEqual(r["refused"], "not sent")
        self.assertEqual(self.grant(self.g)["sent"], 0)
        self.assertTrue(self.send("hi")[0]["sent"])

    def test_case_12_every_guard_by_code(self):
        # §13 case 12: 22:01, a closed grant, 13 words, a link, Zohar's private chat: all refused, nothing sent.
        s = Sender()
        self.refused("ok", "outside 08:00–22:00", now=at(22, 1), sender=s)
        self.refused(" ".join(["w"] * 61), "more than 60 words", sender=s)
        self.refused("see http://x.example", "link", sender=s)
        grants.close_grant(self.store, self.g, "cancelled", at(11))
        self.refused("ok", "grant not open", sender=s)
        self.cfg["zohar_chat_ids"] = [CHAT]
        g = self.open(now=at(12), chat="100000090@s.whatsapp.net")["grant_id"]
        self.cfg["zohar_chat_ids"].append("100000090@s.whatsapp.net")
        self.refused("ok", "zohar", gid=g, sender=s)
        self.assertEqual(s.calls, [])
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM grant_sends").fetchone()[0], 0)


    # --- security review fixes ---

    def test_only_personal_chat_ids_can_get_a_grant(self):
        for bad in ("120363000000000001@broadcast", "status@broadcast", "120363000000000001@newsletter",
                    "100000009@g.us", "abc@s.whatsapp.net", "1234@c.us", "100000001@s.whatsapp.net.evil",
                    "100000001@S.whatsapp.net", "100000001:7@s.whatsapp.net", "100000001@lid "):
            with self.assertRaises(ValueError, msg=bad):
                self.open(chat=bad)
        for good in ("100000011@c.us", "100000012@s.whatsapp.net", "100000013@lid"):
            self.open(chat=good)

    def test_grant_send_rechecks_the_chat_id_right_before_sending(self):
        self.store._db.execute("UPDATE grants SET chat_id='status@broadcast' WHERE id=?", (self.g,))
        self.refused("ok", "not a person's chat")
        self.store._db.execute("UPDATE grants SET chat_id=? WHERE id=?", (ZOHAR, self.g))
        self.refused("ok", "zohar")

    def test_bypass_invisible_characters_and_lookalikes(self):
        for t in ("I am a b\u200do\u200dt", "my \u200fAI\u200f", "ｂｏｔ here", "ａｇｅｎｔ", "Cla\u2060ude",
                  "pa\u200by me", "ｗｗｗ.x"):
            r, s = self.send(t)
            self.assertFalse(r["sent"], t)
            self.assertEqual(s.calls, [], t)

    def test_bypass_non_printing_characters_refused(self):
        for t in ("hello\x07there", "hi\x00", "hi \ue000", "hi\u2028there", "hi\x1b[0m"):
            self.refused(t, "non-printing characters")

    def test_what_is_checked_is_what_is_sent(self):
        r, s = self.send("see\u200b you\tthursday\n")
        self.assertEqual(s.calls, [(CHAT, "see you thursday")])

    def test_bypass_word_count_by_runs_of_letters_and_digits(self):
        ok = "-".join("w%d" % i for i in range(60))
        self.assertTrue(self.send(ok)[0]["sent"])
        letters = [chr(ord("a") + i % 26) for i in range(61)]
        for t in ("-".join("w%d" % i for i in range(61)), ",".join(letters), "/".join(letters),
                  "\u05be".join("\u05d0" for _ in range(61)), "\n".join("word" for _ in range(61))):
            r, s = self.send(t)
            self.assertEqual((r["sent"], s.calls), (False, []), t)

    def test_bypass_links_any_dot_between_letters(self):
        for t in ("site.com", "go to a.b", "t.me/x", "foo.bar", "ex-ample.xyz", "mine.לינק", "site1.com", "x.y1",
                  "ＷＷＷ.example", "h t t p s://x", "visit Example.Com now"):
            r, s = self.send(t)
            self.assertEqual((r["sent"], s.calls), (False, []), t)
        for ok in ("thursday 12.11 works", "19:30 ok?", "see you at 6.5"):
            self.assertTrue(self.send(ok)[0]["sent"], ok)

    def test_bypass_digits_with_any_separators_and_scripts(self):
        for t in ("0 5 0 1 2 3 4 5 6 7", "050.123.45.67", "050/123/4567", "050 - 123 - 4567", "050\u200b1234567",
                  "٠٥٠١٢٣٤٥٦٧", "०५०१२३४५६७", "０５０１２３４５６７", "9-7-2 5-0-1 2-3", "code: 1 2 3 4 5 6", "(050) 123_4567"):
            r, s = self.send(t)
            self.assertEqual((r["sent"], s.calls), (False, []), t)

    def test_toctou_unscanned_bot_question_blocks_the_send(self):
        # He is asked "is this a bot?" after the last tick; no scan has run, but grant_send looks first.
        self.msg(at(10, 30), "wait, is this a bot?")
        r, s = self.send("thursday?", now=at(10, 31))
        self.assertEqual((r["refused"], s.calls), ("grant not open", []))
        self.assertEqual(self.grant(self.g)["state"], "handover")
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM grant_sends").fetchone()[0], 0)

    def test_toctou_expiry_at_the_send_moment(self):
        r, s = self.send("ok", now=at(10) + 72 * 3600)
        self.assertEqual((r["refused"], s.calls), ("grant not open", []))
        self.assertEqual(self.grant(self.g)["state"], "expired")

    def test_toctou_state_changed_by_another_caller_between_calls(self):
        # the state is read inside the lock: a close that lands first wins
        grants.close_grant(self.store, self.g, "agreed", at(11))
        r, s = self.send("ok")
        self.assertEqual((r["refused"], s.calls), ("grant not open", []))

    def test_tool_uses_wa_send_adapter_by_default(self):
        from unittest import mock
        with mock.patch.object(wa_send, "send", return_value={"ok": True, "message_id": "m"}) as m:
            r = grants.grant_send(self.store, self.cfg, self.g, "hello", at(11))
        self.assertTrue(r["sent"])
        self.assertEqual(m.call_args.args[:2], (CHAT, "hello"))
        self.assertNotIn("owner_direct", m.call_args.kwargs)   # fail closed: a grant is never owner-direct
        self.assertEqual(m.call_args.kwargs["purpose"], grants._row(self.store, self.g)["purpose"])


class WaSendTest(unittest.TestCase):
    """The transport is Hermes's WhatsApp guard CLI (wa_chat_access.py); `run` is injected, no real subprocess."""
    CHAT = "1@s.whatsapp.net"
    NOW = 1789000000.0

    def setUp(self):
        import os
        import tempfile
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.py = os.path.join(self.d.name, "python3")
        self.script = os.path.join(self.d.name, "wa_chat_access.py")
        self.links = os.path.join(self.d.name, "data", "links.json")
        for f in (self.py, self.script):
            open(f, "w").close()
        self.cfg = {"wa_python": self.py, "wa_access_script": self.script, "wa_owner_links": self.links}

    def runner(self, send=(0, "sent", ""), read=(0, "hi there", ""), open_=(0, "", ""), stop=(0, "", "")):
        calls = []

        def run(argv, timeout):
            calls.append((argv, timeout))
            r = {"open": open_, "send": send, "read": read, "stop": stop}[argv[2]]
            if isinstance(r, BaseException):
                raise r
            return r
        run.calls = calls
        return run

    def go(self, run, text="hi there", **kw):
        kw.setdefault("now", self.NOW)
        return wa_send.send(self.CHAT, text, cfg=self.cfg, run=run, **kw)

    def links_list(self):
        import os
        if not os.path.exists(self.links):
            return None
        return json.load(open(self.links))

    def test_owner_direct_flow(self):
        import os
        run = self.runner()
        r = self.go(run, owner_direct=True)
        self.assertEqual(r, {"ok": True, "read_back_confirmed": True})
        verbs = [c[0][2] for c in run.calls]
        self.assertEqual(verbs, ["open", "send", "read", "stop"])
        op = run.calls[0][0]
        self.assertEqual(op[:2], [self.py, self.script])
        for a in (["--mode", "autonomous"], ["--chat", self.CHAT], ["--hours", "1"], ["--max-msgs", "1"],
                  ["--purpose", "One reply the owner approved in Claude"]):
            i = op.index(a[0])
            self.assertEqual(op[i:i + 2], a)
        name = op[3]
        self.assertTrue(name.startswith("claude-"))
        self.assertEqual(run.calls[1][0], [self.py, self.script, "send", name, "hi there"])
        self.assertEqual(run.calls[2][0], [self.py, self.script, "read", name, "3"])
        self.assertEqual(run.calls[3][0], [self.py, self.script, "stop", name])
        self.assertTrue(all(c[1] == 180 for c in run.calls))
        lst = self.links_list()
        self.assertEqual(len(lst), 1)
        self.assertEqual((lst[0]["chat"], lst[0]["text"], lst[0]["source"]),
                         (self.CHAT, "hi there", "owner-direct via Claude hub_send_approved"))
        self.assertEqual(lst[0]["expires"], "2026-09-10T00:29:40Z")   # NOW + 3 minutes
        self.assertEqual(oct(os.stat(self.links).st_mode & 0o777), "0o600")

    def test_grant_send_writes_no_owner_link_and_uses_grant_purpose(self):
        run = self.runner()
        r = self.go(run, purpose="Meetup with Dana")
        self.assertTrue(r["ok"])
        self.assertIsNone(self.links_list())
        op = run.calls[0][0]
        self.assertEqual(op[op.index("--purpose") + 1], "Meetup with Dana")

    def test_owner_direct_defaults_to_false(self):
        self.go(self.runner())
        self.assertIsNone(self.links_list())

    def test_links_file_prunes_expired_and_keeps_others(self):
        import os
        os.makedirs(os.path.dirname(self.links))
        json.dump([{"chat": "x", "text": "old", "expires": "2026-09-09T23:26:40Z", "source": "s"},
                   {"chat": "y", "text": "live", "expires": "2026-09-10T01:26:40Z", "source": "s"}],
                  open(self.links, "w"))
        self.go(self.runner(), owner_direct=True)
        self.assertEqual([e["text"] for e in self.links_list()], ["live", "hi there"])
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.links))], ["links.json"])   # no temp file left

    def test_corrupt_links_file_is_replaced_not_fatal(self):
        import os
        os.makedirs(os.path.dirname(self.links))
        open(self.links, "w").write("{not json")
        self.assertTrue(self.go(self.runner(), owner_direct=True)["ok"])
        self.assertEqual(len(self.links_list()), 1)

    def test_read_back_not_confirmed_is_still_ok(self):
        r = self.go(self.runner(read=(0, "something else", "")))
        self.assertEqual(r, {"ok": True, "read_back_confirmed": False})
        r = self.go(self.runner(read=(1, "", "boom")))
        self.assertEqual(r, {"ok": True, "read_back_confirmed": False})
        r = self.go(self.runner(read=RuntimeError("x")))
        self.assertEqual(r, {"ok": True, "read_back_confirmed": False})

    def test_rc3_is_uncertain_and_never_retried(self):
        run = self.runner(send=(3, "", "locked"))
        r = self.go(run)
        self.assertEqual((r["ok"], r["uncertain"]), (False, True))
        self.assertIn("Do not retry", r["error"])
        verbs = [c[0][2] for c in run.calls]
        self.assertEqual(verbs, ["open", "send", "stop"])   # one send only; the grant is stopped

    def test_send_timeout_or_crash_is_uncertain(self):
        for exc in (TimeoutError(), OSError("x")):
            run = self.runner(send=exc)
            r = self.go(run)
            self.assertEqual((r["ok"], r.get("uncertain")), (False, True))
            self.assertEqual([c[0][2] for c in run.calls].count("send"), 1)
            self.assertEqual(run.calls[-1][0][2], "stop")

    def test_unknown_exit_code_is_uncertain(self):
        for rc in (4, 137, -9):
            run = self.runner(send=(rc, "", "x"))
            r = self.go(run)
            self.assertEqual((r["ok"], r.get("uncertain")), (False, True))
            self.assertEqual([c[0][2] for c in run.calls].count("send"), 1)

    def test_dash_leading_text_never_reaches_the_cli(self):
        run = self.runner()
        r = self.go(run, text="--mode open")
        self.assertFalse(r["ok"])
        self.assertEqual(run.calls, [])

    def test_guard_refusal_is_definitely_not_sent(self):
        run = self.runner(send=(1, "", "outside window"))
        r = self.go(run)
        self.assertEqual(r["ok"], False)
        self.assertNotIn("uncertain", r)
        self.assertIn("refused", r["error"])
        self.assertEqual(run.calls[-1][0][2], "stop")

    def test_open_failure_sends_nothing(self):
        for o in ((2, "", "no"), RuntimeError("x")):
            run = self.runner(open_=o)
            r = self.go(run)
            self.assertEqual(r["ok"], False)
            self.assertNotIn("uncertain", r)
            self.assertNotIn("send", [c[0][2] for c in run.calls])

    def test_stop_failure_does_not_change_result(self):
        self.assertTrue(self.go(self.runner(stop=RuntimeError("x")))["ok"])

    def test_missing_script_or_python_sends_nothing(self):
        import os
        for key in ("wa_python", "wa_access_script"):
            cfg = dict(self.cfg, **{key: os.path.join(self.d.name, "nope")})
            run = self.runner()
            r = wa_send.send(self.CHAT, "hi", cfg=cfg, run=run, owner_direct=True, now=self.NOW)
            self.assertEqual(r["ok"], False)
            self.assertNotIn("uncertain", r)
            self.assertIn(key, r["error"])
            self.assertEqual(run.calls, [])
        self.assertIsNone(self.links_list())

    def test_default_python_is_newest_glob_match(self):
        import os
        home = os.path.join(self.d.name, "home")
        for v in ("3.14.7", "3.14.7_2"):
            b = os.path.join(home, ".hermes", "tools", "python-" + v, "bin")
            os.makedirs(b)
            open(os.path.join(b, "python3"), "w").close()
        os.makedirs(os.path.join(home, ".hermes", "scripts"))
        open(os.path.join(home, ".hermes", "scripts", "wa_chat_access.py"), "w").close()
        from unittest import mock
        run = self.runner()
        with mock.patch.dict(os.environ, {"HOME": home}):
            r = wa_send.send(self.CHAT, "hi there", cfg={}, run=run, now=self.NOW)
        self.assertTrue(r["ok"])
        self.assertEqual(run.calls[0][0][0], os.path.join(home, ".hermes", "tools", "python-3.14.7_2", "bin", "python3"))

    def test_bad_input_never_runs(self):
        run = self.runner()
        for chat, text in (("", "hi"), (self.CHAT, " "), (None, "hi"), (self.CHAT, "x" * 4001)):
            self.assertFalse(wa_send.send(chat, text, cfg=self.cfg, run=run)["ok"])
        self.assertEqual(run.calls, [])

    def test_old_post_transport_is_refused(self):
        run = self.runner()
        r = wa_send.send(self.CHAT, "hi", cfg=self.cfg, post=lambda *a: (200, b""), run=run)
        self.assertEqual(r["ok"], False)
        self.assertEqual(run.calls, [])

    def test_never_raises_and_never_echoes_text(self):
        r = self.go(self.runner(send=RuntimeError("secret words")), text="secret words")
        self.assertNotIn("secret", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
