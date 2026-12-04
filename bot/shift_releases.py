"""Scheduled post of one Google Sheet cell at 9:50 New York time: Mondays and Fridays to #shift-releases, Tuesdays to #operations."""
import asyncio
import datetime
import logging
import os
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks

from database.database import audit
from bot.permissions import is_admin

log = logging.getLogger(__name__)

TZ = ZoneInfo("America/New_York")
SEND_AT = datetime.time(9, 50, tzinfo=TZ)
CHANNEL_NAME = "shift-releases"
# Weekday (Monday=0) -> channel the scheduled post goes to.
SCHEDULE = {0: CHANNEL_NAME, 1: "operations", 4: CHANNEL_NAME}
DISCORD_LIMIT = 2000


def shift_releases_enabled():
    return bool(os.getenv("SHIFT_RELEASE_SHEET_ID", "").strip())


def scheduled_channel_name(now):
    """The channel to post to at this time's 9:50 slot, or None on a day with no post."""
    return SCHEDULE.get(now.astimezone(TZ).weekday())


def split_message(text, limit=DISCORD_LIMIT):
    """Split into Discord-sized parts, breaking at line ends where possible."""
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            parts.append(current)
            current = ""
        current += line
    if current.strip():
        parts.append(current)
    return [p.rstrip("\n") for p in parts if p.strip()]


class ShiftReleasePoster:
    def __init__(self, bot, client):
        self.bot = bot
        self.client = client  # an authorised gspread client
        self.sheet_id = os.getenv("SHIFT_RELEASE_SHEET_ID", "").strip()
        self.tab = os.getenv("SHIFT_RELEASE_TAB", "When I Work").strip()
        self.cell = os.getenv("SHIFT_RELEASE_CELL", "D2").strip()
        self._lock = asyncio.Lock()

    def read_message(self):
        ws = self.client.open_by_key(self.sheet_id).worksheet(self.tab)
        return (ws.acell(self.cell).value or "").strip()

    def channel(self, name=CHANNEL_NAME):
        guild = self.bot.get_guild(self.bot.guild_id)
        if not guild:
            return None
        return discord.utils.get(guild.text_channels, name=name)

    async def post(self, by="schedule", channel=None, channel_name=CHANNEL_NAME):
        """Post the cell's message to `channel`, else the channel named `channel_name`. Returns a one-line result."""
        async with self._lock:
            try:
                text = await asyncio.to_thread(self.read_message)
            except Exception as exc:
                log.exception("Shift release: sheet read failed")
                audit(None, None, "SHIFT_RELEASE_FAILED", f"By={by}; sheet read: {exc!r}"[:300])
                return "Not posted: the sheet could not be read. Details are in the audit log."
            if not text:
                log.error("Shift release: %s on tab %s is empty; nothing posted", self.cell, self.tab)
                audit(None, None, "SHIFT_RELEASE_FAILED", f"By={by}; {self.cell} empty")
                return f"Not posted: {self.cell} on the {self.tab} tab is empty."
            channel = channel or self.channel(channel_name)
            if channel is None:
                log.error("Shift release: #%s not found", channel_name)
                audit(None, None, "SHIFT_RELEASE_FAILED", f"By={by}; #{channel_name} missing")
                return f"Not posted: #{channel_name} was not found."
            parts = split_message(text)
            for part in parts:
                await channel.send(part)
            audit(None, None, "SHIFT_RELEASE_POSTED", f"By={by}; channel={channel.id}; parts={len(parts)}; chars={len(text)}")
            return f"Posted to #{channel.name} ({len(parts)} message{'s' if len(parts) != 1 else ''})."

    # Fires daily at 9:50 New York time (DST-aware); SCHEDULE picks the day's channel, if any.
    @tasks.loop(time=SEND_AT)
    async def loop(self):
        name = scheduled_channel_name(datetime.datetime.now(TZ))
        if not name:
            return
        try:
            await self.post(channel_name=name)
        except Exception:
            # An escaped exception would stop tasks.loop for good.
            log.exception("Shift release post failed")
            audit(None, None, "SHIFT_RELEASE_FAILED", "By=schedule; send error")

    @loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()


def register_shift_releases(bot, poster):

    @bot.tree.command(name="shift_release_test", description="Preview the scheduled #shift-releases post, or post it now")
    @discord.app_commands.describe(
        post_now="True posts now; default shows a private preview",
        channel="Where post_now sends it; default #shift-releases",
    )
    async def shift_release_test(interaction: discord.Interaction, post_now: bool = False, channel: discord.TextChannel = None):
        if not is_admin(interaction):
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if post_now:
            try:
                result = await poster.post(by=str(interaction.user.id), channel=channel)
            except discord.Forbidden:
                result = f"Not posted: the bot is not allowed to post in #{(channel or poster.channel()).name}."
            await interaction.followup.send(result, ephemeral=True)
            return
        try:
            text = await asyncio.to_thread(poster.read_message)
        except Exception as exc:
            await interaction.followup.send(f"The sheet could not be read: {type(exc).__name__}", ephemeral=True)
            return
        if not text:
            await interaction.followup.send(f"{poster.cell} on the {poster.tab} tab is empty; nothing would be posted.", ephemeral=True)
            return
        parts = split_message(text)
        channel = "found" if poster.channel() else "NOT FOUND"
        await interaction.followup.send(
            f"Preview ({len(parts)} message(s); #{CHANNEL_NAME} {channel}). Sends 9:50 New York time: Mon/Fri #shift-releases, Tue #operations.",
            ephemeral=True,
        )
        for part in parts:
            await interaction.followup.send(part, ephemeral=True)
