"""Exact Schema 3 -> 4 mapping. Used only by the offline converter."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from fractions import Fraction
from itertools import zip_longest
import math
from pathlib import Path
import sqlite3
from typing import Any

from app.db.migrations import current_schema_sql, execute_schema, read_schema_version, validate_schema
from app.nutrition import FOOD_NUTRIENT_FIELDS, NUTRIENT_NAMES
from app.timestamps import parse_datetime
from app.version import SCHEMA_VERSION


SOURCE_VERSION = 3
TARGET_VERSION = 4
MAPPING_REVISION = "cal102-3-to-4-1"

# Foreign-key order, including all factual and derived tables.
TABLES = (
    ("schema_version", "version"), ("profile", "id"), ("profile_revisions", "id"),
    ("weight_measurements", "id"), ("foods", "id"), ("food_servings", "id"),
    ("recipes", "id"), ("recipe_items", "id"), ("intake_events", "id"),
    ("exercise_types", "id"), ("exercise_events", "id"), ("calibration_runs", "id"),
    ("daily_metrics_cache", "date"), ("app_settings", "key"), ("recalculation_state", "id"),
)
_OLD_FOOD = ("protein_g", "fiber_g", "fat_g", "carb_g")
_OLD_INTAKE = ("protein_snapshot", "fiber_snapshot", "fat_snapshot", "carb_snapshot")
_MASS_FOOD = tuple(f"{name}_per_100g" for name in NUTRIENT_NAMES)

Issue = dict[str, int | str | bool]


class ConversionError(RuntimeError):
    """Safe, actionable refusal; a database must not be published."""


def source_schema_sql() -> str:
    return Path(__file__).with_name("cal102_schema3.sql").read_text(encoding="utf-8")


def _columns(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    return {row[1]: row[2] for row in connection.execute(f"PRAGMA table_info({table})")}


def _rows(connection: sqlite3.Connection, table: str, key: str) -> Iterator[dict[str, Any]]:
    expected_types = {"INTEGER": int, "REAL": float, "TEXT": str}
    columns = _columns(connection, table)
    for row in connection.execute(f"SELECT * FROM {table} ORDER BY {key}"):
        values = dict(row)
        for column, value in values.items():
            if value is None:
                continue
            if type(value) is not expected_types[columns[column]] or (
                type(value) is float and not math.isfinite(value)
            ):
                raise ConversionError(f"Invalid value type or non-finite value in {table}.{column}.")
        yield values


def _issue(
    issues: list[Issue] | None, table: str, row_id: int, field: str, code: str, proposed: str,
    *, review: bool = True,
) -> None:
    if issues is not None:
        issues.append(dict(table=table, id=row_id, field=field, code=code, proposed=proposed, review=review))


def _legacy_food(row: dict[str, Any], applied_at: str) -> bool:
    if row["is_builtin"] == 1 and row["builtin_key"]:
        return True
    try:
        return parse_datetime(row["created_at"]) < parse_datetime(applied_at)
    except (TypeError, ValueError, OverflowError):
        return False


def _per_100(value: float, basis_amount: float) -> float:
    # Round once, with no intermediate binary64 overflow or underflow.
    try:
        result = float(Fraction(value) * 100 / Fraction(basis_amount))
    except (OverflowError, ZeroDivisionError) as exc:
        raise ConversionError("Legacy nutrient cannot be represented per 100 units.") from exc
    if not math.isfinite(result) or (value != 0 and result == 0):
        raise ConversionError("Legacy nutrient cannot be represented per 100 units.")
    return result


def _legacy_matches(modern: float, old: float, basis: float) -> bool:
    try:
        return math.isclose(modern, _per_100(old, basis), rel_tol=1e-12)
    except ConversionError:
        return False


def _map_food(row: dict[str, Any], applied_at: str, issues: list[Issue] | None) -> None:
    legacy = _legacy_food(row, applied_at)
    for dest, current, previous in zip(FOOD_NUTRIENT_FIELDS, _MASS_FOOD, _OLD_FOOD, strict=True):
        modern, old = row[current], row[previous]
        if modern is not None and row["basis_unit"] == "ml":
            value = None
            _issue(issues, "foods", row["id"], dest, "MASS_VALUE_ON_VOLUME_FOOD", "keep_unknown")
        elif modern is not None:
            value = modern
            if issues is not None:
                if legacy and not _legacy_matches(modern, old, row["basis_amount"]):
                    _issue(issues, "foods", row["id"], dest, "MODERN_WINS", "keep_explicit", review=False)
                elif not legacy and old > 0:
                    _issue(issues, "foods", row["id"], dest, "MODERN_WINS_UNPROVEN_LEGACY", "keep_explicit", review=False)
        elif legacy:
            value = _per_100(old, row["basis_amount"])
        else:
            value = None
            if old > 0:
                _issue(issues, "foods", row["id"], dest, "UNPROVEN_LEGACY_FOOD", "keep_unknown")
        row[dest] = value


def _map_intake(row: dict[str, Any], issues: list[Issue] | None) -> None:
    flag = row["nutrition_complete"]
    if flag is None:
        for current, old in zip(NUTRIENT_NAMES, _OLD_INTAKE, strict=True):
            if row[current] is None:
                row[current] = row[old]
            elif row[current] != row[old]:
                _issue(issues, "intake_events", row["id"], current, "MODERN_WINS", "keep_explicit", review=False)
        row["nutrition_complete"] = int(all(row[name] is not None for name in NUTRIENT_NAMES))
    elif flag == 1 and any(row[name] is None for name in NUTRIENT_NAMES):
        _issue(issues, "intake_events", row["id"], "nutrition_complete", "INCONSISTENT_COMPLETE", "keep_values_mark_incomplete")
        row["nutrition_complete"] = 0
    elif (
        flag == 0 and row["source_type"] in {"FOOD", "RECIPE"}
        and all(row[name] is None for name in NUTRIENT_NAMES)
        and any(row[name] > 0 for name in _OLD_INTAKE)
    ):
        _issue(issues, "intake_events", row["id"], "nutrition_complete", "AMBIGUOUS_CAL12_MATCH", "keep_unknown")
    # Modern partial subtotals, valid complete rows and already repaired rows
    # keep their recorded values. No current food/recipe lookup takes place.


class Mapping:
    def __init__(self, source: sqlite3.Connection) -> None:
        if SCHEMA_VERSION != TARGET_VERSION:
            raise ConversionError("This converter requires the reviewed Schema 4 source tree.")
        source.row_factory = sqlite3.Row
        if read_schema_version(source) != SOURCE_VERSION:
            raise ConversionError("Unsupported source schema; only verified Schema 3 is accepted.")
        validate_schema(source, SOURCE_VERSION, reference_sql=source_schema_sql())
        self.source = source
        self.applied_at = source.execute("SELECT applied_at FROM schema_version WHERE version = 3").fetchone()[0]
        with closing(sqlite3.connect(":memory:")) as fresh:
            execute_schema(fresh, current_schema_sql())
            self.columns = {table: tuple(_columns(fresh, table)) for table, _ in TABLES}
        self.sequences = self._sequence_rows(source)
        if source.execute("""
            SELECT 1 FROM intake_events e
            WHERE (e.source_type = 'FOOD' AND NOT EXISTS (SELECT 1 FROM foods f WHERE f.id = e.source_id))
               OR (e.source_type = 'RECIPE' AND NOT EXISTS (SELECT 1 FROM recipes r WHERE r.id = e.source_id))
               OR (e.source_type = 'CUSTOM' AND e.source_id IS NOT NULL)
            LIMIT 1
        """).fetchone() is not None:
            raise ConversionError("Unsupported intake source reference. No records were dropped or relinked.")
        if source.execute("""
            SELECT 1 FROM recipe_items r JOIN foods f ON f.id = r.food_id
            WHERE r.unit <> f.basis_unit LIMIT 1
        """).fetchone() is not None:
            raise ConversionError("Recipe ingredient unit does not match its food; no dimension conversion is allowed.")

    @staticmethod
    def _sequence_rows(connection: sqlite3.Connection) -> tuple[tuple[str, int], ...]:
        auto_tables = {
            row[0] for row in connection.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'")
            if row[1] and "AUTOINCREMENT" in row[1].upper()
        }
        rows = tuple(tuple(row) for row in connection.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name"))
        by_name = dict(rows)
        if len(by_name) != len(rows) or by_name.keys() - auto_tables:
            raise ConversionError("Invalid SQLite sequence names.")
        for table in auto_tables:
            seq = by_name.get(table, 0)
            maximum = connection.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]
            if type(seq) is not int or seq < max(0, maximum or 0):
                raise ConversionError("Invalid SQLite sequence high-water mark.")
        return rows

    def rows(
        self, table: str, key: str, *, converted_at: str | None = None, issues: list[Issue] | None = None,
    ) -> Iterator[tuple[Any, ...]]:
        for values in _rows(self.source, table, key):
            if table == "foods":
                _map_food(values, self.applied_at, issues)
            elif table == "intake_events":
                _map_intake(values, issues)
            yield tuple(values[name] for name in self.columns[table])
        if table == "schema_version" and converted_at is not None:
            yield TARGET_VERSION, converted_at

    def inspect(self) -> tuple[dict[str, int], list[Issue]]:
        issues: list[Issue] = []
        counts = {
            table: sum(1 for _ in self.rows(table, key, issues=issues))
            for table, key in TABLES
        }
        return counts, issues

    def copy(self, target: sqlite3.Connection, converted_at: str) -> None:
        """Caller owns the transaction; no initialization or seeding is used."""
        execute_schema(target, current_schema_sql())
        for table, key in TABLES:
            columns = self.columns[table]
            target.executemany(
                f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                self.rows(table, key, converted_at=converted_at),
            )
        # Explicit inserts may advance a table only to its max live ID. The
        # source might have issued and deleted a higher ID.
        target.execute("DELETE FROM sqlite_sequence")
        target.executemany("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", self.sequences)

    def verify(self, target: sqlite3.Connection, converted_at: str) -> None:
        validate_schema(target, TARGET_VERSION)
        for table, key in TABLES:
            columns = self.columns[table]
            actual = target.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY {key}")
            for expected, got in zip_longest(self.rows(table, key, converted_at=converted_at), actual):
                if expected is None or got is None or any(
                    type(a) is not type(b) or a != b for a, b in zip(expected, got, strict=True)
                ):
                    raise ConversionError(f"Converted rows do not match the approved mapping for {table}.")
        if self._sequence_rows(target) != self.sequences:
            raise ConversionError("Converted SQLite sequence values do not match the source.")
