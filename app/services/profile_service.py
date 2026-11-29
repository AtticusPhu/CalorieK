"""Profile and effective-dated profile revision operations."""

from __future__ import annotations

import math
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any

from app.db.database import (
    Database,
    normalize_date,
    normalize_datetime,
    now_iso,
    row_to_dict,
)
from app.profile_revisions import ProfilePeriod, RevisionChange, RevisionPreview, RevisionValues
from app.services.fact_dates import (
    active_profile_anchor, cached_calculation_horizon, validate_actual_day, validate_initial_anchor,
)


def _gender(value: str) -> str:
    normalized = value.strip().lower()
    aliases = {"m": "male", "男": "male", "f": "female", "女": "female"}
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"male", "female"}:
        raise ValueError("gender must be 'male' or 'female'")
    return normalized


def _clock(value: str) -> str:
    try:
        parsed = time.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid time: {value!r}") from exc
    return parsed.isoformat(timespec="minutes")


def _daily_schedule(wake_time: str, sleep_time: str) -> tuple[str, str]:
    """Normalize and validate the two boundaries of a daily schedule.

    A schedule with identical boundaries is ambiguous (zero awake hours or
    twenty-four awake hours).  Keep this validation in the persistence layer
    so an invalid revision is rejected before any profile data is written.
    """

    wake_value = _clock(wake_time)
    sleep_value = _clock(sleep_time)
    # Baseline integration treats these as local wall-clock boundaries and
    # deliberately ignores any offset attached to a ``time`` value.  Mirror
    # that rule here so values such as 07:00+08:00 and 07:00+09:00 cannot
    # evade persistence validation and fail only during later calculation.
    wake_clock = time.fromisoformat(wake_value).replace(tzinfo=None)
    sleep_clock = time.fromisoformat(sleep_value).replace(tzinfo=None)
    if wake_clock == sleep_clock:
        raise ValueError("wake_time and sleep_time must differ")
    return wake_value, sleep_value


def _positive_number(value: float, label: str) -> float:
    normalized = float(value)
    if not math.isfinite(normalized) or normalized <= 0:
        raise ValueError(f"{label} must be a finite positive number")
    return normalized


def _stored_values(row: dict[str, Any]) -> RevisionValues:
    return RevisionValues(row["gender"], date.fromisoformat(row["birth_date"]), row["height_cm"],
                          row["wake_time"], row["sleep_time"], row["awake_multiplier"],
                          row["sleep_multiplier"], row["bmr_formula"])


def _validated_values(values: RevisionValues, original: RevisionValues, day: date) -> RevisionValues:
    if values.birth_date > day:
        raise ValueError("出生日期不能晚于该版本的生效日。")
    if not values.bmr_formula.strip():
        raise ValueError("bmr_formula must not be empty")
    wake, sleep = _daily_schedule(values.wake_time, values.sleep_time)
    return replace(
        values, gender=_gender(values.gender), height_cm=_positive_number(values.height_cm, "height_cm"),
        awake_multiplier=_positive_number(values.awake_multiplier, "awake_multiplier"),
        sleep_multiplier=_positive_number(values.sleep_multiplier, "sleep_multiplier"),
        wake_time=values.wake_time if values.wake_time == original.wake_time else wake,
        sleep_time=values.sleep_time if values.sleep_time == original.sleep_time else sleep,
    )


