"""Date controls for the dashboard's daily chart; no application or database calls."""

from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .context import CANDLE_PRESETS, DEFAULT_CANDLE_DAYS, CandleRange
from .date_field import DateField


class CandleRangeBar(QWidget):
    requested = Signal(object)  # Exact date to highlight on a jump, otherwise None.
    records_requested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.window = CandleRange.ending_on(date.today())
        self._follow_today = True
        self.preset = QComboBox()
        self.preset.setAccessibleName("日 K 线日期范围")
        for days in CANDLE_PRESETS:
            self.preset.addItem(f"{days} 日", days)
        self.preset.addItem("自定义", "custom")
        self.preset.setCurrentIndex(self.preset.findData(DEFAULT_CANDLE_DAYS))
        self.anchor = DateField("日线截至日期", self.window.end_day)
        self.jump = QPushButton("跳转")
        self.jump.setAccessibleName("跳转至指定日期，以该日为范围末日")
        self.today = QPushButton("回到今天")
        self.records = QPushButton("查看范围记录")
        self.records.setAccessibleName("在历史记录中心查看当前范围的全部记录")
        top = QHBoxLayout()
        top.addWidget(self.preset)
        top.addWidget(QLabel("截至"))
        top.addWidget(self.anchor)
        top.addWidget(self.jump)
        top.addWidget(self.today)
        top.addStretch()
        top.addWidget(self.records)

        self.custom = QWidget()
        fields = QHBoxLayout(self.custom)
        fields.setContentsMargins(0, 0, 0, 0)
        self.start = DateField("日线开始日期", self.window.start_day)
        self.end = DateField("日线结束日期", self.window.end_day)
        self.apply = QPushButton("应用范围")
        for widget in (QLabel("从"), self.start, QLabel("至"), self.end, self.apply):
            fields.addWidget(widget)
        fields.addStretch()
        self.custom.hide()
        self.status = QLabel()
        self.status.setAccessibleName("日线范围与缓存状态")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addWidget(self.custom)
        layout.addWidget(self.status)

        self.preset.currentIndexChanged.connect(self._preset_changed)
        self.jump.clicked.connect(self._jump)
        self.anchor.returnPressed.connect(self._jump)
        self.today.clicked.connect(self._today)
        self.apply.clicked.connect(self._apply)
        self.start.returnPressed.connect(self._apply)
        self.end.returnPressed.connect(self._apply)
        self.records.clicked.connect(lambda: self.records_requested.emit(self.window))

    @property
    def uses_dashboard_snapshot(self) -> bool:
        return self._follow_today and self.preset.currentData() == DEFAULT_CANDLE_DAYS

    def _set_window(self, window: CandleRange) -> None:
        self.window = window
        self.anchor.setText(window.end_day.isoformat())
        self.start.setText(window.start_day.isoformat())
        self.end.setText(window.end_day.isoformat())

    def follow_on_refresh(self, today: date) -> None:
        if self._follow_today and self.window.end_day != today:
            self._set_window(CandleRange.ending_on(today, self.preset.currentData()))

    def _preset_changed(self) -> None:
        preset = self.preset.currentData()
        self.custom.setVisible(preset == "custom")
        end = self.window.end_day
        self._follow_today = preset != "custom" and end == date.today()
        self._set_window(self.window if preset == "custom" else CandleRange.ending_on(end, preset))
        self.requested.emit(None)

    def _jump(self) -> None:
        try:
            end = self.anchor.day()
        except ValueError as exc:
            self.describe(f"日期未应用：{exc}")
            return
        preset = self.preset.currentData()
        self._follow_today = preset != "custom" and end == date.today()
        self._set_window(CandleRange.ending_on(end, self.window.days if preset == "custom" else preset))
        self.requested.emit(end)

    def _today(self) -> None:
        self.anchor.setText(date.today().isoformat())
        self._jump()

    def _apply(self) -> None:
        try:
            window = CandleRange(self.start.day(), self.end.day())
        except ValueError as exc:
            self.describe(f"日期未应用：{exc}")
            return
        self._follow_today = False
        self._set_window(window)
        self.requested.emit(None)

    def describe(self, message: str) -> None:
        self.status.setText(f"{self.window.start_day.isoformat()} 至 {self.window.end_day.isoformat()} · {message}")
