"""Nightly When I Work timesheet check at 3:00 New York time, for the day before.

Flags time entries still clocked in and blocks clocked more than 15 minutes over schedule (rules in
scheduling/daily_check.py), skipping the Fashion Nova and Admin locations. Each flagged agent gets a DM about the shifts no timesheet adjustment request covers yet, and one summary is posted to WIW_CHECKS_SUMMARY_CHANNEL_ID (the owner is DMed if it is unset). While DRY_RUN_ALERTS
is on (the default), every DM goes to DRY_RUN_ALERTS_USER_ID instead and no agent or owner is messaged.
"""
import asyncio
import datetime
import logging
import os

import discord
from discord.ext import tasks

from bot.permissions import is_admin
from bot.shift_releases import split_message
from database.database import (audit, emergency_releases, get_verified_by_email, mark_wiw_check_sent,
                               pending_adjustments, timesheet_adjustments, wiw_check_was_sent)
from integrations.google_sheets import field, truthy
from scheduling.daily_check import (CATEGORIES, SUBMITTED, agent_message, category, covered, day_label, day_window,
                                    find_issues, released, summary_message, to_shifts)
from scheduling.time import TZ

log = logging.getLogger(__name__)

SEND_AT = datetime.time(3, 0, tzinfo=TZ)
# Entries that start late on the day can run past midnight; fetch far enough to see their ends.
FETCH_PAST_MIDNIGHT = datetime.timedelta(hours=6)
EMAIL_COLUMNS = ("Email", "Attentive Email", "Concierge Email")
# Comma-separated; a location whose name contains any of these is not checked.
DEFAULT_EXCLUDED = "Fashion Nova, Admin"
# The same, for /paycheck.
DEFAULT_PAYCHECK_EXCLUDED = "Admin"


def _names(raw):
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def wiw_checks_enabled():
    return truthy(os.getenv("WIW_CHECKS_ENABLED", ""))


def dry_run_from_env():
    """On unless DRY_RUN_ALERTS is explicitly false, so a missing setting can never message agents."""
    return os.getenv("DRY_RUN_ALERTS", "true").strip().lower() not in {"false", "0", "no", "off"}


def previous_day(now):
    return (now.astimezone(TZ) - datetime.timedelta(days=1)).date()


def _request_window(start, end):
    """An adjustment request's (start, end) as datetimes, or None if either cannot be read."""
    try:
        return datetime.datetime.fromisoformat(start), datetime.datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return None


def _parse_et(text):
    try:
        return datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _discord_id(value):
    text = str(value or "").strip().lstrip("'")
    return int(text) if text.isdigit() else None


