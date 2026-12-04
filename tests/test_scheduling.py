import unittest
from datetime import date, datetime, timezone

from scheduling.time import TimeRange, next_week_dates, parse_range_text, parse_time_range, wiw_timestamps


class TimeRangeTests(unittest.TestCase):
    def test_accepts_and_normalizes(self):
        for s, e, want in [("09:00", "19:00", ("09:00", "19:00")), ("11:00", "21:00", ("11:00", "21:00")),
                           ("9:00", "17:00", ("09:00", "17:00"))]:
            with self.subTest(s=s, e=e):
                r = parse_time_range(s, e)
                self.assertEqual((r.start, r.end), want)
        self.assertEqual(parse_range_text(" 9:00 - 17:00 "), TimeRange("09:00", "17:00"))

    def test_rejects(self):
        for s, e in [("08:59", "12:00"), ("12:00", "21:01"), ("09:00", "21:00"), ("09:00", "19:01"),
                     ("15:00", "10:00"), ("12:00", "12:00"), ("24:00", "25:00"), ("abc", "10:00")]:
            with self.subTest(s=s, e=e):
                self.assertIsInstance(parse_time_range(s, e), str)
        self.assertIsInstance(parse_range_text("0900"), str)


class NextWeekTests(unittest.TestCase):
    def test_sunday_late_night_new_york(self):
        # Sunday 2027-03-07 23:30 New York is already Monday 04:30 UTC.
        now = datetime(2027, 3, 8, 4, 30, tzinfo=timezone.utc)
        days = next_week_dates(now)
        self.assertEqual(days["mon"], date(2027, 3, 8))
        self.assertEqual(days["fri"], date(2027, 3, 12))

    def test_dst_keeps_local_time(self):
        before = wiw_timestamps(date(2027, 3, 1), TimeRange("09:00", "17:00"))
        after = wiw_timestamps(date(2027, 3, 15), TimeRange("09:00", "17:00"))
        self.assertTrue(before[0].endswith("09:00:00 -0500"))
        self.assertTrue(after[0].endswith("09:00:00 -0400"))


class ScheduleTests(unittest.TestCase):
    def test_off_wins_and_remaining(self):
        from scheduling.schedule import FormChoices, build_schedule, remaining_days

        nine_five = TimeRange("09:00", "17:00")
        c = FormChoices(first_day="wed", first_range=nine_five, same=["thu", "fri"], off=["fri", "mon"])
        self.assertEqual(remaining_days(c), ["tue"])
        self.assertEqual(
            build_schedule(c, {"tue": TimeRange("10:00", "14:00")}),
            {"tue": TimeRange("10:00", "14:00"), "wed": nine_five, "thu": nine_five},
        )
