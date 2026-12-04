import asyncio
import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.shift_releases import SEND_AT, TZ, ShiftReleasePoster, scheduled_channel_name, split_message


class ScheduleTests(unittest.TestCase):
    def test_sends_at_950_new_york(self):
        self.assertEqual((SEND_AT.hour, SEND_AT.minute, str(SEND_AT.tzinfo)), (9, 50, "America/New_York"))

    def test_monday_friday_shift_releases_tuesday_operations(self):
        # 2026-11-30 is a Monday.
        days = [scheduled_channel_name(datetime.datetime(2026, 11, 30, 9, 50, tzinfo=TZ) + datetime.timedelta(days=i)) for i in range(7)]
        self.assertEqual(days, ["shift-releases", "operations", None, None, "shift-releases", None, None])


class SplitTests(unittest.TestCase):
    def test_short_message_is_one_part(self):
        self.assertEqual(split_message("a\nb"), ["a\nb"])

    def test_long_message_splits_at_lines_within_limit(self):
        parts = split_message("x" * 15 + "\n" + "y" * 15, limit=20)
        self.assertEqual(parts, ["x" * 15, "y" * 15])

    def test_overlong_line_is_cut(self):
        self.assertTrue(all(len(p) <= 20 for p in split_message("z" * 50, limit=20)))


class PostTests(unittest.TestCase):
    def make(self, text):
        poster = ShiftReleasePoster(MagicMock(), MagicMock())
        poster.read_message = MagicMock(return_value=text)
        channel = MagicMock(send=AsyncMock())
        poster.channel = MagicMock(return_value=channel)
        return poster, channel

    def test_posts_the_cell(self):
        poster, channel = self.make("Shifts for next week")
        with patch("bot.shift_releases.audit"):
            result = asyncio.run(poster.post())
        channel.send.assert_awaited_once_with("Shifts for next week")
        self.assertIn("Posted", result)

    def test_empty_cell_posts_nothing(self):
        poster, channel = self.make("")
        with patch("bot.shift_releases.audit"):
            result = asyncio.run(poster.post())
        channel.send.assert_not_awaited()
        self.assertIn("empty", result)

    def test_sheet_error_posts_nothing(self):
        poster, channel = self.make("")
        poster.read_message.side_effect = RuntimeError("down")
        with patch("bot.shift_releases.audit"):
            result = asyncio.run(poster.post())
        channel.send.assert_not_awaited()
        self.assertIn("could not be read", result)

    def test_posts_to_a_chosen_channel(self):
        poster, default = self.make("Hi")
        other = MagicMock(send=AsyncMock())
        other.name = "testing"
        with patch("bot.shift_releases.audit"):
            result = asyncio.run(poster.post(channel=other))
        other.send.assert_awaited_once_with("Hi")
        default.send.assert_not_awaited()
        self.assertIn("#testing", result)

    def test_posts_to_a_named_channel(self):
        poster, _ = self.make("Hi")
        with patch("bot.shift_releases.audit"):
            asyncio.run(poster.post(channel_name="operations"))
        poster.channel.assert_called_once_with("operations")
