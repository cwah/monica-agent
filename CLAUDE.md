# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Monica is a weekly meal-planning agent for one household: it plans dinners from a
recipe library, enforces dietary rules, computes a grocery list split across the
store's order windows, and gates on human approval.

## Commands

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"

.venv/bin/python demo.py                              # whole graph, seed data, no network
PYTHONPATH=src .venv/bin/python -m pytest -q          # 482 tests, ~20s, no network
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_quantity.py
PYTHONPATH=src .venv/bin/python -m pytest -q -k "season or reheat"
.venv/bin/ruff check src tests scripts              # clean; keep it that way
.venv/bin/python scripts/check_health.py            # every live service, one round trip each
.venv/bin/python scripts/run_monica.py              # the unattended runner (bot + schedule)
```

`PYTHONPATH=src` is needed because `pyproject.toml` sets it for pytest but not
for direct interpreter runs. Scripts insert it themselves.

Several dependencies have been declared in `pyproject.toml` but missing from the
venv (`langgraph-checkpoint-sqlite`, `pillow`, the Google client, `ruff`), each
discovered as a runtime failure. Re-run the install above rather than chasing
them one at a time.

`docs/DECISIONS.md` logs operational decisions (host, supervision, schedule,
OAuth, channel) with the alternatives weighed; add an entry when one changes.
`scripts/README.md` is the operator runbook: every script, what it reads and
writes, what it needs in `.env`, and a troubleshooting table.
`scripts/evaluate.py N` measures plan quality over N weeks and is the fastest
way to see whether a scoring change helped.

## Architecture

**The graph** (`graph/orchestrator.py`) is eight LangGraph nodes:

```
context_retriever -> meal_planner -> guardrail -> grocery_calculator -> quality_check
                          ^              |                                    |
                          +-- prepare_revision <--+                           v
                          |                                             approval_gate
                          |                                               |       |
                          +---------------------------------------- rejected   approved
                                                                                  |
                                                                                  v
                                                                   pantry_updater -> END
