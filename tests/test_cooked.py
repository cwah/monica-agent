"""After dinner: the cook check, the note that follows it, and /note."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from monica import cooked
from monica.integrations.memory import InMemoryPlanRepository, InMemoryRecipeRepository
from monica.integrations.telegram import bot as bot_module
from monica.integrations.telegram.bot import MonicaBot
from monica.models import CookSession, MealPlan
from monica.seed import loader

CHAT = 42
WEEK = date(2026, 11, 29)          # a Sunday
COOK_DAY = WEEK + timedelta(days=1)  # Monday: cook; Tuesday: its leftovers


def _recipes():
    base = loader.load_recipes()[0]
    titles = {
        "beef": "Black Pepper Beef and Cabbage Stir-Fry",
        "fish": "Ginger-Scallion Steamed Fish",
        "fish2": "Pesto White Fish",
    }
    return [base.model_copy(update={"id": rid, "title": t, "modifications": []})
            for rid, t in titles.items()]


def _plan():
    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=COOK_DAY, recipe_id="beef", covers=[COOK_DAY, COOK_DAY + timedelta(days=1)]),
    ])
    plan.rebuild_meals()
    return plan


class FakeOrchestrator:
    def __init__(self, status="approved", plan=None):
        self.values = {"plan": plan or _plan(), "status": status, "candidate_recipes": _recipes()}

    def state(self, week):
        return SimpleNamespace(values=self.values if week == WEEK else {})


def _plans():
    plans = InMemoryPlanRepository()
    plans.save_plan(_plan())
    return plans


# -- the plan side ---------------------------------------------------------


def test_a_cook_night_is_found_with_its_title():
    [cook] = cooked.cooks_on(FakeOrchestrator(), COOK_DAY)
    assert (cook.recipe_id, cook.title, cook.week) == ("beef", "Black Pepper Beef and Cabbage Stir-Fry", WEEK)
    assert cooked.find_cook(FakeOrchestrator(), cook.key) == cook


def test_leftover_and_flex_nights_ask_nothing():
    orch = FakeOrchestrator()
    assert cooked.cooks_on(orch, COOK_DAY + timedelta(days=1)) == []  # leftovers
    assert cooked.cooks_on(orch, COOK_DAY + timedelta(days=3)) == []  # flex


def test_an_unapproved_plan_asks_nothing():
    assert cooked.cooks_on(FakeOrchestrator(status="awaiting_approval"), COOK_DAY) == []


def test_sunday_belongs_to_the_week_it_starts():
    assert cooked.week_of(WEEK) == WEEK
    assert cooked.week_of(WEEK + timedelta(days=6)) == WEEK


def test_a_cook_is_counted_once_however_often_it_is_confirmed():
    recipes, plans = InMemoryRecipeRepository(_recipes()), _plans()
    before = recipes.get_recipe("beef").times_cooked
    cook = cooked.cooks_on(FakeOrchestrator(), COOK_DAY)[0]

    first = cooked.record_made(recipes, plans, cook)
    second = cooked.record_made(recipes, plans, cook)

    assert first.times_cooked == before + 1 and not first.already
    assert second.already
    assert recipes.get_recipe("beef").times_cooked == before + 1
    assert plans.cooked_this_week(WEEK) == ["beef"]


def test_a_missing_plan_page_still_counts_the_cook_and_says_so():
    class NoPage(InMemoryPlanRepository):
        def confirm_cook(self, week_start, recipe_id):
            raise LookupError("no plan found for the week")

    recipes = InMemoryRecipeRepository(_recipes())
    made = cooked.record_made(recipes, NoPage(), cooked.cooks_on(FakeOrchestrator(), COOK_DAY)[0])
    assert made.week_problem == "no plan found for the week"
    assert made.times_cooked == _recipes()[0].times_cooked + 1


def test_matching_needs_every_word_and_prefers_an_exact_title():
    library = _recipes()
    assert [r.id for r in cooked.match_recipes(library, "pepper beef")] == ["beef"]
    assert {r.id for r in cooked.match_recipes(library, "fish")} == {"fish", "fish2"}
    assert [r.id for r in cooked.match_recipes(library, "pesto white fish")] == ["fish2"]
    assert cooked.match_recipes(library, "lasagna") == []


def test_a_note_merges_and_does_not_repeat():
    recipes = InMemoryRecipeRepository(_recipes())
    cooked.save_note(recipes, "beef", "Half the sugar", COOK_DAY)
    cooked.save_note(recipes, "beef", "half the sugar.", COOK_DAY)
    [mod] = recipes.get_recipe("beef").modifications
    assert (mod.note, mod.source, mod.recorded_at) == ("Half the sugar", "telegram", COOK_DAY)


def test_notion_add_note_writes_only_the_callout_and_appends_before_deleting():
    from monica.integrations.notion.repository import NotionRecipeRepository
    from tests.test_notion_repository import FakeNotion

    client = FakeNotion()
    calls = []
    client.pages.update = lambda **kw: calls.append("properties")
    append, delete = client.blocks.children.append, client.blocks.delete
    client.blocks.children.append = lambda **kw: (calls.append("append"), append(**kw))[1]
    client.blocks.delete = lambda **kw: (calls.append("delete"), delete(**kw))[1]
    client.blocks_by_page["page-1"] = [{"type": "callout", "callout": {
        "rich_text": [{"plain_text": "Household Modifications"}]}}]

    repo = NotionRecipeRepository(client, "recipes-db")
    recipe = _recipes()[0].model_copy(update={"notion_page_id": "page-1", "times_cooked": 9})
    repo.get_recipe = lambda rid: recipe

    saved = repo.add_note("beef", cooked.HouseholdModification(note="Half the sugar"))

    assert [m.note for m in saved.modifications] == ["Half the sugar"]
    assert calls == ["append", "delete"]  # no property write: Times Cooked untouched
    assert [b["type"] for b in client.blocks_by_page["page-1"]] == ["__deleted__", "callout"]


# -- the bot ---------------------------------------------------------------


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))


def _bot(orch=None, recipes=None, plans=None):
    return MonicaBot(
        token="t", allowed_chat_ids=[CHAT], orchestrator=orch or FakeOrchestrator(),
        recipes=recipes or InMemoryRecipeRepository(_recipes()), plans=plans or _plans(),
        runner=SimpleNamespace(clock=lambda: COOK_DAY),
    )


def _message(text=""):
    sent, kwargs = [], []

    async def reply_text(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    return SimpleNamespace(text=text, chat_id=CHAT, reply_text=reply_text), sent, kwargs


def _update(text=""):
    message, sent, kwargs = _message(text)
    return SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), message=message), sent, kwargs


def _tap(bot, data):
    edits, markups = [], []

    async def edit_message_text(text, **kw):
        edits.append(text)
        markups.append(kw.get("reply_markup"))

    async def edit_message_reply_markup(reply_markup=None):
        markups.append(reply_markup)

    async def answer(*a, **k):
        return None

    message, _, _ = _message()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT),
        callback_query=SimpleNamespace(
            data=data, message=message, answer=answer, from_user=None,
            edit_message_text=edit_message_text, edit_message_reply_markup=edit_message_reply_markup,
        ),
    )
    asyncio.run(bot.on_callback(update, None))
    return edits, markups


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_the_evening_check_asks_about_tonights_cook():
    telegram = FakeBot()
    asyncio.run(_bot().send_cook_checks(telegram))
    [(chat, text, kw)] = telegram.sent
    assert chat == CHAT and "Black Pepper Beef" in text
    assert _buttons(kw["reply_markup"]) == [("Made it", f"ck+|{COOK_DAY}:0"), ("Didn't", f"ck-|{COOK_DAY}:0")]


def test_nothing_is_sent_on_a_leftover_night():
    telegram = FakeBot()
    bot = _bot()
    bot._runner = SimpleNamespace(clock=lambda: COOK_DAY + timedelta(days=1))
    asyncio.run(bot.send_cook_checks(telegram))
    assert telegram.sent == []


def test_a_broken_plan_read_reaches_the_chat():
    class Broken:
        def state(self, week):
            raise RuntimeError("checkpoint db locked")

    telegram = FakeBot()
    asyncio.run(_bot(orch=Broken()).send_cook_checks(telegram))
    assert "checkpoint db locked" in telegram.sent[0][1]


def test_made_it_logs_the_cook_and_the_next_message_is_its_note():
    recipes, plans = InMemoryRecipeRepository(_recipes()), _plans()
    bot = _bot(recipes=recipes, plans=plans)
    before = recipes.get_recipe("beef").times_cooked

    edits, markups = _tap(bot, f"ck+|{COOK_DAY}:0")
    assert "Logged" in edits[-1] and "Any notes" in edits[-1]
    assert _buttons(markups[-1]) == [("No notes", "nt0|x")]
    assert recipes.get_recipe("beef").times_cooked == before + 1
    assert plans.cooked_this_week(WEEK) == ["beef"]

    update, sent, _ = _update("Too salty - halve the soy sauce")
    asyncio.run(bot.on_text(update, None))
    assert "Black Pepper Beef" in sent[-1]
    assert [m.note for m in recipes.get_recipe("beef").modifications] == ["Too salty - halve the soy sauce"]
    assert recipes.get_recipe("beef").times_cooked == before + 1  # the note did not undo the count


def test_tapping_made_it_twice_counts_once():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    before = recipes.get_recipe("beef").times_cooked
    _tap(bot, f"ck+|{COOK_DAY}:0")
    edits, _ = _tap(bot, f"ck+|{COOK_DAY}:0")
    assert "already logged" in edits[-1]
    assert recipes.get_recipe("beef").times_cooked == before + 1


def test_didnt_and_no_notes_write_nothing():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    before = recipes.get_recipe("beef").times_cooked

    edits, _ = _tap(bot, f"ck-|{COOK_DAY}:0")
    assert "not logged" in edits[-1]
    assert recipes.get_recipe("beef").times_cooked == before

    _tap(bot, f"ck+|{COOK_DAY}:0")
    _tap(bot, "nt0|x")
    update, sent, _ = _update("just chatting")
    asyncio.run(bot.on_text(update, None))
    assert recipes.get_recipe("beef").modifications == []
    assert "/note" in sent[-1]


def test_a_stale_prompt_does_not_take_a_note(monkeypatch):
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    _tap(bot, f"ck+|{COOK_DAY}:0")
    clock = bot_module.time.monotonic() + bot_module.NOTE_WINDOW_SECONDS + 1
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: clock)
    update, _, _ = _update("next day's message")
    asyncio.run(bot.on_text(update, None))
    assert recipes.get_recipe("beef").modifications == []


def test_note_with_one_match_asks_then_saves():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    update, sent, kwargs = _update("/note pepper beef: use half the sugar")
    asyncio.run(bot.cmd_note(update, None))

    assert "Black Pepper Beef" in sent[-1] and "use half the sugar" in sent[-1]
    assert recipes.get_recipe("beef").modifications == []  # not before the tap
    [save, cancel] = _buttons(kwargs[-1]["reply_markup"])
    assert save[0] == "Save" and cancel[0] == "Cancel"

    edits, _ = _tap(bot, save[1])
    assert "Added to" in edits[-1]
    assert [m.note for m in recipes.get_recipe("beef").modifications] == ["use half the sugar"]
    assert bot._note_choices == {}


def test_note_with_several_matches_offers_each():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    update, _, kwargs = _update("/note fish: more ginger")
    asyncio.run(bot.cmd_note(update, None))
    buttons = _buttons(kwargs[-1]["reply_markup"])
    assert [t for t, _ in buttons] == ["Ginger-Scallion Steamed Fish", "Pesto White Fish", "Cancel"]

    _tap(bot, buttons[1][1])
    assert [m.note for m in recipes.get_recipe("fish2").modifications] == ["more ginger"]
    assert recipes.get_recipe("fish").modifications == []


def test_note_cancel_saves_nothing():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    update, _, kwargs = _update("/note fish: more ginger")
    asyncio.run(bot.cmd_note(update, None))
    edits, _ = _tap(bot, _buttons(kwargs[-1]["reply_markup"])[-1][1])
    assert "Cancelled" in edits[-1]
    assert bot._note_choices == {}
    assert all(not r.modifications for r in recipes.list_recipes())


def test_note_without_text_asks_for_it():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    update, sent, _ = _update("/note pepper beef")
    asyncio.run(bot.cmd_note(update, None))
    assert "Send the note" in sent[-1]

    update, _, _ = _update("Add a splash of rice vinegar\nat the end")
    asyncio.run(bot.on_text(update, None))
    assert [m.note for m in recipes.get_recipe("beef").modifications] == [
        "Add a splash of rice vinegar\nat the end"
    ]


@pytest.mark.parametrize("text, expected", [
    ("/note", "/note <part"),
    ("/note lasagna: more cheese", "No recipe title"),
])
def test_note_usage_and_no_match(text, expected):
    update, sent, _ = _update(text)
    asyncio.run(_bot().cmd_note(update, None))
    assert expected in sent[-1]


def test_strangers_cannot_add_notes():
    recipes = InMemoryRecipeRepository(_recipes())
    bot = _bot(recipes=recipes)
    update, sent, _ = _update("/note pepper beef: hello")
    update.effective_chat.id = 999
    asyncio.run(bot.cmd_note(update, None))
    asyncio.run(bot.on_text(update, None))
    assert sent == []
