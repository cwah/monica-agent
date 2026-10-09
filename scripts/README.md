# Running Monica

Every command assumes the repo root as the working directory and the project
venv. Scripts read `.env` through `monica.config.settings`.

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

## What each script needs

| Script | Reads | Writes | Needs |
|---|---|---|---|
| `demo.py` | seed YAML | nothing | — |
| `evaluate.py` | seed YAML or Notion | nothing | `--notion` needs the Notion keys |
| `bootstrap_notion.py` | — | creates 4 databases | Notion token + a shared page |
| `push_seed.py` | seed YAML | Recipes + Pantry rows | Notion token + db ids |
| `add_recipe.py` | a PDF or URL | Recipes row, with `--save` | Anthropic key; Notion to save |
| `review_feedback.py` | Notion comments | replies, with `--ack` | Notion token + comment permissions |
| `log_cook.py` | Recipes + Meal Plans | Times Cooked, Cooked Ids, a comment | Notion token + plans db |
| `sync_nyt.py` | NYT private notes | merges notes into Recipes | `MONICA_NYT_COOKIE` + Notion |
| `import_pdfs.py` | a folder of PDFs | new Recipes rows + covers | Anthropic key + Notion |
| `backfill_covers.py` | source pages | page covers, Source URL | Notion (NYT cookie helps) |
| `check_calendar.py` | Google Calendar | nothing | `credentials.json` |

`.env` keys:

| Key | Needed for |
|---|---|
| `MONICA_NOTION_TOKEN` | anything touching Notion |
| `MONICA_NOTION_RECIPES_DB` / `_PANTRY_DB` / `_PLANS_DB` / `_GROCERY_DB` | printed by `bootstrap_notion.py` |
| `MONICA_ANTHROPIC_API_KEY` | parsing recipes from PDFs and URLs |
| `MONICA_NYT_COOKIE` | syncing your NYT Cooking notes |
| `MONICA_CHECKPOINT_DB` | optional; defaults to `checkpoints.sqlite` |

Put secrets in without them passing through a shell argument, where they land in
history and transcripts:

```bash
read -s -p "value: " V && echo "MONICA_ANTHROPIC_API_KEY=$V" >> .env && unset V
```

---

## See it work, with no setup

```bash
.venv/bin/python demo.py                 # plans the week of 2026-09-27
.venv/bin/python demo.py 2026-11-01      # any Sunday
```

Runs the whole graph against the seed with no network. Prints every node's
trace, the plan, guardrail findings and the grocery list split across both
order windows. The fastest way to see what the system does.

---

## First-time Notion setup

**1.** Create an internal integration at <https://www.notion.so/my-integrations>.
Enable **Read content**, **Update content**, **Insert content**, **Read
comments** and **Insert comments**. Put the secret in `.env` as
`MONICA_NOTION_TOKEN`.

**2.** Open the Notion page the databases should live under, then `···` →
**Connections** → add the integration. Copy the page id from the URL: the
32-character string after the last `/`, before any `?`.

> Skipping this is the most common failure. The API returns *"Could not find
> page"* for a page that plainly exists, because the integration cannot see it.

**3.** Create the databases and load the seed:

```bash
.venv/bin/python scripts/bootstrap_notion.py <parent_page_id>
# paste the four printed ids into .env, then:
.venv/bin/python scripts/push_seed.py --dry-run
.venv/bin/python scripts/push_seed.py
```

Both are safe to re-run. `bootstrap_notion.py` skips databases that exist and
adds any missing properties, so re-run it after pulling changes that alter the
schema. `push_seed.py` matches recipes on `Slug`, so it updates rather than
duplicates, and leaves your Household Modifications callouts untouched.

> `push_seed.py` writes immediately when run with no arguments. Use
> `--dry-run` first if you want to see what it would do.

---

## Setting up Google Calendar

The calendar answers two questions: whether a week is worth planning at all, and
which evenings are actually free.

**1. Create OAuth credentials.** At <https://console.cloud.google.com>, make (or
pick) a project, enable the **Google Calendar API**, then Credentials → Create
credentials → **OAuth client ID** → **Desktop app**. Download the JSON and save
it as `credentials.json` in the repo root. It is gitignored.

**2. Authorise.** The first run opens a browser and writes `token.json`:

```bash
.venv/bin/python scripts/check_calendar.py --list
```

That prints every calendar the account can see, marking the ones Monica reads.

**3. Check the names.** `seed/household.yaml` lists them under `store.calendars`,
with `store.trip_calendars` naming the ones that mean *away from home*:

```yaml
calendars: [Kids, Family Shared Events, Trips]
trip_calendars: [Trips]
```

Names must match Google exactly. A name that matches nothing raises rather than
quietly contributing no events — a calendar silently missing is indistinguishable
from a calendar with nothing in it.

