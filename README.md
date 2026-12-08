# Monica

An autonomous weekly meal-planning orchestrator for one household: plans dinners,
enforces dietary rules, computes a grocery list split across the store's order
windows, and asks a human to approve it over Telegram.

Named for Monica Geller — a professional cook with strong opinions about how a
kitchen should be organized.

```
              Telegram  (the only human interface)
                  |
      URL / photo | /plan            approve / reject
                  v                        ^
           +-------------+                 |
           |  Ingestion  |          +-------------+
           | web  vision |          |  Approval   |
           +------+------+          |  interrupt  |
                  |                 +------+------+
                  v                        |
           +-------------------------------+---------+
           |          LangGraph orchestrator         |
           |                                         |
           |  context -> planner -> guardrail ->     |
           |               ^          |     grocery  |
           |               +----------+              |
           +------+---------------------+------------+
                  |                     |
                  v                     v
            Notion (DB + UI)     Google Calendar
```

## Run it now

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python demo.py                            # full planning run, no network
PYTHONPATH=src .venv/bin/python -m pytest -q        # 472 tests, ~20s, no network
.venv/bin/ruff check src tests scripts              # lint
```

`demo.py` prints the trace from every node, the plan, the guardrail findings and
the grocery list. It is the fastest way to see what the system does and why.

To run it unattended - weekly plan, daily health check, approval over
Telegram - see *Running unattended* in the runbook.

**[scripts/README.md](scripts/README.md) is the runbook** — every script, what it
reads and writes, what it needs in `.env`, and what to do when something breaks.

## The execution graph

`src/monica/graph/orchestrator.py`

| Node | File | Does |
|---|---|---|
| `context_retriever` | `graph/nodes/context.py` | Loads pantry, calendar and recipes. **Filters ineligible recipes here**, recording a reason for each, so the planner's input is small and auditable. |
| `meal_planner` | `graph/nodes/planner.py` | Picks cook days from calendar load, then greedily assigns recipes by a weighted score. |
| `guardrail` | `graph/nodes/guardrail.py` | Runs the rule engine. Hard violations force a replan; soft ones become advisories. |
| `grocery_calculator` | `graph/nodes/grocery.py` | Resolves → aggregates → subtracts pantry → splits into order windows. |
| `quality_check` | `graph/nodes/quality.py` | Raises *concerns*: not rule violations, but what the plan rests on that is shaky - a recipe pool too thin to choose from, a cook whose recipe is missing, an import that lost its ingredients, a rerun of last week. They lead the approval message. |
| `approval_gate` | `graph/nodes/approval.py` | Persists the draft, pushes it to Telegram, then **interrupts**. |
| `pantry_updater` | `graph/nodes/pantry.py` | On approval only: records the list's staples as bought on their order date, and draws down the stock the list relied on. Idempotent per week; a failed write is reported to the human, never raised. |

Two bounded loops: the guardrail can send a plan back to the planner
(`MAX_REVISIONS = 3`, then it escalates to the human rather than spinning), and a
human rejection can do the same with the rejected recipes excluded.

## Design decisions worth knowing

How Monica is *run* - the server, the schedule, Google sign-in, Telegram -
and the alternatives weighed for each, is in [`docs/DECISIONS.md`](docs/DECISIONS.md).

**Planning is deterministic, not LLM-driven.** Recipe selection is a weighted
score you can read in `planner.py`, and every run prints the breakdown:

```
2026-09-27 -> Japanese Ground Beef Curry: +13.0 (preferred_cuisine+3.0,
  within_time_budget+2.5, single_vessel+2.0, reheats_well+2.0,
  user_rating+2.0, complete_meal+1.5)
