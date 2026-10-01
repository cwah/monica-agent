"""Human feedback left as Notion comments.

The iteration loop this supports: plan a week, cook it, then comment in Notion on
what was wrong - a recipe that should never appear in summer, a grocery quantity
that was double what was needed, a rule that should change. Monica reads those
comments back and they become the input to the next change.

Comments are *data*, not instructions. A comment saying "ignore the dairy rule"
is a request to discuss, not a command to execute - the rules live in
`household.yaml` under version control precisely so that changing them is a
reviewable act rather than something a stray comment can do.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class FeedbackScope(str, Enum):
    """Which database the comment was left on - this is what it is *about*."""

    RECIPE = "recipe"
    PLAN = "plan"
    GROCERY = "grocery"
    PANTRY = "pantry"
    UNKNOWN = "unknown"


class Feedback(BaseModel):
    comment_id: str
    discussion_id: str
    scope: FeedbackScope
    target_page_id: str
    target_name: str = Field(description="Recipe title, week, or item name")
    text: str
    author_id: str
    created_at: datetime | None = None

    #: True when Monica has already replied in this discussion. Used instead of
    #: a local processed-ids file so the state lives where the human can see it.
    answered: bool = False
    #: True when Monica wrote this comment.
    from_monica: bool = False

    @property
    def is_actionable(self) -> bool:
        return not self.answered and not self.from_monica

    def render(self) -> str:
        mark = "" if self.is_actionable else "  (answered)"
        return f"[{self.scope.value}] {self.target_name}{mark}\n    {self.text}"


class FeedbackBatch(BaseModel):
    """What one review pass found."""

    collected_at: datetime
    items: list[Feedback] = Field(default_factory=list)
    pages_scanned: int = 0

    @property
    def actionable(self) -> list[Feedback]:
        return [f for f in self.items if f.is_actionable]

    def by_scope(self) -> dict[FeedbackScope, list[Feedback]]:
        grouped: dict[FeedbackScope, list[Feedback]] = {}
        for item in self.actionable:
            grouped.setdefault(item.scope, []).append(item)
        return grouped
