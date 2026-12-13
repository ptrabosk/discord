import asyncio
import dataclasses
import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot import wiw_checks
from bot.wiw_checks import SEND_AT, WiwDailyCheck, parse_days, pay_period, payroll_message, previous_day
from database import database
from scheduling.daily_check import Shift, agent_message, backfill_message, build_blocks, find_issues, summary_message
from scheduling.time import TZ
from scheduling.wiw import WiwPerson, WiwShift, WiwTime

DAY = datetime.date(2026, 12, 10)
NOW = datetime.datetime(2026, 12, 11, 3, 0, tzinfo=TZ)
A, B, FN = 1, 2, 99  # locations; FN is Fashion Nova
LOCATIONS = {A: "White Glove", B: "Professional Services", FN: "Fashion Nova"}


def at(hhmm, day=DAY):
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime.combine(day, datetime.time(h, m), tzinfo=TZ)


def shift(start, end, loc=A, user=7):
    return Shift(user, loc, at(start), at(end))


_ids = iter(range(1000, 100000))


def entry(start, end, loc=A, user=7):
    return WiwTime(next(_ids), user, loc, at(start), at(end) if end else None)


def check(shifts, times):
    return find_issues(DAY, shifts, times, {FN}, NOW).get(7, [])


class RuleTests(unittest.TestCase):
    def test_consecutive_shifts_merge_into_one_block(self):
        blocks = build_blocks([shift("16:00", "18:00"), shift("14:00", "16:00")])
        self.assertEqual([(b.start, b.end) for b in blocks], [(at("14:00"), at("18:00"))])

    def test_consecutive_block_within_grace_not_flagged(self):
        self.assertEqual(check([shift("14:00", "16:00"), shift("16:00", "18:00")], [entry("14:00", "18:15")]), [])

    def test_consecutive_block_over_grace_flagged_on_total(self):
        issues = check([shift("14:00", "16:00"), shift("16:00", "18:00")], [entry("14:00", "18:16")])
        self.assertEqual(len(issues), 1)
        self.assertEqual((issues[0].kind, issues[0].scheduled, issues[0].worked),
                         ("over", datetime.timedelta(hours=4), datetime.timedelta(hours=4, minutes=16)))

    def test_gap_between_shifts_checks_each_block(self):
        issues = check([shift("14:00", "16:00"), shift("18:00", "20:00")],
                       [entry("14:00", "16:20"), entry("18:00", None)])
        self.assertEqual([(i.kind, i.start) for i in issues], [("over", at("14:00")), ("open", at("18:00"))])

    def test_back_to_back_locations_are_separate_blocks(self):
        self.assertEqual(check([shift("14:00", "16:00", A), shift("16:00", "18:00", B)],
                               [entry("14:00", "16:00", A), entry("16:00", "18:10", B)]), [])

    def test_staying_clocked_into_first_location_is_wrong_schedule_not_overtime(self):
        issues = check([shift("14:00", "16:00", A), shift("16:00", "18:00", B)], [entry("14:00", "18:00", A)])
        self.assertEqual([(i.kind, i.location_id) for i in issues], [("wrong", B)])

    def test_two_entries_in_one_block_are_summed(self):
        issues = check([shift("14:00", "16:00"), shift("16:00", "18:00")],
                       [entry("14:00", "16:10"), entry("16:10", "18:20")])
        self.assertEqual(issues[0].worked, datetime.timedelta(hours=4, minutes=20))

    def test_fashion_nova_is_ignored(self):
        self.assertEqual(check([shift("14:00", "16:00", FN)], [entry("14:00", "20:00", FN), entry("21:00", None, FN)]), [])

    def test_unscheduled_time_over_grace_flagged(self):
        issues = check([], [entry("10:00", "10:20")])
        self.assertEqual([(i.kind, i.scheduled_block) for i in issues], [("over", False)])

    def test_unscheduled_time_within_grace_not_flagged(self):
        self.assertEqual(check([], [entry("10:00", "10:10")]), [])

    def test_open_entry_flagged_and_skips_overtime(self):
        issues = check([shift("14:00", "16:00")], [entry("14:00", "15:00"), entry("15:00", None)])
        self.assertEqual([i.kind for i in issues], ["open"])

    def test_zero_length_entry_is_not_a_clock_in(self):
        e = WiwTime(1, 7, A, at("14:00"), at("14:00"))
        self.assertEqual([i.kind for i in check([shift("14:00", "16:00")], [e])], ["missed"])

    def test_scheduled_without_any_clock_in_is_missed(self):
        issues = check([shift("14:00", "16:00"), shift("18:00", "20:00")], [entry("14:00", "16:00")])
        self.assertEqual([(i.kind, i.start) for i in issues], [("missed", at("18:00"))])

    def test_clocked_into_other_location_for_whole_shift_is_wrong_not_unscheduled(self):
        issues = check([shift("16:00", "18:00", B)], [entry("16:00", "18:00", A)])
        self.assertEqual([(i.kind, i.location_id) for i in issues], [("wrong", B)])

    def test_brief_time_elsewhere_is_still_missed(self):
        issues = check([shift("16:00", "18:00", B)], [entry("16:00", "16:10", A)])
        self.assertEqual([i.kind for i in issues], ["missed"])

    def test_wrong_schedule_with_extra_unscheduled_time(self):
        issues = check([shift("16:00", "18:00", B)], [entry("15:00", "18:00", A)])
        self.assertEqual(sorted(i.kind for i in issues), ["over", "wrong"])  # the 3-4pm hour is still unscheduled

    def test_approved_time_off_is_not_missed(self):
        issues = find_issues(DAY, [shift("09:00", "17:00")], [], set(), NOW, [(7, at("00:00"), at("23:59"))])
        self.assertEqual(issues, {})
        other_user = find_issues(DAY, [shift("09:00", "17:00")], [], set(), NOW, [(8, at("00:00"), at("23:59"))])
        self.assertEqual([i.kind for i in other_user[7]], ["missed"])

    def test_missed_block_at_excluded_location_is_ignored(self):
        self.assertEqual(check([shift("14:00", "16:00", FN)], []), [])

    def test_entry_past_midnight_counts_toward_its_day(self):
        e = WiwTime(2, 7, A, at("22:00"), at("01:00", DAY + datetime.timedelta(days=1)))
        issues = check([shift("22:00", "23:59")], [e])
        self.assertEqual(issues[0].worked, datetime.timedelta(hours=3))

    def overnight(self, day, end, now, **kw):
        """8pm-12am on DAY and 12am-4am the next day, with one clock-in at 8pm."""
        nxt = DAY + datetime.timedelta(days=1)
        shifts = [Shift(7, A, at("20:00"), at("00:00", nxt)), Shift(7, A, at("00:00", nxt), at("04:00", nxt))]
        found = find_issues(day, shifts, [WiwTime(9, 7, A, at("20:00"), end)] if end != "none" else [], set(), now, **kw)
        return [i.kind for i in found.get(7, [])]

    def test_shifts_touching_at_midnight_need_one_clock_in_and_out(self):
        nxt = DAY + datetime.timedelta(days=1)
        later = at("03:00", DAY + datetime.timedelta(days=2))
        for day in (DAY, nxt):
            for flag in (True, False):
                self.assertEqual(self.overnight(day, at("04:10", nxt), later, overnight_to_next_day=flag), [])

    def test_overnight_problems_are_reported_once(self):
        nxt = DAY + datetime.timedelta(days=1)
        later = at("03:00", DAY + datetime.timedelta(days=2))
        for end, kind in ((None, "open"), (at("04:30", nxt), "over"), ("none", "missed")):
            self.assertEqual(self.overnight(DAY, end, later), [])
            self.assertEqual(self.overnight(nxt, end, later), [kind])
            # Payroll: under the day the shift starts.
            self.assertEqual(self.overnight(DAY, end, later, overnight_to_next_day=False), [kind])
            self.assertEqual(self.overnight(nxt, end, later, overnight_to_next_day=False), [])

    def test_person_still_on_shift_is_not_flagged(self):
        for flag in (True, False):
            self.assertEqual(self.overnight(DAY, None, NOW, overnight_to_next_day=flag), [])

    def test_forgotten_clock_out_stays_with_its_own_shift(self):
        nxt = DAY + datetime.timedelta(days=1)
        shifts = [shift("14:00", "16:00"), Shift(7, A, at("09:00", nxt), at("17:00", nxt))]
        times = [entry("14:00", None), WiwTime(9, 7, A, at("09:00", nxt), at("17:00", nxt))]
        later = at("03:00", DAY + datetime.timedelta(days=2))
        self.assertEqual([i.kind for i in find_issues(DAY, shifts, times, set(), later)[7]], ["open"])
        self.assertEqual(find_issues(nxt, shifts, times, set(), later), {})

    def test_other_days_are_ignored(self):
        e = WiwTime(3, 7, A, at("23:00", DAY - datetime.timedelta(days=1)), None)
        self.assertEqual(check([], [e]), [])

    def test_dst_day_window(self):
        day = datetime.date(2026, 11, 1)  # clocks go back: a 25-hour day
        e = WiwTime(4, 7, A, datetime.datetime.combine(day, datetime.time(23, 30), tzinfo=TZ), None)
        self.assertEqual(len(find_issues(day, [], [e], set(), NOW).get(7, [])), 1)

    def test_other_users_entries_do_not_mix(self):
        issues = find_issues(DAY, [shift("14:00", "16:00", user=7)], [entry("14:00", "16:00", user=8)], set(), NOW)
        self.assertEqual({u: [i.kind for i in found] for u, found in issues.items()}, {7: ["missed"], 8: ["over"]})


