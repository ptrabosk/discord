# Discord Ops Bot

Creates and manages the Discord operations server structure, controlled agent onboarding, and ongoing access synchronization.

## Server structure

- SETUP — public
  - initial-setup
- BOT — Ops Bot Admin and Moderator
  - errors — Ops Bot Admin only
- OPERATIONS — public to read; only Leadership and Workflows post
  - announcements
  - general
  - schedules
  - help
- PROFESSIONAL SERVICES — role locked
  - ps-announcements
  - ps-questions
  - ps-resources
- WHITE GLOVE — role locked
  - wg-announcements
  - wg-questions
  - wg-resources
- GROWTH STRATEGY — role locked
  - gs-announcements
  - gs-questions
  - gs-resources
- ORDER OPERATIONS — role locked
  - oo-announcements
  - oo-questions
  - oo-resources
- FASHION NOVA — role locked
  - fn-announcements
  - fn-questions
  - fn-resources
- CONCIERGE — role locked
  - concierge-announcements
  - team-nadir
  - team-josh
  - team-thaniel
  - shift-releases — all Concierge, Leadership, Moderator, Ops Bot Admin (QA excluded)
- WORKFLOWS — role locked
  - main — public override
  - wiw-adjustments
  - surveys
  - qa-disputes — plus QA; Leadership and Ops Bot Admin view
  - location-change — plus Leadership and Ops Bot Admin view
  - wg-apps — private; Workflows and Ops Bot Admin only. Receives `/apply` submissions (see below)
- QA — role locked
  - qa-announcements
  - qa-questions
  - qa-resources
- LEADERSHIP — role locked
  - operations
  - qa
  - staffing
  - reporting
  - chat
- CASUAL — public
  - chat
  - pets
  - meme-department
- REACHOUTS — Leadership and Ops Bot Admin; per-agent channels are managed by the reachouts module

`config/server_structure.json` options: `public`, `role` (full access), `also_roles` (full access to
the whole category, team channels included), `roles` / `view_roles` (extra full or view-only access),
`post_roles` (on a public category: only these roles post), and `private` (a channel that ignores
its category's permissions), and `read_only` (a channel in a public category that everyone can read but not post in).

## Google Sheet

Create a worksheet named `Discord Access` with these headers:

Email | Attentive Email | Concierge Email | First Name | Team Lead Email | Last Name | Active | Professional Services | White Glove | Growth Strategy | Order Operations | Fashion Nova | Concierge | Workflows | Leadership | QA | Verified | Discord User ID

The bot finds columns by header name, so column letters can change. `Attentive Email` and `Concierge Email` are optional; disputes and timesheet adjustments use `Concierge Email` and fall back to the personal email when it is blank. The bot sets `Verified` to TRUE when a person completes Verify Personal Email. `Discord User ID` is optional; when present, the bot writes the verified account's ID there and clears it whenever the verification is reset. Run `backfill-verified` once after adding the column to fill it for people who verified earlier. Verify Personal Email matches only the `Email` column, and access sync does the same. If an agent's `Email` changes, the next access sync removes their managed roles until they verify again with the new address. An address that is not on an active row, or that is already linked to another Discord account, is refused; each refusal is logged and written to `audit_log` with its reason.

Boolean access fields accept TRUE/YES/1/X.

`Team Lead Email` is the person's team lead. It grants the team channel of that lead (via `team_leads` in
[`config/role_mapping.json`](config/role_mapping.json), lead email → Nadir/Josh/Thaniel), and it is
the lead who receives that agent's reachout notifications. A lead's own row gets their team channel from their
own email being listed in `team_leads`; leave their Team Lead Email blank if they have none. Leave it blank for
Leadership. Rosters that still have a `Concierge Team` column keep working until it is renamed.

`QA` grants the QA role and the QA category (`qa-announcements`, `qa-questions`, `qa-resources`),
plus every CONCIERGE channel listed in `config/server_structure.json` (`also_roles`).

Share the access-roster Sheet with the service-account email from `credentials.json` as Viewer.

## Applications (`/apply`)

Anyone in the server can run `/apply`. It opens a short form (Name, Available hours per week, optional Previous experience). Available hours must be a whole number from 1 to 168. A valid submission is posted to `#wg-apps` with the applicant's mention and display name. Nothing is written to Sheets.

## White Glove shift requests (`/wgshifts`)

