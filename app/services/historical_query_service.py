"""Bounded reads and DTO mapping for dated facts and already-calculated candles."""

from __future__ import annotations

from datetime import date
from typing import Any

from app.db.database import Database, normalize_date
from app.nutrition import intake_contribution
from app.services.daily_metrics_service import DailyMetricsService
from app.timestamps import parse_datetime, parse_local_datetime
from app.ui.context import CandleDTO, DailyRecordDTO


class HistoricalQueryService:
    def __init__(self, database: Database, daily: DailyMetricsService) -> None:
        self.db = database
        self.daily = daily

    def list_records(
        self, *, start_day: date | str, end_day: date | str, include_inactive: bool = False,
    ) -> tuple[DailyRecordDTO, ...]:
        """Read facts in an inclusive stored local-date range. A reversed range is empty."""
        start = normalize_date(start_day)
        end = normalize_date(end_day)
        if start > end:
            return ()

        active_filter = "" if include_inactive else " AND active = 1"
        records: list[DailyRecordDTO] = []
        with self.db.connection() as connection:
            for table, to_record in (
                ("intake_events", self.intake_record),
                ("exercise_events", self.exercise_record),
                ("weight_measurements", self._weight_record),
            ):
                rows = connection.execute(
                    f"SELECT * FROM {table} WHERE local_date BETWEEN ? AND ?{active_filter}",
                    (start, end),
                )
                records.extend(to_record(dict(row)) for row in rows)

        # Use the recorded clock for ordering while preserving the offset in each DTO.
        records.sort(key=lambda record: (
            parse_local_datetime(record.occurred_at), record.kind, record.record_id,
        ))
        return tuple(records)

    @staticmethod
    def intake_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "intake", int(row["id"]), parse_datetime(row["occurred_at"]),
            row["name_snapshot"], note=row["note"] or "", amount=float(row["amount"]),
            unit=row["unit"], meal_type=row["meal_type"], energy_kj=float(row["kj_snapshot"]),
            intake_source_type=row["source_type"], intake_source_id=row["source_id"],
            intake_nutrition=intake_contribution(row), active=bool(row["active"]),
        )

    @staticmethod
    def exercise_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "exercise", int(row["id"]), parse_datetime(row["occurred_at"]),
            row["name_snapshot"], note=row["note"] or "", duration_min=float(row["duration_min"]),
            energy_kj=float(row["active_kj"]), exercise_type_id=row["exercise_type_id"], active=bool(row["active"]),
        )

    @staticmethod
    def _weight_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "weight", int(row["id"]), parse_datetime(row["occurred_at"]),
            "体重", note=row["note"] or "", amount=float(row["weight_kg"]), unit="kg",
            weight_anchor=row["anchor"], active=bool(row["active"]),
        )

    def read_candle_window(
        self, *, start_day: date, end_day: date,
    ) -> tuple[tuple[CandleDTO, ...], dict[str, Any] | None]:
        """Read cached candles within both inclusive bounds and the row for end_day, if present."""
        if start_day > end_day:
            return (), None

        rows = self.daily.list_metrics(start_day=start_day, end_day=end_day)
        candles = tuple(
            CandleDTO(
                local_date=date.fromisoformat(row["date"]),
                open_kg=float(row["open_kg"]),
                high_kg=float(row["high_kg"]),
                low_kg=float(row["low_kg"]),
                close_kg=float(row["close_kg"]),
                intake_kj=float(row["intake_kj"]),
                burn_kj=float(row["total_burn_kj"]),
                balance_kj=float(row["balance_kj"]),
                actual_weight_count=int(row["actual_weight_count"]),
                open_source=str(row["open_source"]),
                close_source=str(row["close_source"]),
            )
            for row in rows
        )
        current_row = rows[-1] if rows and rows[-1]["date"] == end_day.isoformat() else None
        return candles, current_row
