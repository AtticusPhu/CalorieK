"""Preview and atomically append one explicitly selected batch of intake facts."""

from datetime import date, datetime
from math import isfinite
import sqlite3
from typing import Mapping, Sequence

from app.db.database import Database
from app.nutrition import IntakePortion, intake_contribution
from app.services.fact_dates import validate_fact_change
from app.services.food_service import FoodService
from app.services.intake_snapshot import save_source_snapshot
from app.services.recipe_service import RecipeService
from app.timestamps import parse_local_datetime
from app.ui.context import MealCopyItem, MealCopyMode, MealCopyPreview


class MealCopyService:
    def __init__(self, database: Database, foods: FoodService, recipes: RecipeService) -> None:
        self.db = database
        self.foods = foods
        self.recipes = recipes
        self._prepared: MealCopyPreview | None = None

    def preview(
        self, record_ids: Sequence[int], *, source_day: date, target: datetime,
        mode: MealCopyMode = "snapshot", serving_ids: Mapping[int, int] | None = None,
    ) -> MealCopyPreview:
        self._prepared = None
        ids = tuple(record_ids)
        if not ids or any(type(key) is not int or key <= 0 for key in ids) or len(set(ids)) != len(ids):
            raise ValueError("请选择不重复的有效饮食记录")
        if not isinstance(target, datetime):
            raise ValueError("请指定目标日期和时间")
        if mode not in ("snapshot", "catalog"):
            raise ValueError("请选择复制方式")
        choices = dict(serving_ids or {})
        if choices and (mode != "catalog" or not choices.keys() <= set(ids)):
            raise ValueError("份量选择与复制项目不符")
        # New facts use the same recorded-local second precision as ordinary intake.
        target = parse_local_datetime(target).replace(microsecond=0)
        with self.db.connection() as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            self._prepared = self._resolve(connection, ids, source_day, target, mode, choices)
        return self._prepared

    def _resolve(
        self, connection: sqlite3.Connection, ids: tuple[int, ...], source_day: date,
        target: datetime, mode: MealCopyMode, choices: Mapping[int, int],
    ) -> MealCopyPreview:
        validate_fact_change(connection, target.date().isoformat())
        items = []
        for key in ids:
            row = connection.execute(
                "SELECT * FROM intake_events WHERE id = ? AND local_date = ? AND active = 1",
                (key, source_day.isoformat()),
            ).fetchone()
            if row is None:
                raise LookupError(f"原饮食记录 #{key} 已删除、移至其它日期或不存在，请重新选择")
            if not isfinite(row["amount"]) or row["amount"] <= 0:
                raise ValueError(f"原饮食记录 #{key} 的份量无效")
            original = IntakePortion(
                row["name_snapshot"], row["amount"], row["unit"], row["kj_snapshot"], intake_contribution(row),
            )
            portion = original
            serving_id = choices.get(key)
            if mode == "catalog":
                portion = self._catalog_portion(connection, row, serving_id)
            items.append(MealCopyItem(
                key, row["occurred_at"], row["source_type"], row["source_id"], row["meal_type"],
                row["note"], original, portion, serving_id,
            ))
        return MealCopyPreview(source_day, target, mode, tuple(items))

    def _catalog_portion(
        self, connection: sqlite3.Connection, row: sqlite3.Row, serving_id: int | None,
    ) -> IntakePortion:
        source_id = row["source_id"]
        if row["source_type"] == "CUSTOM" or source_id is None:
            raise ValueError(f"“{row['name_snapshot']}”没有关联的食品或食谱，请使用原快照复制")
        amount, unit = row["amount"], row["unit"]
        if row["source_type"] == "FOOD":
            # Schema 4 stores the unit, not a serving ID. Never infer a named conversion.
            if serving_id is None and unit not in ("g", "ml"):
                raise ValueError(f"请为“{row['name_snapshot']}”选择当前份量，或使用原快照复制")
            return self.foods.resolve_intake_portion(
                connection, source_id, amount=amount, unit=unit, serving_id=serving_id,
            )
        if row["source_type"] != "RECIPE" or serving_id is not None or unit not in ("g", "ml", "recipe"):
            raise ValueError("原记录无法按当前食谱重算，请使用原快照复制")
        # "recipe" is already a fraction of the entire recipe, not a percentage.
        return self.recipes.resolve_intake_portion(connection, source_id, amount=amount, unit=unit)

    def save(self, preview: MealCopyPreview) -> tuple[int, ...]:
        # Only the currently displayed preview from this owner can authorize one commit.
        if self._prepared is None or preview is not self._prepared:
            raise ValueError("预览已失效或已保存，请重新预览")
        ids = tuple(item.record_id for item in preview.items)
        choices = {item.record_id: item.serving_id for item in preview.items if item.serving_id is not None}
        with self.db.transaction() as connection:
            current = self._resolve(connection, ids, preview.source_day, preview.target, preview.mode, choices)
            if current != preview:
                raise ValueError("原记录或当前来源已更改，未保存任何项目，请重新预览")
            created = tuple(
                save_source_snapshot(
                    self.db, connection, source_type=item.source_type, source_id=item.source_id,
                    portion=item.portion, occurred_at=current.target, meal_type=item.meal_type, note=item.note,
                )
                for item in current.items
            )
        self._prepared = None
        return created

    def discard(self, preview: MealCopyPreview | None = None) -> None:
        if preview is None or self._prepared is preview:
            self._prepared = None
