"""Select intake facts from one local day, inspect the exact copy and confirm once."""

from datetime import date, timedelta

from PySide6.QtCore import QDateTime, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDateTimeEdit, QDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.energy_units import format_energy
from .context import DailyRecordDTO, MealCopyPreview, PostCommitRecalculationError, UIContext
from .date_field import DateField
from .nutrition import NUTRIENT_CAPTIONS


_MEALS = {"BREAKFAST": "早餐", "LUNCH": "午餐", "DINNER": "晚餐", "SNACK": "零食", "OTHER": "其它"}
_KINDS = {"FOOD": "食品", "RECIPE": "食谱", "CUSTOM": "自定义"}


def _quantity(amount: float, unit: str) -> str:
    return f"{amount} " + {"recipe": "份食谱", "serving": "份"}.get(unit, unit)


class MealCopyDialog(QDialog):
    def __init__(
        self, context: UIContext, parent: QWidget | None = None, *, record: DailyRecordDTO | None = None,
    ) -> None:
        super().__init__(parent)
        self._context = context
        self._records: tuple[DailyRecordDTO, ...] = ()
        self._preview: MealCopyPreview | None = None
        self.changed = self.recalculation_pending = False
        self.setWindowTitle("复制饮食")
        self.resize(780, 600)
        root = QVBoxLayout(self)
        root.addWidget(QLabel("勾选要复制的有效饮食，或按餐选择。所有副本使用同一个目标时间，原记录保持不变。"))
        source = QHBoxLayout()
        source.addWidget(QLabel("来源日期"))
        day = record.occurred_at.date() if record else date.today() - timedelta(days=1)
        self.source_date = DateField("饮食来源日期", day)
        source.addWidget(self.source_date)
        yesterday = QPushButton("昨天")
        yesterday.clicked.connect(lambda: self.source_date.setText((date.today() - timedelta(days=1)).isoformat()))
        source.addWidget(yesterday)
        source.addStretch()
        self.meal = QComboBox()
        self.meal.setAccessibleName("按餐选择饮食")
        self.meal.addItem("按餐选择…")
        self.meal.addItem("当天全部", "all")
        for key, label in _MEALS.items():
            self.meal.addItem(label, key)
        self.meal.currentIndexChanged.connect(self._select_meal)
        source.addWidget(self.meal)
        clear = QPushButton("清空选择")
        clear.clicked.connect(lambda: self._check_meal(None))
        source.addWidget(clear)
        root.addLayout(source)

        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("可复制的原饮食记录")
        self.table.setHorizontalHeaderLabels(("选择 · 时间 / 餐次", "类型 / 名称", "原份量", "原能量"))
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 170)
        self.table.setColumnWidth(2, 140)
        self.table.setColumnWidth(3, 125)
        root.addWidget(self.table, 3)

        options = QHBoxLayout()
        options.addWidget(QLabel("目标时间"))
        self.target = QDateTimeEdit(QDateTime.currentDateTime())
        self.target.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.target.setAccessibleName("复制目标日期和时间")
        self.target.setCalendarPopup(True)
        options.addWidget(self.target)
        self.mode = QComboBox()
        self.mode.setAccessibleName("复制方式")
        self.mode.addItem("原样复制历史快照", "snapshot")
        self.mode.addItem("按当前食品 / 食谱重算", "catalog")
        options.addWidget(self.mode, 1)
        root.addLayout(options)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setObjectName("muted")
        root.addWidget(self.hint)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("待保存饮食预览")
        self.details.setPlaceholderText("选择记录并核对目标时间后，点击“预览复制”。")
        root.addWidget(self.details, 2)

        actions = QHBoxLayout()
        self.preview_button = QPushButton("预览复制")
        self.save_button = QPushButton("保存副本…")
        self.save_button.setProperty("primary", True)
        cancel = QPushButton("取消")
        actions.addWidget(self.preview_button)
        actions.addStretch()
        actions.addWidget(cancel)
        actions.addWidget(self.save_button)
        root.addLayout(actions)
        self.source_date.textChanged.connect(lambda _text: self._load_day())
        self.table.itemChanged.connect(self._invalidate)
        self.target.dateTimeChanged.connect(self._invalidate)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.preview_button.clicked.connect(self._prepare)
        self.save_button.clicked.connect(self._save)
        cancel.clicked.connect(self.reject)
        self.finished.connect(self._invalidate)
        self._mode_changed()
        self._load_day(focus=record.record_id if record else None)

    def _mode_changed(self) -> None:
        self.hint.setText(
            "原样保留名称、餐次、备注、份量、能量和各项营养。支持自定义饮食及已停用的食品或食谱。"
            if self.mode.currentData() == "snapshot"
            else "使用当前来源和原份量重算。命名份量需重新选择。自定义或失效来源请使用历史快照。"
        )
        self._invalidate()

    def _load_day(self, *, focus: int | None = None) -> None:
        self._records = ()
        self.table.setRowCount(0)
        self._invalidate()
        try:
            day = self.source_date.day()
            unit = self._context.get_energy_display_unit()
            self._records = tuple(
                entry for entry in self._context.get_daily_records(day) if entry.kind == "intake" and entry.active
            )
        except Exception as exc:
            self.details.setPlainText(f"无法读取原记录：{exc}")
            return
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self._records))
            for row, entry in enumerate(self._records):
                check = QTableWidgetItem(f"{entry.occurred_at:%H:%M:%S} · {_MEALS[entry.meal_type]}")
                check.setCheckState(Qt.CheckState.Checked if entry.record_id == focus else Qt.CheckState.Unchecked)
                self.table.setItem(row, 0, check)
                for col, text in enumerate((
                    f"【{_KINDS.get(entry.intake_source_type, '饮食')}】{entry.name}",
                    _quantity(entry.amount, entry.unit), format_energy(entry.energy_kj, unit),
                ), 1):
                    item = QTableWidgetItem(text)
                    item.setToolTip(f"#{entry.record_id}  {text}\n{entry.note}")
                    self.table.setItem(row, col, item)
        self._invalidate()
        if not self._records:
            self.details.setPlainText("当天没有可复制的有效饮食。")

    def _select_meal(self) -> None:
        self._check_meal(self.meal.currentData())
        with QSignalBlocker(self.meal):
            self.meal.setCurrentIndex(0)

    def _check_meal(self, key: str | None) -> None:
        with QSignalBlocker(self.table):
            for row, record in enumerate(self._records):
                checked = key in ("all", record.meal_type)
                self.table.item(row, 0).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self._invalidate()

    def _selection(self) -> tuple[DailyRecordDTO, ...]:
        return tuple(
            record for row, record in enumerate(self._records)
            if self.table.item(row, 0).checkState() == Qt.CheckState.Checked
        )

    def _invalidate(self) -> None:
        if self._preview is not None:
            self._context.discard_meal_copy(self._preview)
        self._preview = None
        self.details.clear()
        self.save_button.setEnabled(False)
        self.preview_button.setEnabled(bool(self._selection()) and not self.changed)

    def _servings(self, records: tuple[DailyRecordDTO, ...]) -> dict[int, int] | None:
        choices = {}
        for record in records:
            if record.intake_source_type != "FOOD" or record.intake_source_id is None:
                continue
            source = self._context.get_food_intake_source(record.intake_source_id)
            options = {
                f"{s.name}（{s.serving_amount} {s.serving_unit} = {s.base_amount} {s.basis_unit}）": s.serving_id
                for s in source.servings if s.serving_unit == record.unit
            }
            if not options:
                continue
            base = f"直接按 {record.unit} 计量"
            labels = ([base] if record.unit in source.allowed_units else []) + list(options)
            selected, ok = QInputDialog.getItem(
                self, "选择当前份量", f"#{record.record_id} {record.name} · {_quantity(record.amount, record.unit)}"
                "\n原记录未保存份量编号，请确认当前换算方式。", labels, 0, False,
            )
            if not ok:
                return None
            if selected != base:
                choices[record.record_id] = options[selected]
        return choices

    def _prepare(self) -> None:
        self._invalidate()
        selected = self._selection()
        if self.changed or not selected:
            return
        mode = self.mode.currentData()
        try:
            servings = self._servings(selected) if mode == "catalog" else {}
            if servings is None:
                return
            preview = self._context.preview_meal_copy(
                tuple(row.record_id for row in selected), source_day=self.source_date.day(),
                target=self.target.dateTime().toPython(), mode=mode, serving_ids=servings,
            )
        except Exception as exc:
            self.details.setPlainText(f"无法预览，未保存任何项目。\n{exc}")
            return
        lines = [f"{self.mode.currentText()} · {preview.target:%Y-%m-%d %H:%M:%S} · 新增 {len(preview.items)} 条"]
        for item in preview.items:
            portion = item.portion
            source = f"原记录 #{item.record_id} · {item.original_time}"
            if mode == "catalog":
                source += f" · {item.original.name} · {item.original.energy_kj} kJ"
            lines.append(source)
            lines.append(f"{_MEALS[item.meal_type]} · {_KINDS[item.source_type]} · {portion.name}  "
                         f"{_quantity(portion.amount, portion.unit)} · {portion.energy_kj} kJ")
            values = portion.composition.values.as_tuple()
            nutrients = "  ·  ".join(
                f"{name} " + ("未知" if value is None else f"{value} g")
                for name, value in zip(NUTRIENT_CAPTIONS, values, strict=True)
            )
            lines.append(("营养完整： " if portion.composition.complete else "营养不完整： ") + nutrients)
            if item.note:
                lines.append(f"备注：{item.note}")
        self.details.setPlainText("\n".join(lines))
        self._preview = preview
        self.save_button.setEnabled(True)

    def _save(self) -> None:
        preview = self._preview
        if self.changed or preview is None or not self.save_button.isEnabled():
            return
        self.save_button.setEnabled(False)
        answer = QMessageBox.question(
            self, "确认新增饮食",
            f"{self.mode.currentText()}，在 {preview.target:%Y-%m-%d %H:%M:%S} 新增 {len(preview.items)} 条饮食？"
            "\n原记录将保留，副本将另行计入当天统计。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if self._preview is not preview:
            return
        if answer != QMessageBox.StandardButton.Yes:
            self.save_button.setEnabled(True)
            return
        try:
            self._context.save_meal_copy(preview)
        except PostCommitRecalculationError as exc:
            self.changed = self.recalculation_pending = True
            QMessageBox.warning(self, "饮食已复制，图表待刷新", str(exc))
        except Exception as exc:
            self._invalidate()
            self.details.setPlainText(f"复制未保存，请核对后重新预览。\n{exc}")
            return
        self.changed = True
        self.accept()
