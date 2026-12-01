"""Things Monica is unsure about, raised before the human approves.

Distinct from a `RuleViolation`, which says the plan breaks a household rule. A
concern says the plan may be fine but rests on something shaky - a recipe pool
too small to choose from, an import that looks incomplete - and names what a
human should look at. The run carries on either way; the point is that a plan
built on weak inputs says so, rather than looking exactly like a good one.
"""

from __future__ import annotations

from pydantic import BaseModel


class Concern(BaseModel):
    #: Stable identifier, for counting across weeks.
    code: str
    message: str
    #: What the human should check or do.
    ask: str = ""
