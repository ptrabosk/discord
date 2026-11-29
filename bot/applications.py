import logging
import os
import re

import discord
from discord import app_commands

from database.database import get_verified_user

log = logging.getLogger(__name__)

CHANNEL_NAME = "wg-apps"
MAX_HOURS_PER_WEEK = 168


def parse_hours(value: str) -> int | None:
    """Whole number of hours per week, 1 to 168. Anything else (decimals, words, signs) is rejected."""
    text = value.strip()
    if not re.fullmatch(r"\d{1,3}", text):
        return None
    hours = int(text)
    return hours if 1 <= hours <= MAX_HOURS_PER_WEEK else None


class ApplicationModal(discord.ui.Modal, title="Application"):
    name_input = discord.ui.TextInput(label="Name", max_length=100)
    hours_input = discord.ui.TextInput(
        label="Available hours",
        placeholder="How many hours are you able to work per week?",
        max_length=3,
    )
    experience_input = discord.ui.TextInput(
        label="Previous experience",
        placeholder="Not required, for informational purposes only.",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        hours = parse_hours(self.hours_input.value)
        if hours is None:
            await interaction.response.send_message(
                "Available hours must be a whole number of hours per week, from 1 to 168. "
                "Please submit the application again.",
                ephemeral=True,
            )
            return

        channel = discord.utils.get(interaction.guild.text_channels, name=CHANNEL_NAME)
        if channel is None:
            log.error("Application channel #%s not found in guild %s", CHANNEL_NAME, interaction.guild.id)
            await interaction.response.send_message(
                "The applications channel is not set up yet. Please tell a Workflows member.",
                ephemeral=True,
            )
            return

        experience = self.experience_input.value.strip() or "None given"
        body = (
            f"**New application**\n"
            f"**Agent:** {interaction.user.display_name} (@{interaction.user.name})\n"
            f"**Name:** {self.name_input.value.strip()}\n"
            f"**Available hours per week:** {hours}\n"
            f"**Previous experience:** {experience}"
        )
        await channel.send(body, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.send_message("Your application was submitted.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.exception("Application form failed", exc_info=error)
        await interaction.response.send_message(
            "The application could not be submitted. Please try again.", ephemeral=True
        )


def wgshifts_allowed_emails(raw: str | None = None) -> set[str]:
    """Lower-cased emails from WGSHIFTS_ALLOWED_EMAILS (comma-separated)."""
    raw = os.getenv("WGSHIFTS_ALLOWED_EMAILS", "") if raw is None else raw
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def can_use_wgshifts(user_id: int, raw: str | None = None) -> bool:
    """True when the user's verified email is on the allowed list."""
    row = get_verified_user(user_id)
    return bool(row) and row[1].strip().lower() in wgshifts_allowed_emails(raw)


class ShiftRequestModal(discord.ui.Modal, title="White Glove shift request"):
    shifts_input = discord.ui.TextInput(
        label="Shifts you want",
        placeholder="Which days and times would you like to work?",
        style=discord.TextStyle.paragraph,
        max_length=1500,
    )

    async def on_submit(self, interaction: discord.Interaction):
        channel = discord.utils.get(interaction.guild.text_channels, name=CHANNEL_NAME)
        if channel is None:
            log.error("Application channel #%s not found in guild %s", CHANNEL_NAME, interaction.guild.id)
            await interaction.response.send_message(
                "The shift request channel is not set up yet. Please tell a Workflows member.", ephemeral=True
            )
            return
        body = (
            f"**New WG shift request**\n"
            f"**Agent:** {interaction.user.display_name} (@{interaction.user.name})\n"
            f"**Requested shifts:**\n{self.shifts_input.value.strip()}"
        )
        await channel.send(body, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.send_message("Your shift request was submitted.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.exception("Shift request form failed", exc_info=error)
        await interaction.response.send_message(
            "The shift request could not be submitted. Please try again.", ephemeral=True
        )


def is_link(value: str) -> bool:
    """A single http(s) link with no spaces."""
    return bool(re.fullmatch(r"https?://\S+", value.strip()))


class VideoSubmissionModal(discord.ui.Modal, title="Video Submissions"):
    without_ai_input = discord.ui.TextInput(label="Without AI", placeholder="https://...", max_length=500)
    with_ai_input = discord.ui.TextInput(label="With AI", placeholder="https://...", max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        without_ai, with_ai = self.without_ai_input.value.strip(), self.with_ai_input.value.strip()
        if not (is_link(without_ai) and is_link(with_ai)):
            await interaction.response.send_message(
                "Each box must contain one link starting with http:// or https://. Please submit again.",
                ephemeral=True,
            )
            return
        channel = discord.utils.get(interaction.guild.text_channels, name=CHANNEL_NAME)
        if channel is None:
            log.error("Application channel #%s not found in guild %s", CHANNEL_NAME, interaction.guild.id)
            await interaction.response.send_message(
                "The submissions channel is not set up yet. Please tell a Workflows member.", ephemeral=True
            )
            return
        body = (
            f"**New WG video submission**\n"
            f"**Agent:** {interaction.user.display_name} (@{interaction.user.name})\n"
            f"**Without AI:** {without_ai}\n"
            f"**With AI:** {with_ai}"
        )
        await channel.send(body, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.send_message("Your videos were submitted.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.exception("Video submission form failed", exc_info=error)
        await interaction.response.send_message(
            "The video submission could not be sent. Please try again.", ephemeral=True
        )


def register_applications(bot):
    @bot.tree.command(name="apply", description="Submit an application to the Workflows team")
    @app_commands.guild_only()
    async def apply(interaction: discord.Interaction):
        if interaction.guild_id != bot.guild_id:
            await interaction.response.send_message("This command only works in the authorized server.", ephemeral=True)
            return
        await interaction.response.send_modal(ApplicationModal())

    @bot.tree.command(name="wgshifts", description="Tell the Workflows team which White Glove shifts you want")
    @app_commands.guild_only()
    async def wgshifts(interaction: discord.Interaction):
        if interaction.guild_id != bot.guild_id:
            await interaction.response.send_message("This command only works in the authorized server.", ephemeral=True)
            return
        if not can_use_wgshifts(interaction.user.id):
            await interaction.response.send_message("You are not set up to use /wgshifts.", ephemeral=True)
            return
        await interaction.response.send_modal(ShiftRequestModal())

    @bot.tree.command(name="wgvideos", description="Submit your White Glove videos (without AI and with AI)")
    @app_commands.guild_only()
    async def wgvideos(interaction: discord.Interaction):
        if interaction.guild_id != bot.guild_id:
            await interaction.response.send_message("This command only works in the authorized server.", ephemeral=True)
            return
        if not can_use_wgshifts(interaction.user.id):
            await interaction.response.send_message("You are not set up to use /wgvideos.", ephemeral=True)
            return
        await interaction.response.send_modal(VideoSubmissionModal())
