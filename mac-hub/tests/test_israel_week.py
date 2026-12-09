"""Weeks start on Sunday in Israel (owner 2026-12-07): the frame every planning tool hands the agents."""
import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mac_hub import actions

TZ = ZoneInfo("Asia/Jerusalem")
at = lambda *d: int(datetime(*d, tzinfo=TZ).timestamp())


class IsraelWeekTest(unittest.TestCase):
    def test_sunday_to_saturday_from_any_day(self):
        for day in range(6, 13):                                   # Sun 06.12.2026 .. Sat 12.12.2026
            w = actions.israel_week(at(2026, 12, day, 12, 0))
            self.assertEqual([x.split()[-1] for x in w["this_week"]], ["2026-12-06", "2026-12-12"])
            self.assertEqual([x.split()[-1] for x in w["next_week"]], ["2026-12-13", "2026-12-19"])
            self.assertEqual([x.split()[-1] for x in w["this_weekend"]], ["2026-12-11", "2026-12-12"])
        self.assertTrue(actions.israel_week(at(2026, 12, 6, 9, 0))["today"].startswith("ראשון"))   # ראשון

    def test_late_saturday_night_is_still_this_week(self):
        w = actions.israel_week(at(2026, 12, 12, 23, 30))
        self.assertEqual(w["this_week"][0].split()[-1], "2026-12-06")


if __name__ == "__main__":
    unittest.main()
