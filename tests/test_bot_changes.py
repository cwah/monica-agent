"""Changing a plan that waits for approval, from Telegram: swaps and list edits.

Drives the bot over the real graph (in-memory adapters), so a tap or a message
goes all the way through the planner or the grocery calculator and back to the
approval gate.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from monica.integrations.telegram import keyboards as kb
from monica.integrations.telegram.bot import MonicaBot, parse_swap
from tests.test_bot_ingest import CHAT, _tap, _update
from tests.test_graph import WEEK, make_orchestrator


class ScriptedLLM:
    """Answers each list-edit request with the next scripted JSON reply."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[dict] = []

    def complete(self, system, user, *, json_schema=None):
        self.prompts.append(json.loads(user))
        return json.dumps(self.replies.pop(0))


def _setup(llm=None, *, plan=True):
    orch = make_orchestrator()
    if plan:
        orch.plan_week(WEEK)
    bot = MonicaBot(token="t", allowed_chat_ids=[CHAT], orchestrator=orch, recipes=None, llm=llm)
    bot._today = lambda: WEEK - timedelta(days=1)  # the Saturday before
    shown: list = []

    async def send_approval(chat, ctx, state, week):
        shown.append(state)

    bot._send_approval = send_approval
    return bot, orch, shown


def _say(bot, text):
    update, ctx, sent, kwargs = _update(text=text)
    asyncio.run(bot.on_text(update, ctx))
    return sent, kwargs


def _cooks(plan):
    return {s.day: s.recipe_id for s in plan.cook_sessions}


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


# -- parsing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("swap", (None, None, None)),
        ("Swap a meal", (None, None, None)),
        ("swap tuesday", (1, None, None)),
        ("swap tue for pepper beef", (1, None, "pepper beef")),
        ("/swap wed with the japchae", (2, None, "japchae")),
        ("/swap@monica_bot fri", (4, None, None)),
        ("swap the tuna tostadas", (None, "tuna tostadas", None)),
        ("swapping recipes is fun", None),
        ("add 2 lemons", None),
    ],
)
def test_swap_messages_are_read_for_a_day_a_meal_and_a_replacement(text, parsed):
    assert parse_swap(text) == parsed


# -- swap --------------------------------------------------------------------


def test_swap_by_day_replaces_that_cook_and_comes_back_for_approval():
    bot, orch, shown = _setup()
    before = orch.state(WEEK).values["plan"]
    session = before.cook_sessions[0]

    sent, _ = _say(bot, f"swap {session.day:%A}")

    after = shown[-1]["plan"]
    assert _cooks(after)[session.day] != session.recipe_id
    assert sent[0].startswith(f"Swapping {session.day:%A}")
    assert shown[-1]["swap_note"].startswith(f"Swapped {session.day:%A}")


def test_swap_can_name_the_replacement_by_title_words():
    bot, orch, shown = _setup()
    values = orch.state(WEEK).values
    unused = next(r for r in values["candidate_recipes"] if r.id not in values["plan"].recipe_ids)
    day = values["plan"].cook_sessions[1].day

    _say(bot, f"swap {day:%a} for {unused.title}")
    assert _cooks(shown[-1]["plan"])[day] == unused.id


def test_swap_can_name_the_meal_instead_of_the_day():
    bot, orch, shown = _setup()
    values = orch.state(WEEK).values
    session = values["plan"].cook_sessions[-1]
    title = next(r.title for r in values["candidate_recipes"] if r.id == session.recipe_id)

    _say(bot, f"swap {title}")
    assert _cooks(shown[-1]["plan"])[session.day] != session.recipe_id


def test_a_replacement_that_cannot_be_planned_is_refused_before_anything_changes():
    bot, _orch, shown = _setup()
    sent, _ = _say(bot, "swap tuesday for zzz nonexistent")
    assert "No recipe that can be planned this week" in sent[0]
    assert shown == []


def test_swap_with_no_day_offers_each_cook_by_day_and_title_and_monica_picks():
    bot, orch, _ = _setup()
    _sent, kwargs = _say(bot, "swap a meal")
    buttons = _buttons(kwargs[0]["reply_markup"])
    plan = orch.state(WEEK).values["plan"]

    days = [data for _, data in buttons if data.startswith(kb.ACTION_SWAP_DAY + kb.SEP)]
    assert len(days) == len(plan.cook_sessions)
    assert all(len(data.encode()) <= 64 for _, data in buttons)
    assert any(text == "Monica picks" for text, _ in buttons)
    first = plan.cook_sessions[0].day
    assert any(text.startswith(f"{first:%a}") for text, _ in buttons), "buttons say the day"


def test_tapping_monica_picks_swaps_one_cook_and_keeps_the_others():
    bot, orch, shown = _setup()
    before = _cooks(orch.state(WEEK).values["plan"])
    _tap(bot, kb.encode(kb.ACTION_SWAP_AUTO, WEEK.isoformat()))

    after = _cooks(shown[-1]["plan"])
    changed = [d for d in before if before[d] != after[d]]
    assert len(changed) == 1
    assert "fit the week worst" in shown[-1]["swap_note"]


def test_tapping_a_day_swaps_that_day():
    bot, orch, shown = _setup()
    session = orch.state(WEEK).values["plan"].cook_sessions[2]
    _tap(bot, kb.encode(kb.ACTION_SWAP_DAY, f"{WEEK.isoformat()}:{session.day.isoformat()}"))
    assert _cooks(shown[-1]["plan"])[session.day] != session.recipe_id


def test_nothing_to_swap_when_no_plan_is_waiting():
    bot, _, shown = _setup(plan=False)
    sent, _ = _say(bot, "swap tuesday")
    assert "nothing to swap" in sent[0]
    assert shown == []


