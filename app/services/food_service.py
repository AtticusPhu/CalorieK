"""Food catalogue and immutable-nutrition intake snapshots."""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime
from typing import Any

from app.db.database import Database, now_iso, row_to_dict
from app.intake_edits import CustomIntakeEdit, IntakeSnapshotEdit
from app.nutrition import (
    FOOD_NUTRIENT_FIELDS, NUTRIENT_NAMES, IntakePortion, NutrientValues, NutritionContribution,
    food_contribution, intake_contribution, optional_nutrient,
)
from app.services.fact_dates import set_fact_active, validate_fact_change
from app.services.intake_snapshot import save_source_snapshot
from app.timestamps import preserve_or_normalize_event_update


MEAL_TYPES = frozenset({"BREAKFAST", "LUNCH", "DINNER", "SNACK", "OTHER"})


def _finite_number(value: float, label: str, *, positive: bool = False) -> float:
    normalized = float(value)
    if not math.isfinite(normalized) or (normalized <= 0 if positive else normalized < 0):
        condition = "positive" if positive else "non-negative"
        raise ValueError(f"{label} must be a finite {condition} number")
    return normalized


def food_energy_kj(food: dict[str, Any], base_amount: float) -> float:
    return _finite_number(float(food["kj"]) * (base_amount / float(food["basis_amount"])), "kj")


