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
| `backfill_covers.py` | source pages, recipes/*.pdf | page covers, Source URL | Notion (NYT cookie helps) |
| `check_calendar.py` | Google Calendar | nothing | `credentials.json` |
| `check_health.py` | every service, one round trip each | nothing (`--notify`: one Telegram message) | whatever is configured |
| `run_monica.py` | everything | plans, grocery rows, pantry, Telegram | **all of it** - refuses to start on stand-ins |

`.env` keys:

| Key | Needed for |
|---|---|
| `MONICA_NOTION_TOKEN` | anything touching Notion |
| `MONICA_NOTION_RECIPES_DB` / `_PANTRY_DB` / `_PLANS_DB` / `_GROCERY_DB` | printed by `bootstrap_notion.py` |
| `MONICA_ANTHROPIC_API_KEY` | parsing recipes from PDFs, photos and pages without recipe markup - in the bot and `import_pdfs.py` |
| `MONICA_NYT_COOKIE` | syncing your NYT Cooking notes |
| `MONICA_CHECKPOINT_DB` | optional; defaults to `checkpoints.sqlite` |
| `MONICA_TELEGRAM_BOT_TOKEN` | approvals and alerts - from @BotFather |
| `MONICA_TELEGRAM_ALLOWED_CHAT_IDS` | a JSON list, `[123456789]`; a bare number is refused |
| `MONICA_PLAN_DAY` / `_PLAN_TIME` | weekly plan; default `friday` / `09:00`. A day **name** - see below |
| `MONICA_CHECK_TIME` | daily health check and approval reminder; default `08:00` |
| `MONICA_COOK_CHECK_TIME` | on cook nights, "did you make it?" and a note; default `20:30`, blank turns it off |
| `MONICA_DISH_PHOTO_TIME` | on cook nights, a reminder to photograph a dish with no gallery photo; default `17:30`, blank turns it off |
| `MONICA_TIMEZONE` | default `America/Los_Angeles`; set it, servers are often UTC |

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

**A main that is all protein gets a vegetable side.** Pork chops, an oven
pork tenderloin or chimichurri chicken have nothing green in them; the library's
vegetable dishes (a tomato and egg stir-fry, tofu and broccoli, the salads) can
never be a dinner on their own. When the planner picks such a main it adds a
side, shown under the main on the plan (`🥬 + Chinese Tomato Egg Stir-fry`),
bought at the same scale, and checked against every dietary rule. The side is
chosen by:

- **Cuisine.** Same cuisine first. Clashing cuisines (Chinese with Mexican) are
  never paired; "other" pairs with anything, since it means unknown.
- **Time.** Main and side together must fit the evening's effort limit (45 min on
  a weeknight). If nothing fits, the main goes alone. A side is a preference,
  never a reason to drop a main.
- **Rotation.** A side cooked recently scores lower, like a main, and each side
  is used once a week.

Both judgements come from ingredient names, not the parser's grocery categories,
which file green beans under pantry. To make a recipe a side explicitly, tag it
`side_dish` in Notion; to stop a main getting one, tag it `complete_meal` or
give it a vegetable in **Serve With**. To drop a side from a plan, use **Swap a
meal**: sides are listed with the mains, and dropping one replans with another
side or none. `evaluate.py` reports how many mains needed one and which sides
were used.

## Weekly use

### Measure plan quality

```bash
.venv/bin/python scripts/evaluate.py 8            # 8 weeks, from the seed
.venv/bin/python scripts/evaluate.py 12 --notion  # against the live library
```

Reports how much the library actually rotates, protein and cuisine variety
(including the longest run of weeks with the same protein), why recipes are
being excluded, how many things each week's recipes put on the list and how
many of those more than one dish uses, and how often the grocery maths had to
give up and flag a line for review. No pass/fail — it is a measurement, and the useful
output is usually the exclusion reasons.

`--notion` is slow (roughly 45 API calls per week planned) because every
recipe's blocks are fetched to read ingredients and modifications.

### Sync notes from NYT Cooking

```bash
.venv/bin/python scripts/sync_nyt.py --dry-run
.venv/bin/python scripts/sync_nyt.py
```

Or send `/nyt` to the bot: it runs the same sync (`monica/ingestion/nyt_sync.py`)
on the server, for real rather than as a dry run, and replies with what changed.
An expired cookie is reported in the chat.

**Recipes on rotation but not in Monica.** With `MONICA_NYT_COLLECTION_ID` set to
a Recipe Box folder (the number in the folder's URL; "On Rotation" is
`137329882`), both also list every recipe in that folder that is not in Notion
yet. In Telegram each comes with an **Import** button: tapping it reads that one
recipe from your NYT account (the same API and cookie as the notes, never the
page), shows it with your NYT notes already attached, and saves it - with its
photo as the Notion page cover - only when you
tap Save. Pasting an NYT recipe link into the bot does the same.

**Import all** at the top of the list imports every missing recipe after one
confirmation, with no per-recipe review: about 2-3 minutes for 34. What is
missing is worked out when you confirm, so nothing is imported twice. A recipe
NYT will not return, or that comes back without ingredients or steps, is
skipped and named, and stays in the list for a one-by-one import. The closing
summary lists recipes with no protein or cuisine "other" to fix in Notion. The
list
shrinks as you import; to stop a recipe appearing, take it out of the folder.

Check what lands as cuisine "other" after importing: NYT rarely tags cuisine and
the name-based guess misses many dishes, and "other" loses the household's
cuisine preference in scoring. Set it in Notion. A recipe with no recognisable
protein (a side salad) is flagged at import; it cannot be planned until one is
set. A folder that cannot be read completely is
reported as such, never as "nothing missing". Leave the setting empty to skip
the check.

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

**Telegram does this for you on cook nights.** At `MONICA_COOK_CHECK_TIME`
(20:30 by default), for each meal cooked tonight in the week's *approved* plan,
the bot asks "Did you make …?". **Made it** adds one to Times Cooked and marks
the recipe on the week's plan page, exactly as `log_cook.py` does; tapping it
twice counts once. Then it asks for notes: the next message you send (within
12 hours) is saved to that recipe, or tap **No notes**. Leftover and flex
nights are not asked about, and neither is an unapproved plan. If the plan
can't be read, you get a message saying so.

**Photos of the cooked dish go in the gallery.** At `MONICA_DISH_PHOTO_TIME`
(17:30 by default) on a cook night, if tonight's recipe has no cover photo in
Notion, the bot asks you to snap one before you eat. The next photo you send
(within 6 hours) becomes that recipe's cover - it is not read as a recipe. The
after-dinner check asks again if there is still none. After saving any import
the bot offers **Add a photo of the dish** (or **Use my own photo of the
dish** when the site supplied one), and **`/photo <part of a title>`** sets one
for any recipe. A photo meant as a recipe import that lands as a dish photo by
mistake: send it again. Recipes read from a photo of a cookbook page keep that
page under **Original recipe** in the page body - never as the cover - and a
Replace from a new photo swaps it.

**`/note <part of a title>: <note>`** adds a note to any recipe, e.g.
`/note pepper beef: half the sugar`. The words can come in any order; one
match asks you to confirm with **Save**, several give a button each, and with
no `: note` part it asks you to send the note next.

Notes from Telegram are **household modifications** - the 📝 callout on the
recipe page, the same place `/nyt` puts your NYT notes - not comments like
`--note`. They are merged and deduplicated like any other note, and go to
Notion only, never back to NYT. The write touches only the callout, so it cannot undo the
Times Cooked count logged a moment earlier.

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

## Adding a recipe from Telegram

Send the bot any of these. Each becomes a preview (title, servings, time,
ingredients, warnings) with **Save** and **Discard**; nothing is written to
Notion until you tap Save.

| Send | How it is read | Needs |
|---|---|---|
| An NYT Cooking link | Your account's API, as `/nyt` does: exact lines, the cover photo, your notes | `MONICA_NYT_COOKIE` |
| Any other recipe link | The page's recipe markup; the LLM only if there is none | the LLM for pages without markup |
| A PDF | The same as `import_pdfs.py`: the source URL from the printed header, the text layer, and a cover. The cover is the page's own preview image (`og:image`, or the full-size recipe-card photo when the PDF only carries a `/wprm_print/` link), read once from the site **only if its robots.txt allows Monica and Anthropic's agents** - The Woks of Life does not, so its PDFs keep the photo embedded in the PDF. The caption, if any, is a title hint | the LLM |
| A photo | The LLM reads the image; the caption is a title hint. Flagged for review - quantities read off an image are the likeliest to be wrong. On Save (or Replace) the photo itself goes on the recipe's Notion page under **Original recipe**: Notion keeps ingredients but not the method, and a cookbook page has no link to go back to. It is not made the cover | the LLM |

**For sites that refuse automated fetching** (The Woks of Life, RecipeTin Eats,
anything behind Cloudflare), print the recipe to PDF in your browser and send
the PDF. A failed link says so. Telegram lets the bot fetch files up to 20 MB;
a larger PDF is refused before downloading.

**A recipe already in the library is offered as Replace, not Save.** Send the
link, PDF or photo again (same title, so the same id) and the preview opens
with *…is already in your library* and a **Replace** button. Replace re-reads
only what the source owns: the ingredient list, servings, total time, source
link, author and star rating, each only where the new copy has one (a PDF of a
linked recipe keeps its link and stars). Your title, cuisine, proteins, tags,
hands-on time, rating, Times Cooked, notes and cover stay. Use it when an
import came out wrong - ingredients run together, quantities missing. A plain
Save would rewrite every property from the parsed copy, which is why it is
never offered for a recipe already there. Use `/note` to add to one instead.

**One that only looks like a saved recipe is asked about.** If the library has
a recipe with the same source link (any title; for NYT, the same recipe number)
or a very similar name ("Chicken & Broccoli" next to "Chicken and Broccoli",
"Easy Dan Dan Noodles" next to "Dan Dan Noodles"), the preview opens with
*Already in your library?* naming the match, and the button reads **Save
anyway**. Discard if it is the same dish. If it is a fresh copy of that dish -
a re-import whose title came out differently, common with photos - tap
**Replace <its title>** instead: it updates that recipe exactly as Replace
does above, and no second copy is made. Different dishes that share an
ingredient ("Pesto Salmon" and "Pesto-Roasted Salmon With Tomatoes and White
Beans") are not flagged. The thresholds live in `ingestion/duplicates.py`,
tuned on this library's titles, which `tests/test_duplicates.py` keeps. Import
all from `/nyt` does not ask; that list comes from your own On Rotation folder.

If Save fails (Notion times out), the recipe stays staged and the Save button
comes back; tap it again. Parsing runs in the background, so the bot keeps
answering while a page or the LLM takes its time.

## Changing the plan before you approve

While a plan waits for approval you can change it by message, as often as you
like. Each change goes back through the planner or the grocery maths and comes
back as a fresh approval message, headed by what changed. Nothing is decided
until you tap Approve. A swap or an edit never uses up the three replans that
*Reject & replan* is limited to.

**Swap one meal.** The rest of the week stays exactly as it was.

| You send | What happens |
|---|---|
| **Swap a meal** button, or `swap` | One button per cook, by day and title, plus **Monica picks** |
| `swap tuesday` (or tap Tue) | Tuesday's cook is replaced; Monica picks the replacement |
| `swap the tostadas` | The meal is found by title words instead of the day |
| `swap tuesday for japchae` | You pick the replacement, by title words |
| **Monica picks** | Monica swaps the cook that fits the week worst, and says why |

A leftover night swaps the cook that made it. A replacement you name must be
plannable this week - it has passed the dietary rules and fits the calendar -
or Monica says so and changes nothing. The meal you swap out is not offered
again for that week.

Monica picks a replacement the same way she plans: it should share
ingredients with the rest of the week (a second use for the cilantro), add
few new things to buy, and avoid a protein the last three weeks leaned on.

There is no Swap button in a week with nothing to cook.

**Edit the grocery list.** Say what to change in plain words:

```
add 2 lemons
add a bag of limes to the second order
remove the cilantro
make the chicken thighs 3 lb
we already have rice
```

Monica reads the message back as a list of changes - **Apply** or **Cancel** -
and applies nothing until you tap Apply. Added items go on the first order
unless you name another. "We have it" takes the line off **on the assumption it
is in the pantry**; the pantry itself is not changed, and the assumption is
repeated at the top of the approval message. If a name matches two lines
("chicken" when there are thighs and breasts), or the message is unclear,
Monica asks; just answer, and the answer is read with your first message.

Your edits are kept apart from the calculated list and applied again whenever
the list is recalculated, so swapping a meal does not undo them. An edit that
no longer matches anything - you removed the shallots, then swapped out the
dish that needed them - is listed as not applied rather than dropped.

Editing by message needs `MONICA_ANTHROPIC_API_KEY`; swapping does not.
Lists can only be edited while the plan is waiting: after approval, edit the
grocery rows in Notion.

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
.venv/bin/python scripts/backfill_covers.py --pdf --dry-run
```

Repairs source URLs from the PDFs and gives any cover-less recipe the social
preview image from its source page, or, where the page gives nothing or may
not be fetched, the photo embedded in its PDF in `recipes/`. `--pdf` instead
swaps PDF-photo covers (uploaded files, never a `dish.*` photo from `/photo`)
for the source page's image. Sites that refuse automated requests, or ask
Anthropic's agents not to fetch them in robots.txt, are skipped and reported.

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

## Running unattended

`run_monica.py` is one long-running process for an always-on machine: the
Telegram bot, a weekly job that plans next week and sends it for approval, and
a daily job that checks every credential and reminds you about an unapproved
plan. You should hear from it only when there is something to approve or
something to fix.

| When | What you get |
|---|---|
| Start | "Monica is running", and the week's status. Inside the planning window (plan day through Saturday) with no plan yet, it plans at once - a reboot does not cost a week |
| Plan day | The plan, led by *Before you approve* (anything Monica is unsure of) and *Check on the list* (flagged lines, each with its reason), then Approve / Reject |
| Daily | Nothing, unless something broke - then one message naming the fix, and one more when it recovers. Not a message every morning |
| Saturday | One reminder if next week is still unapproved; the first order is Sunday |
| Approval | The pantry is updated. If a write fails you are told which, so you can fix it by hand |
| Cook nights, 20:30 | "Did you make …?" - see *Confirm what you actually cooked* |

It never plans over a week that is already waiting or approved, so restarts
and a manual `/plan` cannot produce competing plans.

**Commands.** Send `/help` for the list, or type `/` for Telegram's menu.

| Command | What it does |
|---|---|
| `/plan` | Plan next week, or show the plan waiting for approval |
| `/swap`, `/swap tuesday`, `/swap tuesday for <title words>` | Swap one meal of the plan waiting for approval - see *Changing the plan before you approve* |
| `/note <title words>: <note>` | Add a note to a recipe - see *Confirm what you actually cooked* |
| `/nyt` | Pull in NYT Cooking notes and list recipes not yet imported |
| `/status` | Whether a planning run is in progress |
| `/help` | List the commands |
| `/start` | Introduction and command list |

No command is needed to import a recipe: send a link, a photo or a PDF - see
*Adding a recipe from Telegram*. After dinner on cook nights Monica asks
whether you made it and takes your reply as a note. While a plan waits for
approval, a plain message changes it - see below.

Monica registers the menu on every start, for the allowed chats only, so a
stranger who finds the bot sees no commands. The handlers, `/help` and the menu
all come from `COMMANDS` in `telegram/bot.py`; add a new command there and it
appears in all three - then add it to the table above, which is the one copy
maintained by hand. If the menu doesn't show up, restart Telegram: clients
cache it.

**1. Make the bot.** In Telegram, message **@BotFather**, send `/newbot`, and
follow the prompts; it replies with a token. Then send your new bot any
message, and find your chat id:

```bash
read -s -p "bot token: " T && curl -s "https://api.telegram.org/bot$T/getUpdates" | python3 -m json.tool | grep -A2 '"chat"'; unset T
```

Put both in `.env` without them passing through a shell argument:

```bash
read -s -p "bot token: " V && echo "MONICA_TELEGRAM_BOT_TOKEN=$V" >> .env && unset V
echo 'MONICA_TELEGRAM_ALLOWED_CHAT_IDS=[123456789]' >> .env     # your id, in brackets
```

The allowlist is the only thing between a stranger and a bot that writes to
your Notion, so it refuses everyone when empty.

**2. Stop the Google token expiring.** An OAuth app in *Testing* mode issues
refresh tokens that die after 7 days - fine by hand, fatal unattended. In the
Cloud console: **APIs & Services -> OAuth consent screen -> Publish app**. A
personal app with the read-only calendar scope needs no Google review; you will
see an "unverified app" warning once when signing in (Advanced -> Go to ...).
Publishing does not extend a token issued while the app was in Testing, so sign
in once more afterwards: delete `token.json` and run `check_calendar.py --list`.

**3. Copy Monica to the machine.** Clone the repo, create the venv, and copy
across `.env`, `credentials.json` and `token.json`. Sign in to Google on a
machine with a browser (`check_calendar.py --list`) and copy the resulting
`token.json`: the runner never opens a browser, because on a server nobody is
there to use it.

**4. Check everything from the machine itself.**

```bash
.venv/bin/python scripts/check_health.py
```

Every line must read `ok` (a `WARN` for NYT or Anthropic is fine - they only
affect the notes sync and reading photos and PDFs). A `FAIL` names its fix. A Notion schema behind the code shows as missing
properties: run `bootstrap_notion.py <parent page id>`, which only adds.

**5. Run it under systemd.** Edit the user and paths in
`deploy/monica.service`, then:

```bash
sudo cp deploy/monica.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now monica
journalctl -u monica -f
```

It restarts after a crash, but not after exit status 2, which means "a human
must fix configuration" - restarting would only repeat the alert.

> **Day names, not numbers.** `household.yaml` numbers weekdays from Monday
> (`order_weekdays: [6, 2]` is Sunday and Wednesday); the scheduler numbers them
> from Sunday. `MONICA_PLAN_DAY` takes a name so the two can never be confused.

**6. Install security updates automatically.** On the server, as your own
user. Debian images on Google Cloud may already have this on; these steps
check and turn it on if not:

```bash
sudo apt install -y unattended-upgrades apt-listchanges
sudo dpkg-reconfigure -plow unattended-upgrades      # answer Yes
cat /etc/apt/apt.conf.d/20auto-upgrades              # both lines should end in "1"
sudo unattended-upgrade --dry-run --debug 2>&1 | tail -5   # runs without errors
```

Kernel updates only apply after a reboot. To let the server reboot itself when
one needs it, edit `/etc/apt/apt.conf.d/50unattended-upgrades` with `sudo nano`
and uncomment (remove the `//`) and set these two lines:

```
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "11:00";
```

The server's clock is UTC, so 11:00 is 3-4am Pacific, well clear of the 08:00
check and Friday's 09:00 plan. A reboot is safe: systemd starts Monica again,
the waiting plan is on disk, and a restart on Friday or Saturday with no plan
yet plans at once.

**7. Snapshot the disk daily.** Run from Cloud Shell or your Mac. The disk is
named after the VM. This keeps a week of daily snapshots, taken at 11:00 UTC,
and keeps them even if the disk itself is deleted:

```bash
gcloud compute resource-policies create snapshot-schedule monica-daily \
  --region=us-west1 --daily-schedule --start-time=11:00 \
  --max-retention-days=7 --on-source-disk-delete=keep-auto-snapshots
gcloud compute disks add-resource-policies monica \
  --zone=us-west1-b --resource-policies=monica-daily
gcloud compute disks describe monica --zone=us-west1-b --format="value(resourcePolicies)"
```

The last line should print a URL ending in `monica-daily`; the day after,
`gcloud compute snapshots list` shows the first snapshot. Snapshots are
incremental and the disk is mostly empty, so they should cost very little, but
they sit outside the free tier - check current snapshot pricing.

What they protect is `checkpoints.sqlite` (a plan waiting for approval and the
run history) and the secrets; recipes, pantry and plans are in Notion already.
To restore, make a disk from a snapshot and a VM from that disk:

```bash
gcloud compute snapshots list
gcloud compute disks create monica-restored --zone=us-west1-b --source-snapshot=<name>
gcloud compute instances create monica-2 --zone=us-west1-b --machine-type=e2-micro \
  --disk=name=monica-restored,boot=yes
```

Stop the old VM first, or two Monicas plan the same Friday.

**Updating Monica** after a change is pushed:

```bash
sudo -iu monica bash -c 'cd ~/home && git pull && .venv/bin/python scripts/check_health.py'
sudo systemctl restart monica
```

Or in one go from your own machine. It refuses to pull over local changes on
the server, pulls only if that is a fast-forward, and restarts only if the
health check passes:

```bash
gcloud compute ssh monica --zone=us-west1-b --command 'sudo -iu monica bash -c "cd ~/home && test -z \"\$(git status --porcelain)\" && git pull --ff-only && .venv/bin/python scripts/check_health.py" && sudo systemctl restart monica'
```

Keep the backslash in `\$(git status --porcelain)`. Without it, the shell you
log in with runs `git status` in your own home directory, before `sudo`. That
directory is not a repository, so the result is always empty and the
local-changes check passes whatever is on the server. It went unnoticed for
several deploys; the only sign was a `fatal: not a git repository` line in the
output.

If `pyproject.toml` changed, also run `uv pip install -e ".[dev]"` as `monica`
before restarting.

---

## Tests

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q        # 482 tests, ~20s, no network
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_quantity.py   # one file
PYTHONPATH=src .venv/bin/python -m pytest -q -k "travel"              # by name
.venv/bin/ruff check src tests scripts                                # lint; keep it clean
```

`PYTHONPATH=src` is needed because `pyproject.toml` sets it for pytest's own
runner but not for `python -m`. If an import fails or pytest warns about an
unknown option, a dev dependency is missing from the venv: re-run
`.venv/bin/pip install -e ".[dev]"`.

| File | Covers |
|---|---|
| `test_graph.py` | The whole graph end to end, including the revision and rejection loops |
| `test_availability.py` | Calendar rules: travel detection, evening commitments, TripIt "free" events |
| `test_quantity.py` | Unit arithmetic; count and mass never interconverted |
| `test_recipe_modifications.py` | Household tweaks over base recipes, merged on re-ingest |
| `test_pdf_ingestion.py` | Recipe import from printed PDFs |
| `test_nyt_sync.py` | NYT ratings and private-notes sync |
| `test_notion_repository.py` | Notion mapping and idempotent per-week writes |
| `test_feedback.py` | Reading cook feedback back from Notion |
| `test_pantry.py` | Approval updating the pantry: staple cadences, draw-down once per week, unverified stock surfaced |
| `test_quality.py` | Concerns raised before approval; an ordinary seed week raises none |
| `test_health.py` | Pre-flight checks name their fix; the Telegram notifier |
| `test_runner.py` | Unattended decisions: never plan over a waiting week, alert once per problem, remind once |
| `test_bot_commands.py` | Every command has a handler and a `/help` line; the `/` menu is valid, set only for allowed chats, and a failure to set it is not fatal |
| `test_bot_ingest.py` | PDFs, links and photos from Telegram: parsed off the event loop, staged until Save, the PDF's photo as cover, a photo kept on its page under Original recipe, an existing recipe offered as Replace, never Save, a failed save kept staged; the Anthropic health check |
| `test_duplicates.py` | Near-duplicates on the real library's titles: one pair of 2,628 flagged, reworded titles find their originals, the same link matches under any title; the bot asks with *Save anyway* and never reads the full library to check |
| `test_pairing.py` | Vegetable sides: which mains need one and which dishes are one (seasoning and pantry lines are not vegetables), same cuisine first and clashes never, fits the evening with the main, rotates, replaced when it breaks a rule, stored as `main+side` in Notion |
| `test_replace.py` | Replace: a re-import takes only the source's fields (ingredients, servings, times, link, stars) and only where the new copy has them; title, cuisine, tags, rating, Times Cooked, notes and cover stay; Notion writes six properties and swaps the ingredient bullets; Replace from the near-duplicate warning when the title read differently; a new original photo swaps the old one |
| `test_dish_photos.py` | Dish photos: the cook-night reminder only for a recipe with no cover, the next photo (within the window) as the cover and only the next, the after-dinner ask, `/photo`, the offer after Save; Notion cover upload and `has_cover` in the index |
| `test_preview.py` | A PDF's cover from its page: robots.txt read first and honoured for Monica and Anthropic's tokens (The Woks of Life's real rules refuse), unreadable robots means no fetch, NYT never fetched, og:image or the full-size WordPress recipe-card photo (checked before use), the PDF's own photo as fallback |
| `test_bot_changes.py` | Swaps and list edits from Telegram: by day, by title, Monica picks; buttons say the day; edits read back and applied only on Apply; a question when unsure; no Swap in an empty week |
| `test_swap_and_edits.py` | Through the graph: a swap changes one cook only and comes back for approval; swaps never end the run; edits survive a swap; ambiguous names match nothing |
| `test_reuse_scoring.py` | Fewer things to buy, perishables shared across the week, staples ignored, proteins rotated across weeks |
| `test_bot_plan.py` | `/plan` goes through the runner: shows a waiting plan again, leaves an approved one, never plans a week twice |
| `test_cooked.py` | After dinner: asks only about tonight's cook in an approved plan, counts a cook once, the next message becomes its note; `/note` finds recipes by title words and saves only after a tap |
| `test_bot_nyt.py` | `/nyt` syncs notes, offers an Import button per missing recipe, stages taps and NYT links without fetching pages |
| `test_nyt_import.py` | NYT recipes from the account API: exact lines, no HTML, the real rating, failures never half-imported |
| `test_nyt_bulk.py` | Import all: one confirmation, only what is missing now, bad recipes skipped and named, a failed save loses nothing else |
| `test_render.py` | Every message is well-formed whatever the data holds (`sheet_pan`, `*`, `<`, `&`); uncaught errors reach the chat |
| `test_wire.py` | Building the live orchestrator, with stubs for anything unconfigured |

The suite checks behaviour, not live credentials. To check those, run
`check_calendar.py` (Google) and `sync_nyt.py` (NYT cookie).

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
| "Monica did not start: would run with stand-ins for ..." | Something is unconfigured, and the runner will not plan from seed data in the background. `check_health.py` names it. |
| `CalendarAuthError` / "no usable Google token" | The runner never opens a browser. Sign in where there is one (`check_calendar.py --list`) and copy `token.json` over. |
| `RefreshError: invalid_grant` from Google | The saved token is dead. An OAuth app left in *Testing* mode issues refresh tokens that expire after 7 days. Delete `token.json` and run `check_calendar.py --list` to sign in again; publishing the app in the Cloud console stops the expiry. |
| `no calendar named [...]` | A name in `store.calendars` does not match Google. Run `check_calendar.py --list`. |
| A week plans nothing | A trip covers the shopping weekend, or 3+ days that week are travel. `check_calendar.py` shows which. |
| A long recipe never gets scheduled | Over `weeknight_effort_limit` it only fits a weekend, and there is one weekend cook day a week. Record a real hands-on time if the elapsed figure overstates the work. |
| A recipe shows `active` of 5 minutes | Recipe sites publish prep time, not hands-on time. Monica leaves `active_minutes` empty and schedules on elapsed time; set it by hand only where you know the real figure. |
| Planner picks the same recipes every week | The eligible pool is too small. Run `evaluate.py` and read the exclusion reasons — usually seasonality or reheat quality. |
| `Used For Week is not a property that exists` (or `Verified On`, `Note`) | The schema predates pantry tracking. Re-run `bootstrap_notion.py`; it adds missing properties and leaves data alone. |
| Every staple flagged "still wanted?" | No purchase recorded for two cycles - expected the first week after pantry tracking was added, since `Last Purchased` dates are from the seed. Approving a week records them. |
| Duplicate rows in Notion after replanning | Should not happen; writes are idempotent per week. If it does, `Week Start` is probably missing from the Grocery List schema — re-run `bootstrap_notion.py`. |
