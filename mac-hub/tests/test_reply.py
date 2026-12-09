import unittest
from unittest import mock

from mac_hub import reply
from mac_hub.store import Store

T0 = 1_800_000_000
GROUP = "120363000000000001@g.us"
FAMILY = "120363000000000002@g.us"
ONE = "972500000001@s.whatsapp.net"
ZOHAR = "972500000002@s.whatsapp.net"
CFG = {"zohar_chat_ids": [ZOHAR], "family_group_id": FAMILY}


class Sender:
    def __init__(self, result=None, exc=None):
        self.calls, self.result, self.exc = [], result if result is not None else {"ok": True, "message_id": "m1"}, exc

    def __call__(self, chat_id, text):
        self.calls.append((chat_id, text))
        if self.exc:
            raise self.exc
        return self.result


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        for c in (GROUP, ONE, ZOHAR, FAMILY):
            self.wa(c, "Chat " + c[:5])

    def wa(self, chat, name):
        self.s.upsert_item("whatsapp", "wa:" + chat, "%s-%s" % (chat, name), T0, "f",
                           {"chat_id": chat, "chat_name": name, "sender": name, "from_me": False, "text": "hi", "at": T0})

    def propose(self, chat=GROUP, text="נתראה ב-5", ref="rowA", now=T0, cfg=CFG):
        return reply.propose_reply(self.s, cfg, chat, text, ref, now)["proposal_id"]

    def test_propose_registers_text_and_sends_nothing(self):
        send = Sender()
        pid = self.propose()
        self.assertTrue(pid.startswith("prop_"))
        self.assertEqual(send.calls, [])
        row = self.s._db.execute("SELECT chat_id, text, state, expires_at FROM reply_proposals").fetchone()
        self.assertEqual(row, (GROUP, "נתראה ב-5", "proposed", T0 + 48 * 3600))

    def test_send_sends_the_registered_text_byte_for_byte(self):
        pid = self.propose(text="  see you at 5 \n ok")
        send = Sender()
        r = reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        self.assertEqual(send.calls, [(GROUP, "  see you at 5 \n ok")])
        self.assertEqual(r["sent"], True)
        self.assertEqual(r["message_id"], "m1")

    def test_no_tool_sends_free_text(self):
        send_tool = next(t for t in reply.TOOLS if t["hub_name"] == "hub_send_approved")
        self.assertEqual(list(send_tool["inputSchema"]["properties"]), ["proposal_id"])
        self.assertEqual({t["hub_name"] for t in reply.TOOLS}, {"hub_propose_reply", "hub_send_approved"})

    def test_unknown_proposal_refused(self):
        send = Sender()
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, "prop_nope", T0 + 600, send)
        self.assertEqual(send.calls, [])

    def test_each_proposal_sends_at_most_once(self):
        pid = self.propose()
        send = Sender()
        reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 700, send)
        self.assertIn("already sent", str(cm.exception))
        self.assertEqual(len(send.calls), 1)

    def test_proposal_expires_after_48_hours(self):
        pid = self.propose()
        send = Sender()
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 48 * 3600, send)
        self.assertIn("expired", str(cm.exception))
        reply.send_approved(self.s, CFG, pid, T0 + 48 * 3600 - 1, send)
        self.assertEqual(len(send.calls), 1)

    def test_cannot_send_in_the_same_breath(self):
        pid = self.propose()
        send = Sender()
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 5, send)
        self.assertIn("too soon", str(cm.exception))
        self.assertEqual(send.calls, [])
        reply.send_approved(self.s, dict(CFG, reply_min_age_seconds=0), pid, T0 + 5, send)   # a later retry is fine
        self.assertEqual(len(send.calls), 1)

    def test_zohar_private_chat_refused_by_id_and_by_name(self):
        with self.assertRaises(ValueError) as cm:
            self.propose(chat=ZOHAR)
        self.assertIn("family group", str(cm.exception))
        self.wa(ONE, "Zohar Test")
        with self.assertRaises(ValueError):
            self.propose(chat=ONE)
        self.assertTrue(self.propose(chat=FAMILY))

    def test_zohar_added_to_config_after_propose_blocks_the_send(self):
        pid = self.propose(chat=ONE)
        send = Sender()
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, dict(CFG, zohar_chat_ids=[ONE]), pid, T0 + 600, send)
        self.assertEqual(send.calls, [])

    def _grants(self, state, chat=GROUP):
        self.s._db.execute(
            "INSERT INTO grants(id, chat_id, chat_name, purpose, state, opened_at, expires_at, max_msgs, pointer) "
            "VALUES('g_1', ?, 'x', 'p', ?, ?, ?, 5, 0)", (chat, state, T0 - 10, T0 + 10 * 3600))

    def test_chat_with_open_grant_refused_at_propose(self):
        self._grants("open")
        with self.assertRaises(ValueError) as cm:
            self.propose()
        self.assertIn("grant", str(cm.exception))

    def test_grant_opened_after_propose_blocks_the_send(self):
        pid = self.propose()
        self._grants("open")
        send = Sender()
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        self.assertEqual(send.calls, [])

    def test_closed_grant_does_not_block(self):
        self._grants("closed")
        self.assertTrue(self.propose())

    def test_uncertain_result_is_never_resent(self):
        pid = self.propose()
        send = Sender({"ok": False, "uncertain": True})
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        self.assertIn("uncertain", str(cm.exception))
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, pid, T0 + 700, send)
        self.assertEqual(len(send.calls), 1)

    def test_exception_in_send_counts_as_uncertain(self):
        pid = self.propose()
        send = Sender(exc=OSError("boom secret text"))
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        self.assertNotIn("secret", str(cm.exception))
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, pid, T0 + 700, Sender())

    def test_definite_failure_is_final_for_this_proposal(self):
        pid = self.propose()
        with self.assertRaises(ValueError) as cm:
            reply.send_approved(self.s, CFG, pid, T0 + 600, Sender({"ok": False, "error": "bridge down"}))
        self.assertIn("nothing was delivered", str(cm.exception))
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, pid, T0 + 700, Sender())

    def test_default_send_goes_through_wa_send(self):
        pid = self.propose()
        with mock.patch("mac_hub.wa_send.send", return_value={"ok": True, "message_id": "w1"}) as m:
            r = reply.send_approved(self.s, CFG, pid, T0 + 600)
        m.assert_called_once_with(GROUP, "נתראה ב-5", CFG, owner_direct=True)
        self.assertEqual(r["message_id"], "w1")

    def test_unknown_chat_refused_at_propose_and_at_send(self):
        with self.assertRaises(ValueError) as cm:
            self.propose(chat="972500000009@s.whatsapp.net")
        self.assertIn("unknown chat", str(cm.exception))
        self.s._db.execute("INSERT INTO reply_proposals VALUES('prop_x','972500000009@s.whatsapp.net','hi','r',"
                           "'proposed',?,?,NULL,NULL,NULL)", (T0, T0 + 3600))
        send = Sender()
        with self.assertRaises(ValueError):
            reply.send_approved(self.s, CFG, "prop_x", T0 + 600, send)
        self.assertEqual(send.calls, [])

    def test_jid_variants_are_one_chat(self):
        self.assertEqual(reply.canonical("+972500000002@c.us"), ZOHAR)
        for v in ("972500000002@c.us", "+972500000002@s.whatsapp.net", "wa:972500000002@C.US"):
            with self.assertRaises(ValueError, msg=v):
                self.propose(chat=v)
        self._grants("open", chat="972500000001@c.us")
        with self.assertRaises(ValueError):
            self.propose(chat=ONE)

    def test_known_chat_is_sent_under_the_stored_id(self):
        self.wa("972500000007@c.us", "Dana")
        pid = self.propose(chat="+972500000007@s.whatsapp.net")
        send = Sender()
        reply.send_approved(self.s, CFG, pid, T0 + 600, send)
        self.assertEqual(send.calls[0][0], "972500000007@c.us")

    def test_zohar_fails_closed(self):
        lid = "5551234567@lid"
        self.wa(lid, "Someone")
        cfg = dict(CFG, zohar_chat_ids=[lid])
        with self.assertRaises(ValueError):
            self.propose(chat=lid, cfg=cfg)
        self.wa("972500000005@s.whatsapp.net", None)   # no name: unknown, refused
        with self.assertRaises(ValueError):
            self.propose(chat="972500000005@s.whatsapp.net")
        with self.assertRaises(ValueError):   # config id in another JID form
            self.propose(chat=ONE, cfg=dict(CFG, zohar_chat_ids=["+972500000001@c.us"]))

    def test_same_text_same_chat_reuses_the_proposal(self):
        a = self.propose()
        b = self.propose(now=T0 + 30)
        self.assertEqual(a, b)
        self.assertNotEqual(a, self.propose(text="other"))

    def test_bad_arguments_refused(self):
        for chat, text, ref in (("Dana", "hi", "r"), (GROUP, "", "r"), (GROUP, "x" * 1001, "r"),
                                (GROUP, "a\x00b", "r"), (GROUP, "hi", ""), (GROUP, "hi", "r" * 101)):
            with self.assertRaises(ValueError, msg=(chat, text[:5], ref[:5])):
                reply.propose_reply(self.s, CFG, chat, text, ref, T0)
        self.assertTrue(reply.propose_reply(self.s, CFG, "wa:" + GROUP, "a\nb", "r", T0)["proposal_id"])

    def test_tools_use_hub_store_config_and_clock(self):
        hub = mock.Mock(store=self.s, cfg=CFG)
        hub.now.return_value = T0
        r = reply.TOOLS[0]["fn"](hub, {"chat_id": GROUP, "text": "ok", "suggestion_ref": "row1"})
        self.assertIn("proposal_id", r)
        hub.now.return_value = T0 + 600
        with mock.patch.object(reply, "_wa_send", return_value=Sender()):
            self.assertTrue(reply.TOOLS[1]["fn"](hub, {"proposal_id": r["proposal_id"]})["sent"])


if __name__ == "__main__":
    unittest.main()