class ProfileService:
    def __init__(self, database: Database) -> None:
        self.db = database

    def is_initialized(self) -> bool:
        with self.db.connection() as connection:
            return connection.execute("SELECT 1 FROM profile WHERE id = 1").fetchone() is not None

    def create_profile(
        self,
        *,
        gender: str,
        birth_date: date | str,
        height_cm: float,
        current_weight_kg: float,
        wake_time: str = "07:00",
        sleep_time: str = "23:00",
        awake_multiplier: float = 1.20,
        sleep_multiplier: float = 0.95,
        note: str | None = None,
        bmr_formula: str = "mifflin_st_jeor",
        effective_from: date | datetime | str | None = None,
        measured_at: datetime | date | str | None = None,
    ) -> int:
        """Create the singleton profile, its first revision, and a real weight fact."""

        gender_value = _gender(gender)
        birth_value = normalize_date(birth_date)
        height_value = _positive_number(height_cm, "height_cm")
        weight_value = _positive_number(current_weight_kg, "current_weight_kg")
        awake_value = _positive_number(awake_multiplier, "awake_multiplier")
        sleep_multiplier_value = _positive_number(
            sleep_multiplier, "sleep_multiplier"
        )
        wake_value, sleep_value = _daily_schedule(wake_time, sleep_time)
        occurred_at, measured_date = normalize_datetime(measured_at)
        revision_date = normalize_date(effective_from or measured_date)
        if birth_value > min(measured_date, revision_date):
            raise ValueError("birth_date cannot be after the initial effective date")
        formula_value = str(bmr_formula).strip()
        if not formula_value:
            raise ValueError("bmr_formula must not be empty")
        timestamp = now_iso()

        with self.db.transaction() as connection:
            if connection.execute("SELECT 1 FROM profile WHERE id = 1").fetchone():
                raise ValueError("profile is already initialized")
            validate_initial_anchor(connection, measured_date, revision_date)
            connection.execute(
                "INSERT INTO profile(id, gender, birth_date, note, created_at, updated_at) "
                "VALUES (1, ?, ?, ?, ?, ?)",
                (gender_value, birth_value, note, timestamp, timestamp),
            )
            connection.execute(
                """
                INSERT INTO profile_revisions(
                    profile_id, effective_from, gender, birth_date, height_cm,
                    wake_time, sleep_time, awake_multiplier, sleep_multiplier,
                    bmr_formula, created_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    revision_date,
                    gender_value,
                    birth_value,
                    height_value,
                    wake_value,
                    sleep_value,
                    awake_value,
                    sleep_multiplier_value,
                    formula_value,
                    timestamp,
                ),
            )
            cursor = connection.execute(
                """
                INSERT INTO weight_measurements(
                    occurred_at, local_date, weight_kg, anchor, note,
                    created_at, updated_at, active
                ) VALUES (?, ?, ?, 'AUTO', ?, ?, ?, 1)
                """,
                (
                    occurred_at,
                    measured_date,
                    weight_value,
                    "Initial profile weight",
                    timestamp,
                    timestamp,
                ),
            )
            self.db.mark_dirty(min(revision_date, measured_date), connection=connection)
            return int(cursor.lastrowid)

    def get_profile(
        self, *, connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        with (nullcontext(connection) if connection is not None else self.db.connection()) as connection:
            row = connection.execute("SELECT * FROM profile WHERE id = 1").fetchone()
        return row_to_dict(row)

    def get_current_profile(
        self, *, connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        profile = self.get_profile(connection=connection)
        if profile is None:
            return None
        revision = (
            self.get_revision_for_date(date.today(), connection=connection)
            or self.get_latest_revision(connection=connection)
        )
        if revision:
            profile.update(revision)
            profile["profile_id"] = 1
        return profile

    def get_revision_for_date(
        self, value: date | datetime | str, *, connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        target = normalize_date(value)
        with (nullcontext(connection) if connection is not None else self.db.connection()) as connection:
            row = connection.execute(
                "SELECT * FROM profile_revisions "
                "WHERE profile_id = 1 AND effective_from <= ? "
                "ORDER BY effective_from DESC, id DESC LIMIT 1",
                (target,),
            ).fetchone()
        return row_to_dict(row)

    def get_latest_revision(
        self, *, connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        with (nullcontext(connection) if connection is not None else self.db.connection()) as connection:
            row = connection.execute(
                "SELECT * FROM profile_revisions WHERE profile_id = 1 "
                "ORDER BY effective_from DESC, id DESC LIMIT 1"
            ).fetchone()
        return row_to_dict(row)

    def list_revisions(self, *, connection: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with (nullcontext(connection) if connection is not None else self.db.connection()) as connection:
            rows = connection.execute(
                "SELECT * FROM profile_revisions WHERE profile_id = 1 "
                "ORDER BY effective_from, id"
            ).fetchall()
        return [dict(row) for row in rows]

    def revision_periods(self, *, connection: sqlite3.Connection | None = None) -> tuple[ProfilePeriod, ...]:
        rows = self.list_revisions(connection=connection)
        return tuple(ProfilePeriod(
            row["id"], date.fromisoformat(row["effective_from"]),
            date.fromisoformat(rows[i + 1]["effective_from"]) - timedelta(days=1) if i + 1 < len(rows) else None,
            _stored_values(row),
        ) for i, row in enumerate(rows))

    def _plan_revision(
        self, connection: sqlite3.Connection, change: RevisionChange, pending_through: date | None = None,
    ) -> RevisionPreview:
        day, values = change.effective_from, change.values
        validate_actual_day(day.isoformat())
        periods = self.revision_periods(connection=connection)
        if not periods or self.get_profile(connection=connection) is None:
            raise ValueError("没有有效的个人资料版本。")
        if day < periods[0].start:
            raise ValueError("不能在首个资料版本之前新增版本或移动首个生效日。")
        source = next((period for period in periods if period.covers(day)), None)
        if change.mode == "insert" and source is not None and source.start == day:
            raise ValueError("该生效日期已有版本。如需修正，请明确选择该版本。")
        if source is None or source != change.source:
            raise ValueError("所选资料版本或有效范围已变化，请重新载入并预览。")
        if change.mode not in ("correct", "insert") or (change.mode == "correct" and day != source.start):
            raise ValueError("修正不能更改原版本的生效日期。")
        if values.bmr_formula != source.values.bmr_formula:
            raise ValueError("不支持在历史资料中更换计算公式。")
        values = _validated_values(values, source.values, day)
        if change.mode == "correct" and values == source.values:
            raise ValueError("所选资料版本没有修改。")
        first_weight = active_profile_anchor(connection, periods[0].start.isoformat())
        today = date.today()
        horizon = cached_calculation_horizon(connection, today)
        if pending_through is not None:
            horizon = max(horizon, pending_through)
        prior_dirty = self.db.get_dirty_from_date(connection=connection)
        return RevisionPreview(replace(change, values=values), min(source.end or horizon, horizon),
                               first_weight, horizon, date.fromisoformat(prior_dirty) if prior_dirty else None,
                               source.covers(today))

    def preview_revision(self, change: RevisionChange, *, pending_through: date | None = None) -> RevisionPreview:
        with self.db.connection() as connection:
            connection.execute("BEGIN")  # One read snapshot across revisions, coverage and horizon.
            return self._plan_revision(connection, change, pending_through)

    def save_revision(self, preview: RevisionPreview, *, pending_through: date | None = None) -> int:
        with self.db.transaction() as connection:
            if self._plan_revision(connection, preview.change, pending_through) != preview:
                raise ValueError("资料、称重锚点或待重算范围已变化，请重新预览。")
            return self._write_revision(connection, preview)

    def _write_revision(self, connection: sqlite3.Connection, preview: RevisionPreview) -> int:
        change = preview.change
        v = change.values
        fields = (v.gender, v.birth_date.isoformat(), v.height_cm, v.wake_time, v.sleep_time,
                  v.awake_multiplier, v.sleep_multiplier)
        if change.mode == "correct":
            revision_id = change.source.revision_id
            updated = connection.execute(
                "UPDATE profile_revisions SET gender=?, birth_date=?, height_cm=?, wake_time=?, "
                "sleep_time=?, awake_multiplier=?, sleep_multiplier=? WHERE profile_id=1 AND id=? AND effective_from=?",
                (*fields, revision_id, change.effective_from.isoformat()),
            )
            if updated.rowcount != 1:
                raise ValueError("所选版本不存在；未保存。")
        else:
            inserted = connection.execute(
                "INSERT INTO profile_revisions(profile_id, gender, birth_date, height_cm, wake_time, "
                "sleep_time, awake_multiplier, sleep_multiplier, bmr_formula, effective_from, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*fields, v.bmr_formula, change.effective_from.isoformat(), now_iso()),
            )
            revision_id = int(inserted.lastrowid)
        if preview.applies_today:
            connection.execute(
                "UPDATE profile SET gender=?, birth_date=?, updated_at=? WHERE id=1 AND (gender<>? OR birth_date<>?)",
                (v.gender, v.birth_date.isoformat(), now_iso(), v.gender, v.birth_date.isoformat()),
            )
        self.db.mark_dirty(change.effective_from, connection=connection)
        return revision_id

    def update_profile(
        self,
        *,
        effective_from: date | datetime | str | None = None,
        gender: str | None = None,
        birth_date: date | str | None = None,
        height_cm: float | None = None,
        wake_time: str | None = None,
        sleep_time: str | None = None,
        awake_multiplier: float | None = None,
        sleep_multiplier: float | None = None,
        bmr_formula: str | None = None,
        note: str | None = None,
        update_note: bool = False,
        insert_only: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> int | None:
        """Update current metadata and append/replace an effective-day revision.

        Settings retain their same-day upsert. A historical date can only
        insert a new boundary here; correction requires an explicitly selected version.
        A supplied connection participates in the caller's transaction, including
        reads and dirty/cache writes; this method never commits or closes it.
        """

        target_date = normalize_date(effective_from or date.today())
        day = date.fromisoformat(target_date)
        changes: dict[str, Any] = dict(gender=gender, height_cm=height_cm, wake_time=wake_time, sleep_time=sleep_time,
                                       awake_multiplier=awake_multiplier, sleep_multiplier=sleep_multiplier)
        if birth_date is not None:
            changes["birth_date"] = date.fromisoformat(normalize_date(birth_date))
        if bmr_formula is not None:
            changes["bmr_formula"] = bmr_formula.strip()
        changes = {name: value for name, value in changes.items() if value is not None}
        revision_id: int | None = None
        with (nullcontext(connection) if connection is not None else self.db.transaction()) as connection:
            current = self.get_revision_for_date(day, connection=connection)
            profile = self.get_profile(connection=connection)
            if profile is None or (current is None and self.get_latest_revision(connection=connection) is None):
                raise LookupError("profile is not initialized")
            if current is None:
                raise ValueError("不能在首个资料版本之前新增版本。")
            original = _stored_values(current)
            v = _validated_values(replace(original, **changes), original, day)
            if insert_only or day != date.today():
                if not changes:
                    raise ValueError("at least one revision field must be provided")
                if update_note or note is not None:
                    raise ValueError("备注不是历史版本字段，请在当前资料中修改。")
                base = next(p for p in self.revision_periods(connection=connection) if p.covers(day))
                change = RevisionChange("insert", base, day, v)
                return self._write_revision(connection, self._plan_revision(connection, change))
            timestamp = now_iso()
            connection.execute(
                "UPDATE profile SET gender = ?, birth_date = ?, note = ?, updated_at = ? "
                "WHERE id = 1",
                (
                    v.gender,
                    v.birth_date.isoformat(),
                    note if update_note or note is not None else profile["note"],
                    timestamp,
                ),
            )
            if changes:
                connection.execute(
                    """
                    INSERT INTO profile_revisions(
                        profile_id, effective_from, gender, birth_date, height_cm,
                        wake_time, sleep_time, awake_multiplier, sleep_multiplier,
                        bmr_formula, created_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id, effective_from) DO UPDATE SET
                        gender = excluded.gender,
                        birth_date = excluded.birth_date,
                        height_cm = excluded.height_cm,
                        wake_time = excluded.wake_time,
                        sleep_time = excluded.sleep_time,
                        awake_multiplier = excluded.awake_multiplier,
                        sleep_multiplier = excluded.sleep_multiplier,
                        bmr_formula = excluded.bmr_formula,
                        created_at = excluded.created_at
                    """,
                    (
                        target_date,
                        v.gender, v.birth_date.isoformat(), v.height_cm, v.wake_time, v.sleep_time,
                        v.awake_multiplier, v.sleep_multiplier, v.bmr_formula,
                        timestamp,
                    ),
                )
                revision_id = int(
                    connection.execute(
                        "SELECT id FROM profile_revisions "
                        "WHERE profile_id = 1 AND effective_from = ?",
                        (target_date,),
                    ).fetchone()[0]
                )
                self.db.mark_dirty(target_date, connection=connection)
        return revision_id

    def add_revision(self, **values: Any) -> int:
        result = self.update_profile(insert_only=True, **values)
        if result is None:
            raise ValueError("at least one revision field must be provided")
        return result

    @staticmethod
    def age_on(birth_date: date | str, on_date: date | str | None = None) -> int:
        born = date.fromisoformat(normalize_date(birth_date))
        target = date.fromisoformat(normalize_date(on_date or date.today()))
        if born > target:
            raise ValueError("birth date cannot be after target date")
        return target.year - born.year - ((target.month, target.day) < (born.month, born.day))
