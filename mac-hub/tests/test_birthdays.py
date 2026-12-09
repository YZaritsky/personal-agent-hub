import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import birthdays, circle
from mac_hub.actions import TZ
from mac_hub.store import Store

T0 = 1_800_000_000   # 2027-01-15 10:00 Asia/Jerusalem
CFG = {"calendars": {"personal": {"calendar_id": "primary", "env": {}}}, "zohar_chat_ids": [], "redeliver_minutes": 30}


def day(n):
    return (datetime.fromtimestamp(T0, TZ) + timedelta(days=n)).strftime("%Y-%m-%d")


def bday(i, summary, n, **kw):
    ev = {"id": i, "status": "confirmed", "summary": summary, "start": {"date": day(n)}, "end": {"date": day(n + 1)}}
    ev.update(kw)
    return ev


class BirthdaysTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cals = {birthdays.CONTACTS_CALENDAR: [], "primary": []}
        self.fail = set()

    def run_gws(self, argv):
        params = json.loads(argv[argv.index("--params") + 1])
        cal = params["calendarId"]
        if cal in self.fail:
            return 1, "", "404 Not Found"
        return 0, json.dumps({"items": self.cals.get(cal, [])}), ""

    def upcoming(self, days=2):
        return birthdays.upcoming(self.store, CFG, T0, self.run_gws, days)

    def test_both_calendar_shapes_are_read_and_names_are_taken_out_of_the_title(self):
        self.cals[birthdays.CONTACTS_CALENDAR] = [bday("a", "Test Friend Omer's birthday", 1),
                                                  bday("b", "יום ההולדת של חבר בדיקה", 0)]
        self.cals["primary"] = [bday("c", "Happy birthday Test Friend Tal", 2, eventType="birthday"),
                                bday("d", "Dentist", 1),                                    # not a birthday
                                bday("a2", "Test Friend Omer's birthday", 1, eventType="birthday")]   # the same person twice
        got = self.upcoming()["birthdays"]
        self.assertEqual([(b["name"], b["in_days"]) for b in got],
                         [("חבר בדיקה", 0), ("Test Friend Omer", 1), ("Test Friend Tal", 2)])
        self.assertEqual(got[1]["date"], day(1))
        self.assertEqual(self.upcoming(days=1)["birthdays"][-1]["name"], "Test Friend Omer")

    def test_the_circle_marks_who_may_be_greeted(self):
        circle.circle_set(self.store, CFG, "Test Friend Omer", "omer@c.us", 30, True, False, T0)
        self.cals[birthdays.CONTACTS_CALENDAR] = [bday("a", "Test Friend Omer's birthday", 1),
                                                  bday("b", "Test Friend Gil's birthday", 1)]
        got = {b["name"]: (b["on_his_list"], b["greet"]) for b in self.upcoming()["birthdays"]}
        self.assertEqual(got, {"Test Friend Omer": (True, True), "Test Friend Gil": (False, False)})

    def test_zohar_and_his_own_birthday_are_left_out_and_a_missing_calendar_is_reported(self):
        self.cals[birthdays.CONTACTS_CALENDAR] = [bday("n", "Zohar's birthday", 1)]
        self.cals["primary"] = [bday("me", "Happy birthday!", 1, eventType="birthday")]
        self.assertEqual(self.upcoming()["birthdays"], [])
        self.fail = {birthdays.CONTACTS_CALENDAR}
        r = self.upcoming()
        self.assertEqual((r["birthdays"], r["unread"]), ([], ["contacts birthdays calendar"]))
        self.fail = {birthdays.CONTACTS_CALENDAR, "primary"}
        self.assertEqual(self.upcoming()["unread"], ["contacts birthdays calendar", "personal calendar"])
        with self.assertRaises(ValueError):
            self.upcoming(days=40)


if __name__ == "__main__":
    unittest.main()