class MessageTests(unittest.TestCase):
    def over(self):
        return check([shift("14:00", "18:00")], [entry("14:00", "18:32")])

    def test_agent_message_format(self):
        issues = check([], [entry("09:00", "10:00")])
        text = agent_message(DAY, issues, today=DAY + datetime.timedelta(days=1))
        self.assertEqual(text, "**When I Work timesheet check for Thu Dec 10, 2026**\n"
                               "- You worked without a scheduled shift yesterday. You can submit a WIW adjustment request in any "
                               "server channel where you have permission to post by running **/workflow**.")

    def test_agent_message_joins_kinds_and_dates_older_days(self):
        issues = check([shift("14:00", "16:00")], [entry("10:00", "10:30"), entry("14:00", None)])
        text = agent_message(DAY, issues, today=DAY + datetime.timedelta(days=5))
        self.assertIn("- You worked without a scheduled shift and have not clocked out on Thu Dec 10, 2026.", text)

    def test_missed_and_wrong_have_their_own_lines(self):
        issues = check([shift("09:00", "10:00"), shift("16:00", "18:00", B)],
                       [entry("16:00", "18:00", A), entry("19:00", None)])
        text = agent_message(DAY, issues, today=DAY + datetime.timedelta(days=1))
        self.assertEqual(text.split("\n")[1:], [
            "- You have not clocked out yesterday. You can submit a WIW adjustment request in any server channel where "
            "you have permission to post by running **/workflow**.",
            "- You didn't clock in on Thu Dec 10, 2026. You can submit a WIW adjustment request in any server channel "
            "where you have permission to post by running **/workflow** if you forgot to clock in.",
            "- You clocked into the wrong schedule on Thu Dec 10, 2026. You can submit a WIW adjustment request in any "
            "server channel where you have permission to post by running **/workflow**.",
        ])

    def test_backfill_message_for_one_day_has_no_each_date_ending(self):
        text = backfill_message({DAY: check([shift("09:00", "10:00")], [entry("14:00", None)])})
        self.assertTrue(text.endswith("by running **/workflow**."), text)

    def test_backfill_message_says_these_for_several_missed_days(self):
        missed = check([shift("09:00", "10:00")], [])
        before = [dataclasses.replace(i, window=tuple(t - datetime.timedelta(days=1) for t in i.window)) for i in missed]
        text = backfill_message({DAY: missed, DAY - datetime.timedelta(days=1): before})
        self.assertIn("- You didn't clock in on 12/9, 12/10. Submit a request for these only if you forgot", text)

    def test_summary_lists_missed_and_wrong(self):
        rows = [("Al", "DM sent", check([shift("09:00", "10:00")], []), []),
                ("Bo", "DM sent", check([shift("16:00", "18:00", B)], [entry("16:00", "18:00", A)]), [])]
        text = summary_message(DAY, rows)
        self.assertIn("- __Didn't clock in__: Al", text)
        self.assertIn("- __Clocked into the wrong schedule__: Bo", text)

    def test_summary_groups_names_by_kind(self):
        rows = [("Zoe", "DM sent", self.over(), []), ("Al", "DM sent", self.over(), []),
                ("Bo", "no Discord link", check([], [entry("09:00", None)]), []),
                ("Cy", "DM failed", check([], [entry("09:00", "10:00")]), [])]
        self.assertEqual(summary_message(DAY, rows), "\n".join([
            "**When I Work timesheet check for Thu Dec 10, 2026**",
            "- __Clocked in without a scheduled shift__: Cy",
            "- __Didn't clock out__: Bo",
            "- __Worked more than scheduled__: Al, Zoe",
            "- __Not DMed__: Bo (no Discord link), Cy (DM failed)",
        ]))

    def test_submitted_agents_listed_separately(self):
        rows = [("Al", "DM sent", self.over(), []), ("Bo", "adjustment submitted", [], self.over())]
        text = summary_message(DAY, rows)
        self.assertIn("- __Worked more than scheduled__: Al\n", text)
        self.assertIn("- __Pending adjustment__: Bo", text)
        self.assertNotIn("Not DMed", text)

    def test_empty_summary(self):
        self.assertIn("Nobody flagged", summary_message(DAY, []))