def test_a_week_with_no_cooks_has_no_swap_button():
    with_cooks = _buttons(kb.approval_keyboard(WEEK, can_swap=True))
    without = _buttons(kb.approval_keyboard(WEEK, can_swap=False))
    assert any(text == "Swap a meal" for text, _ in with_cooks)
    assert not any(text == "Swap a meal" for text, _ in without)
    assert {t for t, _ in without} == {"View plan", "View list", "Approve", "Reject & replan"}


def test_an_old_drop_button_says_it_is_out_of_date_rather_than_failing():
    bot, _, shown = _setup()
    edits, _ = _tap(bot, kb.encode(kb.ACTION_REJECT, "some-recipe-id"))
    assert "out of date" in edits[0]
    assert shown == []


# -- list edits --------------------------------------------------------------


def _first_line(orch):
    return orch.state(WEEK).values["grocery_list"].all_lines[0].name


def test_a_list_edit_is_read_back_and_applied_only_after_apply():
    _bot0, orch0, _ = _setup()
    name = _first_line(orch0)
    llm = ScriptedLLM({"edits": [
        {"action": "add", "name": "lemons", "amount": "2", "order": None},
        {"action": "have", "name": name, "amount": None, "order": None},
    ], "clarify": None})
    bot, _orch, shown = _setup(llm)

    sent, kwargs = _say(bot, f"add 2 lemons, and we have {name}")
    assert "Add 2 lemons" in sent[0] and "order 1" in sent[0]
    assert f"Take {name} off - assuming it is in the pantry" in sent[0]
    assert shown == [], "nothing is applied before Apply"
    assert llm.prompts[0]["list"], "the model sees the list it is editing"

    apply = next(d for _, d in _buttons(kwargs[0]["reply_markup"]) if d.startswith(kb.ACTION_EDITS_APPLY))
    _tap(bot, apply)
    names = {line.name for line in shown[-1]["grocery_list"].all_lines}
    assert "lemons" in names and name not in names
    assert len(shown[-1]["grocery_edits"]) == 2


def test_cancel_leaves_the_list_alone():
    llm = ScriptedLLM({"edits": [{"action": "add", "name": "lemons", "amount": "2"}], "clarify": None})
    bot, orch, shown = _setup(llm)
    _, kwargs = _say(bot, "add 2 lemons")
    cancel = next(d for _, d in _buttons(kwargs[0]["reply_markup"]) if d.startswith(kb.ACTION_EDITS_CANCEL))
    edits, _ = _tap(bot, cancel)
    assert "unchanged" in edits[0]
    assert shown == []
    assert not orch.state(WEEK).values.get("grocery_edits")


def test_a_question_is_asked_and_the_answer_read_with_the_original_message():
    llm = ScriptedLLM(
        {"edits": [], "clarify": "Which chicken - thighs or breasts?"},
        {"edits": [{"action": "add", "name": "lemons", "amount": "1"}], "clarify": None},
    )
    bot, _, _ = _setup(llm)
    sent, _ = _say(bot, "more chicken")
    assert sent == ["Which chicken - thighs or breasts?"]

    _say(bot, "thighs")
    assert "more chicken" in llm.prompts[1]["message"] and "thighs" in llm.prompts[1]["message"]


def test_a_name_matching_two_lines_is_asked_about_not_guessed():
    _bot0, orch0, _ = _setup()
    lines = orch0.state(WEEK).values["grocery_list"].all_lines
    # Two lines sharing a word, as the model would name it loosely.
    word = next(
        w for line in lines for w in line.name.lower().split()
        if len(w) > 3 and sum(w in other.name.lower() for other in lines) > 1
    )
    llm = ScriptedLLM({"edits": [{"action": "remove", "name": word}], "clarify": None})
    bot, _, shown = _setup(llm)
    sent, _ = _say(bot, f"remove the {word}")
    assert sent[0].startswith("Which one")
    assert shown == []


def test_something_not_on_the_list_is_said_back():
    llm = ScriptedLLM({"edits": [{"action": "have", "name": "saffron"}], "clarify": None})
    bot, _, shown = _setup(llm)
    sent, _ = _say(bot, "we have saffron")
    assert "Not on the list: saffron" in sent[0]
    assert shown == []


def test_without_a_waiting_plan_a_message_gets_the_usage():
    bot, _, _ = _setup(ScriptedLLM(), plan=False)
    sent, _ = _say(bot, "add 2 lemons")
    assert "add 2 lemons" in sent[0] and "/note" in sent[0]


def test_without_the_anthropic_key_edits_say_what_is_missing():
    bot, _, _ = _setup(None)
    sent, _ = _say(bot, "add 2 lemons")
    assert "MONICA_ANTHROPIC_API_KEY" in sent[0]


def test_a_title_containing_with_names_one_meal_not_a_replacement():
    """"Roasted Sausages With Chickpeas" once swapped the sausages for a
    chickpea dish - which turned out to be the same recipe."""
    bot, orch, shown = _setup()
    values = orch.state(WEEK).values
    titled = {r.id: r.title for r in values["candidate_recipes"]}
    session = next(
        (s for s in values["plan"].cook_sessions if " with " in titled[s.recipe_id].lower()), None
    )
    if session is None:
        pytest.skip("no planned title contains 'with' this week")
    _say(bot, f"swap {titled[session.recipe_id]}")
    assert _cooks(shown[-1]["plan"])[session.day] != session.recipe_id


def test_swapping_a_meal_for_itself_is_refused():
    bot, orch, shown = _setup()
    values = orch.state(WEEK).values
    session = values["plan"].cook_sessions[0]
    title = next(r.title for r in values["candidate_recipes"] if r.id == session.recipe_id)
    sent, _ = _say(bot, f"swap {session.day:%A} for {title}")
    assert "already" in sent[0]
    assert shown == []