class WiwDailyCheck:
    def __init__(self, bot, wiw, owner_user_id):
        self.bot = bot
        self.wiw = wiw  # scheduling.wiw.WiwClient
        self.owner_user_id = owner_user_id
        self.dry_run = dry_run_from_env()
        self.dry_run_user_id = _discord_id(os.getenv("DRY_RUN_ALERTS_USER_ID", ""))
        self.summary_channel_id = _discord_id(os.getenv("WIW_CHECKS_SUMMARY_CHANNEL_ID", ""))
        raw = os.getenv("WIW_CHECKS_EXCLUDE_LOCATION", DEFAULT_EXCLUDED)
        self.exclude = _names(raw)
        self.paycheck_exclude = _names(os.getenv("WIW_PAYCHECK_EXCLUDE_LOCATION", DEFAULT_PAYCHECK_EXCLUDED))
        self._lock = asyncio.Lock()

    def mode_line(self):
        if self.dry_run:
            return f"Dry run: every DM goes to <@{self.dry_run_user_id}>." if self.dry_run_user_id else \
                "Dry run, but DRY_RUN_ALERTS_USER_ID is not set: nothing will be sent."
        where = f"<#{self.summary_channel_id}>" if self.summary_channel_id else f"<@{self.owner_user_id}>"
        return f"Live: flagged agents are DMed and the summary goes to {where}."

    async def _send_summary(self, text):
        """Dry run: DM the dry-run user. Live: post to the summary channel, else DM the owner."""
        if self.dry_run:
            return await self._dm(self.dry_run_user_id, text)
        if not self.summary_channel_id:
            return await self._dm(self.owner_user_id, text)
        try:
            channel = self.bot.get_channel(self.summary_channel_id) or await self.bot.fetch_channel(self.summary_channel_id)
            for part in split_message(text):
                await channel.send(part, allowed_mentions=discord.AllowedMentions.none())
            return True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            log.error("WIW check: could not post the summary to channel %s", self.summary_channel_id)
            audit(None, None, "WIW_CHECK_FAILED", f"Summary post to channel {self.summary_channel_id} failed")
            return False

    async def fetch(self, first_day, last_day):
        """Everything When I Work holds for these New York days, in one round of calls."""
        lo, hi = day_window(first_day)[0], day_window(last_day)[1]
        return {
            "locations": await self.wiw.list_locations(),
            "people": await self.wiw.list_people(),
            "shifts": to_shifts(await self.wiw.list_all_shifts(lo, hi)),
            "times": await self.wiw.list_times(lo, hi + FETCH_PAST_MIDNIGHT),
            "time_off": await self.wiw.list_time_off(lo, hi),
        }

    def excluded_ids(self, locations, names=None):
        names = self.exclude if names is None else names
        return {i for i, name in locations.items() if any(text in name.lower() for text in names)}

    async def gather(self, day, now):
        """(location names, people, issues per WIW user id) for one New York day."""
        data = await self.fetch(day, day)
        issues = find_issues(day, data["shifts"], data["times"], self.excluded_ids(data["locations"]), now,
                             data["time_off"])
        return data["locations"], data["people"], issues

    def discord_ids(self):
        """Lower-cased email -> Discord user id, from every email column of the Access sheet."""
        ids = {}
        for record in self.bot.sheet.all_records():
            user_id = _discord_id(field(record, "Discord User ID"))
            if user_id is None:
                continue
            for column in EMAIL_COLUMNS:
                email = field(record, column).lower()
                if email:
                    ids.setdefault(email, user_id)
        return ids

    @staticmethod
    def lookup(ids, email):
        if not email:
            return None
        if email in ids:
            return ids[email]
        row = get_verified_by_email(email)
        return row[0] if row else None

    async def _dm(self, user_id, text):
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            for part in split_message(text):
                await user.send(part, allowed_mentions=discord.AllowedMentions.none())
            return True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            log.warning("WIW check: could not DM user %s", user_id)
            return False

    async def _rows(self, day, now, data=None, excluded=None, ids=None):
        """(wiw id, name, Discord id, issues still open, issues a request covers) per flagged person. `data`,
        `excluded` and `ids` can be passed in to check many days from one fetch."""
        if data is None:
            _, people, issues = await self.gather(day, now)
        else:
            people = data["people"]
            issues = find_issues(day, data["shifts"], data["times"], excluded, now, data["time_off"])
        if ids is None:
            ids = await asyncio.to_thread(self.discord_ids) if issues else {}
        # A shift can start the evening before and run into the day, so look one day either side.
        one = datetime.timedelta(days=1)
        requests = timesheet_adjustments((day - one).isoformat(), (day + one).isoformat())
        releases = emergency_releases((day - one).isoformat(), (day + one).isoformat())
        rows = []
        for wiw_id, found in issues.items():
            person = people.get(wiw_id)
            name = (person.name or person.email) if person else f"When I Work user {wiw_id}"
            email = person.email if person else ""
            discord_id = self.lookup(ids, email)
            mine = [_request_window(start, end) for uid, mail, start, end in requests
                    if (discord_id and uid == discord_id) or (email and mail == email)]
            mine = [w for w in mine if w]
            given_up = [_parse_et(start) for uid, mail, start in releases
                        if (discord_id and uid == discord_id) or (email and mail == email)]
            found = [i for i in found if not released(i, [s for s in given_up if s])]
            if not found:
                continue  # every flag was a shift the person released: nothing to report
            done = [i for i in found if covered(i, mine)]
            rows.append((wiw_id, name, discord_id, [i for i in found if i not in done], done))
        return rows

    async def payroll_report(self, now=None):
        """Everything the nightly reminders would still flag over the pay period, at every location except
        WIW_PAYCHECK_EXCLUDE_LOCATION (default Admin; Fashion Nova is included), plus
        pending adjustment requests. Pay period: the two whole weeks (Monday-Sunday) before this week's Monday."""
        now = now or datetime.datetime.now(TZ)
        first, last = pay_period(now)
        data = await self.fetch(first, last)
        ids = await asyncio.to_thread(self.discord_ids)
        excluded = self.excluded_ids(data["locations"], self.paycheck_exclude)
        flagged = {key: {} for key, _, _ in CATEGORIES}  # category -> name -> dates
        day = first
        while day <= last:
            for _, name, _, remaining, _ in await self._rows(day, now, data, excluded, ids):
                for issue in remaining:
                    flagged[category(issue)].setdefault(name, []).append(day)
            day += datetime.timedelta(days=1)
        pending = {}
        for name, start in pending_adjustments(first.isoformat(), last.isoformat()):
            pending.setdefault(name or "Unknown", []).append(datetime.date.fromisoformat(start[:10]))
        return payroll_message(first, last, flagged, pending)

    async def preview(self, day, now=None):
        """The summary that a run would send, without sending or recording anything."""
        rows = await self._rows(day, now or datetime.datetime.now(TZ))
        shown = [(name, SUBMITTED if not remaining else "would DM" if discord_id else "no Discord link", remaining, done)
                 for _, name, discord_id, remaining, done in rows]
        return summary_message(day, shown)

    async def run(self, day, by="schedule", now=None):
        """Check `day`, send the DMs and the summary once each, and return a one-line result."""
        async with self._lock:
            if self.dry_run and not self.dry_run_user_id:
                log.error("WIW check: DRY_RUN_ALERTS is on but DRY_RUN_ALERTS_USER_ID is not set; nothing sent")
                audit(None, None, "WIW_CHECK_FAILED", f"Day={day}; by={by}; dry-run user missing")
                return "Not run: DRY_RUN_ALERTS is on but DRY_RUN_ALERTS_USER_ID is not set."
            d = day.isoformat()
            try:
                rows = await self._rows(day, now or datetime.datetime.now(TZ))
            except Exception as exc:
                log.exception("WIW check for %s failed", d)
                audit(None, None, "WIW_CHECK_FAILED", f"Day={d}; by={by}; {type(exc).__name__}: {exc}"[:300])
                await self._send_summary(f"When I Work timesheet check for {day_label(day)} failed "
                                         f"({type(exc).__name__}). Details are in the bot log.")
                return f"Failed: {type(exc).__name__}. Details are in the bot log."

            prefix = "dry:" if self.dry_run else ""
            summary_rows, sent, failed = [], 0, 0
            for wiw_id, name, discord_id, found, done in rows:
                key = f"{prefix}agent:{wiw_id}"
                if not found:
                    status = SUBMITTED  # every problem is covered by an adjustment request: no DM
                elif discord_id is None:
                    status = "no Discord link"
                elif wiw_check_was_sent(d, key):
                    status = "DM already sent"
                else:
                    text = agent_message(day, found, datetime.datetime.now(TZ).date())
                    target = discord_id
                    if self.dry_run:
                        text, target = f"[DRY RUN] would DM {name}\n{text}", self.dry_run_user_id
                    if await self._dm(target, text):
                        mark_wiw_check_sent(d, key)
                        status, sent = ("would DM" if self.dry_run else "DM sent"), sent + 1
                    else:
                        status, failed = "DM failed", failed + 1
                        audit(discord_id, None, "WIW_CHECK_DM_FAILED", f"Day={d}; dry_run={self.dry_run}")
                summary_rows.append((name, status, found, done))

            summary = summary_message(day, summary_rows)
            if self.dry_run:
                summary = f"[DRY RUN]\n{summary}"
            summary_key = f"{prefix}summary"
            if not wiw_check_was_sent(d, summary_key) and await self._send_summary(summary):
                mark_wiw_check_sent(d, summary_key)
            audit(None, None, "WIW_CHECK_RAN",
                  f"Day={d}; by={by}; flagged={len(rows)}; sent={sent}; failed={failed}; dry_run={self.dry_run}")
            return (f"Checked {d}: {len(rows)} flagged, {sent} DM(s) sent, {failed} failed"
                    f"{' (dry run)' if self.dry_run else ''}.")

    # Fires daily at 3:00 New York time (DST-aware) and checks the day before.
    @tasks.loop(time=SEND_AT)
    async def loop(self):
        try:
            await self.run(previous_day(datetime.datetime.now(TZ)))
        except Exception:
            # An escaped exception would stop tasks.loop for good.
            log.exception("WIW check loop failed")
            audit(None, None, "WIW_CHECK_FAILED", "By=schedule; unexpected error")

    @loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()


