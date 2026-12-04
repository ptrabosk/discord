"""Confirm: post the submission, open a thread, write to When I Work, report the result tagging the owner."""
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import discord

from database.database import audit
from scheduling.apply import ApplyResult, apply_schedule
from scheduling.config import SchedulingConfig
from scheduling.schedule import build_schedule
from scheduling.session import claim_confirm, end_session
from scheduling.time import TZ, TimeRange, next_week_dates, wiw_timestamps
from scheduling.wiw import WiwClient

log = logging.getLogger(__name__)


def split_message(text: str, limit: int = 2000) -> list[str]:
    """Discord-sized parts, split at line ends (a single line longer than the limit is cut)."""
    parts, current = [], ""
    for line in text.splitlines():
        while len(line) > limit:
            parts, current = parts + ([current] if current else []) + [line[:limit]], ""
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return parts + ([current] if current else [])


def _clock(hhmm: str) -> str:
    """'09:00' -> '09:00 AM', like the other form embeds."""
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p")


def _day(d) -> str:
    return f"{d:%a, %b} {d.day}"


def submission_embed(*, agent: str, email: str, location_name: str, schedule: dict[str, TimeRange], dates: dict,
                     existing_count: int, submitted_at: datetime, status: str) -> discord.Embed:
    """The channel post for a submission, in the same layout as the other form embeds."""
    embed = discord.Embed(title="Weekly Schedule", color=discord.Color.blue())
    embed.add_field(name="Agent", value=agent[:1024], inline=True)
    embed.add_field(name="WIW Email", value=email[:1024], inline=True)
    embed.add_field(name="Status", value=status, inline=True)
    embed.add_field(name="Schedule", value=location_name, inline=False)
    embed.add_field(name="Week", value=f"{_day(dates['mon'])} - {_day(dates['fri'])}, {dates['fri'].year}", inline=False)
    shifts = "\n".join(
        f"{_day(dates[d])}: {_clock(r.start)} - {_clock(r.end)} ET" for d, r in schedule.items()
    )
    embed.add_field(name="Shifts", value=shifts, inline=False)
    if existing_count:
        embed.add_field(name="Replaces", value=f"{existing_count} existing {location_name} "
                        f"shift{'s' if existing_count != 1 else ''}", inline=False)
    local = submitted_at.astimezone(TZ)
    embed.add_field(name="Submitted At", value=f"{local:%b} {local.day}, {local:%Y %I:%M %p} ET", inline=False)
    return embed


def _when(start: str, end: str) -> str:
    """'Mon 08 Mar 09:00-17:00' in New York time, or the raw strings if WIW sent something unexpected."""
    try:
        s, e = parsedate_to_datetime(start).astimezone(TZ), parsedate_to_datetime(end).astimezone(TZ)
        return f"{s:%a %d %b %H:%M}-{e:%H:%M}"
    except (TypeError, ValueError):
        return f"{start} - {end}"


def format_result(r: ApplyResult, owner_user_id: int, agent_label: str) -> str:
    lines = [f"<@{owner_user_id}>"]
    if r.ok:
        lines.append(f"{agent_label}'s schedule is in When I Work.")
        lines.append(f"**Created ({len(r.created)}, published):**")
        lines += [f"- {_when(s.start, s.end)} (shift {s.id})" for s in r.created]
        if r.replaced:
            lines.append(f"**Replaced ({len(r.replaced)}):**")
            lines += [f"- {_when(s.start, s.end)} (old shift {s.id})" for s in r.replaced]
        if r.warnings:
            lines.append("**Warnings:**")
            lines += [f"- {w}" for w in r.warnings]
    else:
        lines.append(f"{agent_label}'s schedule could not be created in When I Work: {r.error}")
        if r.rolled_back:
            lines.append("The new shifts made before the error were removed again. Their existing shifts are unchanged. "
                         "If the error was a timeout, When I Work may still have saved that last shift: please check their week.")
        else:
            ids = ", ".join(str(i) for i in r.leftover_ids)
            lines.append(f"Some new shifts could not be removed again: {ids}. Please delete them in When I Work. "
                         "Their existing shifts are unchanged.")
    return "\n".join(lines)


async def confirm_submission(interaction: discord.Interaction, client: WiwClient, config: SchedulingConfig) -> None:
    session = claim_confirm(interaction.user.id)
    if session is None:
        await interaction.response.send_message("This form expired or was already submitted. Run /addschedule again.",
                                                ephemeral=True)
        return
    # Removing the buttons at once also stops a second Confirm click.
    await interaction.response.edit_message(content="Sending your schedule to When I Work...", view=None)
    owner = discord.AllowedMentions(users=[discord.Object(config.owner_user_id)], roles=False, everyone=False)
    agent_label = f"{interaction.user.display_name} (@{interaction.user.name})"
    channel = thread = None
    try:
        dates = session.dates or next_week_dates(datetime.now(timezone.utc))
        schedule = build_schedule(session.choices, session.custom)
        location = config.location(session.location_name)
        channel = interaction.client.get_channel(config.channel_id) or await interaction.client.fetch_channel(
            config.channel_id
        )
        existing = await client.list_shifts(session.wiw_user_id, location.wiw_location_id, dates["mon"], dates["fri"])
        embed_args = dict(agent=interaction.user.display_name, email=session.email, location_name=location.name,
                          schedule=schedule, dates=dates, existing_count=len(existing),
                          submitted_at=datetime.now(timezone.utc))
        post = await channel.send(embed=submission_embed(**embed_args, status="Submitting"),
                                  allowed_mentions=discord.AllowedMentions.none())
        thread = await post.create_thread(name=f"{interaction.user.display_name} - week of {dates['mon']:%d %b}"[:100])
        result = await apply_schedule(
            client,
            user_id=session.wiw_user_id,
            location_id=location.wiw_location_id,
            color=location.color,
            shifts=[wiw_timestamps(dates[d], r) for d, r in schedule.items()],
            existing=existing,
        )
        try:
            await post.edit(embed=submission_embed(**embed_args, status="Created" if result.ok else "Failed"))
        except Exception:
            log.exception("Could not update the submission status")
        if result.ok:
            outcome = f"Done. {len(result.created)} shift(s) are now in When I Work for the week of {dates['mon']:%d %b}."
        else:
            outcome = "Your schedule could not be saved in When I Work. The team has been told."
        try:
            for part in split_message(format_result(result, config.owner_user_id, agent_label)):
                await thread.send(part, allowed_mentions=owner)
            audit(interaction.user.id, session.email, "wiw_schedule",
                  f"{'ok' if result.ok else 'failed'} created={len(result.created)} replaced={len(result.replaced)}")
        except Exception:
            log.exception("Schedule saved (ok=%s) but reporting it failed", result.ok)
    except Exception as exc:
        log.exception("Schedule submission failed")
        outcome = "Something went wrong while saving your schedule. The team has been told."
        target = thread or channel
        if target is not None:
            try:
                await target.send(f"<@{config.owner_user_id}> Schedule submission for {agent_label} failed "
                                  f"unexpectedly: {exc}"[:2000], allowed_mentions=owner)
            except Exception:
                log.exception("Could not report the schedule failure in Discord")
    finally:
        end_session(interaction.user.id)
    await interaction.followup.send(outcome, ephemeral=True)
