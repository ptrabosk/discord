import json
import unittest
from pathlib import Path

from bot.applications import parse_hours, can_use_wgshifts, is_link, wgshifts_allowed_emails
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class ParseHoursTests(unittest.TestCase):
    def test_accepts_whole_numbers_in_range(self):
        self.assertEqual(parse_hours("1"), 1)
        self.assertEqual(parse_hours(" 40 "), 40)
        self.assertEqual(parse_hours("168"), 168)

    def test_rejects_non_numbers_and_out_of_range(self):
        for value in ["", "0", "169", "1000", "40.5", "forty", "-5", "+5", "40 hours", "1e2"]:
            with self.subTest(value=value):
                self.assertIsNone(parse_hours(value))


class WgShiftsAccessTests(unittest.TestCase):
    def test_parses_comma_separated_emails(self):
        self.assertEqual(wgshifts_allowed_emails(" A@x.com, b@x.com ,,"), {"a@x.com", "b@x.com"})
        self.assertEqual(wgshifts_allowed_emails(""), set())

    def test_allows_only_verified_users_with_a_listed_email(self):
        with mock.patch("bot.applications.get_verified_user", return_value=(1, "A@X.com", "", None)):
            self.assertTrue(can_use_wgshifts(1, "a@x.com"))
            self.assertFalse(can_use_wgshifts(1, "b@x.com"))
        with mock.patch("bot.applications.get_verified_user", return_value=None):
            self.assertFalse(can_use_wgshifts(1, "a@x.com"))


class IsLinkTests(unittest.TestCase):
    def test_accepts_one_http_link_only(self):
        self.assertTrue(is_link(" https://youtu.be/abc "))
        for value in ["", "youtu.be/abc", "https://a.com https://b.com", "ftp://x"]:
            with self.subTest(value=value):
                self.assertFalse(is_link(value))


class ApplicationChannelConfigTests(unittest.TestCase):
    def test_wg_apps_is_private_to_workflows_and_admins_under_workflows(self):
        structure = json.loads((ROOT / "config" / "server_structure.json").read_text())
        workflows = next(c for c in structure["categories"] if c["name"] == "WORKFLOWS")
        channel = next(c for c in workflows["channels"] if c["name"] == "wg-apps")
        self.assertTrue(channel["private"])
        self.assertEqual(set(channel["roles"]), {"Workflows", "Ops Bot Admin"})
        self.assertNotIn("view_roles", channel)


if __name__ == "__main__":
    unittest.main()
