# Decision log

Decisions about how Monica is run, recorded with the alternatives that were
weighed, so a later change can start from the reasoning rather than repeat it.
Design decisions inside the code (deterministic planning, eligibility vs
scoring, unit handling) are in the README's *Design decisions worth knowing*.

Newest first. Each entry says when to revisit it: a decision is only as good as
the facts it rested on, and those are listed so you can tell when they change.

---

## 2026-12-02 - /plan goes through the same path as the weekly job

**Decision.** The Telegram `/plan` command calls `Runner.plan(week)`, the same
method the Friday job uses, under one lock. A waiting plan is shown again, an
approved week is left alone, and only a week with no plan is planned, after a
health check.

**Why.** `/plan` called the planner directly. A second `/plan` replaced the
plan waiting for approval, the reminder's "send /plan to see it again" would
have done the same, and `/plan` at the same moment as the Friday job could plan
one week twice. Two entry points with different rules is how that happens; one
entry point cannot disagree with itself.

| Alternative | For | Against |
|---|---|---|
| Separate `/show` command, `/plan` always replans | Explicit; replanning stays one tap | Two commands to remember; a stray `/plan` still discards a waiting plan |
| `/plan` refuses when a plan is waiting | Simple | Unhelpful: the plan you wanted to see is right there |

**Revisit when** you want to deliberately throw away a waiting plan and start
again - today that is Reject, which replans without the rejected meal.

---

## 2026-12-01 - Host: a Google Compute Engine VM

**Decision.** Monica runs unattended on a Compute Engine `e2-micro` VM
(Debian 12, `us-west1-b`), under systemd, as an unprivileged `monica` user.

**What the host has to do.** Monica is not a batch job. It is one long-running
process that (1) holds a Telegram connection open to answer buttons and
commands, (2) runs a schedule, Friday 09:00 Pacific plus a daily check, and
(3) keeps the half-finished plan in `checkpoints.sqlite` for however many hours
the human takes to approve. So the host must be always on, keep a disk between
runs, and restart the process when it dies.

**Why a VM, and why this one.**

- It meets all three needs with no change to the code: systemd restarts the
  process, the disk keeps the checkpoints, and `deploy/monica.service` already
  describes it.
- The Google Cloud project already exists for the Calendar OAuth app, so there
  is no new account, bill or console.
- `e2-micro` is in Google's free tier in a few US regions (`us-west1` among
  them), with a standard persistent disk up to 30 GB. Monica is idle almost all
  the time, so the smallest machine is enough. Free-tier terms change; check
  them rather than trusting this line.
- `us-west1` (Oregon) is close to the household, though for a process that
  wakes a few times a day this barely matters.

**Costs of this choice.**

- **You maintain an OS.** Security updates are yours; `unattended-upgrades`
  installs them (step 6 of *Running unattended* in `scripts/README.md`).
- **One machine, one disk.** If the VM is deleted, pending approvals and
  pantry history in the checkpoints go with it. Notion holds the recipes,
  pantry and plans, so the loss is the in-flight week, not the data. A daily
  disk snapshot schedule (step 7) closes most of the gap.
- **1 GB of RAM** is enough for Monica but tight for installing heavy
  dependencies; if `pip` is killed while building, add a swap file.
- **Secrets live on the VM** (`.env`, `credentials.json`, `token.json`), owner-
  readable only. Anyone with SSH access to the project can read them.

| Alternative | For | Against |
|---|---|---|
| **Cloud Shell** (tried first) | Already open in the console; free | A temporary container: no systemd, stops about an hour after you stop using it, recycled regularly, and Google's terms do not allow running services on it |
| **Your Mac** | Zero setup; already has the secrets | Sleeps, travels, restarts for updates. A plan due Friday 09:00 needs a machine awake at Friday 09:00 |
| **Raspberry Pi or home server** | No cloud account; one-off cost; data stays home | Home power and network outages; SD cards wear out; another device to keep patched |
| **WSL on a Windows PC** | Uses a PC you already have | WSL stops when its last terminal closes, and not at all while Windows sleeps; systemd is off by default |
| **Cloud Run / Cloud Functions + Cloud Scheduler** | No OS to patch; scales to zero; pay per use | Telegram must switch from polling to webhooks; checkpoints need an external database because the disk does not persist; the long wait for approval fits badly with request-scoped compute. A real rewrite for a process that runs a few minutes a week |
| **GitHub Actions on a cron** | Free; already where the code is | Cannot answer Telegram buttons between runs; no persistent disk for checkpoints; scheduled runs are delayed or skipped under load |
| **Managed app host** (Fly.io, Railway, Render) | Restarts and deploys handled for you | A new account and bill; free tiers come and go; a persistent volume is usually extra |
| **Docker on any of the above** | Same image everywhere | Adds a layer without solving a problem Monica has: there is one deployment |

**Revisit when** the free tier stops covering it, the VM needs more than
occasional care, or Monica grows a second household - at which point the
Cloud Run shape, with checkpoints in a managed database, starts to pay for
itself.

---

## 2026-12-01 - Process supervision: systemd, with "needs a human" not restarted

**Decision.** `deploy/monica.service` runs `scripts/run_monica.py` with
`Restart=on-failure` and `RestartPreventExitStatus=2`. The runner exits 2 when
a person has to fix something (a missing service, a dead Google token).

