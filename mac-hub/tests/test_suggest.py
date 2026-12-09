"""Suggestions in the Claude app: shown by a run, approved only in a later turn, capped, quiet at night."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions, plancheck, receipts, reply, suggest
from test_grants import at
from test_plancheck import PlanCheckTest, ME


class SuggestTest(unittest.TestCase):
    setUp_base = PlanCheckTest.setUp

    def setUp(self):
        self.setUp_base()
        self.cfg["suggest_channel"] = "claude"

    _list_events = PlanCheckTest._list_events
    _get_event = PlanCheckTest._get_event
    _patch_event = PlanCheckTest._patch_event
    _upcoming = PlanCheckTest._upcoming
    fire = PlanCheckTest.fire
    send = PlanCheckTest.send
    tick = PlanCheckTest.tick
    two_meetings = PlanCheckTest.two_meetings
    issue = PlanCheckTest.issue

    def stick(self, minutes=1):
        self.now += minutes * 60
        return suggest.on_tick(self.store, self.cfg, {}, self.now, fire=self.fire)

    def test_nothing_goes_to_whatsapp_and_one_wake_shows_it_after_five_minutes(self):
        i = self.issue()
        plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move coffee to 15:00", self.now, "e2", "2026-11-17T15:00:00+02:00")
        receipts.suggest_idea(self.store, "Summarise every evening", "he asked twice", self.now)
        self.tick()
        self.assertEqual(self.sent, [])                                                     # not in his WhatsApp chat
        self.fired.clear()
        self.assertEqual(self.stick(1)["woke"], False)                                      # the making run may show it
        self.assertEqual(self.stick(5)["woke"], True)
        self.assertEqual(self.fired, ["SUGGEST"])
        kinds = [x["kind"] for x in suggest.pending(self.store, self.cfg, self.now)]
        self.assertEqual(kinds, ["fix", "idea"])
        self.assertEqual(self.stick(10)["woke"], False)                                     # gap of 90 minutes

    def test_quiet_at_night_and_at_most_two_a_day(self):
        for n in (2, 1, 0):   # one a week, oldest first
            receipts.suggest_idea(self.store, "Idea %d" % n, "why", self.now - n * 7 * 86400)
        items = suggest.pending(self.store, self.cfg, self.now)
        self.assertEqual(len([x for x in items if x["kind"] != "note"]), 2)
        suggest.mark_shown(self.store, [x["item_id"] for x in items], self.now)
        self.assertEqual([x for x in suggest.pending(self.store, self.cfg, self.now) if x["kind"] != "note"], [])
        self.now = at(22, 0, day=(2026, 11, 16))
        self.assertEqual(self.stick()["why"], "quiet hours")

    def test_a_fix_is_applied_only_in_a_later_turn_and_his_words_are_kept(self):
        i = self.issue()
        r = plancheck.suggest_fix(self.store, self.cfg, i["issue_id"], "move coffee to 15:00", self.now, "e2", "2026-11-17T15:00:00+02:00")
        apply = lambda: plancheck.apply_fix(self.store, self.cfg, i["issue_id"], "e2", "2026-11-17T17:00:00+02:00", None, self.now,
                                            his_words="no, 17:00 is better")
        self.assertEqual(apply()["status"], "refused")                                      # not shown yet
        suggest.mark_shown(self.store, [r["fix_id"]], self.now)
        self.assertEqual(apply()["status"], "refused")                                      # the same breath
        self.now += suggest.APPROVE_AFTER
        self.assertEqual(plancheck.apply_fix(self.store, self.cfg, i["issue_id"], "e2", "2026-11-17T17:00:00+02:00", None,
                                             self.now)["status"], "refused")                 # his words are required
        self.assertEqual(apply()["status"], "done")
        self.assertEqual(self.cal["e2"]["start"]["dateTime"][:16], "2026-11-17T17:00")
        self.assertEqual(plancheck.issues(self.store, self.cfg, self.now)["his_fix_notes"][0]["his_words"], "no, 17:00 is better")

    def test_a_drafted_reply_is_never_sent_from_the_claude_app_and_still_reaches_whatsapp_for_his_thumbs_up(self):
        chat = "100000002@c.us"
        self.store.upsert_item("whatsapp", "wa:" + chat, "m1", self.now, "f1", {"chat_id": chat, "chat_name": "Test Friend Dana",
                               "sender": "Test Friend Dana", "from_me": False, "text": "free tomorrow?", "at": self.now})
        pid = reply.propose_reply(self.store, self.cfg, chat, "yes, 19:00 works", "she asked; he is free", self.now)["proposal_id"]

        class Hub:
            store, cfg = self.store, self.cfg

            def now(self):
                return 10 ** 10
        suggest.mark_shown(self.store, [pid], self.now, self.cfg)
        with self.assertRaises(ValueError):
            reply.tool_send(Hub(), {"proposal_id": pid})                                    # never from a "yes" here
        self.tick()
        self.assertIn("yes, 19:00 works", self.sent[-1][1])                                 # his 👍 in WhatsApp sends it

    def test_only_pending_items_can_be_marked_shown(self):
        r = suggest.mark_shown(self.store, ["idea_nothere", "prop_group"], self.now, self.cfg)
        self.assertEqual(r["marked"], 0)

    def test_his_answer_to_an_idea_is_recorded_only_after_he_saw_it(self):
        iid = receipts.suggest_idea(self.store, "Idea A", "why", self.now)["idea_id"]
        self.assertEqual(suggest.answer_idea(self.store, iid, "wanted", "yes please", self.now)["status"], "refused")
        suggest.mark_shown(self.store, [iid], self.now)
        self.assertEqual(suggest.answer_idea(self.store, iid, "wanted", "yes please", self.now + 200)["status"], "saved")
        self.assertEqual(receipts.ideas(self.store, self.now)[0]["state"], "wanted")

    def test_whatsapp_receipts_for_calendar_changes_still_go_out(self):
        ev = {"calendar": "personal", "summary": "Coffee", "start": "2026-11-17T19:00:00+02:00",
              "end": "2026-11-17T20:00:00+02:00", "location": "", "guests": [], "description": ""}
        aid = actions.new_action(self.store, "event_create", self.now + 60, "b1", "wa:100000002@c.us", None, False, "ev1", None, ev)
        actions.set_state(self.store, aid, "verified", self.now + 60)
        self.tick(2)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
