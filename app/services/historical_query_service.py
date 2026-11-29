"""Bounded reads and DTO mapping for dated facts and already-calculated candles."""

from __future__ import annotations

from datetime import date
from typing import Any

from app.db.database import Database, normalize_date
from app.nutrition import intake_contribution
from app.services.daily_metrics_service import DailyMetricsService
from app.timestamps import parse_datetime, parse_local_datetime
from app.ui.context import CandleDTO, DailyRecordDTO, HistoryFilter, HistoryPage, RecordKey


class HistoricalQueryService:
    def __init__(self, database: Database, daily: DailyMetricsService) -> None:
        self.db = database
        self.daily = daily

    def _sources(self):
        return (
            ("intake", "intake_events", self.intake_record),
            ("exercise", "exercise_events", self.exercise_record),
            ("weight", "weight_measurements", self._weight_record),
        )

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
            for _, table, to_record in self._sources():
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

    def record_page(
        self, filters: HistoryFilter, *, page_index: int = 0, page_size: int = 50,
        focus: RecordKey | None = None,
    ) -> HistoryPage:
        """Page actual facts newest first. A still-matching focus takes precedence over page_index."""
        start, end = normalize_date(filters.start_day), normalize_date(filters.end_day)
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        if not 1 <= page_size <= 100 or page_index < 0:
            raise ValueError("无效的分页范围")
        if filters.record_type not in ("all", "food", "recipe", "custom", "exercise", "weight"):
            raise ValueError("无效的记录类型")
        if filters.status not in ("all", "active", "deleted"):
            raise ValueError("无效的记录状态")

        params: dict[str, Any] = {"start": start, "end": end}
        conditions = ["local_date BETWEEN :start AND :end"]
        if filters.status != "all":
            conditions.append("active = :active")
            params["active"] = int(filters.status == "active")
        needle = filters.keyword.strip().casefold()
        params["term"] = needle
        selects = []
        sources = self._sources()
        for kind, table, _ in sources:
            where = conditions.copy()
            if filters.record_type in ("food", "recipe", "custom"):
                if kind != "intake":
                    continue
                where.append("source_type = :source_type")
                params["source_type"] = filters.record_type.upper()
            elif filters.record_type not in ("all", kind):
                continue
            if needle:
                name = "'体重'" if kind == "weight" else "name_snapshot"
                where.append(f"(instr(history_fold({name}), :term) OR instr(history_fold(COALESCE(note, '')), :term))")
            selects.append(
                f"SELECT local_date AS day, occurred_at AS clock, '{kind}' AS kind, id FROM {table} "
                f"WHERE {' AND '.join(where)}"
            )
        keys = " UNION ALL ".join(selects)
        order = "day DESC, clock COLLATE CALORIEK_LOCAL DESC, kind DESC, id DESC"
        with self.db.connection() as connection:
            # Count, locate and hydrate from the same read snapshot, on the existing owner thread.
            if needle:
                connection.create_function("history_fold", 1, str.casefold, deterministic=True)
            connection.execute("BEGIN")
            total = connection.execute(f"SELECT count(*) FROM ({keys})", params).fetchone()[0]
            if not total:
                return HistoryPage((), 0, 0, page_size)
            page_index = min(page_index, (total - 1) // page_size)
            if focus is not None:
                params.update(focus_kind=focus[0], focus_id=focus[1])
                anchor = connection.execute(
                    f"SELECT day, clock FROM ({keys}) WHERE kind = :focus_kind AND id = :focus_id", params,
                ).fetchone()
                if anchor is not None:
                    params.update(day=anchor["day"], clock=anchor["clock"])
                    ahead = connection.execute(
                        f"SELECT count(*) FROM ({keys}) WHERE (day, clock COLLATE CALORIEK_LOCAL, kind, id) "
                        "> (:day, :clock, :focus_kind, :focus_id)", params,
                    ).fetchone()[0]
                    page_index = ahead // page_size
            params.update(limit=page_size, offset=page_index * page_size)
            page_keys = [
                (row["kind"], row["id"]) for row in connection.execute(
                    f"SELECT kind, id FROM ({keys}) ORDER BY {order} LIMIT :limit OFFSET :offset", params,
                )
            ]
            records = {}
            for kind, table, to_record in sources:
                ids = [row_id for row_kind, row_id in page_keys if row_kind == kind]
                if ids:
                    marks = ",".join("?" for _ in ids)
                    for row in connection.execute(f"SELECT * FROM {table} WHERE id IN ({marks})", ids):
                        records[kind, row["id"]] = to_record(dict(row))
            return HistoryPage(tuple(records[key] for key in page_keys), total, page_index, page_size)

    @staticmethod
    def intake_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "intake", int(row["id"]), parse_datetime(row["occurred_at"]),
            row["name_snapshot"], note=row["note"] or "", amount=float(row["amount"]),
            unit=row["unit"], meal_type=row["meal_type"], energy_kj=float(row["kj_snapshot"]),
            intake_source_type=row["source_type"], intake_source_id=row["source_id"],
            intake_nutrition=intake_contribution(row), active=bool(row["active"]),
            stored_timestamp=row["occurred_at"],
        )

    @staticmethod
    def exercise_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "exercise", int(row["id"]), parse_datetime(row["occurred_at"]),
            row["name_snapshot"], note=row["note"] or "", duration_min=float(row["duration_min"]),
            energy_kj=float(row["active_kj"]), exercise_type_id=row["exercise_type_id"], active=bool(row["active"]),
            stored_timestamp=row["occurred_at"],
        )

    @staticmethod
    def _weight_record(row: dict[str, Any]) -> DailyRecordDTO:
        return DailyRecordDTO(
            "weight", int(row["id"]), parse_datetime(row["occurred_at"]),
            "体重", note=row["note"] or "", amount=float(row["weight_kg"]), unit="kg",
            weight_anchor=row["anchor"], active=bool(row["active"]),
            stored_timestamp=row["occurred_at"],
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
                open_source=row["open_source"] or "",
                close_source=row["close_source"] or "",
            )
            for row in rows
            # OHLC is nullable independently of the day's energy summary. Never substitute a prediction.
            if all(row[field] is not None for field in ("open_kg", "high_kg", "low_kg", "close_kg"))
        )
        current_row = rows[-1] if rows and rows[-1]["date"] == end_day.isoformat() else None
        return candles, current_row
