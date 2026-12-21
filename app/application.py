"""Composition root and UI-facing adapter for the local desktop application."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time
from math import isfinite
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

from app.color_modes import candle_palette, treemap_palette
from app.db.database import Database
from app.db.writer_guard import WriterLease
from app.energy_units import DEFAULT_KJ_PER_KG, EnergyUnit, format_energy, kcal_to_kj, normalize_energy_unit
from app.nutrition import DailyNutrition, IntakePortion, food_contribution
from app.paths import database_path, ensure_data_dir, save_data_dir_preference
from app.profile_revisions import ProfilePeriod, RevisionChange, RevisionPreview
from app.services.backup_service import BackupService
from app.services.daily_metrics_service import DailyMetricsService
from app.services.exercise_service import ExerciseService
from app.services.fact_dates import cached_calculation_horizon, validate_fact_change
from app.services.food_service import FoodService, food_energy_kj
from app.services.historical_query_service import HistoricalQueryService
from app.services.meal_copy import MealCopyService
from app.services.nutrition_service import NutritionService
from app.services.profile_service import ProfileService
from app.services.recipe_service import RecipeService
from app.services.treemap_service import TreemapDataService
from app.timestamps import parse_local_datetime
from app.ui.context import (
    CandleDTO,
    CandleRange,
    CustomIntakeDraft,
    DashboardDTO,
    DailyRecordDTO,
    DailyRecordKind,
    HistoryFilter,
    HistoryPage,
    RecordKey,
    IntakeEditDraft,
    RecordRecalculationError,
    ExerciseEditDraft,
    ExerciseDraft,
    ExerciseSection,
    ExerciseTypeDTO,
    ExerciseTypeDraft,
    FoodDTO,
    FoodDraft,
    FoodServingDTO,
    IntakeDraft,
    IntakeSection,
    IntakeSourceDTO,
    MealCopyMode,
    MealCopyPreview,
    WEIGHT_ENTRY_RANGE_KG,
    NutritionDTO,
    ProfileDraft,
    RecipeDetailDTO,
    RecipeDraft,
    RecipeItemDTO,
    RecipeSummaryDTO,
    PostCommitRecalculationError,
    SettingsDTO,
    SettingsDraft,
    TreemapItemDTO,
    WeightDraft,
    WeightEditDraft,
    WeightRecalculationError,
)


DEFAULT_EXERCISES: tuple[tuple[str, float, float], ...] = (
    ("跑步", 30.0, kcal_to_kj(300.0)),
    ("骑行", 45.0, kcal_to_kj(300.0)),
    ("快走", 45.0, kcal_to_kj(180.0)),
    ("力量训练", 45.0, kcal_to_kj(220.0)),
)


def _discard_published_copy(path: Path, published: os.stat_result) -> None:
    """Remove only the file published by this relocation, with its lease held."""

    if os.name != "nt":
        current = path.lstat()
        if S_ISREG(current.st_mode) and os.path.samestat(current, published):
            path.unlink()
        return

    # On Windows, deny sharing and delete by the verified handle, not a
    # second lookup of the path which another process might have replaced.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    )
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    # DELETE | FILE_READ_ATTRIBUTES, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    handle = kernel.CreateFileW(str(path), 0x00010080, 0, None, 3, 0x00200000, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        current = os.fstat(fd)
        if S_ISREG(current.st_mode) and os.path.samestat(current, published):
            delete_file = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
            if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(delete_file), ctypes.sizeof(delete_file)):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)


class ApplicationContext:
    """Concrete implementation of the presentation-layer ``UIContext``."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        try:
            self._bind_data_dir(ensure_data_dir(data_dir))
        except BaseException:
            # Do not let an initialization exception's retained traceback keep
            # a failed startup's writer lease alive indefinitely.
            if hasattr(self, "database"):
                self.database.close()
            raise

    def _bind_data_dir(self, data_dir: str | Path) -> None:
        self.data_dir = ensure_data_dir(data_dir)
        self.database = Database(database_path(self.data_dir))
        created = self.database.initialize()
        self.profile = ProfileService(self.database)
        self.foods = FoodService(self.database)
        self.recipes = RecipeService(self.database)
        self.meal_copy = MealCopyService(self.database, self.foods, self.recipes)
        self.nutrition = NutritionService(self.database)
        self.exercises = ExerciseService(self.database)
        self.daily = DailyMetricsService(self.database)
        self.history = HistoricalQueryService(self.database, self.daily)
        self._pending_recalculation_through: date | None = None
        self.treemap = TreemapDataService(self.database)
        self.backups = BackupService(self.database.path)
        if created:
            self._seed_exercise_shortcuts()

    def _seed_exercise_shortcuts(self) -> None:
        if self.exercises.list_exercise_types(include_inactive=True):
            return
        for name, duration, kj in DEFAULT_EXERCISES:
            self.exercises.create_exercise_type(
                name=name,
                default_duration_min=duration,
                default_active_kj=kj,
            )

    def has_profile(self) -> bool:
        return self.profile.is_initialized()

    def list_profile_periods(self) -> tuple[ProfilePeriod, ...]:
        return self.profile.revision_periods()

    def preview_profile_revision(self, change: RevisionChange) -> RevisionPreview:
        return self.profile.preview_revision(change, pending_through=self._pending_recalculation_through)

    def save_profile_revision(self, preview: RevisionPreview) -> int:
        revision_id = self.profile.save_revision(preview, pending_through=self._pending_recalculation_through)
        self._recalculate_after_save(preview.rebuild_through)
        return revision_id

    def _ensure_calculated(self, through: date, *, refresh_model: bool = False) -> None:
        pending = self._pending_recalculation_through
        if pending is not None:
            # Retry the original range, even for a future entry. A settings
            # save may also have failed before loading the committed model.
            through = max(through, pending)
        if refresh_model or pending is not None:
            self.daily.refresh_model_settings()
        self.daily.ensure_calculated(through)
        self._pending_recalculation_through = None

    def _recalculate_after_save(self, through: date, *, refresh_model: bool = False) -> None:
        try:
            self._ensure_calculated(through, refresh_model=refresh_model)
        except Exception as exc:
            self._pending_recalculation_through = max(
                through, self._pending_recalculation_through or through
            )
            raise PostCommitRecalculationError(
                f"数据已保存，图表待重算。请在首页点击“刷新”，无需再次保存。\n\n{exc}"
            ) from exc

    def save_initial_profile(self, profile: ProfileDraft) -> None:
        self.profile.create_profile(
            gender=profile.sex,
            birth_date=profile.birth_date,
            height_cm=profile.height_cm,
            current_weight_kg=profile.current_weight_kg,
            wake_time=profile.wake_time.isoformat(timespec="minutes"),
            sleep_time=profile.sleep_time.isoformat(timespec="minutes"),
            awake_multiplier=profile.awake_multiplier,
            sleep_multiplier=profile.sleep_multiplier,
            note=profile.note,
            measured_at=datetime.now(),
        )
        self._recalculate_after_save(date.today())

    @staticmethod
    def _food_dto(row: dict) -> FoodDTO:
        return FoodDTO(
            food_id=int(row["id"]),
            name=str(row["name"]),
            category=str(row["category"]),
            brand=str(row.get("brand") or ""),
            basis_amount=float(row["basis_amount"]),
            basis_unit=str(row["basis_unit"]),  # type: ignore[arg-type]
            kj=float(row["kj"]),
            default_serving=float(row.get("default_serving") or row["basis_amount"]),
            is_builtin=bool(row["is_builtin"]),
            is_favorite=bool(row["is_favorite"]),
            user_modified=bool(row["user_modified"]),
            data_source=str(row.get("data_source") or ""),
            source_version=str(row.get("source_version") or ""),
            active=bool(row["active"]),
            protein_g_per_100_basis=row["protein_g_per_100_basis"],
            fiber_g_per_100_basis=row["fiber_g_per_100_basis"],
            fat_g_per_100_basis=row["fat_g_per_100_basis"],
            carbs_g_per_100_basis=row["carbs_g_per_100_basis"],
        )

    def _intake_source_from_food(self, row: dict) -> IntakeSourceDTO:
        amount = float(row.get("default_serving") or row["basis_amount"])
        if row["basis_unit"] not in ("g", "ml") or not isfinite(amount) or amount <= 0:
            raise ValueError("食品份量或单位无效")
        servings = tuple(
            FoodServingDTO(
                serving_id=int(serving["id"]),
                name=str(serving["name"]),
                serving_amount=float(serving["serving_amount"]),
                serving_unit=str(serving["serving_unit"]),
                base_amount=float(serving["base_amount"]),
                basis_unit=str(row["basis_unit"]),  # type: ignore[arg-type]
            )
            for serving in self.foods.list_servings(int(row["id"]))
        )
        return IntakeSourceDTO(
            source_type="food",
            source_id=int(row["id"]),
            name=str(row["name"]),
            category=str(row["category"]),
            detail=f"每 {row['basis_amount']:.2f}{row['basis_unit']} · {format_energy(row['kj'], self.get_energy_display_unit())}",
            kj_reference=food_energy_kj(row, amount),
            composition=food_contribution(row, amount),
            allowed_units=(str(row["basis_unit"]),),
            default_amount=amount,
            favorite=bool(row["is_favorite"]),
            servings=servings,
        )

    def _intake_source_from_recipe(self, row: dict) -> IntakeSourceDTO:
        nutrition = self.recipes.calculate_nutrition(int(row["id"]), for_intake=True)
        normalization_unit = nutrition.get("normalization_unit")
        if normalization_unit == "g":
            amount_detail = f"总重 {nutrition['total_weight_g']:.2f} g"
            allowed_units = ("g", "ratio_percent")
        elif normalization_unit == "ml":
            amount_detail = f"总体积 {nutrition['total_volume_ml']:.2f} ml"
            allowed_units = ("ml", "ratio_percent")
        else:
            amount_detail = (
                f"合计 {nutrition['total_weight_g']:.2f} g + "
                f"{nutrition['total_volume_ml']:.2f} ml"
            )
            allowed_units = ("ratio_percent",)
        reference_factor = self._nutrition_dto(nutrition).per_100_factor
        return IntakeSourceDTO(
            source_type="recipe",
            source_id=int(row["id"]),
            name=str(row["name"]),
            category="我的食谱",
            detail=f"{amount_detail} · 合计 {format_energy(nutrition['kj'], self.get_energy_display_unit())}",
            kj_reference=nutrition["kj"] * reference_factor if reference_factor is not None else None,
            composition=nutrition["composition"].scaled(reference_factor) if reference_factor is not None
            else nutrition["composition"],
            allowed_units=allowed_units,
            default_amount=100.0,
            favorite=bool(row["is_favorite"]),
        )

    def list_intake_sources(
        self, section: IntakeSection, query: str = ""
    ) -> Sequence[IntakeSourceDTO]:
        needle = query.strip().casefold()
        result: list[IntakeSourceDTO] = []

        def add(kind: str, row: dict | None) -> None:
            if not row or not row["name"].strip():
                return
            if needle and needle not in row["name"].casefold() and needle not in (row.get("brand") or "").casefold():
                return
            try:
                source = (self._intake_source_from_food(row) if kind == "FOOD"
                          else self._intake_source_from_recipe(row))
            except (LookupError, ValueError, ArithmeticError):
                # An unavailable ingredient or invalid portion only excludes its own source.
                return
            result.append(source)

        if section == "recent":
            with self.database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT source_type, source_id, MAX(occurred_at COLLATE CALORIEK_LOCAL) AS last_used
                    FROM intake_events
                    WHERE active = 1 AND source_type IN ('FOOD', 'RECIPE') AND source_id IS NOT NULL
                    GROUP BY source_type, source_id
                    ORDER BY last_used COLLATE CALORIEK_LOCAL DESC, source_type, source_id DESC LIMIT 20
                    """
                ).fetchall()
            for row in rows:
                lookup = self.foods.get_food if row["source_type"] == "FOOD" else self.recipes.get_recipe
                add(row["source_type"], lookup(row["source_id"], include_inactive=False))
            if not result:
                for food in self.foods.list_foods():
                    add("FOOD", food)
                    if len(result) == 12:
                        break
            return tuple(result)

        favorite = section == "favorites"
        if section != "recipes":
            for food in self.foods.list_foods(favorites_only=favorite):
                add("FOOD", food)
        for recipe in self.recipes.list_recipes(favorites_only=favorite):
            add("RECIPE", recipe)
        return tuple(sorted(result, key=lambda item: (not item.favorite, item.name.casefold(), item.source_type)))

    def get_food_intake_source(self, food_id: int) -> IntakeSourceDTO:
        row = self.foods.get_food(food_id, include_inactive=False)
        if row is None:
            raise LookupError("原食品已停用或不存在，可按原快照复制")
        return self._intake_source_from_food(row)

    @staticmethod
    def _validate_catalog_entry(event: IntakeDraft) -> None:
        if event.source_type not in ("food", "recipe") or not event.unit.strip():
            raise ValueError("请选择有效的食品或食谱及单位")
        if event.source_type == "recipe" and event.serving_id is not None:
            raise ValueError("食谱不能使用食品的命名份量")

    def preview_intake(self, event: IntakeDraft | CustomIntakeDraft) -> IntakePortion:
        """Read the exact portion totals that the save path computes."""
        if isinstance(event, CustomIntakeDraft):
            return self.foods.preview_custom_intake(
                name=event.name, amount=event.amount, unit=event.unit,
                kj=event.energy_kj, nutrients=event.nutrients,
            )
        self._validate_catalog_entry(event)
        if event.source_type == "recipe":
            return self.recipes.preview_recipe_intake(event.source_id, amount=event.amount, unit=event.unit)
        return self.foods.preview_food_intake(
            event.source_id, amount=event.amount, unit=event.unit, serving_id=event.serving_id,
        )

    def record_intake(self, event: IntakeDraft | CustomIntakeDraft) -> None:
        through = max(event.occurred_at.date(), date.today())
        if isinstance(event, CustomIntakeDraft):
            self.foods.record_custom_intake(
                name=event.name, amount=event.amount, unit=event.unit, kj=event.energy_kj,
                protein_g=event.nutrients.protein_g, fiber_g=event.nutrients.fiber_g,
                fat_g=event.nutrients.fat_g, carbs_g=event.nutrients.carbs_g,
                occurred_at=event.occurred_at, meal_type=event.meal_category, note=event.note,
            )
        else:
            self._save_intake_source(event)
        self._recalculate_after_save(through)

    def preview_meal_copy(
        self, record_ids: Sequence[int], *, source_day: date, target: datetime,
        mode: MealCopyMode = "snapshot", serving_ids: Mapping[int, int] | None = None,
    ) -> MealCopyPreview:
        return self.meal_copy.preview(
            record_ids, source_day=source_day, target=target, mode=mode, serving_ids=serving_ids,
        )

    def save_meal_copy(self, preview: MealCopyPreview) -> tuple[int, ...]:
        through = max(date.today(), preview.target.date())
        created = self.meal_copy.save(preview)
        self._recalculate_after_save(through)
        return created

    def discard_meal_copy(self, preview: MealCopyPreview) -> None:
        self.meal_copy.discard(preview)

    def _save_intake_source(self, event: IntakeDraft, replace_event_id: int | None = None) -> None:
        self._validate_catalog_entry(event)
        if event.source_type == "recipe":
            self.recipes.record_recipe_intake(
                event.source_id,
                amount=event.amount,
                unit=event.unit,
                replace_event_id=replace_event_id,
                occurred_at=event.occurred_at,
                meal_type=event.meal_category,
                note=event.note,
            )
        else:
            self.foods.record_food_intake(
                event.source_id,
                amount=event.amount,
                unit=event.unit,
                serving_id=event.serving_id,
                replace_event_id=replace_event_id,
                occurred_at=event.occurred_at,
                meal_type=event.meal_category,
                note=event.note,
            )

    def _record_change_through(
        self, old_day: str | None = None, occurred_at: datetime | None = None, *, weight_id: int | None = None,
    ) -> date:
        """Capture the chart range before a write and preflight an edit that moves a fact."""
        target = parse_local_datetime(occurred_at).date().isoformat() if occurred_at is not None else None
        with self.database.connection() as connection:
            if target is not None and target != old_day:
                validate_fact_change(
                    connection, target, previous_day=old_day,
                    weight=weight_id is not None, active_weight_id=weight_id,
                )
            return cached_calculation_horizon(connection, date.today())

    def _rebuild_record_edit(self, through: date, record: DailyRecordDTO) -> None:
        try:
            self._ensure_calculated(through)
        except Exception as exc:
            raise RecordRecalculationError(
                f"记录已保存，但图表重算失败。请关闭编辑并刷新首页重试。\n{exc}", record,
            ) from exc

    def update_intake(self, record_id: int, edit: IntakeEditDraft) -> bool:
        if edit.replacement is not None and (edit.snapshot is not None or edit.custom is not None):
            raise ValueError("更换来源不能与手动快照或 CUSTOM 字段修正同时使用")
        old = self.foods.get_intake_event(record_id, include_inactive=False)
        if old is None:
            raise LookupError(f"active intake event {record_id} does not exist")
        if old["source_type"] == "CUSTOM" and edit.replacement is not None:
            raise ValueError("CUSTOM 记录只能修正其自身字段，不能改为食品或食谱来源")
        through = self._record_change_through(old["local_date"], edit.occurred_at)
        # UI displays SQL NULL as empty text; an untouched empty note must not
        # turn a legacy NULL into a write. Nonempty -> empty still clears it.
        note = None if old["note"] is None and edit.note == "" else edit.note
        if edit.replacement is None:
            changed = self.foods.update_intake_event(
                record_id, amount=edit.amount, occurred_at=edit.occurred_at,
                meal_type=edit.meal_category, note=note, update_note=True,
                snapshot=edit.snapshot, custom=edit.custom,
            )
        else:
            source = edit.replacement
            self._save_intake_source(IntakeDraft(
                occurred_at=edit.occurred_at, source_type=source.source_type,
                source_id=source.source_id, amount=edit.amount, unit=source.unit,
                meal_category=edit.meal_category, note=note, serving_id=source.serving_id,
            ), replace_event_id=record_id)
            changed = self.foods.get_intake_event(record_id) != old
        if changed:
            saved = self.foods.get_intake_event(record_id)
            self._rebuild_record_edit(through, self.history.intake_record(saved))
        return changed

    def update_exercise(self, record_id: int, edit: ExerciseEditDraft) -> bool:
        old = self.exercises.get_exercise_event(record_id, include_inactive=False)
        if old is None:
            raise LookupError(f"active exercise event {record_id} does not exist")
        through = self._record_change_through(old["local_date"], edit.occurred_at)
        note = None if old["note"] is None and edit.note == "" else edit.note
        changed = self.exercises.update_exercise_event(
            record_id, exercise_type_id=edit.replacement_type_id, occurred_at=edit.occurred_at,
            duration_min=edit.duration_min, active_kj=edit.active_kj, note=note, update_note=True,
        )
        if changed:
            saved = self.exercises.get_exercise_event(record_id)
            self._rebuild_record_edit(through, self.history.exercise_record(saved))
        return changed

    def get_daily_records(self, day: date, *, include_inactive: bool = False) -> Sequence[DailyRecordDTO]:
        return self.history.list_records(start_day=day, end_day=day, include_inactive=include_inactive)

    def get_history_page(
        self, filters: HistoryFilter, *, page_index: int = 0, page_size: int = 50,
        focus: RecordKey | None = None,
    ) -> HistoryPage:
        return self.history.record_page(filters, page_index=page_index, page_size=page_size, focus=focus)

    def set_daily_record_active(self, kind: DailyRecordKind, record_id: int, *, active: bool) -> bool:
        if kind == "intake":
            change = self.foods.restore_intake_event if active else self.foods.soft_delete_intake_event
        elif kind == "exercise":
            change = self.exercises.restore_exercise_event if active else self.exercises.soft_delete_exercise_event
        elif kind == "weight":
            from app.services.weight_service import WeightService

            weights = WeightService(self.database)
            change = weights.restore_measurement if active else weights.soft_delete_measurement
        else:
            raise ValueError(f"unknown daily record kind: {kind}")
        through = self._record_change_through()
        changed = change(record_id)
        if changed:
            self._recalculate_after_save(through)
        return changed

    def list_exercise_types(
        self, section: ExerciseSection
    ) -> Sequence[ExerciseTypeDTO]:
        if section == "recent":
            rows = self.exercises.list_recent_exercise_types()
        elif section == "favorites":
            rows = self.exercises.list_exercise_types(favorites_only=True)
        else:
            rows = self.exercises.list_exercise_types()
        result: list[ExerciseTypeDTO] = []
        for row in rows:
            last = self.exercises.get_last_values(int(row["id"]))
            result.append(
                ExerciseTypeDTO(
                    exercise_type_id=int(row["id"]),
                    name=str(row["name"]),
                    default_duration_min=float(row["default_duration_min"] or 0),
                    default_active_kj=float(row["default_active_kj"] or 0),
                    last_duration_min=last["duration_min"],
                    last_active_kj=last["active_kj"],
                    favorite=bool(row["favorite"]),
                    active=bool(row["active"]),
                )
            )
        return tuple(result)

    def record_exercise(self, event: ExerciseDraft) -> None:
        through = max(event.occurred_at.date(), date.today())
        self.exercises.record_exercise(
            event.exercise_type_id,
            duration_min=event.duration_min,
            active_kj=event.active_kj,
            occurred_at=event.occurred_at,
            note=event.note,
        )
        self._recalculate_after_save(through)

    @staticmethod
    def _exercise_type_dto(row: dict, last: dict[str, float | None] | None = None) -> ExerciseTypeDTO:
        last_values = last or {"duration_min": None, "active_kj": None}
        return ExerciseTypeDTO(
            exercise_type_id=int(row["id"]),
            name=str(row["name"]),
            default_duration_min=float(row["default_duration_min"] or 0),
            default_active_kj=float(row["default_active_kj"] or 0),
            last_duration_min=last_values.get("duration_min"),
            last_active_kj=last_values.get("active_kj"),
            favorite=bool(row["favorite"]),
            active=bool(row["active"]),
        )

    def list_exercise_shortcuts(
        self, query: str = "", include_inactive: bool = False
    ) -> Sequence[ExerciseTypeDTO]:
        query_value = query.strip().lower()
        rows = self.exercises.list_exercise_types(include_inactive=include_inactive)
        result: list[ExerciseTypeDTO] = []
        for row in rows:
            if query_value and query_value not in str(row["name"]).lower():
                continue
            last = self.exercises.get_last_values(int(row["id"]))
            result.append(self._exercise_type_dto(row, last))
        return tuple(result)

    def save_exercise_type(self, exercise: ExerciseTypeDraft) -> ExerciseTypeDTO:
        values = dict(
            name=exercise.name,
            default_duration_min=exercise.default_duration_min,
            default_active_kj=exercise.default_active_kj,
            favorite=exercise.favorite,
        )
        if exercise.exercise_type_id is None:
            exercise_type_id = self.exercises.create_exercise_type(**values)
        else:
            exercise_type_id = exercise.exercise_type_id
            self.exercises.update_exercise_type(exercise_type_id, **values)
        row = self.exercises.get_exercise_type(exercise_type_id)
        if row is None:
            raise RuntimeError("运动项目保存后无法读取")
        last = self.exercises.get_last_values(exercise_type_id)
        return self._exercise_type_dto(row, last)

    def set_exercise_type_active(self, exercise_type_id: int, active: bool) -> None:
        if active:
            self.exercises.restore_exercise_type(exercise_type_id)
        else:
            self.exercises.soft_delete_exercise_type(exercise_type_id)

    def latest_actual_weight(self, as_of: datetime) -> float | None:
        """A new entry can use only a real reading available by the selected local clock."""
        from app.services.weight_service import WeightService

        row = WeightService(self.database).latest_measurement(
            as_of=min(parse_local_datetime(as_of), datetime.now()), weight_range=WEIGHT_ENTRY_RANGE_KG,
        )
        return float(row["weight_kg"]) if row is not None else None

    def record_weight(self, measurement: WeightDraft) -> None:
        # Import lazily so a partially migrated older source checkout can still
        # show a useful startup error before opening the GUI.
        from app.services.weight_service import WeightService

        through = max(measurement.occurred_at.date(), date.today())
        WeightService(self.database).record_weight(
            weight_kg=measurement.weight_kg,
            occurred_at=measurement.occurred_at,
            anchor=measurement.anchor,
            note=measurement.note,
        )
        self._recalculate_after_save(through)

    def update_weight(self, record_id: int, edit: WeightEditDraft) -> bool:
        from app.services.weight_service import WeightService

        weights = WeightService(self.database)
        old = weights.get_measurement(record_id, include_inactive=False)
        if old is None:
            raise LookupError(f"active weight measurement {record_id} does not exist")
        through = self._record_change_through(old["local_date"], edit.occurred_at, weight_id=record_id)
        changed = weights.update_measurement(
            record_id, weight_kg=edit.weight_kg, occurred_at=edit.occurred_at,
            anchor=edit.anchor, note=edit.note, update_note=edit.note is not None,
        )
        if not changed:
            return False
        # The fact and its dirty marker committed atomically. Rebuild separately:
        # failure must retain the corrected fact and a retryable dirty range.
        try:
            self._ensure_calculated(through)
        except Exception as exc:
            raise WeightRecalculationError(
                "称重记录已保存，但图表重算失败。请关闭编辑并刷新首页重试。\n"
                f"{exc}"
            ) from exc
        return True

    def list_foods(
        self, query: str = "", include_inactive: bool = False
    ) -> Sequence[FoodDTO]:
        return tuple(
            self._food_dto(row)
            for row in self.foods.list_foods(
                query=query or None, include_inactive=include_inactive
            )
        )

    def save_food(self, food: FoodDraft) -> FoodDTO:
        values = dict(
            name=food.name,
            category=food.category,
            brand=food.brand or None,
            basis_amount=food.basis_amount,
            basis_unit=food.basis_unit,
            kj=food.kj,
            default_serving=food.default_serving,
            is_favorite=food.is_favorite,
            protein_g_per_100_basis=food.protein_g_per_100_basis,
            fiber_g_per_100_basis=food.fiber_g_per_100_basis,
            fat_g_per_100_basis=food.fat_g_per_100_basis,
            carbs_g_per_100_basis=food.carbs_g_per_100_basis,
        )
        if food.food_id is None:
            food_id = self.foods.create_food(**values)
        else:
            food_id = food.food_id
            self.foods.update_food(food_id, **values)
        result = self.foods.get_food(food_id)
        if result is None:
            raise RuntimeError("食品保存后无法读取")
        return self._food_dto(result)

    def set_food_active(self, food_id: int, active: bool) -> None:
        if active:
            self.foods.restore_food(food_id)
        else:
            self.foods.soft_delete_food(food_id)

    def _recipe_detail(self, recipe_id: int) -> RecipeDetailDTO:
        row = self.recipes.get_recipe(recipe_id)
        if row is None:
            raise LookupError(f"recipe {recipe_id} does not exist")
        nutrition = self.recipes.calculate_nutrition(recipe_id)
        return RecipeDetailDTO(
            recipe_id=recipe_id,
            name=str(row["name"]),
            note=str(row.get("description") or ""),
            items=tuple(
                RecipeItemDTO(
                    food_id=int(item["food_id"]),
                    food_name=str(item["food_name"]),
                    amount_g=float(item["amount"]),
                    unit=str(item["unit"]),  # type: ignore[arg-type]
                )
                for item in row["items"]
            ),
            nutrition=self._nutrition_dto(nutrition),
            active=bool(row["active"]),
        )

    @staticmethod
    def _nutrition_dto(values: dict[str, Any]) -> NutritionDTO:
        return NutritionDTO(
            total_weight_g=values["total_weight_g"],
            total_volume_ml=values["total_volume_ml"],
            normalization_unit=values["normalization_unit"],
            kj=values["kj"],
            composition=values["composition"],
        )

    def list_recipes(
        self, query: str = "", include_inactive: bool = False
    ) -> Sequence[RecipeSummaryDTO]:
        result: list[RecipeSummaryDTO] = []
        for row in self.recipes.list_recipes(include_inactive=include_inactive):
            if query and query.lower() not in str(row["name"]).lower():
                continue
            try:
                nutrition = self.recipes.calculate_nutrition(int(row["id"]))
            except ValueError:
                nutrition = {"total_weight_g": 0.0, "kj": 0.0}
            result.append(
                RecipeSummaryDTO(
                    recipe_id=int(row["id"]),
                    name=str(row["name"]),
                    total_weight_g=float(nutrition.get("total_weight_g", 0)),
                    total_volume_ml=float(nutrition.get("total_volume_ml", 0)),
                    normalization_unit=nutrition.get("normalization_unit", "g"),  # type: ignore[arg-type]
                    total_kj=float(nutrition.get("kj", 0)),
                    active=bool(row["active"]),
                )
            )
        return tuple(result)

    def get_recipe(self, recipe_id: int) -> RecipeDetailDTO:
        return self._recipe_detail(recipe_id)

    def preview_recipe(self, items: Sequence[RecipeItemDTO]) -> NutritionDTO:
        totals = self.recipes.calculate_items((item.food_id, item.amount_g, item.unit) for item in items)
        return self._nutrition_dto(totals)

    def save_recipe(self, recipe: RecipeDraft) -> RecipeDetailDTO:
        items = [
            {"food_id": item.food_id, "amount": item.amount_g, "unit": item.unit}
            for item in recipe.items
        ]
        if recipe.recipe_id is None:
            recipe_id = self.recipes.create_recipe(
                name=recipe.name, description=recipe.note, items=items
            )
        else:
            recipe_id = recipe.recipe_id
            self.recipes.update_recipe(
                recipe_id,
                name=recipe.name,
                description=recipe.note,
                update_description=True,
                items=items,
            )
        return self._recipe_detail(recipe_id)

    def set_recipe_active(self, recipe_id: int, active: bool) -> None:
        if active:
            self.recipes.restore_recipe(recipe_id)
        else:
            self.recipes.soft_delete_recipe(recipe_id)

    def get_energy_display_unit(self) -> EnergyUnit:
        return normalize_energy_unit(self.database.get_setting("energy_display_unit"))

    def get_settings(self) -> SettingsDTO:
        profile = self.profile.get_current_profile() or {}
        candle_mode = str(self.database.get_setting("candle_color_mode", "china"))
        treemap_mode = str(
            self.database.get_setting("treemap_color_mode", "intake_red")
        )
        try:
            candle_palette(candle_mode)  # type: ignore[arg-type]
        except ValueError:
            candle_mode = "china"
        try:
            treemap_palette("intake", treemap_mode)  # type: ignore[arg-type]
        except ValueError:
            treemap_mode = "intake_red"
        try:
            kj_per_kg = float(
                self.database.get_setting("kj_per_kg", str(DEFAULT_KJ_PER_KG)) or DEFAULT_KJ_PER_KG
            )
        except (TypeError, ValueError):
            kj_per_kg = DEFAULT_KJ_PER_KG
        if not isfinite(kj_per_kg) or kj_per_kg <= 0:
            kj_per_kg = DEFAULT_KJ_PER_KG
        return SettingsDTO(
            sex=str(profile.get("gender", "male")),
            birth_date=date.fromisoformat(str(profile.get("birth_date", "1990-01-01"))),
            height_cm=float(profile.get("height_cm", 170.0)),
            wake_time=time.fromisoformat(str(profile.get("wake_time", "07:00"))),
            sleep_time=time.fromisoformat(str(profile.get("sleep_time", "23:00"))),
            awake_multiplier=float(profile.get("awake_multiplier", 1.20)),
            sleep_multiplier=float(profile.get("sleep_multiplier", 0.95)),
            candle_color_mode=candle_mode,  # type: ignore[arg-type]
            treemap_color_mode=treemap_mode,  # type: ignore[arg-type]
            kj_per_kg=kj_per_kg,
            data_directory=self.data_dir,
            energy_display_unit=self.get_energy_display_unit(),
        )

    @staticmethod
    def _validate_settings(settings: SettingsDraft) -> None:
        if settings.energy_display_unit not in ("kj", "kcal"):
            raise ValueError("能量显示单位必须为 kj 或 kcal")
        if not isfinite(settings.kj_per_kg) or settings.kj_per_kg <= 0:
            raise ValueError("kJ/kg 必须为大于 0 的有限值")
        candle_palette(settings.candle_color_mode)
        treemap_palette("intake", settings.treemap_color_mode)

    def save_settings(self, settings: SettingsDraft) -> bool:
        self._validate_settings(settings)
        requested_directory = settings.data_directory.expanduser().resolve()
        if requested_directory != self.data_dir:
            self._relocate_data_with_settings(requested_directory, settings)
            return True
        model_changed = self._apply_settings(self.database, settings)
        if model_changed:
            self._recalculate_after_save(date.today(), refresh_model=True)
        return model_changed

    @staticmethod
    def _apply_settings(database: Database, settings: SettingsDraft) -> bool:
        """Commit settings and invalidation together, before any model refresh."""
        with database.transaction() as connection:
            profile = ProfileService(database)
            current = profile.get_current_profile(connection=connection) or {}
            # Presentation changes must not create a profile revision, invalidate
            # caches, or rewrite a high-precision energy-to-weight coefficient.
            profile_changed = (
                current.get("gender") != settings.sex
                or current.get("birth_date") != settings.birth_date.isoformat()
                or current.get("height_cm") != settings.height_cm
                or time.fromisoformat(str(current.get("wake_time", "00:00"))) != settings.wake_time
                or time.fromisoformat(str(current.get("sleep_time", "00:00"))) != settings.sleep_time
                or current.get("awake_multiplier") != settings.awake_multiplier
                or current.get("sleep_multiplier") != settings.sleep_multiplier
            )
            if profile_changed:
                profile.update_profile(
                    effective_from=date.today(),
                    gender=settings.sex,
                    birth_date=settings.birth_date,
                    height_cm=settings.height_cm,
                    wake_time=settings.wake_time.isoformat(),
                    sleep_time=settings.sleep_time.isoformat(),
                    awake_multiplier=settings.awake_multiplier,
                    sleep_multiplier=settings.sleep_multiplier,
                    connection=connection,
                )
            try:
                old_kj = float(database.get_setting(
                    "kj_per_kg", str(DEFAULT_KJ_PER_KG), connection=connection,
                ) or DEFAULT_KJ_PER_KG)
            except (TypeError, ValueError):
                old_kj = None
            for key, value in (
                ("candle_color_mode", settings.candle_color_mode),
                ("treemap_color_mode", settings.treemap_color_mode),
                ("energy_display_unit", settings.energy_display_unit),
            ):
                if database.get_setting(key, connection=connection) != value:
                    database.set_setting(key, value, connection=connection)
            if old_kj != settings.kj_per_kg:
                database.set_setting("kj_per_kg", str(settings.kj_per_kg), connection=connection)
                row = connection.execute(
                    "SELECT MIN(local_date) FROM weight_measurements WHERE active = 1"
                ).fetchone()
                if row and row[0]:
                    database.mark_dirty(str(row[0]), connection=connection)
        # Exiting the transaction must succeed before callers refresh/rebuild.
        return profile_changed or old_kj != settings.kj_per_kg

    def _relocate_data_with_settings(
        self, destination: Path, settings: SettingsDraft
    ) -> None:
        # Reserve the actual destination *before* checking existence or staging.
        # The source Database retains its lease throughout this operation.
        self.database.check_access()
        with WriterLease(destination / self.database.path.name):
            self._relocate_owned_data_with_settings(destination, settings)

    def _relocate_owned_data_with_settings(
        self, destination: Path, settings: SettingsDraft
    ) -> None:
        """Prepare a fully updated copy, then atomically switch directories.

        The original database is intentionally retained as a recovery copy.
        Existing target databases are never overwritten through this setting;
        users should use the explicit restore workflow for that operation.
        """

        target = destination / self.database.path.name

        sidecars = ("-wal", "-shm", "-journal")
        occupied = "目标目录包含数据库或 SQLite 侧文件；不会覆盖。旧数据库请先使用离线转换工具。"

        def require_absent(base: Path, suffixes: tuple[str, ...], message: str) -> None:
            for suffix in suffixes:
                try:
                    Path(f"{base}{suffix}").lstat()
                except FileNotFoundError:
                    continue
                raise ValueError(message)

        require_absent(target, ("", *sidecars), occupied)
        self.backups.create_backup(prefix="before_data_directory_change")
        destination.mkdir(parents=True, exist_ok=True)
        prepared = None
        published_identity = None
        try:
            with TemporaryDirectory(prefix=".caloriek-move-", dir=destination) as temporary:
                stage = Path(temporary) / target.name
                # The backup API copies a consistent current-schema snapshot.
                with closing(sqlite3.connect(self.database.path.as_uri() + "?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(stage)) as copied:
                        source.backup(copied)
                with closing(Database(stage)) as staged_database:
                    staged_database.initialize(seed_foods=False)
                    self._apply_settings(staged_database, settings)
                    DailyMetricsService(staged_database).ensure_calculated(date.today())
                    with staged_database.connection() as connection:
                        checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        if not checkpoint or tuple(checkpoint) != (0, 0, 0):
                            raise RuntimeError("数据目录切换的暂存副本未完成 WAL checkpoint。")
                # Move only a standalone main file, retaining its WAL mode.
                require_absent(stage, sidecars, "数据目录切换的暂存副本仍有 SQLite 侧文件。")
                staged_file = stage.stat()
                if not staged_file.st_ino:
                    raise RuntimeError("无法确认数据目录切换的暂存文件身份。")
                require_absent(target, ("", *sidecars), occupied)
                # Do not clobber a file added after preflight.
                if os.name == "nt":
                    stage.rename(target)
                else:
                    os.link(stage, target)
                published_identity = staged_file
            prepared = ApplicationContext(destination)
            save_data_dir_preference(destination)
        except BaseException as failure:
            if prepared is not None:
                prepared.database.close()
            if published_identity is not None:
                try:
                    _discard_published_copy(target, published_identity)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    raise RuntimeError(
                        f"数据目录切换失败：{failure}；无法安全移除本次发布的目标：{cleanup_error}"
                    ) from failure
            raise
        # No filesystem or database work remains after preference publication.
        self.__dict__.update(prepared.__dict__)

    def backup_data(self, destination: Path) -> Path:
        return self.backups.create_backup(destination)

    def restore_data(self, backup_file: Path) -> None:
        self.backups.restore_backup(backup_file)
        self.meal_copy.discard()  # A restored file can reuse the same intake IDs.
        self._pending_recalculation_through = None
        self.database.initialize(seed_foods=False)
        self.daily.refresh_model_settings()

    def export_data(self, destination: Path) -> Path:
        return self.backups.export_json(destination)

    def get_daily_nutrition(self, day: date) -> DailyNutrition:
        """Read snapshots only; selecting a nutrition date never recalculates energy."""
        return self.nutrition.daily_totals(day)

    def get_chart_candles(self, window: CandleRange) -> tuple[CandleDTO, ...]:
        """Navigation reads eligible cache rows only. Legacy future facts belong in history."""
        candles, _ = self.history.read_candle_window(
            start_day=window.start_day, end_day=min(window.end_day, date.today()),
        )
        return candles

    def get_dashboard(self, on_date: date | None = None, *, include_default_chart: bool = True) -> DashboardDTO:
        # Keep the default window, today's projection and the snapshot label on one local date.
        as_of = datetime.now()
        target = on_date or as_of.date()
        self._ensure_calculated(target)
        start = CandleRange.ending_on(target).start_day if include_default_chart else target
        candles, current_row = self.history.read_candle_window(start_day=start, end_day=target)
        actual = self.daily._latest_actual_row(on_or_before=target)
        actual_weight = float(actual["weight_kg"]) if actual is not None else None
        actual_at = (
            parse_local_datetime(actual["occurred_at"]) if actual is not None else None
        )
        if target == as_of.date():
            projection = self.daily.calculate_today_projection(as_of)
        else:
            projection = None
        baseline = float(current_row["baseline_kj"]) if current_row else 0.0
        cached_prediction = current_row["predicted_close_kg"] if current_row else None
        treemap_items = self.treemap.build_day(target, baseline_kj=baseline)
        return DashboardDTO(
            as_of=as_of,
            nutrition=self.get_daily_nutrition(target),
            latest_actual_weight_kg=actual_weight,
            latest_actual_at=actual_at,
            predicted_weight_kg=(
                projection.predicted_close_kg
                if projection is not None
                else (float(cached_prediction) if cached_prediction is not None else None)
            ),
            predicted_change_kg=(
                projection.predicted_change_from_actual_kg
                if projection is not None
                else (
                    float(cached_prediction) - actual_weight
                    if cached_prediction is not None and actual_weight is not None
                    else None
                )
            ),
            intake_kj=(
                projection.today_intake_kj
                if projection is not None
                else (float(current_row["intake_kj"]) if current_row else 0.0)
            ),
            baseline_kj=(
                projection.today_baseline_projected_kj
                if projection is not None
                else baseline
            ),
            exercise_kj=(
                projection.today_exercise_kj
                if projection is not None
                else (float(current_row["exercise_kj"]) if current_row else 0.0)
            ),
            total_burn_kj=(
                projection.today_total_burn_projected_kj
                if projection is not None
                else (float(current_row["total_burn_kj"]) if current_row else 0.0)
            ),
            balance_kj=(
                projection.today_balance_kj
                if projection is not None
                else (float(current_row["balance_kj"]) if current_row else 0.0)
            ),
            candles=candles if include_default_chart else (),
            treemap_items=tuple(
                TreemapItemDTO(
                    key=item.key,
                    name=item.name,
                    kj=item.kj,
                    side=item.side,
                    category=item.category,
                    protein_g=item.details.get("protein_g"),
                    fat_g=item.details.get("fat_g"),
                    carb_g=item.details.get("carb_g"),
                    fiber_g=item.details.get("fiber_g"),
                    duration_min=item.details.get("duration_min"),
                )
                for item in treemap_items
            ),
            calibration_kj_day=(
                projection.calibration_kj_day
                if projection is not None
                else (float(current_row["calibration_kj"]) if current_row else 0.0)
            ),
        )


__all__ = ["ApplicationContext", "DEFAULT_EXERCISES"]