Only verified members whose email is listed in `WGSHIFTS_ALLOWED_EMAILS` (comma-separated, in `.env`; restart after changing) can run `/wgshifts`. It opens one paragraph box for the shifts they want, and the request is posted to `#wg-apps`. Nothing is written to Sheets.

`/wgvideos` uses the same email list. It opens **Video Submissions** with two link boxes, **Without AI** and **With AI** (one http(s) link each), and posts both to `#wg-apps`.

## Nightly When I Work timesheet check

At 3:00 New York time the bot reads the day before from the When I Work API (`/2/locations`, `/2/users`, `/2/shifts`, `/2/times`) and flags two things:

- **Didn't clock out**: a time entry with no end time.
- **Over schedule**: more than 15 minutes clocked above scheduled time.
- **Didn't clock in**: a scheduled block with no clock-in at its location. Skipped when the person has approved time off in When I Work, or filed an emergency shift release (through `/workflow`, not Rejected) for a shift starting in that block (30 minutes slack before it).
- **Wrong schedule**: no clock-in at the block's location, but more than 15 minutes clocked at another location during it. That time is not also counted as overtime or unscheduled time.

Hours are compared per block, not per shift. At one location, shifts that touch or overlap are one block (2-4pm and 4-6pm is one 4-hour block), also across midnight (8pm-12am and 12am-4am is one 8-hour block, so one clock-in and one clock-out cover both). A block is checked only once it is over: one still running, or ending within 15 minutes of, the 3:00 check is reported by the next night's check. Messages always show the date the block starts; the nightly summary adds it after the name when it is not the day checked. Shifts with a gap between them, and back-to-back shifts at different locations, are separate blocks. Each time entry counts toward the same-location block it overlaps most. Time clocked with no matching shift counts as 0 scheduled hours. Locations whose name contains any entry of the comma-separated `WIW_CHECKS_EXCLUDE_LOCATION` (default `Fashion Nova, Admin`) are skipped. Clocking less than scheduled is not flagged.

Each flagged agent gets a DM, except about working more than scheduled (that is only in the summary) and for shifts they already sent a timesheet adjustment request for (through `/workflow`, not Rejected). A request covers a flagged shift when its times overlap that shift, give or take 30 minutes; shifts covered by a pending request are listed in the summary under "Pending adjustment", linked to the request's review card, shifts covered by an approved one are left out, and an agent whose every flagged shift is covered gets no DM. One summary is posted to the channel `WIW_CHECKS_SUMMARY_CHANNEL_ID` (if it is blank, the summary is DMed to `SCHEDULE_OWNER_USER_ID`). It shows first names, with the last initial added where two people in it share a first name. A dry run never posts to the channel. The agent is found by matching their When I Work email against the Access sheet's `Email`, `Attentive Email` and `Concierge Email` columns (its `Discord User ID`), then the verified records. Agents with no match are listed in the summary as "no Discord link". Each DM is sent once per day: reruns skip it (table `wiw_check_sent`).

Settings: `WIW_CHECKS_ENABLED=true` turns the check on. It also needs the weekly-schedule settings. **`DRY_RUN_ALERTS` is on unless set to `false`**: while it is on, every agent DM and the summary go only to `DRY_RUN_ALERTS_USER_ID`, prefixed `[DRY RUN]`. Restart after changing any of these.

Admins can run `/paycheck` to post, in the channel where it is run, a payroll check of the two whole weeks (Monday to Sunday) before the current week's Monday: everything the reminders would still flag on each day except working more than scheduled, at every location except those named in `WIW_PAYCHECK_EXCLUDE_LOCATION` (default `Admin`; Fashion Nova is included), plus timesheet adjustment requests still Pending, each date linked to the request's review card.

Admins can run `/wiw_check` to see a private preview, or `/wiw_check send:true` to run it now, for example after the bot was down at 3:00. `day` defaults to yesterday and takes one date (`2026-12-07`), a comma list (`2026-12-07,2026-12-09`), or a range (`2026-12-07..2026-12-11`), up to 31 days. Only days that have ended can be checked. A day already sent is not sent again. With several days, `send:true` sends each person one DM listing all their dates and posts one combined summary; dates a person was already messaged about are left out.

## Agent forms

Verified agents start Timesheet Adjustments, Emergency Shift Releases, and Qs & Feedback
with `/workflow`. All agent prompts and confirmations are private/ephemeral;
every step after the first has a **Back** button, and a submitted form's message becomes its
confirmation with no controls left, so it cannot be submitted twice;
no public launcher message is needed. Previously posted `Submit a Form` buttons still work, but the
bot no longer posts new ones. Submissions still post review cards to configured private reviewer
channels. Identity comes from the verified-user database and the `Name`/`Email` fields in the
access roster; users never enter identity manually.

