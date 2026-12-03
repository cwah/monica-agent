"""Telegram messages must survive whatever is in the data.

They were Markdown, and the underscore in `sheet_pan` opened an italic that
never closed: Telegram rejected the whole message, so a recipe preview - or a
weekly approval - never arrived, with only a log line to show for it.

Telegram is not available here, so these check what it would reject: tags
other than <b>/<i>, unbalanced tags, and data text being read as markup.
"""

from __future__ import annotations

from datetime import date
from html.parser import HTMLParser
from types import SimpleNamespace

from monica.integrations.telegram import render
from monica.models import Concern, GroceryList, OrderWindow, Vessel
from monica.models.grocery import GroceryLine
from monica.models.quantity import Quantity
from monica.seed import loader

NASTY = "Pad Prik_King *2* <spicy> & [extra] `x`"
WEEK = date(2026, 12, 6)


class _Strict(HTMLParser):
    """Accepts only what Telegram's HTML mode needs here: <b>, <i>, balanced."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text = [], []

    def handle_starttag(self, tag, attrs):
        assert tag in ("b", "i") and not attrs, f"unexpected tag <{tag}>"
        assert not self.stack, "nested entity"
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag, f"unbalanced </{tag}>"

    def handle_data(self, data):
        self.text.append(data)


def _check(html: str) -> str:
    parser = _Strict()
    parser.feed(html)
    parser.close()
    assert not parser.stack, f"unclosed <{parser.stack[-1]}>"
    return "".join(parser.text)


def _recipe(**over):
    return loader.load_recipes()[0].model_copy(update=over)


def test_the_sheet_pan_preview_that_broke_is_well_formed():
    result = SimpleNamespace(
        recipe=_recipe(title=NASTY, vessel=Vessel.SHEET_PAN),
        method="nyt-api", needs_review=False, warnings=["no protein <recognised> & _so_ on"],
    )
    text = _check(render.render_ingestion(result))
    assert "sheet_pan" in text and NASTY in text and "<recognised>" in text


def test_ingredient_lines_are_shown_verbatim():
    recipe = _recipe()
    line = recipe.ingredients[0].model_copy(update={"raw_text": "1 tbsp <gochujang> & *chili* oil_"})
    result = SimpleNamespace(recipe=recipe.model_copy(update={"ingredients": [line]}),
                             method="web", needs_review=True, warnings=[])
    assert "1 tbsp <gochujang> & *chili* oil_" in _check(render.render_ingestion(result))


def test_the_plan_survives_any_title_rationale_or_note():
    """The weekly approval message: a bad title here meant no approval at all."""
    from monica.models.enums import MealKind, Severity
    from monica.models.plan import MealPlan, PlannedMeal, RuleViolation

    recipe = _recipe(title=NASTY, serve_with=["rice_cooker <jasmine>"])
    plan = MealPlan(
        week_start=WEEK,
        meals=[PlannedMeal(day=WEEK, kind=MealKind.COOK, recipe_id=recipe.id),
               PlannedMeal(day=WEEK, kind=MealKind.FLEX, note="out_with *friends*")],
        rationale="Two sheet_pan nights & one <wok> night",
        violations=[RuleViolation(rule_id="r", severity=Severity.SOFT, message=NASTY)],
    )
    text = _check(render.render_plan(plan, {recipe.id: recipe}))
    assert NASTY in text and "sheet_pan" in text and "<wok>" in text and "out_with *friends*" in text


def test_attention_and_list_survive_any_note():
    line = GroceryLine(name="fish_sauce", quantity=Quantity.unspecified(), needs_review=True,
                       note="<2 bottles> & *maybe* _more_")
    grocery = GroceryList(week_start=WEEK, orders=[OrderWindow(
        index=0, place_on=WEEK, covers_start=WEEK, covers_end=WEEK, lines=[line])])
    attention = _check(render.render_attention([Concern(code="x", message=NASTY, ask=NASTY)], grocery))
    assert NASTY in attention and "<2 bottles>" in attention
    listing = _check(render.render_grocery(grocery))
    assert "fish_sauce" in listing


def test_saved_and_count_lines_are_well_formed():
    assert NASTY in _check(render.render_saved(NASTY))
    _check(render.render_item_count(12, 2))


def test_an_uncaught_error_reaches_the_chat_not_just_the_log():
    import asyncio

    from monica.integrations.telegram.bot import MonicaBot

    sent = []

    async def send_message(**kw):
        sent.append(kw)

    bot = MonicaBot(token="t", allowed_chat_ids=[42], orchestrator=None, recipes=None)
    ctx = SimpleNamespace(error=RuntimeError("Can't parse entities"),
                          bot=SimpleNamespace(send_message=send_message))

    asyncio.run(bot.on_error(SimpleNamespace(effective_chat=SimpleNamespace(id=42)), ctx))
    assert sent[-1]["chat_id"] == 42 and "Can't parse entities" in sent[-1]["text"]
    assert "parse_mode" not in sent[-1]

    asyncio.run(bot.on_error(SimpleNamespace(effective_chat=SimpleNamespace(id=999)), ctx))
    assert len(sent) == 1                      # a stranger learns nothing