```bash
.venv/bin/python scripts/check_calendar.py              # the next planning week
.venv/bin/python scripts/check_calendar.py 2026-11-08   # a specific Sunday
```

### What the rules do

**A week is skipped entirely** when a trip covers the shopping weekend — the
Saturday before and the Sunday the week starts on — or when three or more days
that week are spent away. Either way the food would outlast the people.

**An evening is dropped** when something is booked between 5pm and 8pm. Those
nights are not cooked for, and leftovers are not counted against them either: a
Monday cook does not cover Tuesday if Tuesday is spoken for. Fewer free evenings
means fewer cooks — four free evenings carry two double batches, not three.

**Short events do not count.** An event must consume at least
`dinner_block_minutes` (default 60) of the 5-8pm window. A 30-minute daycare
pickup at 5pm clips the edge of it every weekday; counting that left two free
evenings in an ordinary week. `ignore_event_patterns` additionally exempts
routine titles however long they run.

**Flight segments are grouped into trips.** TripIt syncs an outbound and a
return, not the trip between them — read literally that is two one-day trips
with the household mysteriously home in the middle. Travel-calendar events
closer together than `trip_merge_gap_days` become one window. Events are read
three weeks either side of the planning week for the same reason: a return leg
outside the week makes the trip invisible.

**Travel without flights has to be marked.** The Trips calendar only contains
what TripIt has bookings for — in practice, flight segments. Camping, road trips
and driving to family never appear there, so the household is away and Monica has
no idea. Add an **all-day** event on any calendar it reads with one of
`trip_event_patterns` in the title ("Camping - Bodega Bay"). Matching is
restricted to all-day events so "book campsite" at 2pm stays an errand, and the
patterns are opt-in — empty means only the travel calendar counts.

**Trips are identified by their calendar, not their titles.** TripIt has no
usable API, so trips arrive as ordinary all-day events on a synced calendar;
"Flight to Tokyo" on the family calendar is an event, not travel. All-day events
on other calendars do not block dinner, since a birthday or a deadline does not
stop you cooking.

## Weekly use

### Measure plan quality

```bash
.venv/bin/python scripts/evaluate.py 8            # 8 weeks, from the seed
.venv/bin/python scripts/evaluate.py 12 --notion  # against the live library
```

Reports how much the library actually rotates, protein and cuisine variety, why
recipes are being excluded, and how often the grocery maths had to give up and
flag a line for review. No pass/fail — it is a measurement, and the useful
output is usually the exclusion reasons.

`--notion` is slow (roughly 45 API calls per week planned) because every
recipe's blocks are fetched to read ingredients and modifications.

### Sync notes from NYT Cooking

```bash
.venv/bin/python scripts/sync_nyt.py --dry-run
.venv/bin/python scripts/sync_nyt.py
```

Fetches your private notes from NYT's own JSON endpoint and merges them in.
Nothing is ever deleted: notes are deduplicated on text, notes written in Notion
survive, and a recipe that fails to fetch is reported and skipped rather than
treated as having no notes.

Needs `MONICA_NYT_COOKIE` — your own `NYT-S` session cookie (DevTools →
Application → Cookies). It expires every few weeks; a 401 tells you to re-paste
it. Add it without it passing through shell history:

```bash
read -s -p "NYT-S: " V && echo "MONICA_NYT_COOKIE=$V" >> .env && unset V
```

The sync is a no-op once everything is in step — "15 recipes unchanged" is the
healthy result. If it reports notes as new every run, the same note is worded
differently on each side; the comparison folds whitespace, fractions (`½` vs
`1/2`) and punctuation, but not genuine rewording. Notes are never deleted, so
a reworded note leaves the old one behind for you to prune in Notion.

**Your star rating and the COOKED badge are not synced.** They are rendered by
the NYT app but exposed by no endpoint — the candidates either 404 or return
only the aggregate public rating. `log_cook.py` maintains those instead, which
is better: a count Monica keeps is real, where NYT's badge is a one-way boolean.

### Confirm what you actually cooked

```bash
.venv/bin/python scripts/log_cook.py --list
.venv/bin/python scripts/log_cook.py japchae --rating 4 --note "Too salty, halve the soy."
```

Planned and cooked are different facts. The planner reads *plans* to avoid
proposing the same week twice, which is right for rotation — but only you can
say a meal happened. Until this is run, `Times Cooked` is whatever NYT Cooking
reported once and never changes.

`--note` leaves a Notion comment, so it lands in the same review queue as any
other feedback.

### Act on your comments

Comment on a recipe or plan page in Notion — what was wrong, what should change.

```bash
.venv/bin/python scripts/review_feedback.py                    # recipes + plans
.venv/bin/python scripts/review_feedback.py --all              # + pantry, grocery
.venv/bin/python scripts/review_feedback.py --ack "Picked up."
```