**Why.** A crash should come back by itself; a configuration problem should
not, because every restart re-sends the same Telegram alert, once a minute,
until someone fixes it. Exit 2 means "I have told the human; wait for them".

| Alternative | For | Against |
|---|---|---|
| `tmux` and a shell loop | Works anywhere, including without systemd | Gone after a reboot; nothing starts it again |
| `cron @reboot` | Simple | No restart on crash; no logs in `journalctl` |
| Docker `--restart unless-stopped` | Equivalent where Docker is the supervisor | Restarts on every exit code, including "needs a human" |

---

## 2026-12-01 - Schedule inside the bot process, not cron

**Decision.** The Friday plan and the daily health check are jobs in the
Telegram bot's own scheduler (python-telegram-bot's JobQueue), in the
household's timezone, configured by day *name*.

**Why.** The bot and the jobs share state: the approval message a job sends is
answered by the bot, and `/plan` and the Friday job share one lock. One process
owns all of it. Day names because the scheduler counts Sunday as 0 and Python
counts Monday as 0; a number in config would plan on the wrong morning with no
error.

**Cost.** If the process is down at 09:00 Friday, the job does not run. On
start-up between the plan day and Saturday with no plan for next week, the
runner plans at once, so a restart costs minutes rather than a week.

| Alternative | For | Against |
|---|---|---|
| cron or systemd timers calling a script | Survives the bot being down; standard | A second process that must coordinate with the bot over the same checkpoints; no shared lock |

---

## 2026-12-01 - Unattended runs fail loudly instead of degrading

**Decision.** In the background, `wire.build(require_live=True,
interactive=False)` refuses to run on stand-in data and never opens a browser.
A health check (one real request per service, each failure with its fix) runs
before every weekly plan and every morning. Every failure ends in a Telegram
message.

**Why.** By hand, falling back to the seed recipes and an empty calendar is
convenient. Unattended, it produces a plausible-looking plan from the wrong
data, which is worse than no plan because nobody notices. A browser sign-in on
a server waits forever for nobody.

| Alternative | For | Against |
|---|---|---|
| Degrade and say so in the plan message | A plan still arrives | The note is easy to miss, and approving it orders the wrong groceries |
| Log only | Simple | Nobody reads a server's logs until something has already gone wrong |

---

## 2026-12-01 - Python environment on the server: uv

**Decision.** The server's environment is built with `uv venv --python 3.13`
and `uv pip install -e ".[dev]"`, producing the same `.venv` the service file
expects.

**Why.** uv brings its own Python, so the server runs the same version as
development whatever Debian ships, and installs are fast. Nothing else changes.

**Cost.** There is no lockfile, so a reinstall can pick up newer dependency
versions than were tested. `uv sync` would create one; adopt it in the repo
rather than generating it on the server.

---

## 2026-11-30 - Google sign-in: a published, unverified OAuth app

**Decision.** The OAuth app is published ("In production"), unverified, with a
privacy policy in the repo (`PRIVACY.md`) and no logo. The token file is saved
owner-only.

**Why.** An app left in *Testing* issues refresh tokens that expire after 7
days: fine by hand, fatal unattended. Publishing removes the expiry. Google
required a homepage and privacy policy before it would publish. Verification is
not needed for an app only its developer signs in to; the cost is a warning
screen at each sign-in, which now happens rarely. A logo would have triggered
brand verification for no benefit.

| Alternative | For | Against |
|---|---|---|
| Stay in Testing | No paperwork | Sign in again every week, on a machine with a browser, then copy the token to the server |
| Complete Google verification | No warning screen | Needs a verified domain and review, for an audience of one |
| Service account, with calendars shared to it | No sign-in or token expiry at all | Only works for calendars you can share; a calendar subscribed by URL (TripIt) cannot be, and trips are what the calendar rules depend on |
| Google's MCP servers | Google maintains the integration | Planned before 2027-02-01 (see `TODO.md`); not needed to run unattended now |

---

## 2026-11-30 - Telegram as the only human channel

**Decision.** Approvals, alerts and reminders all go to one allowlisted
Telegram chat.

**Why.** The bot already existed for adding recipes; inline buttons make
approve and reject one tap; it is free, works on phone and desktop, and a bot
needs no server-side account beyond a token. The allowlist refuses every other
chat, silently.

| Alternative | For | Against |
|---|---|---|
| Email | Universal | No buttons; approvals would need links to a web endpoint Monica does not have |
| Slack | Rich buttons | A workspace for one household |
| SMS (Twilio) | Reaches any phone | Costs per message; no buttons; another account |
| Notion only | Data is already there | No push notification you would reliably see before Sunday's order |

---

## 2026-11-30 - The pantry is updated on approval, and errs toward buying

**Decision.** Pantry changes are written only when a plan is approved: staples
are marked bought on their order date, and stock the list relied on is drawn
down once per week. Stock no human has confirmed within `pantry_verify_days` is
still counted but its line stays on the list, flagged.

**Why.** Approval is the only moment Monica knows a plan is real. The pantry is
a belief, not a record; an extra item costs little, a missing one costs a
dinner, so doubt stays visible on the list rather than vanishing.

**Cost.** Approval is taken to mean the order was placed. If you approve and
then do not shop, the pantry is wrong until corrected in Notion.

| Alternative | For | Against |
|---|---|---|
| Update when the list is generated | Simpler | Replans and rejections would draw down stock that was never used |
| Never subtract unconfirmed stock | Safest | Re-buys pantry staples every week |
