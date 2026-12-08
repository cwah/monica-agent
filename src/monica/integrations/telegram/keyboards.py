"""Inline keyboard layouts and the callback-data protocol.

Callback data is capped at 64 bytes by Telegram, so it carries an action verb and
a short key only - never a payload. State lives in the LangGraph checkpointer,
keyed by the week.
"""

from __future__ import annotations

from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

SEP = "|"

ACTION_APPROVE = "ok"
ACTION_REJECT = "no"
ACTION_SHOW_PLAN = "plan"
ACTION_SHOW_LIST = "list"
#: Opens the swap menu.
ACTION_SWAP = "swap"
#: Key "<week>:<day>", both ISO dates: swap the cook that covers that day.
ACTION_SWAP_DAY = "sw"
#: Key is the week: Monica chooses which cook to swap.
ACTION_SWAP_AUTO = "sw*"
#: Grocery edits staged for confirmation; the key is a staging token.
ACTION_EDITS_APPLY = "ge+"
ACTION_EDITS_CANCEL = "ge-"
ACTION_CONFIRM_INGEST = "ing+"
ACTION_DISCARD_INGEST = "ing-"
#: Re-import over a recipe already in the library; see `refresh_from_source`.
ACTION_REPLACE_INGEST = "ing~"
ACTION_IMPORT_NYT = "nyt+"
#: Key "ask" asks for confirmation, "go" imports, "no" cancels.
ACTION_IMPORT_ALL_NYT = "nyt*"
#: After dinner. The key is `cooked.Cook.key`: the day and an index, so the cook
#: is found again from the plan even after a restart.
ACTION_COOKED = "ck+"
ACTION_NOT_COOKED = "ck-"
#: /note: the key is a staged-note token; "nt-" cancels a whole group.
ACTION_NOTE_TARGET = "nt+"
ACTION_NOTE_CANCEL = "nt-"
#: Declines the note the after-dinner prompt asked for.
ACTION_NO_NOTES = "nt0"
#: The next photo is of this cooked dish, for the gallery; the key is a token.
ACTION_DISH_PHOTO = "dp+"


def encode(action: str, key: str) -> str:
    data = f"{action}{SEP}{key}"
    if len(data.encode()) > 64:
        raise ValueError(f"callback data too long: {data}")
    return data


def decode(data: str) -> tuple[str, str]:
    action, _, key = data.partition(SEP)
    return action, key


def approval_keyboard(week_start: date, *, can_swap: bool = True) -> InlineKeyboardMarkup:
    """`can_swap` False: nothing is cooked this week, so there is nothing to swap."""
    key = week_start.isoformat()
    rows = [
        [
            InlineKeyboardButton("View plan", callback_data=encode(ACTION_SHOW_PLAN, key)),
            InlineKeyboardButton("View list", callback_data=encode(ACTION_SHOW_LIST, key)),
        ],
    ]
    if can_swap:
        rows.append([InlineKeyboardButton("Swap a meal", callback_data=encode(ACTION_SWAP, key))])
    rows.append(
        [
            InlineKeyboardButton("Approve", callback_data=encode(ACTION_APPROVE, key)),
            InlineKeyboardButton("Reject & replan", callback_data=encode(ACTION_REJECT, key)),
        ]
    )
    return InlineKeyboardMarkup(rows)


def swap_keyboard(week_start: date, cooks: list[tuple[date, str]]) -> InlineKeyboardMarkup:
    """One button per cook, by day and title, plus one to let Monica choose.

    The day rides in the callback, never the recipe id: ids are long enough
    that the 64-byte limit once cut them, and a cut id excluded nothing.
    """
    key = week_start.isoformat()
    rows = [
        [InlineKeyboardButton(
            f"{day:%a} \N{MIDDLE DOT} {title}"[:60],
            callback_data=encode(ACTION_SWAP_DAY, f"{key}:{day.isoformat()}"),
        )]
        for day, title in cooks
    ]
    rows.append([InlineKeyboardButton("Monica picks", callback_data=encode(ACTION_SWAP_AUTO, key))])
    rows.append([InlineKeyboardButton("Back", callback_data=encode(ACTION_SHOW_PLAN, key))])
    return InlineKeyboardMarkup(rows)