A thread counts as handled once Monica has replied in it, so the state is
visible in Notion rather than hidden in a local file. Run `--ack` *after* acting
on the feedback, not before.

`--all` is noticeably slower: Notion has no comment search, so this is one
request per row.

---

## Importing a folder of PDFs

```bash
.venv/bin/python scripts/import_pdfs.py recipes/ --dry-run
.venv/bin/python scripts/import_pdfs.py recipes/ [--limit 5] [--force]
```

For each PDF: pulls the original article URL out of the printed header or footer
(rejoining URLs the print broke across line wraps), parses the recipe from the
text layer, infers protein and cuisine, uploads the dish photo as the page
cover, and upserts.

A PDF in your folder is a recipe you chose, so imports are marked **user
vetted** — the rating floor exists to filter recipes the agent proposes, not
ones you picked. Without this the imports are eligible for nothing.

One LLM call per PDF, so dry-run first.

```bash
.venv/bin/python scripts/backfill_covers.py --dry-run
.venv/bin/python scripts/backfill_covers.py
```

Repairs source URLs from the PDFs and gives any cover-less recipe the social
preview image from its source page. Sites that refuse automated requests are
skipped and reported.

## Adding recipes

```bash
# dry run first - always
.venv/bin/python scripts/add_recipe.py recipe.pdf
.venv/bin/python scripts/add_recipe.py recipe.pdf --url https://original/page --save
.venv/bin/python scripts/add_recipe.py https://minimalistbaker.com/some-recipe/ --save
```

Prints what it parsed so you can check quantities before anything is written.
Without `--save` nothing is stored.

**Use the PDF route for sites that cannot or should not be fetched.** The Woks
of Life, RecipeTin Eats and NYT Cooking disallow `anthropic-ai` and `Claude-Web`
in robots.txt; Serious Eats, Budget Bytes and Cookie and Kate return Cloudflare
403s to any non-browser request. Monica works around neither. Print the page to
PDF from your own browser and pass the file — a printed page keeps its text
layer, so quantities arrive as exact characters rather than an OCR guess. Pass
`--url` to record where it came from.

Scanned or photographed PDFs work through the vision path and are flagged
`NEEDS REVIEW`, because misreading `1/2 tsp` is the failure that quietly ruins a
shopping list.

**A new recipe is not immediately usable.** It arrives with no cuisine, seasons
or proteins, and `reheat_quality=acceptable`, so the planner will not put it on a
leftover night. Set those fields in Notion. That is deliberate: an unproven dish
should not anchor two nights of dinner.

---

## Tests

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q        # 64 tests, ~3s, no network
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_quantity.py
```

Nothing in the suite touches Notion or the Anthropic API. Any new test calling
`monica.wire.build()` inherits your real `.env` unless it opts out — see the
`offline` fixture in `tests/test_wire.py`.

---

## When something breaks

| Symptom | Cause |
|---|---|
| `Could not find page <id>` | The page is not shared with the integration. `···` → Connections. |
| `Insufficient permissions for this endpoint` | Comment capabilities are off. Enable Read + Insert comments on the integration. |
| `object has no attribute 'query'` on `databases` | Notion's 2025 API moved querying to data sources. Pull latest; `repository.py` resolves this. |
| Bootstrap reports fewer properties than expected | `databases.create` silently ignores `properties`; the script applies them via `data_sources.update` and reads back the count. Re-run it. |
| `HTTP 403` fetching a recipe URL | Cloudflare or an AI opt-out. Print to PDF instead. |
| `MONICA_ANTHROPIC_API_KEY is not set` | Needed to structure extracted recipe text. |
| `NYT rejected the cookie (401)` | The NYT-S cookie expired. Copy a fresh one. |
| `no calendar named [...]` | A name in `store.calendars` does not match Google. Run `check_calendar.py --list`. |
| A week plans nothing | A trip covers the shopping weekend, or 3+ days that week are travel. `check_calendar.py` shows which. |
| A long recipe never gets scheduled | Over `weeknight_effort_limit` it only fits a weekend, and there is one weekend cook day a week. Record a real hands-on time if the elapsed figure overstates the work. |
| A recipe shows `active` of 5 minutes | Recipe sites publish prep time, not hands-on time. Monica leaves `active_minutes` empty and schedules on elapsed time; set it by hand only where you know the real figure. |
| Planner picks the same recipes every week | The eligible pool is too small. Run `evaluate.py` and read the exclusion reasons — usually seasonality or reheat quality. |
| Duplicate rows in Notion after replanning | Should not happen; writes are idempotent per week. If it does, `Week Start` is probably missing from the Grocery List schema — re-run `bootstrap_notion.py`. |