### Editing form questions and answers

Edit [`config/forms.json`](config/forms.json), then restart the bot. It contains:

- `form_names`: the top-level choices shown to agents.
- `when_i_work_names`: the two When I Work choices.
- `categories`: the Question, Concern, and Feedback category answers.
- `adjustment_types`: the Timesheet Adjustment type answers.
- `prompts`: the wording shown at each selection step.
- `message_fields`: each form's modal title, required paragraph question, and placeholder.

Change the displayed labels and answer lists, but **do not rename the JSON keys** such as
`question` or `timesheet_adjustment`: those are stable IDs used by SQLite, Sheets, and review
logic. Discord allows at most 25 answers in a select, and labels have length limits; the bot
validates the file at startup. Adding an entirely new field or form type still requires code and
storage changes. Run `.venv/bin/python -m unittest discover -s tests -v` before restarting.

Set `GOOGLE_FORMS_SHEET_ID` to a separate spreadsheet ID. If it is blank, forms use
`GOOGLE_SHEET_ID`. Share the forms spreadsheet with the service account as **Editor**. The bot
uses the read/write `https://www.googleapis.com/auth/spreadsheets` OAuth scope; per-file Google
sharing still allows the access-roster Sheet to remain Viewer-only.

The bot creates missing forms tabs when permitted. Existing tabs must have these exact headers:

- `WIW Timesheet Adjustments`: Submission ID, Submitted At ET, Discord User ID, Concierge Email (falls back
  to the personal email), Agent Name, Adjustment Type, Start Time ET, End Time ET, Adjustment Reason, Reviewed By,
  Reviewed At ET
- `WIW Emergency Releases`: Submission ID, Submitted At ET, Submitted At UTC, Discord User ID,
  Agent Email, Agent Name, Status, Shift Start ET, Shift Start UTC, Release Reason, Reviewed By,
  Reviewed At ET, Reviewed At UTC
- `Questions Concerns Feedback`: Submission ID, Submitted At ET, Submitted At UTC, Discord User ID,
  Agent Email, Agent Name, Type, Category, Message, Status, Reviewed By, Reviewed At ET,
  Reviewed At UTC
- `Disputes`: Timestamp (Unix epoch seconds of Submitted At UTC), Submitted By (Concierge Email, falling back to the personal email), Send ID
  (the Message ID), Dispute Reasoning, Submission ID, Submitted At ET, Discord User ID, Agent Email (the
  Concierge Email, falling back to the personal email), Agent Name
- `Working Location`: Submission ID, Submitted At ET, Submitted At UTC, Discord User ID,
  Agent Email, Agent Name, Status, Start Date, End Date, New Location, Reviewed By,
  Reviewed At ET, Reviewed At UTC

Approving a Working Location request DMs the agent that the operations team has reviewed it.

Configure private Discord review channels by numeric ID:

- `WIW_REVIEW_CHANNEL_ID`
- `QUESTION_REVIEW_CHANNEL_ID`
- `DISPUTE_REVIEW_CHANNEL_ID`
- `WORKING_LOCATION_REVIEW_CHANNEL_ID`

Concern and Feedback are retired and no longer need a channel. Form types may share a channel ID. The bot refuses to post agent data to
a channel visible to `@everyone`. Set `FORM_ERROR_CHANNEL_ID` to a private operations channel for
technical form errors; it defaults to `1550994656966344714`. Error alerts contain only an event
type and reference, not agent messages or credentials. An agent is told about delivery trouble
only if both the review-channel post and Sheets write fail. Existing launcher buttons and reviewer
buttons survive bot restarts.

Timesheet Adjustments and Emergency Shift Releases open one modal with typed fields in New York time: the shift date as `MM/DD/YYYY` (within `FORM_DATE_PAST_DAYS` and `FORM_DATE_FUTURE_DAYS`, default 30 each way), the start time as `hh:mm AM/PM`, and for timesheets the end time as `hh:mm AM/PM` on the same date. Any clock time is accepted. Local datetimes use `America/New_York` and are stored in both ET and UTC.

Disputes open one modal with a required Message ID and Dispute Reasoning. Working Location opens
one modal with required Start Date, End Date, and New Location. Both dates must be `MM/DD/YYYY`, real
dates, with the end date on or after the start date; they are stored in that format.

