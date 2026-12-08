"""Runtime configuration, loaded from environment / .env.

Secrets never appear in the seed files or in Notion - only here.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="MONICA_", extra="ignore"
    )

    # -- Telegram --------------------------------------------------------
    telegram_bot_token: str = ""
    #: Only these chat ids may drive the bot. Empty means "refuse everyone",
    #: which is the safe default for a bot that can spend money.
    telegram_allowed_chat_ids: list[int] = Field(default_factory=list)

    # -- Notion ----------------------------------------------------------
    notion_token: str = ""
    notion_recipes_db: str = ""
    notion_pantry_db: str = ""
    notion_plans_db: str = ""
    notion_grocery_db: str = ""

    # -- Google Calendar -------------------------------------------------
    google_credentials_path: Path = Path("credentials.json")
    google_token_path: Path = Path("token.json")
    google_calendar_ids: list[str] = Field(default_factory=lambda: ["primary"])

    # -- NYT Cooking -----------------------------------------------------
    #: The user's own NYT-S session cookie, for reading their own private notes.
    #: Expires every few weeks; a 401 from the API means re-paste it.
    nyt_cookie: str = ""
    #: The Recipe Box folder whose recipes belong in Monica ("On Rotation").
    #: /nyt lists the ones not yet in the library. Empty turns that check off.
    #: The id is in the folder's URL: cooking.nytimes.com/.../collections/<id>
    nyt_collection_id: int | None = None

    @field_validator("nyt_collection_id", mode="before")
    @classmethod
    def _blank_is_off(cls, value):
        # .env.example ships the key empty; that means "off", not a crash.
        return None if isinstance(value, str) and not value.strip() else value

    # -- LLM -------------------------------------------------------------
    anthropic_api_key: str = ""
    planning_model: str = "claude-opus-5"
    #: Vision and bulk parsing run on the cheaper model.
    parsing_model: str = "claude-haiku-4-5-20251001"

    # -- Schedule (scripts/run_monica.py) ---------------------------------
    #: The weekly plan goes out on this day, early enough to approve before the
    #: first order (Sunday). A day name, because the scheduler numbers weekdays
    #: from Sunday and household.yaml numbers them from Monday.
    plan_day: str = "friday"
    plan_time: str = "09:00"
    #: The daily health check and approval reminder.
    check_time: str = "08:00"
    #: On cook nights, ask whether dinner happened and for notes. Blank turns
    #: the question off.
    cook_check_time: str = "20:30"
    #: On cook nights, before dinner, ask for a photo of a dish that has no
    #: gallery photo yet. Blank turns the reminder off.
    dish_photo_time: str = "17:30"
    #: Every rule is about the clock on the wall at home, and an always-on
    #: machine is often set to UTC.
    timezone: str = "America/Los_Angeles"

    # -- Persistence -----------------------------------------------------
    #: The approval interrupt can last hours, so the checkpointer must outlive
    #: the process. SQLite is the smallest thing that satisfies that.
    checkpoint_db: Path = Path("checkpoints.sqlite")

    @property
    def has_nyt(self) -> bool:
        return bool(self.nyt_cookie)

    @property
    def has_notion(self) -> bool:
        return bool(self.notion_token and self.notion_recipes_db)

    @property
    def has_telegram(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_allowed_chat_ids)


settings = Settings()