class CoverageTests(unittest.TestCase):
    def test_only_the_matching_shift_is_covered(self):
        from scheduling.daily_check import covered
        issues = check([shift("14:00", "16:00"), shift("18:00", "20:00")],
                       [entry("14:00", "16:20"), entry("18:00", None)])
        request = [(at("14:00"), at("16:00"))]
        self.assertEqual([covered(i, request) for i in issues], [True, False])

    def test_missed_shift_covered_by_a_missed_clock_in_request(self):
        from scheduling.daily_check import covered
        issues = check([shift("09:00", "10:00")], [])
        self.assertTrue(covered(issues[0], [(at("09:00"), at("10:00"))]))

    def test_open_entry_matched_through_its_shift(self):
        from scheduling.daily_check import covered
        issues = check([shift("14:00", "18:00")], [entry("13:55", None)])
        self.assertTrue(covered(issues[0], [(at("14:00"), at("18:00"))]))


class PayrollTests(unittest.TestCase):
    def test_pay_period_is_two_whole_weeks_before_this_monday(self):
        d = datetime.date
        saturday = datetime.datetime(2026, 12, 12, 10, 0, tzinfo=TZ)
        monday = datetime.datetime(2026, 12, 14, 0, 30, tzinfo=TZ)
        self.assertEqual(pay_period(saturday), (d(2026, 11, 23), d(2026, 12, 6)))
        self.assertEqual(pay_period(monday), (d(2026, 11, 30), d(2026, 12, 13)))

    def test_payroll_message_format(self):
        d = datetime.date
        text = payroll_message(d(2026, 11, 23), d(2026, 12, 6),
                               {"missed": {"Zoe": [d(2026, 12, 2), d(2026, 11, 30)], "al": [d(2026, 12, 1)]},
                                "open": {}, "over": {}, "unscheduled": {}, "wrong": {}},
                               {"Bo": {d(2026, 12, 3): ["https://x/1", "https://x/2"], d(2026, 12, 4): [None]}})
        self.assertEqual(text, "\n".join([
            "**Payroll check: 11/23 – 12/6**", "",
            "__Not in__", "- al: 12/1", "- Zoe: 11/30, 12/2", "",
            "__Pending adjustment__", "- Bo: [12/3](<https://x/1>) [2](<https://x/2>), 12/4",
        ]))

    def test_payroll_uses_first_names_and_initials_for_clashes(self):
        d = datetime.date
        text = payroll_message(d(2026, 11, 23), d(2026, 12, 6),
                               {"over": {"Olive Over": [d(2026, 12, 1)]},
                                "open": {"Alex Agent": [d(2026, 12, 1)], "Alex Brown": [d(2026, 12, 2)],
                                         "Nora Nolink": [d(2026, 12, 3)]},
                                "unscheduled": {"Nora Nolink": [d(2026, 12, 4)]}},
                               {"Nora Nolink": {d(2026, 12, 5): [None]}})
        self.assertIn("__No shift__\n- Nora: 12/4", text)
        self.assertIn("__No clock out__\n- Alex A.: 12/1\n- Alex B.: 12/2\n- Nora: 12/3", text)
        self.assertNotIn("Olive", text)  # working more than scheduled is left out of /paycheck
        self.assertIn("__Pending adjustment__\n- Nora: 12/5", text)

    def test_nothing_to_fix(self):
        d = datetime.date
        self.assertIn("Nothing to fix.", payroll_message(d(2026, 11, 23), d(2026, 12, 6), {}, {}))


