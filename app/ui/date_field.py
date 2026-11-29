"""Editable ISO local date with an optional calendar, shared by history views."""

from datetime import date

from PySide6.QtCore import QDate
from PySide6.QtWidgets import QCalendarWidget, QLineEdit, QMenu, QStyle, QWidgetAction


class DateField(QLineEdit):
    """Keep the full Python date range editable regardless of the platform calendar's limits."""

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