```

Two bounded loops: the guardrail can send a plan back (`MAX_REVISIONS = 3`, then
it escalates to the human rather than spinning), and a human rejection does the
same with the rejected recipe excluded.
A waiting plan can also be *changed* rather than judged: a swap goes to
`meal_planner`, which replaces one cook and keeps the rest, and a list edit goes
to `grocery_calculator`; both come back to the gate. Neither counts against the
revision budget - each is a human's tap. List edits are stored as
`grocery_edits` and applied on top of every recalculated list, so a swap does
not undo them.

**Selection is deterministic, not LLM-driven.** `graph/nodes/planner.py` scores
every (day, recipe) pair with module-level weights and prints the breakdown into
the trace. The LLM writes rationale prose *after* the decision, and does recipe
parsing and vision — jobs where a wrong answer is cosmetic or reviewable. Ties
are broken by a total order (`_rank`), because score alone is not one and
identical data was producing different weeks depending on repository iteration
order. The household's stated priorities: buy as few distinct things as
possible and reuse each across the week (a second use for the cilantro), and
rotate proteins across weeks (`W_PROTEIN_RECENT_WEEKS`), not only within one.
These apply equally when choosing a replacement for a swapped meal.

**Unattended runs** (`runner.py`, `scripts/run_monica.py`) start with
`health.py`: a real round trip to every service, each failure carrying its fix.
`wire.build(require_live=True, interactive=False)` refuses stand-ins and never
opens a browser - a stub would plan a plausible week from the seed, and a
sign-in prompt would wait forever. Doubt reaches the human two ways: per line
(`GroceryLine.needs_review` with the reason in `note`) and per plan
(`quality_check` concerns), both at the top of the approval message. Every
failure path ends in a Telegram message; none may end only in a log. The bot
has an error handler for whatever a handler misses. Messages are Telegram
**HTML** with every data value escaped (`telegram/render.py`): Markdown let the
underscore in `sheet_pan` open an italic that never closed, Telegram rejected
the message, and the chat was left waiting.

**Adapters are Protocols** (`integrations/protocols.py`). The graph never
imports `notion_client` or `googleapiclient`. `integrations/memory.py` holds
in-memory implementations; every test drives the real graph over those, so the
suite is offline and fast. `wire.py` builds a live Orchestrator and substitutes
stubs for whatever is unconfigured, reporting which half is real.

**Vegetable sides** (`pairing.py`) pair a protein-only main (pork chops)
with a vegetable dish from the library, chosen in the planner after the main.
`side_recipes` in the state is the side pool, kept apart from
`candidate_recipes` because most sides have no protein and are not mains. Use
`recipe_lookup(state)` for anything that resolves a recipe id from a plan, or
a side silently vanishes from the shopping list, the rules or the message.
Notion stores a side as `main+side` inside **Recipe Ids**, aligned with Cook
Days.

**Eligibility vs scoring.** `graph/nodes/context.py` filters the candidate set
and records a reason per rejection; everything else is a scoring preference in
the planner. Getting this boundary wrong is the recurring bug in this codebase —
making seasonality, reheat quality, or full meal-completeness a *gate* has each
time collapsed the eligible pool and produced near-forced plans. Eligibility
requires a protein (in the dish or in `serve_with`); completeness is a bonus.

**Rules are data.** `household.yaml` holds dietary rules and thresholds;
`rules/dietary.py` and `rules/availability.py` evaluate them. Adding "no
shellfish" is a config change. Hard violations force a replan, soft ones become
advisories carried to the human.

### Things that are the way they are for a reason

- **Base recipes are never edited.** Household tweaks live in a separate
  `HouseholdModification` list (`models/recipe.py`), mirroring the Notion callout.
  `Recipe.resolved(scale)` applies them; the grocery calculator only ever sees
  the resolved form. Re-ingesting from a source must not clobber human notes, so
  `upsert_recipe` **merges** modifications — deduplicated on text with
  whitespace, unicode fractions and punctuation folded, because the same note is
  written `1/2` in one place and `½` in another. A single note (Telegram's
  `/note` and after-dinner prompt) goes through `add_note`, which writes only
  the callout: `upsert_recipe` rewrites every property from the copy it is
  given, and would put back a Times Cooked logged a moment earlier. For the
  same reason a recipe already in the library is never offered Save, only
  Replace, which calls `refresh_from_source`: it writes `SOURCE_FIELDS` only
  (`Recipe.refreshed_from`) and swaps the ingredient bullets, which
  `upsert_recipe` on an existing page never touches.
- **Count and mass are never interconverted.** `models/quantity.py` refuses to
  add cloves to heads and the line is split and flagged `needs_review` rather
  than guessing a conversion.
- **Reheat quality is first-class.** Every cook is a double batch eaten over two
  nights, so a dish that reheats badly is a real constraint — but a preference,
  not a gate (the aim is roughly one keeper a week).
- **`effort_minutes`, not prep time.** No recipe site publishes hands-on time;
  NYT's "Prep Time" is pre-cooking chopping and reads as 5 minutes for a
  half-hour dish. `active_minutes` is left empty on import and only set by a
  human; elapsed time is the fallback. Ceilings are per-day
  (`weeknight_effort_limit` 45, `weekend_effort_limit` 120).
- **The pantry only moves on approval, and doubt stays visible.**
  `pantry_updater` records staples as bought on their order date (never moving
  a date backwards) and draws down the stock the list relied on, once per week
  via `used_for_week`. Stock not confirmed by a human within
  `pantry_verify_days` is still subtracted but its line stays on the list
  flagged, rather than silently vanishing; `verified_on` is only ever set by a
  human. When unsure, err toward buying - an extra item is cheap, a missing one
  is no dinner. Any check that runs over several weeks must approve each one
  over a shared pantry, or it measures the seed's purchase dates.
- **Writes are idempotent per week.** `save_plan` finds the week's page and
  updates it; grocery rows carry a `Week Start` tag and are archived and
  rewritten. Replanning used to leave a second copy of everything behind.
- **Anything interactive uses `recipe_index`, not `list_recipes`.** The full
  library is one Notion request per page - 32 seconds for 73 recipes - and the
  index (id, title, source link) is one query, under a second. Finding a
  recipe by name and spotting duplicates need nothing more.
- **`list_recipes` refuses a partial library.** Reading one recipe is several
  requests and Notion times out intermittently; silently returning 35 of 37
  recipes means planning from whatever loaded, with a slightly worse plan as the
  only symptom.

### External services, and their traps

- **Notion uses the 2025 API**: a database contains *data sources*, and the data
  source holds the schema and answers queries. `databases.create(properties=…)`
  is accepted and silently ignored — `bootstrap_notion.py` applies the schema via
  `data_sources.update` and reads back the count rather than trusting the call.
  Pages are created with a `data_source_id` parent.
- **Checkpoint serialization is strict.** The approval node interrupts, so every
  run is msgpack-serialized and read back. Any new domain type reaching graph
  state must be registered in `graph/serde.py`, and `HttpUrl` cannot appear in
  one (hence `models/types.py:UrlStr`). Use a durable checkpointer in production;
  a human may take hours to approve.
- **Google marks TripIt's output "show as free".** Filtering transparent events
  discards the all-day trip summaries that are the only reliable record of a
  trip. Events carry `shows_as_free`; the dinner rule ignores them, travel
  detection does not. Events are read three weeks either side of the planning
  week, because a trip's return leg outside the week makes the trip invisible.
  Event times are normalised to local naive — every rule is about the clock on
  the wall, and Google mixes aware and naive datetimes.
- **NYT Cooking** has no public API. Private notes come from
  `/api/v2/recipes/{id}/private_notes` with the user's own cookie and a `Referer`
  header (missing it returns a 403 that reads exactly like an expired session).
  Scraping the rendered page is not an option: the notes panel hydrates seconds
  after load, so a short read returns an empty list indistinguishable from "no
  notes", and writing that back erases real notes. Star ratings and the COOKED
  badge are exposed by no endpoint; `log_cook.py` owns those.
  **NYT recipes are imported through the same API** (`ingestion/nyt_import.py`):
  `/api/v2/users/me/recipes/{id}`, one recipe, with the user's own subscription
  cookie, only when they tap Import or paste the link - a decision the user made.
  Pages are still never fetched. The Recipe Box folder listing is
  `users/me/search/recipe_box_search?collection_id=`; `user_relationships/
  saved_recipes` looks like a list but is a POST lookup of ids already known.
  Ingredient and step text carries HTML links, and `avg_rating` is rounded
  (4.4 arrives as 5) - use `rating.value`.
- **Several recipe sites refuse automated fetching, and some ask not to be
  crawled.** The Woks of Life, RecipeTin Eats and NYT Cooking disallow
  `anthropic-ai` and `Claude-Web` in robots.txt; others return Cloudflare 403s.
  Do not work around either. NYT is the one exception, through the user's own
  account API above, never its pages. For the rest, the PDF route exists for
  exactly this: a page printed from the user's own browser keeps its text
  layer, so quantities are exact characters rather than an OCR guess.
  The one page read a PDF import makes - the article, for its preview image as
  the gallery cover (`ingestion/preview.py`) - checks robots.txt first and
  honours rules for Anthropic's tokens (`anthropic-ai`, `Claude-Web`,
  `ClaudeBot`) as well as Monica's own: a refusal falls back to the PDF's
  embedded photo. The test suite blocks that fetch in `tests/conftest.py`.

## Working in this repo

- `seed/` holds an **invented sample** household, recipe library and pantry,
  and doubles as the test fixture, so schema drift fails loudly. The real
  household's files live in `seed/private/` (gitignored, same file names, plus
  `local.yaml` deep-merged over `household.yaml`); the loader prefers them when
  present, and `tests/conftest.py` pins every test to the sample. The repo is
  public: real notes, names, places and order history never go in `seed/`.
- **Tests that assert the absence of a specific recipe, or depend on which
  recipes the planner happens to pick, stop testing anything the moment scoring
  or the library changes.** This has already happened twice. Construct the
  situation the test is about.
- Any test calling `wire.build()` inherits the real `.env` unless it opts out —
  see the `offline` fixture in `tests/test_wire.py`. One suite silently started
  writing to the live Notion workspace this way.
- After changing scoring or eligibility, run `scripts/evaluate.py 8` and read the
  exclusion reasons before and after. Several "improvements" have emptied the
  candidate pool without failing a single test.