class ScheduleTests(unittest.TestCase):
    def test_runs_at_3am_new_york(self):
        self.assertEqual((SEND_AT.hour, SEND_AT.minute, str(SEND_AT.tzinfo)), (3, 0, "America/New_York"))

    def test_checks_previous_day(self):
        self.assertEqual(previous_day(NOW), DAY)

    def test_parse_days(self):
        d = datetime.date
        self.assertEqual(parse_days(None, NOW), [DAY])
        self.assertEqual(parse_days("2026-12-01", NOW), [d(2026, 12, 1)])
        self.assertEqual(parse_days("2026-12-09, 2026-12-01,2026-12-09", NOW), [d(2026, 12, 1), d(2026, 12, 9)])
        self.assertEqual(parse_days("2026-12-07..2026-12-10", NOW), [d(2026, 12, 7), d(2026, 12, 8), d(2026, 12, 9), DAY])
        self.assertEqual(parse_days("2026-11-30..2026-12-01,2026-12-05", NOW),
                         [d(2026, 11, 30), d(2026, 12, 1), d(2026, 12, 5)])

    def test_parse_days_rejects(self):
        for text in ("2026-12-11", "2026-12-10..2026-12-11", "12/10", "2026-12-09..2026-12-01", "2026-10-01..2026-12-01"):
            self.assertIsInstance(parse_days(text, NOW), str, text)


