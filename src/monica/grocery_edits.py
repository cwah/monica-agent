"""Turn a message about the grocery list into edits the human confirms.

"add 2 lemons", "drop the cilantro", "make the chicken 3 lb", "we have rice".
The model reads the message against the list as it stands and returns
structured edits. That is extraction, and a wrong answer is caught: nothing is
applied until the human taps Apply on the edits read back to them.

Every name that refers to a line already on the list is checked against the
list here, not trusted. When the model cannot tell what was meant, or a name
matches two lines, the answer is a question for the human, not a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .graph.nodes.grocery import find_lines
from .ingestion.normalize import parse_ingredient_line
from .ingestion.web import parse_json
from .integrations.protocols import LLMPort
from .models import EditAction, GroceryEdit, GroceryList

PROMPT = """You edit a household's grocery list from their message.
The list is given as JSON: each order has an index and the date it is placed,
and each line has a name and an amount.

Return ONLY JSON:
{"edits": [{"action": "add" | "remove" | "set" | "have",
            "name": "...", "amount": "..." or null, "order": 0 or null}],
 "clarify": null or "one short question"}

- add: buy something extra. name is the item as said ("lemons"); amount as said
  ("2", "3 lb") or null. order: the index of the order they named, else null.
- remove: take a line off. name EXACTLY as on the list.
- set: change a line's amount. name EXACTLY as on the list; amount required.
- have: they already have it ("we have rice"). name EXACTLY as on the list.
- If the message names something that matches more than one line, or you
  cannot tell what they want, return no edits and ask in "clarify".
- If the message is not about the grocery list at all, return no edits and
  clarify: null.
"""


@dataclass
class Parsed:
    edits: list[GroceryEdit] = field(default_factory=list)
    #: A question to put to the human. Set, there are no edits.
    clarify: str | None = None
    #: Lines the message referred to that are not on the list - said back, so
    #: "we have rice" with no rice on the list is not silently ignored.
    not_on_list: list[str] = field(default_factory=list)


def list_for_prompt(grocery: GroceryList) -> list[dict]:
    return [
        {
            "order": order.index,
            "placed": order.place_on.isoformat(),
            "lines": [
                {"name": line.name, "amount": line.quantity.humanized()} for line in order.lines
            ],
        }
        for order in grocery.orders
    ]


def parse(text: str, grocery: GroceryList, llm: LLMPort) -> Parsed:
    import json

    raw = llm.complete(
        system=PROMPT,
        user=json.dumps({"list": list_for_prompt(grocery), "message": text}),
    )
    data = parse_json(raw)
    if data.get("clarify"):
        return Parsed(clarify=str(data["clarify"]))

    parsed = Parsed()
    for item in data.get("edits") or []:
        try:
            action = EditAction(item.get("action"))
        except ValueError:
            continue
        name = (item.get("name") or "").strip()
        if not name:
            continue
        amount = item.get("amount")
        quantity = parse_ingredient_line(f"{amount} {name}").quantity if amount else None
        order = item.get("order")
        order = order if isinstance(order, int) and 0 <= order < len(grocery.orders) else None

        if action is not EditAction.ADD:
            lines = find_lines(grocery, name)
            if not lines:
                loose = sorted({line.name for line in grocery.all_lines
                                if name.lower() in line.name.lower()})
                if len(loose) > 1:
                    return Parsed(clarify=f"Which one - {_or(loose)}?")
                parsed.not_on_list.append(name)
                continue
            name = lines[0].name
            if action is EditAction.SET and quantity is None:
                return Parsed(clarify=f"How much {name}?")

        parsed.edits.append(GroceryEdit(action=action, name=name, quantity=quantity, order=order, said=text))
    return parsed


def _or(names: list[str]) -> str:
    return ", ".join(names[:-1]) + f" or {names[-1]}" if len(names) > 1 else names[0]
