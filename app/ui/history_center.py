"""Search and maintain recorded facts independently of the dashboard's candle window."""

from datetime import date, timedelta

from PySide6.QtCore import QDate, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCalendarWidget, QComboBox, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QStyle,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QWidgetAction,
)

from app.energy_units import format_energy
from app.nutrition import NUTRIENT_NAMES
from .context import DailyRecordDTO, HistoryFilter, HistoryPage, RecordKey, UIContext
from .daily_timeline import change_active_from_view, record_editor
from .nutrition import NUTRIENT_CAPTIONS


_TYPES = {"food": "食品", "recipe": "食谱", "custom": "自定义饮食", "exercise": "运动", "weight": "体重"}


class _DateField(QLineEdit):
    """Keep the full Python date range editable, irrespective of a platform calendar's limits."""

    def __init__(self, name: str, day: date) -> None:
        super().__init__(day.isoformat())
        self.setAccessibleName(name)
        self.setPlaceholderText("YYYY-MM-DD")
        self.setMaxLength(10)
        self.setMaximumWidth(160)
        action = self.addAction(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowDown),
                                QLineEdit.ActionPosition.TrailingPosition)
        action.setText(f"选择{name}")
        action.setToolTip(action.text())
        action.triggered.connect(self._choose_date)

    def day(self) -> date:
        try:
            day = date.fromisoformat(self.text())
            if self.text() == day.isoformat():
                return day
        except ValueError:
            pass
        raise ValueError(f"{self.accessibleName()}须为有效日期（YYYY-MM-DD）")

    def _choose_date(self) -> None:
        menu = QMenu(self)
        calendar = QCalendarWidget()
        calendar.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        selected = QDate.fromString(self.text(), "yyyy-MM-dd")
        if selected.isValid():
            calendar.setSelectedDate(selected)
        item = QWidgetAction(menu)
        item.setDefaultWidget(calendar)
        menu.addAction(item)

        def select(value: QDate) -> None:
            self.setText(value.toString("yyyy-MM-dd"))
            menu.close()

        calendar.clicked.connect(select)
        calendar.activated.connect(select)
        menu.exec(self.mapToGlobal(self.rect().bottomLeft()))
        menu.deleteLater()