OWNER, DRY_USER, AGENT_DISCORD = 500, 600, 700


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(database, "DB_PATH", Path(tmp.name) / "test.db")
        p.start()
        self.addCleanup(p.stop)
        database.init_db()
        self.sent = []
        self.posted = []

    def make(self, env, dm_fails=()):
        wiw = MagicMock()
        wiw.list_locations = AsyncMock(return_value=LOCATIONS)
        wiw.list_people = AsyncMock(return_value={
            7: WiwPerson(7, "agent@example.com", "Alex Agent"),
            8: WiwPerson(8, "nolink@example.com", "Nora Nolink"),
        })
        wiw.list_all_shifts = AsyncMock(return_value=[
            WiwShift(1, 7, A, "Thu, 10 Dec 2026 14:00:00 -0500", "Thu, 10 Dec 2026 16:00:00 -0500")])
        wiw.list_times = AsyncMock(return_value=[entry("14:00", None, user=7), entry("09:00", "10:00", user=8)])
        wiw.list_time_off = AsyncMock(return_value=[])
        bot = MagicMock()
        bot.sheet.all_records.return_value = [
            {"Email": "personal@example.com", "Attentive Email": "agent@example.com", "Discord User ID": f"'{AGENT_DISCORD}"}]

        def user(uid):
            u = MagicMock()

            async def send(text, **kwargs):
                if uid in dm_fails:
                    raise discord.Forbidden(MagicMock(status=403), "closed")
                self.sent.append((uid, text))
            u.send = send
            return u
        bot.get_user.side_effect = user
        channel = MagicMock()

        async def post(text, **kwargs):
            self.posted.append(text)
        channel.send = post
        bot.get_channel.return_value = channel
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("DRY_RUN_ALERTS", "DRY_RUN_ALERTS_USER_ID", "WIW_CHECKS_SUMMARY_CHANNEL_ID")}
        with patch.dict(os.environ, {**clean, **env}, clear=True):
            return WiwDailyCheck(bot, wiw, OWNER)

    def run_check(self, checker):
        with patch.object(wiw_checks, "audit"):
            return asyncio.run(checker.run(DAY, now=NOW))

    def test_live_dms_agent_and_owner_summary(self):
        result = self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD, OWNER])
        self.assertIn("- You have not clocked out on Thu Dec 10, 2026.", self.sent[0][1])
        summary = self.sent[1][1]
        self.assertIn("- __Didn't clock out__: Alex", summary)
        self.assertIn("- __Clocked in without a scheduled shift__: Nora", summary)
        self.assertIn("- __Not DMed__: Nora (no Discord link)", summary)
        self.assertIn("2 flagged, 1 DM(s) sent", result)

    def test_working_more_than_scheduled_is_in_the_summary_but_not_dmed(self):
        for user, who in ((7, "Alex"), (8, "Nora")):  # Nora has no Discord link: not listed under Not DMed either
            checker = self.make({"DRY_RUN_ALERTS": "false"})
            checker.wiw.list_all_shifts = AsyncMock(return_value=[
                WiwShift(1, user, A, "Thu, 10 Dec 2026 14:00:00 -0500", "Thu, 10 Dec 2026 16:00:00 -0500")])
            checker.wiw.list_times = AsyncMock(return_value=[entry("14:00", "17:00", user=user)])
            preview = asyncio.run(checker.preview(DAY, now=NOW))
            multi = asyncio.run(checker.preview_backfill([DAY], now=NOW))
            self.assertIn(f"__Worked more than scheduled__\n- {who}: 12/10", multi)
            with patch.object(wiw_checks, "audit"):
                asyncio.run(checker.run_backfill([DAY], "test", now=NOW))
            self.run_check(checker)
            self.assertEqual({uid for uid, _ in self.sent}, {OWNER})
            for text in (preview, multi, *(t for _, t in self.sent)):
                self.assertIn("Worked more than scheduled", text)
                self.assertNotIn("Not DMed", text)
            self.sent.clear()
            with database.connect() as con:
                con.execute("DELETE FROM wiw_check_sent")

    def test_dm_leaves_out_the_overtime_part(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_times = AsyncMock(return_value=[entry("09:00", "10:00"), entry("14:00", "17:00")])
        self.run_check(checker)
        self.assertEqual(self.sent[0][0], AGENT_DISCORD)
        self.assertIn("worked without a scheduled shift", self.sent[0][1])
        self.assertNotIn("more than scheduled", self.sent[0][1])
        self.assertIn("- __Worked more than scheduled__: Alex", self.sent[1][1])

    def test_rerun_does_not_send_twice(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        self.run_check(checker)
        self.sent.clear()
        self.run_check(checker)
        self.assertEqual(self.sent, [])

    def test_dry_run_by_default_sends_only_to_dry_run_user(self):
        self.run_check(self.make({"DRY_RUN_ALERTS_USER_ID": str(DRY_USER)}))
        self.assertEqual({uid for uid, _ in self.sent}, {DRY_USER})
        self.assertTrue(self.sent[0][1].startswith("[DRY RUN] would DM Alex"))
        self.assertTrue(self.sent[-1][1].startswith("[DRY RUN]"))

    def test_dry_run_does_not_block_live_dms_later(self):
        self.run_check(self.make({"DRY_RUN_ALERTS": "true", "DRY_RUN_ALERTS_USER_ID": str(DRY_USER)}))
        self.sent.clear()
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD, OWNER])

    def test_dry_run_without_user_sends_nothing(self):
        result = self.run_check(self.make({"DRY_RUN_ALERTS": "true"}))
        self.assertEqual(self.sent, [])
        self.assertIn("DRY_RUN_ALERTS_USER_ID is not set", result)

    def test_closed_dms_reported_in_summary(self):
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}, dm_fails={AGENT_DISCORD}))
        self.assertEqual([uid for uid, _ in self.sent], [OWNER])
        self.assertIn("- __Not DMed__: Alex (DM failed)", self.sent[0][1])

    def test_wiw_failure_tells_summary_recipient(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_locations = AsyncMock(side_effect=RuntimeError("down"))
        result = self.run_check(checker)
        self.assertTrue(result.startswith("Failed"))
        self.assertEqual([uid for uid, _ in self.sent], [OWNER])
        self.assertIn("failed (RuntimeError)", self.sent[0][1])

    def test_fashion_nova_and_admin_excluded_by_default(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_locations = AsyncMock(return_value={A: "White Glove", 98: "Admin", FN: "Fashion Nova"})
        checker.wiw.list_times = AsyncMock(return_value=[entry("09:00", None, loc=98), entry("09:00", None, loc=FN)])
        checker.wiw.list_all_shifts = AsyncMock(return_value=[])
        _, _, issues = asyncio.run(checker.gather(DAY, NOW))
        self.assertEqual(issues, {})

    def test_exclusion_list_from_env(self):
        checker = self.make({"WIW_CHECKS_EXCLUDE_LOCATION": "white glove"})
        self.assertEqual(checker.exclude, ["white glove"])

    def test_live_summary_posts_to_channel_not_owner(self):
        self.run_check(self.make({"DRY_RUN_ALERTS": "false", "WIW_CHECKS_SUMMARY_CHANNEL_ID": "900"}))
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD])
        self.assertEqual(len(self.posted), 1)
        self.assertIn("- __Didn't clock out__: Alex", self.posted[0])
        self.assertNotIn("Alex (", self.posted[0])

    def test_dry_run_never_posts_to_channel(self):
        self.run_check(self.make({"DRY_RUN_ALERTS_USER_ID": str(DRY_USER), "WIW_CHECKS_SUMMARY_CHANNEL_ID": "900"}))
        self.assertEqual(self.posted, [])
        self.assertEqual({uid for uid, _ in self.sent}, {DRY_USER})

    def test_live_failure_posted_to_channel(self):
        checker = self.make({"DRY_RUN_ALERTS": "false", "WIW_CHECKS_SUMMARY_CHANNEL_ID": "900"})
        checker.wiw.list_locations = AsyncMock(side_effect=RuntimeError("down"))
        self.run_check(checker)
        self.assertEqual(self.sent, [])
        self.assertIn("failed (RuntimeError)", self.posted[0])

    def add_adjustment(self, status="Pending", start="2026-12-10T14:00:00-05:00", end="2026-12-10T16:00:00-05:00",
                       user=AGENT_DISCORD, email="someone@example.com"):
        from database.forms_repository import FormsRepository
        FormsRepository(database.DB_PATH).init()
        with database.connect() as con:
            con.execute(
                "INSERT INTO form_submissions(submission_id, interaction_id, form_type, form_subtype, discord_user_id, "
                "discord_username, discord_display_name, employee_email, employee_name, submitted_at_utc, "
                "submitted_at_et, adjustment_type, start_time_et, end_time_et, message, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"S{status}{start}{user}", f"I{status}{start}{user}", "when_i_work", "timesheet_adjustment", user, "u",
                 "u", email, "n", "t", "t", "Missed clock-out", start, end, "m", status, "t", "t"))

    def test_agent_who_submitted_is_not_dmed(self):
        self.add_adjustment()
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [OWNER])
        self.assertIn("- __Pending adjustment__: Alex", self.sent[0][1])
        self.assertNotIn("__Didn't clock out__", self.sent[0][1])

    def test_submission_matched_by_email(self):
        self.add_adjustment(user=1, email="nolink@example.com", start="2026-12-10T09:00:00-05:00",
                            end="2026-12-10T10:00:00-05:00")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertIn("- __Pending adjustment__: Nora", self.sent[-1][1])

    def test_rejected_or_other_day_submission_still_dms(self):
        self.add_adjustment(status="Rejected")
        self.add_adjustment(start="2026-12-09T14:00:00-05:00", end="2026-12-09T16:00:00-05:00")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD, OWNER])

    def test_request_for_another_shift_that_day_still_dms(self):
        self.add_adjustment(start="2026-12-10T18:00:00-05:00", end="2026-12-10T20:00:00-05:00")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD, OWNER])
        self.assertNotIn("Pending adjustment", self.sent[-1][1])

    def test_request_times_within_slack_cover_the_shift(self):
        self.add_adjustment(start="2026-12-10T16:20:00-05:00", end="2026-12-10T17:00:00-05:00")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertEqual([uid for uid, _ in self.sent], [OWNER])

    def add_release(self, start, user=AGENT_DISCORD, email="someone@example.com", status="Pending"):
        from database.forms_repository import FormsRepository
        FormsRepository(database.DB_PATH).init()
        with database.connect() as con:
            con.execute(
                "INSERT INTO form_submissions(submission_id, interaction_id, form_type, form_subtype, discord_user_id, "
                "discord_username, discord_display_name, employee_email, employee_name, submitted_at_utc, "
                "submitted_at_et, start_time_et, message, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"R{start}{user}{status}", f"RI{start}{user}{status}", "when_i_work", "emergency_shift_release", user,
                 "u", "u", email, "n", "t", "t", start, "m", status, "t", "t"))

    def missed_setup(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_all_shifts = AsyncMock(return_value=[
            WiwShift(1, 7, A, "Thu, 10 Dec 2026 18:00:00 -0500", "Thu, 10 Dec 2026 20:00:00 -0500")])
        checker.wiw.list_times = AsyncMock(return_value=[])
        return checker

    def test_released_shift_is_not_flagged_as_missed(self):
        self.add_release("2026-12-10T18:00:00-05:00")
        self.run_check(self.missed_setup())
        self.assertEqual(self.sent, [(OWNER, "**When I Work timesheet check for Thu Dec 10, 2026**\nNobody flagged.")])

    def test_release_matched_by_email_and_slack(self):
        self.add_release("2026-12-10T17:40:00-05:00", user=1, email="agent@example.com")
        self.run_check(self.missed_setup())
        self.assertNotIn("Didn't clock in", self.sent[-1][1])

    def test_release_for_another_shift_or_rejected_still_flags(self):
        self.add_release("2026-12-10T12:00:00-05:00")
        self.add_release("2026-12-10T18:00:00-05:00", status="Rejected")
        self.run_check(self.missed_setup())
        self.assertIn("- __Didn't clock in__: Alex", self.sent[-1][1])

    def test_release_does_not_hide_other_problems(self):
        self.add_release("2026-12-10T14:00:00-05:00")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))  # 2-4pm shift, still clocked in
        self.assertIn("- __Didn't clock out__: Alex", self.sent[-1][1])

    def backfill(self, checker, *days):
        with patch.object(wiw_checks, "audit"):
            return asyncio.run(checker.run_backfill([datetime.date(2026, 12, d) for d in days], by="1", now=NOW))

    def backfill_checker(self, env=None, **kwargs):
        """Alex: no clock-in on 12/8, still clocked in on 12/10. Nora (no Discord link): unscheduled on 12/10."""
        checker = self.make({"DRY_RUN_ALERTS": "false", **(env or {})}, **kwargs)
        checker.wiw.list_all_shifts = AsyncMock(return_value=[
            WiwShift(1, 7, A, "Tue, 08 Dec 2026 14:00:00 -0500", "Tue, 08 Dec 2026 16:00:00 -0500"),
            WiwShift(2, 7, A, "Thu, 10 Dec 2026 14:00:00 -0500", "Thu, 10 Dec 2026 16:00:00 -0500")])
        return checker

    def test_backfill_sends_one_dm_per_person_and_one_summary(self):
        checker = self.backfill_checker({"WIW_CHECKS_SUMMARY_CHANNEL_ID": "900"})
        result = self.backfill(checker, 8, 9, 10)
        self.assertEqual(self.sent, [(AGENT_DISCORD, "\n".join([
            "**When I Work timesheet check for 12/8 – 12/10**",
            "- You did not clock out on 12/10.",
            "- You didn't clock in on 12/8. Submit a request for this shift only if you forgot to clock in.",
            "You can submit a WIW adjustment request in any server channel where you have permission to post by running "
            "**/workflow**, one for each date.",
        ]))])
        self.assertEqual(self.posted, ["\n".join([
            "**When I Work timesheet check for 12/8 – 12/10**", "",
            "__Clocked in without a scheduled shift__", "- Nora: 12/10", "",
            "__Didn't clock out__", "- Alex: 12/10", "",
            "__Didn't clock in__", "- Alex: 12/8", "",
            "__Not DMed__", "- Nora (no Discord link)",
        ])])
        self.assertIn("2 people flagged, 1 DM(s) sent (one per person)", result)
        self.assertEqual(checker.wiw.list_times.await_count, 1)

    def test_backfill_rerun_sends_nothing(self):
        checker = self.backfill_checker()
        self.backfill(checker, 8, 9, 10)
        self.sent.clear()
        self.backfill(checker, 8, 9, 10)
        self.assertEqual(self.sent, [])

    def test_backfill_leaves_out_dates_the_nightly_run_sent(self):
        checker = self.backfill_checker()
        self.run_check(checker)  # 12/10
        self.sent.clear()
        self.backfill(checker, 8, 9, 10)
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD, OWNER])
        for _, text in self.sent:
            self.assertIn("12/8", text)
            self.assertNotIn("12/10", text)

    def test_nightly_run_does_not_repeat_a_backfilled_day(self):
        checker = self.backfill_checker()
        self.backfill(checker, 8, 9, 10)
        self.sent.clear()
        self.run_check(checker)
        self.assertEqual(self.sent, [])

    def test_failed_backfill_dm_is_reported_and_can_be_retried(self):
        self.backfill(self.backfill_checker(dm_fails={AGENT_DISCORD}), 8, 9, 10)
        self.assertIn("- Alex (DM failed)", self.sent[-1][1])
        self.sent.clear()
        self.backfill(self.backfill_checker(), 8, 9, 10)
        self.assertEqual([uid for uid, _ in self.sent], [AGENT_DISCORD])

    def test_dry_run_backfill_goes_only_to_dry_run_user(self):
        env = {"DRY_RUN_ALERTS": "true", "DRY_RUN_ALERTS_USER_ID": str(DRY_USER), "WIW_CHECKS_SUMMARY_CHANNEL_ID": "900"}
        self.backfill(self.backfill_checker(env), 8, 9, 10)
        self.assertEqual([uid for uid, _ in self.sent], [DRY_USER, DRY_USER])
        self.assertEqual(self.posted, [])

    def set_cards(self):
        """Give every stored request a review card: channel 50, message 100 + its row id."""
        with database.connect() as con:
            con.execute("UPDATE form_submissions SET review_channel_id=50, review_message_id=100+id")

    def test_pending_adjustment_links_to_its_card(self):
        self.add_adjustment()
        self.set_cards()
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.bot.guild_id = 40
        self.run_check(checker)
        self.assertIn("- __Pending adjustment__: [Alex](<https://discord.com/channels/40/50/101>)", self.sent[0][1])

    def test_same_first_names_get_an_initial_and_unknown_users_keep_their_id(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_people = AsyncMock(return_value={
            7: WiwPerson(7, "agent@example.com", "Alex Agent"), 8: WiwPerson(8, "nolink@example.com", "Alex Nolink")})
        checker.wiw.list_times = AsyncMock(return_value=[entry("14:00", None, user=u) for u in (7, 8, 9)])
        self.run_check(checker)
        self.assertIn("- __Didn't clock out__: Alex A., Alex N., WIW#9", self.sent[-1][1])

    def test_approved_adjustment_is_left_out_and_not_dmed(self):
        self.add_adjustment(status="Approved")
        self.run_check(self.make({"DRY_RUN_ALERTS": "false"}))
        self.assertNotIn(AGENT_DISCORD, [uid for uid, _ in self.sent])
        self.assertNotIn("Alex", self.sent[0][1])

    def test_only_pending_cards_are_linked_and_several_are_numbered(self):
        self.add_adjustment(status="Approved")
        self.add_adjustment()
        self.add_adjustment(start="2026-12-10T14:05:00-05:00")
        self.set_cards()
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.bot.guild_id = 40
        self.run_check(checker)
        url = "https://discord.com/channels/40/50/"
        self.assertIn(f"- __Pending adjustment__: [Alex](<{url}102>) [2](<{url}103>)", self.sent[0][1])
        self.assertNotIn(f"{url}101", self.sent[0][1])

    def test_backfill_links_each_date(self):
        self.add_adjustment()
        self.set_cards()
        checker = self.backfill_checker()
        checker.bot.guild_id = 40
        self.backfill(checker, 8, 9, 10)
        self.assertIn("__Didn't clock in__\n- Alex: 12/8", self.sent[-1][1])
        self.assertIn("__Pending adjustment__\n- Alex: [12/10](<https://discord.com/channels/40/50/101>)", self.sent[-1][1])

    def overnight_checker(self):
        """Alex missed 10pm 12/9 - 4am 12/10, which the check of 12/10 finds."""
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_all_shifts = AsyncMock(return_value=[
            WiwShift(1, 7, A, "Wed, 09 Dec 2026 22:00:00 -0500", "Thu, 10 Dec 2026 04:00:00 -0500")])
        checker.wiw.list_times = AsyncMock(return_value=[])
        return checker

    def test_overnight_shift_shows_its_start_date(self):
        self.run_check(self.overnight_checker())
        self.assertIn("- You didn't clock in on Wed Dec 9, 2026.", self.sent[0][1])
        self.assertIn("- __Didn't clock in__: Alex (12/9)", self.sent[1][1])

    def test_overnight_shift_shows_its_start_date_in_a_backfill(self):
        checker = self.overnight_checker()
        self.backfill(checker, 9, 10)
        self.assertIn("- You didn't clock in on 12/9.", self.sent[0][1])
        self.assertIn("__Didn't clock in__\n- Alex: 12/9", self.sent[1][1])
        self.add_adjustment(start="2026-12-09T22:00:00-05:00", end="2026-12-10T04:00:00-05:00")
        text = asyncio.run(checker.preview_backfill([datetime.date(2026, 12, 10)], now=NOW))
        self.assertIn("__Pending adjustment__\n- Alex: 12/9", text)

    def test_backfill_preview_sends_nothing(self):
        days = [datetime.date(2026, 12, d) for d in (8, 9, 10)]
        text = asyncio.run(self.backfill_checker().preview_backfill(days, now=NOW))
        self.assertIn("- Alex: 12/8", text)
        self.assertEqual((self.sent, self.posted), ([], []))

    def test_payroll_report_covers_period_and_all_locations(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_times = AsyncMock(return_value=[entry("14:00", None, user=7), entry("09:00", None, loc=FN, user=8)])
        self.add_adjustment(start="2026-12-01T09:00:00-05:00", end="2026-12-01T10:00:00-05:00", user=1,
                            email="nolink@example.com")
        with database.connect() as con:
            con.execute("UPDATE form_submissions SET employee_name='Nora Nolink'")
        self.set_cards()
        checker.bot.guild_id = 40
        text = asyncio.run(checker.payroll_report(now=datetime.datetime(2026, 12, 14, 9, 0, tzinfo=TZ)))
        self.assertTrue(text.startswith("**Payroll check: 11/30 – 12/13**"))
        self.assertIn("__No clock out__\n- Alex: 12/10\n- Nora: 12/10", text)  # Fashion Nova too
        self.assertIn("__Pending adjustment__\n- Nora: [12/1](<https://discord.com/channels/40/50/101>)", text)
        self.assertEqual(self.sent, [])
        self.assertEqual(checker.wiw.list_times.await_count, 1)  # one fetch for the whole period

    def test_payroll_skips_admin_but_keeps_fashion_nova(self):
        checker = self.make({"DRY_RUN_ALERTS": "false"})
        checker.wiw.list_locations = AsyncMock(return_value={**LOCATIONS, 98: "Admin"})
        checker.wiw.list_all_shifts = AsyncMock(return_value=[])
        checker.wiw.list_times = AsyncMock(return_value=[entry("09:00", None, loc=98, user=7),
                                                         entry("09:00", None, loc=FN, user=8)])
        text = asyncio.run(checker.payroll_report(now=datetime.datetime(2026, 12, 14, 9, 0, tzinfo=TZ)))
        self.assertIn("- Nora: 12/10", text)
        self.assertNotIn("Alex", text)

    def test_preview_sends_nothing(self):
        text = asyncio.run(self.make({"DRY_RUN_ALERTS": "false"}).preview(DAY, now=NOW))
        self.assertEqual(self.sent, [])
        self.assertIn("- __Didn't clock out__: Alex", text)
        self.assertIn("- __Not DMed__: Nora (no Discord link)", text)


if __name__ == "__main__":
    unittest.main()
