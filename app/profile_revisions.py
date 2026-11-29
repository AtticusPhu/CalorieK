"""Immutable values shared by the profile service and historical editor."""

from dataclasses import dataclass
from datetime import date
from typing import Literal


@dataclass(frozen=True, slots=True)
class RevisionValues:
    gender: str
    birth_date: date
    height_cm: float
    wake_time: str
    sleep_time: str
    awake_multiplier: float
    sleep_multiplier: float
    bmr_formula: str


@dataclass(frozen=True, slots=True)
class ProfilePeriod:
    revision_id: int
    start: date
    end: date | None  # Inclusive. None means no subsequent revision.
    values: RevisionValues

    def covers(self, day: date) -> bool:
        return self.start <= day and (self.end is None or day <= self.end)


@dataclass(frozen=True, slots=True)
class RevisionChange:
    mode: Literal["correct", "insert"]
    source: ProfilePeriod  # The version the user saw, not just its date.
    effective_from: date
    values: RevisionValues


@dataclass(frozen=True, slots=True)
class RevisionPreview:
    change: RevisionChange
    direct_through: date
    first_weight: date
    rebuild_through: date
    prior_dirty_from: date | None
    applies_today: bool