def edits_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("Apply", callback_data=encode(ACTION_EDITS_APPLY, token)),
            InlineKeyboardButton("Cancel", callback_data=encode(ACTION_EDITS_CANCEL, token)),
        ]]
    )


def ingestion_keyboard(staging_key: str, *, similar=()) -> InlineKeyboardMarkup:
    """`similar`: titles of library recipes that look like this one. Saving is
    then a decision to keep both - the button says so - and each match gets a
    Replace, for when this is a re-import whose title came out differently."""
    save = "Save anyway" if similar else "Save"
    rows = [
        [
            InlineKeyboardButton(save, callback_data=encode(ACTION_CONFIRM_INGEST, staging_key)),
            InlineKeyboardButton("Discard", callback_data=encode(ACTION_DISCARD_INGEST, staging_key)),
        ]
    ]
    rows += [
        [InlineKeyboardButton(f"Replace {title[:40]}",
                              callback_data=encode(ACTION_REPLACE_INGEST, f"{staging_key}.{i}"))]
        for i, title in enumerate(similar)
    ]
    return InlineKeyboardMarkup(rows)


def dish_photo_keyboard(choices: list[tuple[str, str]], *, label: str | None = None) -> InlineKeyboardMarkup:
    """`choices` is (token, title): one button per recipe the next photo could
    be for. `label` overrides the text of a single button."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label if label and len(choices) == 1 else title[:60],
                              callback_data=encode(ACTION_DISH_PHOTO, token))]
        for token, title in choices
    ])


def replace_keyboard(staging_key: str) -> InlineKeyboardMarkup:
    """For a recipe already in the library: refresh it from this copy, or not."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Replace", callback_data=encode(ACTION_REPLACE_INGEST, staging_key)),
                InlineKeyboardButton("Discard", callback_data=encode(ACTION_DISCARD_INGEST, staging_key)),
            ]
        ]
    )


def nyt_import_keyboard(recipes, *, import_all: int = 0) -> InlineKeyboardMarkup:
    """One button per NYT recipe; the key is its NYT id, which always fits.

    `import_all` adds a first row offering to import every missing recipe. It
    carries no ids - the set is worked out again when confirmed."""
    rows = []
    if import_all > 1:
        rows.append([InlineKeyboardButton(
            f"Import all {import_all}", callback_data=encode(ACTION_IMPORT_ALL_NYT, "ask"))])
    rows += [
        [InlineKeyboardButton(r.title[:60] or r.id, callback_data=encode(ACTION_IMPORT_NYT, r.id))]
        for r in recipes
    ]
    return InlineKeyboardMarkup(rows)


def nyt_import_all_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Yes, import all", callback_data=encode(ACTION_IMPORT_ALL_NYT, "go")),
        InlineKeyboardButton("Cancel", callback_data=encode(ACTION_IMPORT_ALL_NYT, "no")),
    ]])


def cooked_keyboard(cook_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Made it", callback_data=encode(ACTION_COOKED, cook_key)),
        InlineKeyboardButton("Didn't", callback_data=encode(ACTION_NOT_COOKED, cook_key)),
    ]])


def no_notes_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("No notes", callback_data=encode(ACTION_NO_NOTES, "x")),
    ]])


def note_target_keyboard(choices: list[tuple[str, str]], group: str, *, save: bool) -> InlineKeyboardMarkup:
    """`choices` is (token, title). One choice with a note in hand reads "Save";
    several are a pick-one list."""
    if save and len(choices) == 1:
        rows = [[InlineKeyboardButton("Save", callback_data=encode(ACTION_NOTE_TARGET, choices[0][0]))]]
    else:
        rows = [
            [InlineKeyboardButton(title[:60], callback_data=encode(ACTION_NOTE_TARGET, token))]
            for token, title in choices
        ]
    rows.append([InlineKeyboardButton("Cancel", callback_data=encode(ACTION_NOTE_CANCEL, group))])
    return InlineKeyboardMarkup(rows)