MAX_DAYS = 31


def pay_period(now):
    """The two whole weeks, Monday to Sunday, before the Monday of `now`'s week (New York)."""
    today = now.astimezone(TZ).date()
    monday = today - datetime.timedelta(days=today.weekday())
    return monday - datetime.timedelta(days=14), monday - datetime.timedelta(days=1)


# /paycheck headings, by category; the nightly summary keeps its longer ones.
PAYCHECK_HEADINGS = {
    "unscheduled": "No shift",
    "open": "No clock out",
    "over": "Worked more",
    "missed": "Not in",
    "wrong": "Wrong schedule",
}


def _md(day):
    return f"{day.month}/{day.day}"


def short_names(full_names):
    """Full name -> first name, adding the last initial where two different people share a first name."""
    full_names = {n.strip() for n in full_names if n and n.strip()}
    firsts = {}
    for name in full_names:
        firsts.setdefault(name.split()[0].lower(), set()).add(name)
    out = {}
    for name in full_names:
        parts = name.split()
        out[name] = parts[0]
        if len(firsts[parts[0].lower()]) > 1 and len(parts) > 1:
            out[name] = f"{parts[0]} {parts[-1][0].upper()}."
    return out


def payroll_message(first, last, flagged, pending):
    """flagged: category -> person's full name -> dates; pending: full name -> dates."""
    lines = [f"**Payroll check: {_md(first)} – {_md(last)}**"]
    sections = [(PAYCHECK_HEADINGS[key], flagged.get(key, {})) for key, _, _ in CATEGORIES]
    sections.append(("Pending adjustment", pending))
    shown = short_names([name for _, people in sections for name in people])
    for heading, people in sections:
        if not people:
            continue
        lines.append(f"\n__{heading}__")
        merged = {}
        for name, days in people.items():
            merged.setdefault(shown.get(name.strip(), name), set()).update(days)
        for name in sorted(merged, key=str.lower):
            lines.append(f"- {name}: {', '.join(_md(d) for d in sorted(merged[name]))}")
    if len(lines) == 1:
        lines.append("Nothing to fix.")
    return "\n".join(lines)