class HistoryCenterPage(QWidget):
    data_changed = Signal(bool)

    def __init__(self, context: UIContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._context = context
        self._index = 0
        self._focus: RecordKey | None = None
        self._missing: RecordKey | None = None
        self._page: HistoryPage | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._load)

        layout = QVBoxLayout(self)
        title = QLabel("历史记录")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        dates = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.setAccessibleName("日期模式")
        for label, value in (("日期范围", "range"), ("单日", "day"), ("全部日期（含未来）", "all")):
            self.mode.addItem(label, value)
        today = date.today()
        self.start = _DateField("开始日期", today - timedelta(days=29))
        self.end = _DateField("结束日期", today)
        self.until = QLabel("至")
        for widget in (self.mode, self.start, self.until, self.end):
            dates.addWidget(widget)
        dates.addStretch()
        self.reload = QPushButton("刷新")
        self.reload.clicked.connect(self.refresh)
        dates.addWidget(self.reload)
        layout.addLayout(dates)

        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索记录名称或备注")
        self.search.setPlaceholderText("搜索记录名称或备注")
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        self.kind = QComboBox()
        self.kind.setAccessibleName("记录类型")
        self.kind.addItem("全部类型", "all")
        for key, label in _TYPES.items():
            self.kind.addItem(label, key)
        filters.addWidget(self.kind)
        self.activity = QComboBox()
        self.activity.setAccessibleName("记录状态")
        for label, value in (("全部状态", "all"), ("有效", "active"), ("已删除", "deleted")):
            self.activity.addItem(label, value)
        filters.addWidget(self.activity)
        layout.addLayout(filters)

        self.table = QTableWidget(0, 6)
        self.table.setAccessibleName("历史记录列表")
        self.table.setHorizontalHeaderLabels(("原始记录时间", "类型", "项目", "份量 / 时长", "能量", "状态"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.setColumnWidth(0, 202)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)
        footer = QHBoxLayout()
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setAccessibleName("历史查询状态")
        footer.addWidget(self.message, 1)
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.previous.clicked.connect(lambda: self._turn(-1))
        self.next.clicked.connect(lambda: self._turn(1))
        footer.addWidget(self.previous)
        footer.addWidget(self.next)
        layout.addLayout(footer)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("所选记录原始明细")
        self.details.setPlaceholderText("未选择记录")
        self.details.setMaximumHeight(116)
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        self.locate = QPushButton("在全部记录中定位")
        self.locate.clicked.connect(self._locate)
        actions.addWidget(self.locate)
        actions.addStretch()
        self.edit = QPushButton("编辑")
        self.toggle = QPushButton("删除")
        self.edit.clicked.connect(self._edit)
        self.toggle.clicked.connect(self._toggle)
        actions.addWidget(self.edit)
        actions.addWidget(self.toggle)
        layout.addLayout(actions)
        for box in (self.mode, self.kind, self.activity):
            box.currentIndexChanged.connect(self._filter_changed)
        for entry in (self.search, self.start, self.end):
            entry.textChanged.connect(self._filter_changed)
            entry.returnPressed.connect(self.refresh)
        self._clear_rows()

    def _filters(self) -> HistoryFilter:
        mode = self.mode.currentData()
        start = date.min if mode == "all" else self.start.day()
        end = date.max if mode == "all" else start if mode == "day" else self.end.day()
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        return HistoryFilter(start, end, self.kind.currentData(), self.activity.currentData(), self.search.text())

    def _show_date_controls(self) -> None:
        mode = self.mode.currentData()
        self.start.setVisible(mode != "all")
        self.until.setVisible(mode == "range")
        self.end.setVisible(mode == "range")

    def _filter_changed(self) -> None:
        self._show_date_controls()
        self._index = 0
        self._missing = None
        self._queue(180)

    def _clear_rows(self) -> None:
        self._page = None
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
        self.details.clear()
        self.edit.setEnabled(False)
        self.toggle.setEnabled(False)
        self.toggle.setText("删除")
        self.locate.hide()
        self.previous.setEnabled(False)
        self.next.setEnabled(False)

    def _queue(self, delay: int) -> None:
        self._clear_rows()  # A stale row cannot accept an edit while a different filter is pending.
        self.message.setText("正在读取历史记录…")
        self._timer.start(delay)

    def refresh(self) -> None:
        self._queue(0)

    def reset_source(self) -> None:
        # A restored database may reuse a numeric ID for an unrelated fact.
        self._timer.stop()
        self._index, self._focus, self._missing = 0, None, None
        self._clear_rows()
        if self.isVisible():
            self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _load(self) -> None:
        self._timer.stop()
        try:
            filters = self._filters()
            page = self._context.get_history_page(filters, page_index=self._index, focus=self._focus)
            unit = self._context.get_energy_display_unit()
            rows = []
            for record in page.records:
                key = (record.intake_source_type or "").lower() if record.kind == "intake" else record.kind
                quantity = (f"{record.duration_min} min" if record.kind == "exercise"
                            else f"{record.amount} {record.unit}")
                rows.append((
                    record.stored_timestamp or record.occurred_at.isoformat(sep=" "),
                    _TYPES[key], record.name, quantity,
                    format_energy(record.energy_kj, unit) if record.kind != "weight" else "不适用",
                    "有效" if record.active else "已删除",
                ))
        except Exception as exc:
            self._clear_rows()
            self.message.setText(f"未能读取历史记录：{exc}")
            return

        self._index = page.page_index
        self._page = page
        focus = self._focus
        selected_row = None
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(rows))
            for i, (record, cells) in enumerate(zip(page.records, rows, strict=True)):
                for col, value in enumerate(cells):
                    item = QTableWidgetItem(value)
                    if col == 0:
                        item.setData(Qt.ItemDataRole.UserRole, record)
                    self.table.setItem(i, col, item)
                if focus == (record.kind, record.record_id):
                    selected_row = i
            self.table.clearSelection()
            if selected_row is not None:
                self.table.selectRow(selected_row)
        self._selection_changed()
        self.previous.setEnabled(self._index > 0)
        self.next.setEnabled((self._index + 1) * page.page_size < page.total)
        pages = (page.total + page.page_size - 1) // page.page_size
        text = f"共 {page.total} 条 · 第 {self._index + 1} / {pages} 页" if page.total else "没有符合条件的记录"
        if focus is not None and selected_row is None:
            if self.mode.currentData() != "all" or filters.record_type != "all" or filters.status != "all" or filters.keyword.strip():
                self._missing = focus
                text += "；原选记录不在当前结果中"
            else:
                self._missing = None
                text += "；原选记录已不存在"
        self.locate.setVisible(self._missing is not None)
        self.message.setText(text)

    def _selected(self) -> DailyRecordDTO | None:
        rows = self.table.selectionModel().selectedRows(0)
        return rows[0].data(Qt.ItemDataRole.UserRole) if self._page is not None and rows else None

    def _selection_changed(self) -> None:
        record = self._selected()
        self.edit.setEnabled(record is not None and record.active)
        self.toggle.setEnabled(record is not None)
        self.toggle.setText("恢复" if record is not None and not record.active else "删除")
        if record is None:
            self._focus = None
            self.details.clear()
            return
        self._focus = (record.kind, record.record_id)
        self._missing = None
        self.locate.hide()
        when = record.stored_timestamp or record.occurred_at.isoformat(sep=" ")
        lines = [f"{record.name}  ·  {record.kind} #{record.record_id}  ·  {when}"]
        if record.kind == "intake":
            nutrition = record.intake_nutrition
            amounts = []
            for caption, field in zip(NUTRIENT_CAPTIONS, NUTRIENT_NAMES, strict=True):
                value = getattr(nutrition.values, field)
                amounts.append(f"{caption} " + ("未知" if value is None else f"{value} g"))
            lines.append(f"饮食快照：{record.amount} {record.unit}  ·  {record.energy_kj} kJ  ·  {record.meal_type}")
            lines.append(("营养完整：" if nutrition.complete else "营养不完整：") + "  ·  ".join(amounts))
        elif record.kind == "exercise":
            lines.append(f"运动快照：{record.duration_min} min  ·  {record.energy_kj} kJ")
        else:
            lines.append(f"实际称重：{record.amount} kg  ·  {record.weight_anchor}")
        lines.append("备注：" + (record.note or "无"))
        self.details.setPlainText("\n".join(lines))

    def _turn(self, step: int) -> None:
        self._focus = self._missing = None
        self._index += step
        self.refresh()

    def _locate(self) -> None:
        if self._missing is None:
            return
        self._focus, self._missing = self._missing, None
        for box in (self.mode, self.kind, self.activity):
            with QSignalBlocker(box):
                box.setCurrentIndex(box.findData("all"))
        with QSignalBlocker(self.search):
            self.search.clear()
        self._index = 0
        self._show_date_controls()
        self.refresh()

    def _committed(self, pending: bool) -> None:
        self.refresh()
        self.data_changed.emit(pending)

    def _edit(self) -> None:
        record = self._selected()
        if record is None or not record.active:
            return
        try:
            dialog = record_editor(self._context, self, record)
            try:
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
                pending, changed = dialog.recalculation_pending, dialog.changed
            finally:
                dialog.deleteLater()
        except Exception as exc:
            self.refresh()
            QMessageBox.warning(self, "无法打开记录", str(exc))
            return
        # A failed rebuild may have committed before the user closed the editor.
        if pending or (accepted and changed):
            self._committed(pending)

    def _toggle(self) -> None:
        record = self._selected()
        if record is not None:
            change_active_from_view(self, self._context, record, refresh=self.refresh, committed=self._committed)