SQLite is the durable source of truth. A submission succeeds once it is stored locally. Sheets
sync retries every `FORM_SHEETS_RETRY_MINUTES` and searches column A for the Submission ID before
appending, so retries update the existing row rather than duplicating it.

## Agent reachouts

Operators release reachouts from a Google Sheet; the bot posts them in each agent's private,
read-only channel, collects acknowledgments and responses through button-launched forms, DMs the
assigned team lead, and nudges the lead when a required item is overdue. The feature is off until
`REACHOUT_SHEET_ID` is set, and starts in test mode. See [`guides/reachouts/`](guides/reachouts/):

- [Implementation overview](guides/reachouts/overview.md)
- [Google Sheets setup and data dictionary](guides/reachouts/sheets-setup.md)
- [Administrator deployment guide](guides/reachouts/admin-deployment.md)
- [Operator and team-lead guide](guides/reachouts/operator-lead-guide.md)
- [Acceptance-test checklist](guides/reachouts/acceptance-tests.md)

## Discord application setup

1. Create a Discord application and bot in the Discord Developer Portal.
2. Enable **Server Members Intent**.
3. Invite it to the target server.
4. Give it:
   - View Channels
   - Send Messages
   - Read Message History
   - Embed Links
   - Manage Roles
   - Manage Channels
   - Use Application Commands
5. The bot role must be ABOVE every role it manages.
6. Do not give Administrator unless needed temporarily for troubleshooting.

## Install

Python 3.11+ recommended.

Windows:

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt -c constraints.txt
copy .env.example .env
```

`constraints.txt` pins every package, direct and indirect, to a tested, advisory-free set, so a rebuilt environment matches the one that runs. To update it, install `requirements.txt` into a fresh virtual environment with the new floors, run the tests, check the result for advisories (OSV), and save `pip freeze` without pip, setuptools and wheel.

Fill `.env` and put the Google service-account JSON at `credentials.json`.

## Development tests

Use a separate development environment so the production virtual environment stays runtime-only:

```bash
python -m venv .venv-dev
.venv-dev/bin/pip install -r requirements-dev.txt -c constraints.txt
.venv-dev/bin/python -m pytest
```

## Email

Configure SMTP in `.env`. The SMTP account sends six-digit verification codes.

## Initial server creation

```bash
python main.py setup
```

This creates/reconciles roles, categories, channels, permissions, and the persistent verification button.

The setup is intended to be rerunnable. Existing matching categories/channels/roles are reused.

## Run bot

```bash
python main.py
```

## Access behavior

Google Sheets is the authorization source of truth.

1. Agent clicks **Verify Personal Email**.
2. Bot checks domain, roster presence, and Active status.
3. Bot sends a six-digit code to the personal email.
4. Agent enters the code.
5. Bot re-reads the Sheet.
6. Bot calculates desired managed roles.
7. Missing authorized roles are added.
8. Unauthorized managed roles are removed.
9. The bot periodically reconciles verified users.

If `Active` becomes FALSE or the agent disappears from the Sheet, managed access roles are removed on the next sync.

A sync pass never acts on a roster that looks damaged. It is skipped, logged as an error, and recorded as `SYNC_FAILED` when the roster has no `Email` values, or when the pass would remove roles from more members than the limit: a fifth of the verified members in the server, and never fewer than 10. For a planned change larger than that, set `SYNC_MAX_REMOVALS` in `.env` for the day and restart the bot, or use `/access_sync` per member, which is not limited.

## Security

Never commit:
- `.env`
- `credentials.json`
- `data/opsbot.db`

The bot owns only roles listed in `config/role_mapping.json`. Other Discord roles are not removed by synchronization.

## Admin commands

Members with `Ops Bot Admin` or Discord Administrator can use:

- `/access_status @member`
- `/access_sync @member`
- `/wiw_check [day] [send]` (when the nightly When I Work check is enabled).
- `/paycheck` (same condition): posts the payroll check for the last two whole weeks.
- `/reachout_status reachout_id`, `/reachout_poll`, `/reachout_sync`, `/reachout_retry_failed` (when reachouts are enabled).
  `/reachout_poll` is the only command that releases ticked rows and sends. `/reachout_sync` rewrites the Sheets tabs from the database and sends nothing. The bot never polls Sheets on its own.

Any verified agent can run `/workflow` privately.

## Notes

This is the initial access-management foundation. WIW workflows, surveys, structured team questions, QA disputes, and reporting can be added as separate modules later.
