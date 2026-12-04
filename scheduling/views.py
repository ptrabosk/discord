"""The /addschedule form: four private screens, then Confirm (scheduling/confirm.py) sends it to When I Work."""
import logging
from datetime import datetime, timezone

import discord

from scheduling.confirm import confirm_submission
from scheduling.schedule import FormChoices, build_schedule, build_summary, remaining_days
from scheduling.session import EXPIRY_SECONDS, Session, end_session, get_session, start_session
from scheduling.time import WEEKDAYS, next_week_dates, parse_range_text, parse_time_range
from scheduling.wiw import WiwClient

log = logging.getLogger(__name__)

DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday"}
EXPIRED = "This form expired. Run /addschedule again."
FAILED = "Something went wrong with the schedule form. Please run /addschedule again."


async def _reply(interaction: discord.Interaction, message: str, view: discord.ui.View | None = None):
    kwargs = {"ephemeral": True} if view is None else {"ephemeral": True, "view": view}
    if interaction.response.is_done():
        await interaction.followup.send(message, **kwargs)
    else:
        await interaction.response.send_message(message, **kwargs)


def _live(interaction: discord.Interaction, session: Session) -> bool:
    """True when `session` is still this user's current, unexpired, unconfirmed form."""
    return get_session(interaction.user.id) is session


class _View(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=EXPIRY_SECONDS)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("This form belongs to another user.", ephemeral=True)
        return False

    async def on_error(self, interaction, error, item):
        log.exception("Schedule form interaction failed", exc_info=error)
        await _reply(interaction, FAILED)


class _Modal(discord.ui.Modal):
    async def on_error(self, interaction, error):
        log.exception("Schedule form modal failed", exc_info=error)
        await _reply(interaction, FAILED)


