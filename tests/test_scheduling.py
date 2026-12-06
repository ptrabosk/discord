import unittest
from unittest import mock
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


class WiwClientTests(unittest.IsolatedAsyncioTestCase):
    def client(self):
        from scheduling.config import SchedulingConfig
        from scheduling.wiw import WiwClient

        return WiwClient(SchedulingConfig(1, 2, "key", "bot@example.com", "pw", ()))

    async def test_email_match_ignores_case_and_spaces(self):
        c = self.client()
        users = {"users": [{"id": 7, "email": "agent@example.com", "locations": [3, 4]},
                           {"id": 8, "email": "other@example.com", "locations": [3]}]}
        with mock.patch.object(c, "_request", mock.AsyncMock(return_value=users)):
            user = await c.find_user("  Agent@Example.COM ")
            self.assertEqual(user.id, 7)
            self.assertTrue(user.works_at(4))
            self.assertFalse(user.works_at(5))
            self.assertIsNone(await c.find_user("nobody@example.com"))

    async def test_create_shift_is_published_with_location_and_color(self):
        c = self.client()
        shift = {"shift": {"id": 1, "user_id": 7, "location_id": 3, "start_time": "s", "end_time": "e"}}
        with mock.patch.object(c, "_request", mock.AsyncMock(return_value=shift)) as req:
            await c.create_shift(user_id=7, location_id=3, color="cc0000", start="s", end="e")
        method, path = req.call_args.args
        body = req.call_args.kwargs["json"]
        self.assertEqual((method, path), ("POST", "/2/shifts"))
        self.assertIs(body["published"], True)
        self.assertEqual((body["color"], body["location_id"], body["user_id"]), ("cc0000", 3, 7))


class FakeWiw:
    def __init__(self, fail_on_create=None):
        self.log, self.fail_on_create, self.next_id = [], fail_on_create, 100

    async def create_shift(self, *, user_id, location_id, color, start, end):
        from scheduling.wiw import WiwError, WiwShift

        self.log.append(("create", start))
        if len([x for x in self.log if x[0] == "create"]) == self.fail_on_create:
            raise WiwError("boom")
        self.next_id += 1
        return WiwShift(self.next_id, user_id, location_id, start, end)

    async def delete_shift(self, shift_id):
        self.log.append(("delete", shift_id))


class ApplyTests(unittest.IsolatedAsyncioTestCase):
    def existing(self):
        from scheduling.wiw import WiwShift

        return [WiwShift(i, 7, 3, f"old{i}", f"oldend{i}") for i in (1, 2, 3)]

    async def test_creates_all_then_deletes_old(self):
        from scheduling.apply import apply_schedule

        fake = FakeWiw()
        r = await apply_schedule(fake, user_id=7, location_id=3, color="c", shifts=[("a", "b"), ("c", "d")],
                                 existing=self.existing())
        self.assertTrue(r.ok)
        self.assertEqual(fake.log, [("create", "a"), ("create", "c"), ("delete", 1), ("delete", 2), ("delete", 3)])
        self.assertEqual([s.id for s in r.replaced], [1, 2, 3])

    async def test_failed_create_rolls_back_and_keeps_old(self):
        from scheduling.apply import apply_schedule

        fake = FakeWiw(fail_on_create=3)
        r = await apply_schedule(fake, user_id=7, location_id=3, color="c",
                                 shifts=[("a", "b"), ("c", "d"), ("e", "f")], existing=self.existing())
        self.assertFalse(r.ok)
        self.assertTrue(r.rolled_back)
        self.assertEqual(r.leftover_ids, [])
        deleted = [x[1] for x in fake.log if x[0] == "delete"]
        self.assertEqual(sorted(deleted), [101, 102])


class SessionTests(unittest.TestCase):
    def test_confirm_once_and_expiry(self):
        from scheduling import session as s

        s.start_session(1, email="a@x.com", wiw_user_id=7, location_name="White Glove", now=0)
        self.assertIsNotNone(s.claim_confirm(1, now=10))
        self.assertIsNone(s.claim_confirm(1, now=11))

        s.start_session(1, email="a@x.com", wiw_user_id=7, location_name="White Glove", now=0)
        self.assertIsNotNone(s.get_session(1, now=899))
        self.assertIsNone(s.get_session(1, now=901))


class ListShiftsTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_this_users_shifts_on_this_schedule_next_week(self):
        from scheduling.config import SchedulingConfig
        from scheduling.wiw import WiwClient

        c = WiwClient(SchedulingConfig(1, 2, "key", "bot@example.com", "pw", ()))
        mon = "Mon, 07 Dec 2026 09:00:00 -0500"
        shifts = {"shifts": [
            {"id": 1, "user_id": 7, "location_id": 3, "start_time": mon, "end_time": mon},
            {"id": 2, "user_id": 7, "location_id": 4, "start_time": mon, "end_time": mon},  # other schedule
            {"id": 3, "user_id": 8, "location_id": 3, "start_time": mon, "end_time": mon},  # other user
            {"id": 4, "user_id": 7, "location_id": 3, "start_time": "Mon, 14 Dec 2026 09:00:00 -0500",
             "end_time": mon},  # the week after
        ]}
        with mock.patch.object(c, "_request", mock.AsyncMock(return_value=shifts)):
            got = await c.list_shifts(7, 3, date(2026, 12, 7), date(2026, 12, 11))
        self.assertEqual([s.id for s in got], [1])


class LoadConfigTests(unittest.TestCase):
    ENV = {"SCHEDULE_CHANNEL_ID": "1", "SCHEDULE_OWNER_USER_ID": "2", "WIW_API_KEY": "k",
           "WIW_EMAIL": "bot@example.com", "WIW_PASSWORD": "pw"}

    def load(self, locations):
        import json, tempfile
        from pathlib import Path
        from scheduling.config import load_config

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", self.ENV):
            path = Path(tmp) / "scheduling.json"
            path.write_text(json.dumps({"locations": locations}))
            return load_config(path)

    def test_a_placeholder_location_id_is_refused_at_load(self):
        with self.assertRaisesRegex(ValueError, "no wiw_location_id for: Email Strategy"):
            self.load([{"name": "White Glove", "wiw_location_id": 5, "color": "CCA454"},
                       {"name": "Email Strategy", "wiw_location_id": 0, "color": "000000"}])

    def test_real_location_ids_load(self):
        config = self.load([{"name": "White Glove", "wiw_location_id": 5, "color": "CCA454"}])
        self.assertEqual(config.location("White Glove").wiw_location_id, 5)