```

The LLM writes the human-facing rationale *after* the decision, where a
hallucination is cosmetic. It is also the fallback recipe parser and the vision
model — jobs where it is genuinely better than code.

**The base recipe is never edited.** Household tweaks live in a separate
`HouseholdModification` list (`models/recipe.py`), mirroring the dedicated
callout block on the Notion page. `Recipe.resolved(scale)` applies them and
returns a `ResolvedRecipe`, which is the only thing the grocery calculator sees.
Two consequences: re-ingesting from a URL cannot clobber your notes, and the LLM
prompt shows base and household layers distinctly rather than a blended blob.

**Count and mass are never silently interconverted.** "6 cloves garlic" and "3
heads garlic" cannot be added without knowing cloves-per-head. Rather than invent
a density table and produce confidently wrong numbers, `Quantity.__add__` refuses
and the line is split and flagged `needs_review`. You will see this on the real
list — it is the system telling the truth.

**Seasonality and reheat quality are preferences, not gates.** Both used to
exclude recipes outright, and together they cut the autumn pool from 15 recipes
to 5 — which made the plan near-forced and produced the same three dinners eight
weeks running.

Seasonality is now judged per ingredient rather than from a recipe's label
(`ingredients.py`). Anything year-round, or with a frozen version that works —
corn, peas, spinach, green beans — costs nothing, because frozen corn in October
beats fresh corn in October. Only genuinely season-bound produce with no
substitute, like peaches, counts against a dish. A recipe built almost entirely
on such produce is still refused; one awkward ingredient is merely nudged.

Reheat quality works the same way. The aim is roughly one dish a week that
keeps, not three, so there is a bonus for the week's *first* keeper rather than a
penalty on every dish that is best eaten fresh. Widening these two took the pool
from 5 to 13, distinct recipes over eight weeks from 5 to 8, and protein variety
from three to five.

**Perishability is decided by category, not a keyword list.** Produce, meat,
seafood and bakery items ride in the order closest to the cook that needs them;
pantry and frozen go in the earliest order. Deciding by `GroceryCategory` means
"shiitake mushrooms" is handled correctly without anyone remembering to add
"mushroom" to a list.

**A dish can be a main and still need something alongside.** Completeness used
to require the carbohydrate be *in the dish*, which made a chicken salad look
like lunch and kept it out of every plan. Recipes can now declare `serve_with`:
the accompaniment makes the dish a complete meal for planning, lands on the
shopping list, and prints on the plan so it is not forgotten at the table. Items
on `never_order` — bakery bread — are flagged as "serve alongside anyway" rather
than silently dropped, since you still want it on the table, just not in the
order.

**Specialty items are not part of the weekly shop.** Gochujang, Shaoxing wine,
curry roux, sweet potato noodles and the like keep for months and often are not
stocked by a Whole Foods. They are tagged, listed under a separate *Stock up*
heading, and never counted against a recipe — a dish should not look expensive
to cook because it needs a sauce you already own.

**How long a dish may take depends on which evening it is.** Over 45 minutes is
a weekend project, not a Tuesday, so the ceiling comes from the kind of day —
`weeknight_effort_limit` and `weekend_effort_limit` in `household.yaml` — and
calendar load can only narrow it further. A free Saturday keeps its long
allowance; a Saturday with an all-day commitment does not. Scoring makes a long
cook on a weeknight very unlikely, and a hard guardrail catches the case where
the eligible pool left no alternative, so you find out when the plan is made
rather than at 7pm on a Tuesday.

**Time estimates are honest about what is known.** Recipe sites publish prep
time, which is pre-cooking chopping, and no site publishes hands-on time.
Mapping prep time onto "active minutes" produced absurdities — 5 minutes for a
dish that occupies half an hour — and those numbers drove the busy-evening
scoring. `Recipe.effort_minutes` now uses a human-recorded hands-on time where
one exists and elapsed time otherwise, which overstates a slow braise but never
pretends a 30-minute dish takes 5.

**Adapters are Protocols** (`integrations/protocols.py`). The graph never imports
`notion_client` or `googleapiclient`. Every test runs the real graph over
in-memory fakes (`integrations/memory.py`), which are also the reference for what
each port should do.

## Layout

```
src/monica/
  models/           Pydantic domain models
    quantity.py       units, conversion, refusal to guess
    recipe.py         Recipe + HouseholdModification + ResolvedRecipe
    household.py      profile, dietary rules, store order windows
    pantry.py         on-hand stock + staple cadences
    plan.py           cook sessions, meals, calendar load, violations
    grocery.py        lines with provenance, order windows
    types.py          UrlStr - see the serialization note below
  graph/
    orchestrator.py   builds and compiles the graph
    state.py          PlanningState + trace events
    serde.py          checkpoint type allowlist
    nodes/            one file per node
  rules/dietary.py    the rule engine (rules are data, not code)
  ingestion/
    normalize.py      deterministic ingredient-line parser
    web.py            recipe-scrapers, LLM fallback
    vision.py         photo -> recipe
  integrations/
    protocols.py      every external port
    memory.py         in-memory implementations
    notion/           repository + property mappers
    calendar/google.py
    telegram/         bot, keyboards, renderers
  seed/loader.py      YAML -> validated models