class RetryView(_View):
    """A 'Try again' button that reopens a form with what the agent typed. A modal cannot open a modal."""

    def __init__(self, owner_id: int, make_modal):
        super().__init__(owner_id)
        self.make_modal = make_modal

    @discord.ui.button(label="Try again", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = self.make_modal()
        if modal is None:
            await interaction.response.send_message(EXPIRED, ephemeral=True)
        else:
            await interaction.response.send_modal(modal)


class StartModal(_Modal, title="Next week's schedule"):
    """Screen 1: email, schedule, first day and its times. Five components, the Discord maximum."""

    def __init__(self, client: WiwClient, prefill: dict | None = None):
        super().__init__(timeout=EXPIRY_SECONDS)
        self.client = client
        p = prefill or {}
        self.email = discord.ui.TextInput(default=p.get("email"), max_length=200)
        self.location = discord.ui.Select(options=[
            discord.SelectOption(label=loc.name, value=loc.name, default=loc.name == p.get("location"))
            for loc in client.config.locations
        ])
        self.first_day = discord.ui.Select(options=[
            discord.SelectOption(label=DAY_NAMES[d], value=d, default=d == p.get("first_day")) for d in WEEKDAYS
        ])
        self.start = discord.ui.TextInput(placeholder="09:00", default=p.get("start"), max_length=5)
        self.end = discord.ui.TextInput(placeholder="17:00", default=p.get("end"), max_length=5)
        self.add_item(discord.ui.Label(text="When I Work email", component=self.email))
        self.add_item(discord.ui.Label(text="Schedule", component=self.location))
        self.add_item(discord.ui.Label(text="First day you work next week", component=self.first_day))
        self.add_item(discord.ui.Label(text="Start time that day (24-hour HH:MM)", component=self.start))
        self.add_item(discord.ui.Label(text="End time that day (24-hour HH:MM)", component=self.end))

    async def on_submit(self, interaction: discord.Interaction):
        values = {
            "email": self.email.value.strip(),
            "location": self.location.values[0],
            "first_day": self.first_day.values[0],
            "start": self.start.value,
            "end": self.end.value,
        }
        retry = RetryView(interaction.user.id, lambda: StartModal(self.client, values))
        first_range = parse_time_range(values["start"], values["end"])
        if isinstance(first_range, str):
            await interaction.response.send_message(first_range, ephemeral=True, view=retry)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = await self.client.find_user(values["email"])
        if user is None:
            await interaction.followup.send(
                f"No When I Work user has the email {values['email']}. Check it and try again.",
                ephemeral=True, view=retry,
            )
            return
        if not user.works_at(self.client.config.location(values["location"]).wiw_location_id):
            await interaction.followup.send(
                f"You are not on the {values['location']} schedule in When I Work. Pick a schedule you are on, "
                "or ask your lead to add you to it.",
                ephemeral=True, view=retry,
            )
            return
        session = start_session(interaction.user.id, email=values["email"], wiw_user_id=user.id,
                                location_name=values["location"])
        session.choices = FormChoices(values["first_day"], first_range, [], [])
        view = DaysView(self.client, session)
        await interaction.followup.send(view.prompt, ephemeral=True, view=view)


class DaysView(_View):
    """Screen 2: which other days match the first day, and which are off. Off wins."""

    def __init__(self, client: WiwClient, session: Session):
        super().__init__(session.discord_user_id)
        self.client, self.session = client, session
        first = session.choices.first_day
        others = [d for d in WEEKDAYS if d != first]
        r = session.choices.first_range
        self.prompt = (f"{DAY_NAMES[first]}: {r.start}-{r.end}.\n"
                       "Pick the days with the same hours and your days off. Days in neither get their own times next.")
        self.same = self._select(others, "Same hours as the first day", 0)
        self.off = self._select(others, "Days off", 1)
        button = discord.ui.Button(label="Continue", style=discord.ButtonStyle.primary, row=2)
        button.callback = self.go_on
        self.add_item(button)

    def _select(self, days: list[str], placeholder: str, row: int) -> discord.ui.Select:
        select = discord.ui.Select(placeholder=placeholder, min_values=0, max_values=len(days), row=row,
                                   options=[discord.SelectOption(label=DAY_NAMES[d], value=d) for d in days])

        async def keep(interaction: discord.Interaction):
            await interaction.response.defer()
        select.callback = keep
        self.add_item(select)
        return select

    async def go_on(self, interaction: discord.Interaction):
        if not _live(interaction, self.session):
            await interaction.response.edit_message(content=EXPIRED, view=None)
            return
        self.session.choices.same = list(self.same.values)
        self.session.choices.off = list(self.off.values)
        self.session.custom = {}
        days = remaining_days(self.session.choices)
        if days:
            view = TimesButtonView(self.client, self.session, days)
            await interaction.response.edit_message(content=view.prompt, view=view)
        else:
            await interaction.response.defer()
            await show_summary(interaction, self.client, self.session)


class TimesButtonView(_View):
    """Between screens 2 and 3: a modal can only be opened from a button."""

    def __init__(self, client: WiwClient, session: Session, days: list[str]):
        super().__init__(session.discord_user_id)
        self.client, self.session, self.days = client, session, days
        self.prompt = "Enter times for: " + ", ".join(DAY_NAMES[d] for d in days) + "."

    @discord.ui.button(label="Enter times", style=discord.ButtonStyle.primary)
    async def open(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _live(interaction, self.session):
            await interaction.response.edit_message(content=EXPIRED, view=None)
            return
        await interaction.response.send_modal(TimesModal(self.client, self.session, self.days))


class TimesModal(_Modal, title="Times for your other days"):
    """Screen 3: one HH:MM-HH:MM field per remaining day (at most four)."""

    def __init__(self, client: WiwClient, session: Session, days: list[str], prefill: dict | None = None):
        super().__init__(timeout=EXPIRY_SECONDS)
        self.client, self.session, self.days = client, session, days
        self.inputs = {}
        for d in days:
            field = discord.ui.TextInput(placeholder="09:00-17:00", default=(prefill or {}).get(d), max_length=13)
            self.inputs[d] = field
            self.add_item(discord.ui.Label(text=f"{DAY_NAMES[d]} (HH:MM-HH:MM)", component=field))

    async def on_submit(self, interaction: discord.Interaction):
        if not _live(interaction, self.session):
            await interaction.response.send_message(EXPIRED, ephemeral=True)
            return
        typed = {d: f.value for d, f in self.inputs.items()}
        parsed = {d: parse_range_text(text) for d, text in typed.items()}
        errors = [f"{DAY_NAMES[d]}: {r}" for d, r in parsed.items() if isinstance(r, str)]
        if errors:
            session = self.session
            retry = RetryView(
                interaction.user.id,
                lambda: TimesModal(self.client, session, self.days, typed) if _live(interaction, session) else None,
            )
            await interaction.response.send_message("\n".join(errors), ephemeral=True, view=retry)
            return
        self.session.custom = parsed
        await interaction.response.defer()
        await show_summary(interaction, self.client, self.session)


async def show_summary(interaction: discord.Interaction, client: WiwClient, session: Session):
    """Screen 4. The interaction is already deferred; this edits the form message."""
    dates = session.dates = next_week_dates(datetime.now(timezone.utc))
    schedule = build_schedule(session.choices, session.custom)
    location_id = client.config.location(session.location_name).wiw_location_id
    existing = await client.list_shifts(session.wiw_user_id, location_id, dates["mon"], dates["fri"])
    text = (f"**Your schedule for the week of {dates['mon']:%d %b}**\n"
            + build_summary(schedule, dates, session.location_name, len(existing))
            + "\n\nNothing is sent to When I Work until you press Confirm.")
    await interaction.edit_original_response(content=text, view=ConfirmView(client, session))


class ConfirmView(_View):
    def __init__(self, client: WiwClient, session: Session):
        super().__init__(session.discord_user_id)
        self.client, self.session = client, session

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _live(interaction, self.session):
            await interaction.response.edit_message(content=EXPIRED, view=None)
            return
        await confirm_submission(interaction, self.client, self.client.config)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if _live(interaction, self.session):
            end_session(interaction.user.id)
        await interaction.response.edit_message(content="Cancelled. Nothing was sent to When I Work.", view=None)


def register_scheduling(bot, client: WiwClient) -> None:
    @bot.tree.command(name="addschedule", description="Submit your shifts for next week to When I Work")
    async def addschedule(interaction: discord.Interaction):
        try:
            await interaction.response.send_modal(StartModal(client))
        except Exception:
            log.exception("Could not open the schedule form")
            await _reply(interaction, "The schedule form could not be opened. Please try again.")