def parse_days(text, now):
    """Past New York dates, oldest first, from "YYYY-MM-DD", a comma list, or a range "YYYY-MM-DD..YYYY-MM-DD"
    (default yesterday); or an error message."""
    today = now.astimezone(TZ).date()
    if not text or not text.strip():
        return [previous_day(now)]
    days = set()
    try:
        for part in text.replace(" ", "").split(","):
            if not part:
                continue
            if ".." in part:
                first, last = (datetime.date.fromisoformat(x) for x in part.split("..", 1))
                if last < first:
                    return f"The range {part} ends before it starts."
                if (last - first).days >= MAX_DAYS:
                    return f"At most {MAX_DAYS} days at a time."
                days.update(first + datetime.timedelta(days=i) for i in range((last - first).days + 1))
            else:
                days.add(datetime.date.fromisoformat(part))
    except ValueError:
        return "Give days as YYYY-MM-DD, a comma list, or a range like 2026-12-07..2026-12-11."
    if not days:
        return [previous_day(now)]
    if max(days) >= today:
        return "Only days that have ended can be checked."
    if len(days) > MAX_DAYS:
        return f"At most {MAX_DAYS} days at a time."
    return sorted(days)


def register_wiw_checks(bot, checker):

    @bot.tree.command(name="wiw_check", description="Preview the nightly When I Work timesheet check, or run it now")
    @discord.app_commands.describe(
        day="YYYY-MM-DD, a comma list, or a range like 2026-12-07..2026-12-11; default yesterday",
        send="True sends the DMs and summary now; default shows a private preview",
    )
    async def wiw_check(interaction: discord.Interaction, day: str = None, send: bool = False):
        if not is_admin(interaction):
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        days = parse_days(day, datetime.datetime.now(TZ))
        if isinstance(days, str):
            await interaction.followup.send(days, ephemeral=True)
            return
        if send:
            results = [await checker.run(d, by=str(interaction.user.id)) for d in days]
            for part in split_message("\n".join(results + [checker.mode_line()])):
                await interaction.followup.send(part, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        await interaction.followup.send(f"Preview of {len(days)} day(s), nothing sent. {checker.mode_line()}",
                                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        for d in days:
            try:
                text = await checker.preview(d)
            except Exception as exc:
                log.exception("WIW check preview failed")
                text = f"Preview for {d} failed: {type(exc).__name__}"
            for part in split_message(text):
                await interaction.followup.send(part, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name="paycheck", description="Post the payroll check for the last two whole weeks")
    async def paycheck(interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            text = await checker.payroll_report()
        except Exception as exc:
            log.exception("Payroll check failed")
            audit(interaction.user.id, None, "WIW_PAYCHECK_FAILED", f"{type(exc).__name__}: {exc}"[:300])
            await interaction.followup.send(f"Payroll check failed: {type(exc).__name__}. Details are in the bot log.")
            return
        audit(interaction.user.id, None, "WIW_PAYCHECK_POSTED", f"Channel={interaction.channel_id}")
        for part in split_message(text):
            await interaction.followup.send(part, allowed_mentions=discord.AllowedMentions.none())