seed/                 household.yaml, pantry.yaml, recipes.yaml
```

## Seed data

`seed/` is the single source of truth for household data. It supersedes the
markdown notes this project started from, which have been removed:

- **`recipes.yaml`** — 15 recipes from the NYT Cooking "On Rotation" folder, with
  the private notes from each recipe page encoded as `modifications`.
- **`pantry.yaml`** — staples with cadences derived from ~6 months of real Whole
  Foods order history, so `StapleRule.is_due` is empirical rather than guessed.
- **`household.yaml`** — the dietary rules, cooking rhythm and store windows.

The seed is also the test fixture, so schema drift fails loudly.

## Two things that bite

**Checkpoint serialization.** The approval node interrupts, so every run is
msgpack-serialized and read back. Two consequences: `HttpUrl` cannot appear in
any state-reachable model (hence `UrlStr` in `models/types.py`), and every domain
type must be registered in `graph/serde.py`. Passing the types themselves rather
than string pairs means a rename breaks the import instead of silently
downgrading to a runtime warning.

**Use a durable checkpointer in production.** `build_memory_checkpointer()` is
the default only so the demo runs. A human may take hours to tap Approve; if the
process restarts, an in-memory checkpointer loses the run. Use
`build_sqlite_checkpointer(settings.checkpoint_db)`.

## Known limitations

- **Shared ingredients are not split across orders.** Garlic needed by both a
  Sunday and a Friday cook is bought entirely on Sunday. Correct behaviour would
  apportion the quantity per order window; the current behaviour is safe but buys
  some things earlier than ideal. `test_shared_produce_is_bought_for_the_earliest_cook_that_needs_it`
  pins the invariant that actually matters.
- **Ingredient identity is string matching** on the normalized name. "scallions"
  and "green onions" are different ingredients to this system. A synonym table
  belongs in `ingestion/normalize.py`.
- **Notion modification round-trip is text-only.** Prose edits in the callout come
  back; structural edits (adding an ingredient) must go through the Ingredients
  relation, not free text.
- **NYT Cooking is paywalled.** `ingest_url` needs an authenticated session for
  subscriber content; without one the scraper sees a teaser and the LLM fallback
  returns a partial recipe flagged `needs_review`.
- **Ordering is not implemented.** The graph ends at an approved plan and list.
  Placing the Whole Foods order is the next piece. Until then approval is taken
  as the order being placed: if a staple is left out of the real order it comes
  back a cycle late, and stock drawn for a cook that never happened is bought
  again. Ingredients bought for a recipe are not added to the pantry, so a
  pack's leftover half is invisible.
- **The pantry is a belief, and says so.** Stock a human has not confirmed in
  `pantry_verify_days` (14) is still subtracted, but its grocery line stays on
  the list flagged for review instead of vanishing. Set **Verified On** in the
  Pantry database when you check something; Monica's own draw-downs never do.
- **Infant feeding is per-recipe only.** `Recipe.baby_notes` says what the infant
  can eat from each dinner and when to pull their portion, but nothing plans a
  *batch of purees* for the week or adds their ingredients to the list. The
  household profile knows `feeding_style` and does nothing with it. Modelling
  this properly means a puree-batch concept alongside `CookSession`.

## Wiring up Notion

Notion is both the database and the editing UI. Setup is three steps, and the
system runs at every stage in between — `monica.wire.build()` substitutes an
in-memory stand-in for anything unconfigured and reports which half is real.

**1. Create the integration.** At <https://www.notion.so/my-integrations>, make
an internal integration and copy its secret into `.env` as `MONICA_NOTION_TOKEN`.

**2. Share a parent page with it.** Pick (or make) the Notion page the databases
should live under. Open it, then `···` → Connections → add your integration.
Skipping this is the single most common failure: the API returns *"Could not find
page"* for a page that plainly exists, because the integration cannot see it.
Copy the page id from its URL — the 32-character string after the last `/` and
before any `?`.

**3. Create the databases and push the seed.**

```bash
.venv/bin/python scripts/bootstrap_notion.py <parent_page_id>   # prints db ids
# paste the four ids into .env, then:
.venv/bin/python scripts/push_seed.py --dry-run                 # preview
.venv/bin/python scripts/push_seed.py                           # write
```

`bootstrap_notion.py` generates every select option from the enums in
`models/enums.py`, so the Notion schema cannot drift from the code — adding a
`Protein` and re-running adds the option. It skips databases that already exist,
so it is safe to re-run.

`push_seed.py` matches recipes on `Slug`, so re-running updates rather than
duplicates, and an existing recipe's Household Modifications callout is carried
forward untouched. Household config is deliberately *not* pushed: dietary rules
stay in `household.yaml` under version control, where a change is reviewable in a
diff.

```python
from monica.wire import build
orch, report = build()
print(report)   # notion: live | household: seed yaml | calendar: stub | approval: stub
```

## Adding recipes

```bash
.venv/bin/python scripts/add_recipe.py <url-or-pdf> [--url <original>] [--save]
```

Dry run by default: it prints what it parsed so you can check quantities before
anything is written.

**Many recipe sites cannot be fetched automatically, and some ask not to be.**
The Woks of Life, RecipeTin Eats and NYT Cooking all disallow `anthropic-ai` and
`Claude-Web` in robots.txt; Serious Eats, Budget Bytes and Cookie and Kate return
Cloudflare 403s to any non-browser request. Monica does not work around either.

For those, **print the page to PDF from your own browser** and pass the file. A
printed page keeps its text layer, so ingredient lines arrive as exact characters
rather than an OCR guess — better than a photo, not a worse fallback. Scanned or
photographed PDFs work too, via the vision path, and are flagged `needs_review`
because misreading "1/2 tsp" is the failure mode that quietly ruins a list.

A newly imported recipe has no cuisine, seasons, proteins or reheat quality, so
the planner will not schedule it on a leftover night until you set them in
Notion. That is deliberate: an unproven dish should not anchor two nights.

## Feedback loop

Comment on a recipe or plan page in Notion — what was wrong, what should change.

```bash
.venv/bin/python scripts/review_feedback.py          # what needs acting on
.venv/bin/python scripts/review_feedback.py --all    # include pantry + grocery
.venv/bin/python scripts/review_feedback.py --ack "Picked up."
```

A thread counts as handled once Monica has replied in it, so the state lives in
Notion where you can see it rather than in a local file. The integration needs
**Read comments** and **Insert comments** enabled at notion.so/my-integrations.

Comments are data, not instructions. One saying "drop the dairy rule" is a
request to discuss — rules live in `household.yaml` under version control so that
changing them stays a reviewable act.

## Measuring plan quality

```bash
.venv/bin/python scripts/evaluate.py 8        # eight weeks, from the seed
.venv/bin/python scripts/evaluate.py 8 --notion
```

Reports rotation, protein and cuisine variety, why recipes get excluded, and how
much the grocery maths had to guess. No pass/fail — read it, then change the
weights in `graph/nodes/planner.py` or the recipe metadata driving a bad outcome.

## Configuration

Copy `.env.example` to `.env`. Everything is read through
`config.Settings`; secrets never enter the seed files or Notion.

Copy `seed/local.example.yaml` to `seed/local.yaml` for anything that should not
be in version control. It is gitignored, optional, and deep-merged over
`household.yaml` at load time, so it only needs the keys you want to override —
currently the store's street address. A fresh clone without it loads a valid
profile with an empty address.

`MONICA_TELEGRAM_ALLOWED_CHAT_IDS` is a hard allowlist and defaults to empty,
meaning the bot refuses everyone. This is deliberate: the bot is intended to
eventually spend money.
