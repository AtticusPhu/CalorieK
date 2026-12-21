"""User recipes, current nutrition totals, and immutable intake snapshots."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from app.db.database import Database, now_iso
from app.nutrition import IntakePortion, aggregate_contributions, food_contribution
from app.services.food_service import food_energy_kj, normalize_meal_type
from app.services.intake_snapshot import save_source_snapshot


class RecipeService:
    def __init__(self, database: Database) -> None:
        self.db = database

    @staticmethod
    def _coerce_item(item: Mapping[str, Any] | tuple[Any, ...]) -> tuple[int, float, str | None]:
        if isinstance(item, Mapping):
            return int(item["food_id"]), float(item["amount"]), item.get("unit")
        if len(item) == 2:
            return int(item[0]), float(item[1]), None
        if len(item) == 3:
            return int(item[0]), float(item[1]), str(item[2])
        raise ValueError("recipe item must contain food_id, amount, and optional unit")

    def _validated_items(
        self,
        connection: sqlite3.Connection,
        items: Iterable[Mapping[str, Any] | tuple[Any, ...]],
        *,
        allow_empty: bool = False,
    ) -> list[tuple[dict[str, Any], float, str]]:
        result: list[tuple[dict[str, Any], float, str]] = []
        for raw_item in items:
            food_id, amount, requested_unit = self._coerce_item(raw_item)
            if not math.isfinite(amount) or amount <= 0:
                raise ValueError("recipe item amount must be a finite positive number")
            food = connection.execute(
                "SELECT * FROM foods WHERE id = ? AND active = 1",
                (food_id,),
            ).fetchone()
            if food is None:
                raise LookupError(f"active food {food_id} does not exist")
            unit = (requested_unit or food["basis_unit"]).lower()
            if unit != food["basis_unit"]:
                raise ValueError(
                    f"food {food_id} is measured in {food['basis_unit']}, not {unit}"
                )
            result.append((dict(food), amount, unit))
        if not result and not allow_empty:
            raise ValueError("recipe must contain at least one item")
        return result

    def create_recipe(
        self,
        *,
        name: str,
        items: Iterable[Mapping[str, Any] | tuple[Any, ...]],
        description: str | None = None,
        is_favorite: bool = False,
    ) -> int:
        name_value = name.strip()
        if not name_value:
            raise ValueError("recipe name must not be empty")
        timestamp = now_iso()
        with self.db.transaction() as connection:
            normalized_items = self._validated_items(connection, items)
            cursor = connection.execute(
                "INSERT INTO recipes(name, description, is_favorite, created_at, updated_at, active) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (name_value, description, int(is_favorite), timestamp, timestamp),
            )
            recipe_id = int(cursor.lastrowid)
            connection.executemany(
                """
                INSERT INTO recipe_items(
                    recipe_id, food_id, amount, unit, created_at, updated_at, active
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    (recipe_id, food["id"], amount, unit, timestamp, timestamp)
                    for food, amount, unit in normalized_items
                ),
            )
            return recipe_id

    def get_recipe(self, recipe_id: int, *, include_inactive: bool = True) -> dict[str, Any] | None:
        sql = "SELECT * FROM recipes WHERE id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        with self.db.connection() as connection:
            row = connection.execute(sql, (recipe_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            item_rows = connection.execute(
                """
                SELECT ri.*, f.name AS food_name, f.basis_amount, f.basis_unit, f.kj
                FROM recipe_items ri JOIN foods f ON f.id = ri.food_id
                WHERE ri.recipe_id = ? AND ri.active = 1 ORDER BY ri.id
                """,
                (recipe_id,),
            ).fetchall()
        result["items"] = [dict(item) for item in item_rows]
        return result

    def list_recipes(
        self,
        *,
        include_inactive: bool = False,
        favorites_only: bool = False,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if not include_inactive:
            clauses.append("active = 1")
        if favorites_only:
            clauses.append("is_favorite = 1")
        if query:
            clauses.append("name LIKE ?")
            parameters.append(f"%{query.strip()}%")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM recipes" + where + " ORDER BY is_favorite DESC, name, id",
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_recent_recipes(self, *, limit: int = 10) -> list[dict[str, Any]]:
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if limit == 0:
            return []
        with self.db.connection() as connection:
            rows = connection.execute(
                """
                SELECT r.*, MAX(e.occurred_at COLLATE CALORIEK_LOCAL) AS last_used_at
                FROM recipes r
                JOIN intake_events e
                  ON e.source_type = 'RECIPE' AND e.source_id = r.id AND e.active = 1
                WHERE r.active = 1
                GROUP BY r.id
                ORDER BY last_used_at COLLATE CALORIEK_LOCAL DESC, r.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_recipe(
        self,
        recipe_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        update_description: bool = False,
        is_favorite: bool | None = None,
        items: Iterable[Mapping[str, Any] | tuple[Any, ...]] | None = None,
    ) -> None:
        current = self.get_recipe(recipe_id)
        if current is None:
            raise LookupError(f"recipe {recipe_id} does not exist")
        name_value = str(name if name is not None else current["name"]).strip()
        if not name_value:
            raise ValueError("recipe name must not be empty")
        timestamp = now_iso()
        with self.db.transaction() as connection:
            normalized_items = self._validated_items(connection, items) if items is not None else None
            connection.execute(
                "UPDATE recipes SET name = ?, description = ?, is_favorite = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    name_value,
                    (
                        description
                        if update_description or description is not None
                        else current["description"]
                    ),
                    int(is_favorite) if is_favorite is not None else current["is_favorite"],
                    timestamp,
                    recipe_id,
                ),
            )
            if normalized_items is not None:
                # Keep removed components for auditability while excluding them from
                # current recipe calculations.
                connection.execute(
                    "UPDATE recipe_items SET active = 0, updated_at = ? "
                    "WHERE recipe_id = ? AND active = 1",
                    (timestamp, recipe_id),
                )
                connection.executemany(
                    """
                    INSERT INTO recipe_items(
                        recipe_id, food_id, amount, unit, created_at, updated_at, active
                    ) VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        (recipe_id, food["id"], amount, unit, timestamp, timestamp)
                        for food, amount, unit in normalized_items
                    ),
                )

    replace_recipe_items = update_recipe

    def soft_delete_recipe(self, recipe_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE recipes SET active = 0, updated_at = ? WHERE id = ?",
                (now_iso(), recipe_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"recipe {recipe_id} does not exist")

    def restore_recipe(self, recipe_id: int) -> None:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                "UPDATE recipes SET active = 1, updated_at = ? WHERE id = ?",
                (now_iso(), recipe_id),
            )
            if cursor.rowcount != 1:
                raise LookupError(f"recipe {recipe_id} does not exist")

    @staticmethod
    def _totals(items: Iterable[tuple[dict[str, Any], float, str]]) -> dict[str, Any]:
        energy_kj = total_weight_g = total_volume_ml = 0.0
        contributions = []
        for food, amount, unit in items:
            if unit != food["basis_unit"]:
                raise ValueError(f"recipe ingredient unit does not match food {food['id']}")
            if unit == "g":
                total_weight_g += amount
            else:
                total_volume_ml += amount
            energy_kj += food_energy_kj(food, amount)
            contributions.append(food_contribution(food, amount))
        if not all(map(math.isfinite, (energy_kj, total_weight_g, total_volume_ml))):
            raise ValueError("recipe totals must be finite")

        normalization_unit = None
        total_amount = None
        if total_weight_g > 0 and total_volume_ml == 0:
            normalization_unit, total_amount = "g", total_weight_g
        elif total_volume_ml > 0 and total_weight_g == 0:
            normalization_unit, total_amount = "ml", total_volume_ml
        return {
            "kj": energy_kj,
            "composition": aggregate_contributions(contributions),
            "total_weight_g": total_weight_g,
            "total_volume_ml": total_volume_ml,
            "normalization_unit": normalization_unit,
            "total_amount": total_amount,
        }

    @staticmethod
    def _calculate_with_connection(
        connection: sqlite3.Connection, recipe_id: int, *, for_intake: bool = False,
    ) -> dict[str, Any]:
        if connection.execute("SELECT 1 FROM recipes WHERE id = ?", (recipe_id,)).fetchone() is None:
            raise LookupError(f"recipe {recipe_id} does not exist")
        rows = connection.execute(
            """
            SELECT f.*, ri.amount AS recipe_amount, ri.unit AS recipe_unit
            FROM recipe_items ri LEFT JOIN foods f ON f.id = ri.food_id
            WHERE ri.recipe_id = ? AND ri.active = 1
            ORDER BY ri.id
            """,
            (recipe_id,),
        ).fetchall()
        if not rows:
            raise ValueError(f"recipe {recipe_id} has no active items")
        if any(row["id"] is None or (for_intake and not row["active"]) for row in rows):
            raise LookupError("食谱包含失效的食品，请先修改食谱或使用原记录快照")
        return RecipeService._totals(
            (dict(row), float(row["recipe_amount"]), str(row["recipe_unit"])) for row in rows
        )

    def calculate_nutrition(self, recipe_id: int, *, for_intake: bool = False) -> dict[str, Any]:
        with self.db.connection() as connection:
            return self._calculate_with_connection(connection, recipe_id, for_intake=for_intake)

    calculate_recipe = calculate_nutrition

    def calculate_items(
        self, items: Iterable[Mapping[str, Any] | tuple[Any, ...]]
    ) -> dict[str, Any]:
        """Preview using the same calculation as a stored recipe."""
        with self.db.connection() as connection:
            return self._totals(self._validated_items(connection, items, allow_empty=True))

    preview_recipe = calculate_items

    def resolve_intake_portion(
        self, connection: sqlite3.Connection, recipe_id: int, *,
        amount: float | None, unit: str | None, fraction: float | None = None,
    ) -> IntakePortion:
        if amount is not None and fraction is not None:
            raise ValueError("specify consumed grams or recipe fraction, not both")
        recipe = connection.execute(
            "SELECT name FROM recipes WHERE id = ? AND active = 1", (recipe_id,),
        ).fetchone()
        if recipe is None:
            raise LookupError(f"active recipe {recipe_id} does not exist")
        if not recipe["name"].strip():
            raise ValueError("食谱缺少有效名称")
        totals = self._calculate_with_connection(connection, recipe_id, for_intake=True)

        if fraction is not None:
            amount, unit = fraction, "recipe"
        elif amount is None:
            amount, unit = 1.0, "recipe"
        elif unit == "ratio_percent":
            amount, unit = float(amount) / 100.0, "recipe"

        event_amount = float(amount)
        if unit == "recipe":
            ratio, event_unit = event_amount, unit
        else:
            expected_unit = totals["normalization_unit"]
            if expected_unit is None:
                raise ValueError("mixed g/ml recipes can only be recorded as a recipe fraction")
            event_unit = (unit or expected_unit).lower()
            if event_unit != expected_unit:
                raise ValueError(f"recipe is measured in {expected_unit}, not {event_unit}")
            ratio = event_amount / totals["total_amount"]
        if not math.isfinite(ratio) or not math.isfinite(event_amount) or ratio <= 0 or event_amount <= 0:
            raise ValueError("consumed amount or fraction must be finite and positive")
        return IntakePortion(
            name=str(recipe["name"]), amount=event_amount, unit=event_unit,
            energy_kj=totals["kj"] * ratio, composition=totals["composition"].scaled(ratio),
        )

    def preview_recipe_intake(self, recipe_id: int, *, amount: float, unit: str) -> IntakePortion:
        with self.db.connection() as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            return self.resolve_intake_portion(connection, recipe_id, amount=amount, unit=unit)

    def record_recipe_intake(
        self,
        recipe_id: int,
        *,
        amount: float | None = None,
        amount_g: float | None = None,
        fraction: float | None = None,
        unit: str | None = None,
        occurred_at: datetime | date | str | None = None,
        meal_type: str = "OTHER",
        note: str | None = None,
        replace_event_id: int | None = None,
    ) -> int:
        supplied_amount = amount_g if amount_g is not None else amount
        supplied_unit = "g" if amount_g is not None else unit
        with self.db.transaction() as connection:
            portion = self.resolve_intake_portion(
                connection, recipe_id, amount=supplied_amount, unit=supplied_unit, fraction=fraction,
            )
            return save_source_snapshot(
                self.db, connection, source_type="RECIPE", source_id=recipe_id, portion=portion,
                occurred_at=occurred_at,
                meal_type=normalize_meal_type(meal_type), note=note,
                replace_event_id=replace_event_id,
            )

    record_intake = record_recipe_intake