def normalize_meal_type(value: str | None) -> str:
    if value is None:
        return "OTHER"
    normalized = value.strip().upper()
    aliases = {
        "早餐": "BREAKFAST",
        "午餐": "LUNCH",
        "晚餐": "DINNER",
        "零食": "SNACK",
        "其他": "OTHER",
        "其它": "OTHER",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in MEAL_TYPES:
        raise ValueError(f"invalid meal type: {value!r}")
    return normalized


class FoodService:
    def __init__(self, database: Database) -> None:
        self.db = database

    def create_food(
        self,
        *,
        name: str,
        category: str,
        basis_unit: str,
        kj: float,
        basis_amount: float = 100,
        brand: str | None = None,
        default_serving: float | None = None,
        is_favorite: bool = False,
        data_source: str = "user",
        source_version: str = "user-v1",
        protein_g_per_100_basis: float | None = None,
        fiber_g_per_100_basis: float | None = None,
        fat_g_per_100_basis: float | None = None,
        carbs_g_per_100_basis: float | None = None,
    ) -> int:
        name_value = name.strip()
        category_value = category.strip()
        unit_value = basis_unit.strip().lower()
        if not name_value or not category_value:
            raise ValueError("food name and category must not be empty")
        if unit_value not in {"g", "ml"}:
            raise ValueError("basis_unit must be 'g' or 'ml'")
        basis_value = _finite_number(basis_amount, "basis_amount", positive=True)
        kj_value = _finite_number(kj, "kj")
        serving_value = (
            _finite_number(default_serving, "default_serving", positive=True)
            if default_serving is not None
            else basis_value
        )
        composition = NutrientValues(protein_g_per_100_basis, fiber_g_per_100_basis, fat_g_per_100_basis, carbs_g_per_100_basis)
        timestamp = now_iso()
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO foods(
                    builtin_key, name, category, brand, basis_amount, basis_unit,
                    kj, default_serving,
                    is_builtin, is_favorite, user_modified, data_source,
                    source_version, created_at, updated_at, active,
                    protein_g_per_100_basis, fiber_g_per_100_basis, fat_g_per_100_basis, carbs_g_per_100_basis
                ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, 0, ?, 1, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    name_value,
                    category_value,
                    brand.strip() if brand else None,
                    basis_value,
                    unit_value,
                    kj_value,
                    serving_value,
                    int(is_favorite),
                    data_source,
                    source_version,
                    timestamp,
                    timestamp,
                    *composition.as_tuple(),
                ),
            )
            food_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO food_servings(
                    food_id, name, serving_amount, serving_unit, base_amount,
                    created_at, updated_at, active
                ) VALUES (?, '默认份', 1, 'serving', ?, ?, ?, 1)
                """,
                (food_id, serving_value, timestamp, timestamp),
            )
            return food_id

    def get_food(self, food_id: int, *, include_inactive: bool = True) -> dict[str, Any] | None:
        sql = "SELECT * FROM foods WHERE id = ?"
        parameters: tuple[Any, ...] = (food_id,)
        if not include_inactive:
            sql += " AND active = 1"
        with self.db.connection() as connection:
            row = connection.execute(sql, parameters).fetchone()
        return row_to_dict(row)

    def list_foods(
        self,
        *,
        include_inactive: bool = False,
        query: str | None = None,
        favorites_only: bool = False,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if not include_inactive:
            clauses.append("active = 1")
        if query:
            clauses.append("(name LIKE ? OR COALESCE(brand, '') LIKE ?)")
            pattern = f"%{query.strip()}%"
            parameters.extend((pattern, pattern))
        if favorites_only:
            clauses.append("is_favorite = 1")
        if category:
            clauses.append("category = ?")
            parameters.append(category)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM foods" + where + " ORDER BY is_favorite DESC, name, id",
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_recent_foods(self, *, limit: int = 10) -> list[dict[str, Any]]:
        """Return active foods ordered by their latest active intake event."""

        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        with self.db.connection() as connection:
            rows = connection.execute(
                """
                SELECT f.*, MAX(e.occurred_at COLLATE CALORIEK_LOCAL) AS last_used_at
                FROM foods f
                JOIN intake_events e
                  ON e.source_type = 'FOOD' AND e.source_id = f.id AND e.active = 1
                WHERE f.active = 1
                GROUP BY f.id
                ORDER BY last_used_at COLLATE CALORIEK_LOCAL DESC, f.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_food(self, food_id: int, **changes: Any) -> None:
        """Update food data without changing its persisted physical dimension."""
        allowed = {
            "name",
            "category",
            "brand",
            "basis_amount",
            "basis_unit",
            "kj",
            "default_serving",
            "is_favorite",
            "data_source",
            "source_version",
        }
        allowed.update(FOOD_NUTRIENT_FIELDS)
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"unsupported food fields: {sorted(unknown)}")
        if not changes:
            return
        current = self.get_food(food_id)
        if current is None:
            raise LookupError(f"food {food_id} does not exist")
        normalized: dict[str, Any] = dict(changes)
        for name in FOOD_NUTRIENT_FIELDS:
            if name in normalized:
                normalized[name] = optional_nutrient(normalized[name])
        for field in ("name", "category"):
            if field in normalized:
                normalized[field] = str(normalized[field]).strip()
                if not normalized[field]:
                    raise ValueError(f"food {field} must not be empty")
        if "brand" in normalized:
            normalized["brand"] = str(normalized["brand"]).strip() or None
        if "basis_unit" in normalized:
            basis_unit = str(normalized.pop("basis_unit")).lower()
            if basis_unit not in {"g", "ml"}:
                raise ValueError("basis_unit must be 'g' or 'ml'")
            if basis_unit != current["basis_unit"]:
                raise ValueError(
                    "basis_unit cannot be changed for an existing food; "
                    "create a new food to use a different unit"
                )
            # Same-unit submissions are valid, but never write the immutable
            # field. This protects servings and recipe items for every food.
        if "basis_amount" in normalized:
            normalized["basis_amount"] = _finite_number(
                normalized["basis_amount"], "basis_amount", positive=True
            )
        if "kj" in normalized:
            normalized["kj"] = _finite_number(normalized["kj"], "kj")
        if "default_serving" in normalized and normalized["default_serving"] is not None:
            normalized["default_serving"] = _finite_number(
                normalized["default_serving"], "default_serving", positive=True
            )
        if "is_favorite" in normalized:
            normalized["is_favorite"] = int(bool(normalized["is_favorite"]))
        if not normalized:
            return
        assignments = [f"{field} = ?" for field in normalized]
        values = list(normalized.values())
        assignments.extend(("user_modified = 1", "updated_at = ?"))
        values.extend((now_iso(), food_id))
        with self.db.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE foods SET {', '.join(assignments)} WHERE id = ?", values
            )
            if cursor.rowcount != 1:
                raise LookupError(f"food {food_id} does not exist")
            if "default_serving" in normalized:
                default_value = normalized["default_serving"]
                if default_value is None:
                    connection.execute(
                        """
                        UPDATE food_servings
                        SET active = 0, updated_at = ?
                        WHERE food_id = ? AND name = '默认份'
                        """,
                        (now_iso(), food_id),
                    )
                else:
                    timestamp = now_iso()
                    connection.execute(
                        """
                        INSERT INTO food_servings(
                            food_id, name, serving_amount, serving_unit,
                            base_amount, created_at, updated_at, active
                        ) VALUES (?, '默认份', 1, 'serving', ?, ?, ?, 1)
                        ON CONFLICT(food_id, name) DO UPDATE SET
                            serving_amount = 1,
                            serving_unit = 'serving',
                            base_amount = excluded.base_amount,
                            updated_at = excluded.updated_at,
                            active = 1
                        """,
                        (food_id, default_value, timestamp, timestamp),
                    )

    def soft_delete_food(self, food_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE foods SET active = 0, user_modified = 1, updated_at = ? "
                "WHERE id = ?",
                (now_iso(), food_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"food {food_id} does not exist")

    def restore_food(self, food_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE foods SET active = 1, updated_at = ? WHERE id = ?",
                (now_iso(), food_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"food {food_id} does not exist")

    def add_serving(
        self,
        food_id: int,
        *,
        name: str,
        base_amount: float,
        serving_amount: float = 1,
        serving_unit: str = "serving",
    ) -> int:
        if self.get_food(food_id, include_inactive=False) is None:
            raise LookupError(f"active food {food_id} does not exist")
        name_value = name.strip()
        unit_value = serving_unit.strip()
        if not name_value or not unit_value:
            raise ValueError("serving name and unit must not be empty")
        base_value = _finite_number(base_amount, "base_amount", positive=True)
        serving_value = _finite_number(
            serving_amount, "serving_amount", positive=True
        )
        timestamp = now_iso()
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO food_servings(
                    food_id, name, serving_amount, serving_unit, base_amount,
                    created_at, updated_at, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    food_id,
                    name_value,
                    serving_value,
                    unit_value,
                    base_value,
                    timestamp,
                    timestamp,
                ),
            )
            return int(cursor.lastrowid)

    def get_serving(
        self, serving_id: int, *, include_inactive: bool = True
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM food_servings WHERE id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        with self.db.connection() as connection:
            row = connection.execute(sql, (serving_id,)).fetchone()
        return row_to_dict(row)

    def list_servings(self, food_id: int, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM food_servings WHERE food_id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        sql += " ORDER BY id"
        with self.db.connection() as connection:
            rows = connection.execute(sql, (food_id,)).fetchall()
        return [dict(row) for row in rows]

    def update_serving(self, serving_id: int, **changes: Any) -> None:
        allowed = {"name", "base_amount", "serving_amount", "serving_unit"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"unsupported serving fields: {sorted(unknown)}")
        if not changes:
            return
        if self.get_serving(serving_id) is None:
            raise LookupError(f"serving {serving_id} does not exist")
        normalized = dict(changes)
        if "name" in normalized:
            normalized["name"] = str(normalized["name"]).strip()
            if not normalized["name"]:
                raise ValueError("serving name must not be empty")
        if "serving_unit" in normalized:
            normalized["serving_unit"] = str(normalized["serving_unit"]).strip()
            if not normalized["serving_unit"]:
                raise ValueError("serving_unit must not be empty")
        for field in ("base_amount", "serving_amount"):
            if field in normalized:
                normalized[field] = _finite_number(
                    normalized[field], field, positive=True
                )
        assignments = [f"{field} = ?" for field in normalized]
        values = list(normalized.values())
        assignments.append("updated_at = ?")
        values.extend((now_iso(), serving_id))
        with self.db.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE food_servings SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            if cursor.rowcount != 1:
                raise LookupError(f"serving {serving_id} does not exist")

    def soft_delete_serving(self, serving_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE food_servings SET active = 0, updated_at = ? WHERE id = ?",
                (now_iso(), serving_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"serving {serving_id} does not exist")

    def restore_serving(self, serving_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE food_servings SET active = 1, updated_at = ? WHERE id = ?",
                (now_iso(), serving_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"serving {serving_id} does not exist")

    @staticmethod
    def resolve_intake_portion(
        connection: sqlite3.Connection,
        food_id: int,
        *,
        amount: float,
        unit: str | None,
        serving_id: int | None,
    ) -> IntakePortion:
        row = connection.execute("SELECT * FROM foods WHERE id = ? AND active = 1", (food_id,)).fetchone()
        if row is None:
            raise LookupError(f"active food {food_id} does not exist")
        food = dict(row)
        if not food["name"].strip() or food["basis_unit"] not in ("g", "ml"):
            raise ValueError("食品缺少有效名称或计量单位")
        _finite_number(food["basis_amount"], "basis_amount", positive=True)
        amount_value = _finite_number(amount, "amount", positive=True)
        if serving_id is not None:
            serving = connection.execute(
                "SELECT * FROM food_servings WHERE id = ? AND food_id = ? AND active = 1",
                (serving_id, food_id),
            ).fetchone()
            if serving is None:
                raise LookupError(f"serving {serving_id} does not exist for food {food_id}")
            unit_value = str(serving["serving_unit"])
            if not unit_value.strip() or (unit is not None and unit != unit_value):
                raise ValueError("所选份量单位已变化，请重新选择")
            base_amount = amount_value * _finite_number(serving["base_amount"], "base_amount", positive=True)
            base_amount /= _finite_number(serving["serving_amount"], "serving_amount", positive=True)
        else:
            unit_value = (unit or food["basis_unit"]).lower()
            if unit_value != food["basis_unit"]:
                raise ValueError(f"food {food_id} is measured in {food['basis_unit']}, not {unit_value}")
            base_amount = amount_value
        return IntakePortion(
            name=food["name"], amount=amount_value, unit=unit_value,
            energy_kj=food_energy_kj(food, base_amount), composition=food_contribution(food, base_amount),
        )

    def preview_food_intake(
        self, food_id: int, *, amount: float, unit: str | None = None, serving_id: int | None = None,
    ) -> IntakePortion:
        with self.db.connection() as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            return self.resolve_intake_portion(connection, food_id, amount=amount, unit=unit, serving_id=serving_id)

    def calculate_nutrition(self, food_id: int, amount: float, *, unit: str | None = None) -> dict[str, Any]:
        portion = self.preview_food_intake(food_id, amount=amount, unit=unit)
        return {"kj": portion.energy_kj, "composition": portion.composition}

    def record_food_intake(
        self,
        food_id: int,
        *,
        amount: float,
        occurred_at: datetime | date | str | None = None,
        unit: str | None = None,
        serving_id: int | None = None,
        meal_type: str = "OTHER",
        note: str | None = None,
        replace_event_id: int | None = None,
    ) -> int:
        with self.db.transaction() as connection:
            portion = self.resolve_intake_portion(connection, food_id, amount=amount, unit=unit, serving_id=serving_id)
            return save_source_snapshot(
                self.db, connection, source_type="FOOD", source_id=food_id, portion=portion,
                occurred_at=occurred_at,
                meal_type=normalize_meal_type(meal_type), note=note,
                replace_event_id=replace_event_id,
            )

    # Concise aliases are useful to UI call sites and tests.
    add_intake_event = record_food_intake
    record_intake = record_food_intake

    @staticmethod
    def preview_custom_intake(
        *, name: str, amount: float, unit: str, kj: float, nutrients: NutrientValues,
    ) -> IntakePortion:
        name_value = name.strip()
        unit_value = unit.strip()
        amount_value = _finite_number(amount, "amount", positive=True)
        if not name_value or not unit_value:
            raise ValueError("custom intake name and unit must not be empty")
        return IntakePortion(
            name=name_value, amount=amount_value, unit=unit_value,
            energy_kj=_finite_number(kj, "kj"), composition=NutritionContribution.from_values(nutrients),
        )

    def record_custom_intake(
        self,
        *,
        name: str,
        amount: float,
        unit: str,
        kj: float,
        protein_g: float | None = None,
        fat_g: float | None = None,
        carbs_g: float | None = None,
        fiber_g: float | None = None,
        occurred_at: datetime | date | str | None = None,
        meal_type: str = "OTHER",
        note: str | None = None,
    ) -> int:
        portion = self.preview_custom_intake(
            name=name, amount=amount, unit=unit, kj=kj,
            nutrients=NutrientValues(protein_g, fiber_g, fat_g, carbs_g),
        )
        with self.db.transaction() as connection:
            return save_source_snapshot(
                self.db, connection, source_type="CUSTOM", source_id=None, portion=portion,
                occurred_at=occurred_at, meal_type=normalize_meal_type(meal_type), note=note,
            )

    def get_intake_event(self, event_id: int, *, include_inactive: bool = True) -> dict[str, Any] | None:
        sql = "SELECT * FROM intake_events WHERE id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        with self.db.connection() as connection:
            row = connection.execute(sql, (event_id,)).fetchone()
        return row_to_dict(row)

    def list_intake_events(
        self,
        *,
        local_date: date | str | None = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if local_date is not None:
            from app.db.database import normalize_date

            clauses.append("local_date = ?")
            parameters.append(normalize_date(local_date))
        if not include_inactive:
            clauses.append("active = 1")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM intake_events" + where + " ORDER BY occurred_at COLLATE CALORIEK_LOCAL, id",
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def update_intake_event(
        self,
        event_id: int,
        *,
        amount: float | None = None,
        occurred_at: datetime | date | str | None = None,
        meal_type: str | None = None,
        note: str | None = None,
        update_note: bool = False,
        snapshot: IntakeSnapshotEdit | None = None,
        custom: CustomIntakeEdit | None = None,
    ) -> bool:
        """Correct one active fact; ordinary scaling never consults its source.

        Explicit snapshot totals apply to the final amount without scaling.
        A changed nutrition vector explicitly sets known/unknown values.
        Unchanged totals preserve completeness, including partial recipe subtotals.
        """
        event = self.get_intake_event(event_id, include_inactive=False)
        if event is None:
            raise LookupError(f"active intake event {event_id} does not exist")
        if custom is not None:
            if not isinstance(custom, CustomIntakeEdit) or event["source_type"] != "CUSTOM":
                raise ValueError("only CUSTOM intake allows direct name/unit correction")
            if not custom.name.strip() or not custom.unit.strip():
                raise ValueError("custom intake name and unit must not be empty")
        if snapshot is not None and not isinstance(snapshot, IntakeSnapshotEdit):
            raise ValueError("snapshot must be an explicit IntakeSnapshotEdit")
        amount_value = _finite_number(
            amount if amount is not None else event["amount"],
            "amount",
            positive=True,
        )
        occurred_value, local_date = preserve_or_normalize_event_update(
            event["occurred_at"], event["local_date"], occurred_at,
        )
        values = dict(
            occurred_at=occurred_value, local_date=local_date, amount=amount_value,
            meal_type=normalize_meal_type(event["meal_type"] if meal_type is None else meal_type),
            note=note if update_note or note is not None else event["note"],
        )
        if custom is not None:
            values.update(name_snapshot=custom.name, unit=custom.unit)
        if snapshot is None:
            if amount_value != event["amount"]:
                scale = amount_value / float(event["amount"])
                for field in ("kj_snapshot", *NUTRIENT_NAMES):
                    value = event[field]
                    values[field] = None if value is None else _finite_number(float(value) * scale, field)
                # A portion change does not alter the completeness of a snapshot.
        else:
            values["kj_snapshot"] = _finite_number(snapshot.energy_kj, "energy_kj")
            nutrients = NutrientValues(*snapshot.nutrients.as_tuple())
            if nutrients != intake_contribution(event).values:
                values.update(zip(NUTRIENT_NAMES, nutrients.as_tuple(), strict=True))
                values["nutrition_complete"] = int(all(value is not None for value in nutrients.as_tuple()))
        if all(event[field] == value for field, value in values.items()):
            return False
        values["updated_at"] = now_iso()
        with self.db.transaction() as connection:
            validate_fact_change(connection, local_date, previous_day=event["local_date"])
            cursor = connection.execute(
                f"UPDATE intake_events SET {', '.join(f'{field} = ?' for field in values)} WHERE id = ? AND active = 1",
                (*values.values(), event_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"active intake event {event_id} does not exist")
            self.db.mark_dirty(min(event["local_date"], local_date), connection=connection)
        return True

    def soft_delete_intake_event(self, event_id: int) -> bool:
        return set_fact_active(self.db, "intake_events", event_id, False)

    def restore_intake_event(self, event_id: int) -> bool:
        return set_fact_active(self.db, "intake_events", event_id, True)
