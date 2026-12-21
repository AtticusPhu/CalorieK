"""Interactive daily weight candlestick chart backed by PyQtGraph."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPicture
from PySide6.QtWidgets import QLabel, QStackedLayout, QToolTip, QWidget

from app.color_modes import candle_palette
from app.energy_units import EnergyUnit, format_energy, normalize_energy_unit

try:  # PySide6 can still show the rest of the application without PyQtGraph.
    import pyqtgraph as pg
except ImportError:  # pragma: no cover - exercised only in a reduced installation
    pg = None  # type: ignore[assignment]


ColorMode = Literal["china", "international"]
_SOURCE_LABELS = {
    "actual": "实测", "theoretical": "模型估算", "theoretical_reverse": "模型反推",
    "previous_close": "沿用前收盘", "": "未记录",
}


@dataclass(frozen=True, slots=True)
class CandlePoint:
    local_date: date
    open_kg: float
    high_kg: float
    low_kg: float
    close_kg: float
    intake_kj: float = 0.0
    burn_kj: float = 0.0
    balance_kj: float = 0.0
    actual_weight_count: int = 0
    open_source: str = ""
    close_source: str = ""

    @property
    def direction_text(self) -> str:
        if self.close_kg > self.open_kg:
            return "上涨"
        if self.close_kg < self.open_kg:
            return "下跌"
        return "横盘"


if pg is not None:

    class _CalendarAxis(pg.AxisItem):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self._first: date | None = None
            self._last: date | None = None
            self._first_x = 0

        def set_span(self, first: date | None, last: date | None, first_x: int = 0) -> None:
            self._first, self._last, self._first_x = first, last, first_x
            self.picture = None
            self.update()

        def tickStrings(
            self,
            values: Sequence[float],
            scale: float,
            spacing: float,
        ) -> list[str]:
            del scale, spacing
            if self._first is None or self._last is None:
                return [""] * len(values)
            span = (self._last - self._first).days
            labels: list[str] = []
            for value in values:
                index = int(round(value))
                offset = index - self._first_x
                if 0 <= offset <= span and abs(value - index) < 0.15:
                    stamp = date.fromordinal(self._first.toordinal() + offset).isoformat()
                    labels.append(stamp if self._first.year != self._last.year else stamp[5:])
                else:
                    labels.append("")
            return labels


    class _CandlestickGraphicsItem(pg.GraphicsObject):
        def __init__(self) -> None:
            super().__init__()
            self._data: dict[int, CandlePoint] = {}
            self._up = QColor("#DC2626")
            self._down = QColor("#059669")
            self._flat = QColor("#64748B")
            self._picture = QPicture()

        def set_data(
            self,
            data: dict[int, CandlePoint],
            up: QColor,
            down: QColor,
            flat: QColor,
        ) -> None:
            self.prepareGeometryChange()
            self._data = data
            self._up, self._down, self._flat = up, down, flat
            self._build_picture()
            self.update()

        def _build_picture(self) -> None:
            picture = QPicture()
            painter = QPainter(picture)
            body_width = 0.62
            up, down, flat = [(pg.mkPen(color, width=1.4), pg.mkBrush(color))
                              for color in (self._up, self._down, self._flat)]
            for index, candle in self._data.items():
                if candle.close_kg > candle.open_kg:
                    pen, brush = up
                elif candle.close_kg < candle.open_kg:
                    pen, brush = down
                else:
                    pen, brush = flat

                painter.setPen(pen)
                painter.setBrush(brush)
                painter.drawLine(
                    pg.Point(index, candle.low_kg),
                    pg.Point(index, candle.high_kg),
                )
                body_low = min(candle.open_kg, candle.close_kg)
                body_height = abs(candle.close_kg - candle.open_kg)
                if body_height < 0.00005:
                    painter.drawLine(
                        pg.Point(index - body_width / 2, candle.open_kg),
                        pg.Point(index + body_width / 2, candle.open_kg),
                    )
                else:
                    painter.drawRect(
                        pg.QtCore.QRectF(
                            index - body_width / 2,
                            body_low,
                            body_width,
                            body_height,
                        )
                    )
            painter.end()
            self._picture = picture

        def paint(self, painter: QPainter, *args: object) -> None:
            del args
            painter.drawPicture(0, 0, self._picture)

        def boundingRect(self):  # type: ignore[no-untyped-def]
            return self._picture.boundingRect()


class CandlestickChart(QWidget):
    """Daily OHLC widget with linear kg axis, pan/zoom and hover crosshair."""

    date_selected = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("体重日 K 线")
        self.setMinimumHeight(290)
        self._data: tuple[CandlePoint, ...] = ()
        self._by_offset: dict[int, CandlePoint] = {}
        self._bounds: tuple[date, date] | None = None
        self._selected_date: date | None = None
        self._selection_line = None
        self._fitted_x: tuple[float, float] | None = None
        self._fitted_y: tuple[float, float] | None = None
        self._color_mode: ColorMode = "china"
        self._display_unit: EnergyUnit = "kj"

        self._stack = QStackedLayout(self)
        self._empty = QLabel("所选范围暂无有效日线", self)
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setObjectName("muted")
        self._empty.setWordWrap(True)

        if pg is None:
            unavailable = QLabel(
                "K 线组件不可用：请安装 PyQtGraph 后重新启动。",
                self,
            )
            unavailable.setAlignment(Qt.AlignmentFlag.AlignCenter)
            unavailable.setWordWrap(True)
            unavailable.setObjectName("muted")
            self._stack.addWidget(unavailable)
            self._plot = None
            self._axis = None
            self._candles = None
            self._v_line = None
            self._h_line = None
            self._proxy = None
            return

        pg.setConfigOptions(antialias=True)
        self._axis = _CalendarAxis(orientation="bottom")
        self._plot = pg.PlotWidget(axisItems={"bottom": self._axis}, parent=self)
        self._plot.setBackground("#FFFFFF")
        self._plot.showGrid(x=True, y=True, alpha=0.14)
        self._plot.setLabel("left", "体重", units="kg")
        self._plot.setLabel("bottom", "日期")
        self._plot.setMouseEnabled(x=True, y=True)
        self._plot.getViewBox().setMouseMode(pg.ViewBox.PanMode)
        self._plot.getViewBox().setLogMode(False, False)
        self._plot.setMenuEnabled(False)

        self._candles = _CandlestickGraphicsItem()
        self._plot.addItem(self._candles)
        self._selection_line = pg.InfiniteLine(
            angle=90, movable=False, pen=pg.mkPen("#2563EB", width=2, style=Qt.PenStyle.DashLine),
        )
        self._selection_line.hide()
        self._plot.addItem(self._selection_line, ignoreBounds=True)
        self._v_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#64748B"))
        self._h_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#64748B"))
        self._v_line.hide()
        self._h_line.hide()
        self._plot.addItem(self._v_line, ignoreBounds=True)
        self._plot.addItem(self._h_line, ignoreBounds=True)
        self._proxy = pg.SignalProxy(
            self._plot.scene().sigMouseMoved,
            rateLimit=40,
            slot=self._mouse_moved,
        )
        self._plot.scene().sigMouseClicked.connect(self._mouse_clicked)

        self._stack.addWidget(self._plot)
        self._stack.addWidget(self._empty)
        self._stack.setCurrentWidget(self._empty)

    def set_color_mode(self, mode: ColorMode) -> None:
        if self._color_mode == mode:
            return
        self._color_mode = mode
        # A display preference must not reset the user's kg-axis zoom/pan.
        self._paint_candles()

    def _paint_candles(self) -> None:
        if pg is None or self._candles is None:
            return
        up_hex, down_hex, flat_hex = candle_palette(self._color_mode)
        self._candles.set_data(
            self._by_offset, QColor(up_hex), QColor(down_hex), QColor(flat_hex)
        )

    def set_data(
        self, data: Sequence[CandlePoint], *, bounds: tuple[date, date] | None = None, fit: bool = False,
    ) -> None:
        points = tuple(data)
        if points and bounds is None:
            bounds = (points[0].local_date, points[-1].local_date)
        changed = points != self._data
        if not changed and bounds == self._bounds:
            if fit:
                self.fit_view()
            self._update_accessibility()
            return
        # Capture before repaint. X is measured in days relative to the first
        # available candle, which can move even when the requested dates do not.
        old_bounds = self._bounds
        viewport = None
        if (not fit and self._plot is not None and self._data and points
                and old_bounds and bounds and old_bounds[0] <= bounds[1] and bounds[0] <= old_bounds[1]):
            (left, right), (bottom, top) = self._plot.viewRange()
            shift = (self._data[0].local_date - points[0].local_date).days
            # Following is reserved for a fitted axis. A zoomed view ending
            # at the latest day is still an explicit historical position.
            if (left, right) != self._fitted_x:
                self._fitted_x = None
            if (bottom, top) != self._fitted_y:
                self._fitted_y = None
            viewport = ((left + shift, right + shift), (bottom, top))
        self._bounds = bounds
        if changed:
            self._data = points
            # Keep X=0 at the first available candle. Earlier empty dates have negative coordinates.
            self._by_offset = {(p.local_date - points[0].local_date).days: p for p in points}
        self._render(repaint=changed)
        if not self._data:
            self._fitted_x = self._fitted_y = None
        elif viewport is not None and old_bounds is not None:
            self._restore_view(viewport, old_bounds)
        else:
            self.fit_view()

    def _fit_ranges(self) -> tuple[tuple[float, float], tuple[float, float]]:
        assert self._bounds is not None
        first, last = self._bounds
        origin = self._data[0].local_date
        padding = 0.8 + ((last - first).days + 1.6) * 0.02
        low = min(point.low_kg for point in self._data)
        high = max(point.high_kg for point in self._data)
        margin = max(high - low, 0.2) * 0.12
        return (
            ((first - origin).days - padding, (last - origin).days + padding),
            (max(0.0, low - margin), high + margin),
        )

    def fit_view(self) -> None:
        """Fit the applied calendar window and all kg values without changing selection."""
        if self._plot is None or not self._data:
            return
        self._clear_cursor()
        x, y = self._fit_ranges()
        self._plot.getViewBox().setRange(xRange=x, yRange=y, padding=0)
        fitted_x, fitted_y = self._plot.viewRange()
        self._fitted_x, self._fitted_y = tuple(fitted_x), tuple(fitted_y)

    def _restore_view(
        self, viewport: tuple[tuple[float, float], tuple[float, float]], old_bounds: tuple[date, date],
    ) -> None:
        assert self._bounds is not None
        x, y = viewport
        full_x, full_y = self._fit_ranges()
        if self._fitted_x is not None:
            x = full_x
        elif self._bounds[0] > old_bounds[0] or self._bounds[1] < old_bounds[1]:
            # Only constrain a side that lost dates. Appending a day must not
            # erase the fractional margins of a manually positioned view.
            width = x[1] - x[0]
            if width >= full_x[1] - full_x[0]:
                x = full_x
            elif self._bounds[0] > old_bounds[0] and x[0] < full_x[0]:
                x = (full_x[0], full_x[0] + width)
            elif self._bounds[1] < old_bounds[1] and x[1] > full_x[1]:
                x = (full_x[1] - width, full_x[1])
        if self._fitted_y is not None and any(p.low_kg < y[0] or p.high_kg > y[1] for p in self._data):
            y = full_y
        current_x, current_y = self._plot.viewRange()
        if tuple(current_x) != x or tuple(current_y) != y:
            self._plot.getViewBox().setRange(xRange=x, yRange=y, padding=0)
        actual_x, actual_y = self._plot.viewRange()
        if self._fitted_x is not None:
            self._fitted_x = tuple(actual_x)
        if self._fitted_y is not None:
            self._fitted_y = tuple(actual_y)

    @property
    def selected_date(self) -> date | None:
        return self._selected_date

    def _select(self, day: date | None) -> None:
        self._selected_date = None
        if self._selection_line is not None:
            self._selection_line.hide()
        if day is not None and self._data:
            offset = (day - self._data[0].local_date).days
            if offset in self._by_offset:
                self._selected_date = day
                if self._selection_line is not None:
                    self._selection_line.setPos(offset)
                    self._selection_line.show()
        self._update_accessibility()

    def _clear_cursor(self) -> None:
        if self._v_line is not None:
            self._v_line.hide()
            self._h_line.hide()
            QToolTip.hideText()

    def focus_date(self, day: date) -> bool:
        """Locate an exact cached date without opening a timeline or choosing a neighbor."""
        self._clear_cursor()
        self._select(day)
        if self._selected_date is None:
            return False
        x = (day - self._data[0].local_date).days
        point = self._by_offset[x]
        if self._plot is not None:
            (left, right), (bottom, top) = self._plot.viewRange()
            if x < left or x > right:
                half = max(0.5, (right - left) / 2)
                self._plot.setXRange(x - half, x + half, padding=0)
            if point.high_kg < bottom or point.low_kg > top:
                mid = (point.low_kg + point.high_kg) / 2
                half = max(0.1, (top - bottom) / 2, (point.high_kg - point.low_kg) * 0.6)
                self._plot.setYRange(max(0.0, mid - half), mid + half, padding=0)
        return True

    def set_display_unit(self, unit: str) -> None:
        """Change energy text only, preserving kg geometry and the view range."""

        normalized = normalize_energy_unit(unit)
        if self._display_unit != normalized:
            self._display_unit = normalized
            QToolTip.hideText()
        self._update_accessibility()
        self.update()

    def _update_accessibility(self) -> None:
        if not self._data:
            self.setAccessibleDescription("暂无体重日线数据")
            return
        summary = f"共 {len(self._data)} 天，最新 " + self._tooltip(self._data[-1])
        if self._selected_date is not None:
            offset = (self._selected_date - self._data[0].local_date).days
            summary += "\n已选 " + self._tooltip(self._by_offset[offset])
        self.setAccessibleDescription(summary)

    def _render(self, *, repaint: bool) -> None:
        self._clear_cursor()
        self._select(self._selected_date)
        if pg is None or self._plot is None or self._candles is None or self._axis is None:
            return
        if repaint:
            self._paint_candles()
        if not self._data or self._bounds is None:
            self._axis.set_span(None, None)
            self._stack.setCurrentWidget(self._empty)
            return

        first, last = self._bounds
        origin = self._data[0].local_date
        self._axis.set_span(first, last, (first - origin).days)
        self._stack.setCurrentWidget(self._plot)

    def _mouse_clicked(self, event) -> None:
        if self._plot is None or not self._data or event.button() != Qt.MouseButton.LeftButton:
            return
        view = self._plot.getViewBox()
        if not view.sceneBoundingRect().contains(event.scenePos()):
            return
        x = view.mapSceneToView(event.scenePos()).x()
        candle = self._by_offset.get(round(x))
        if candle is not None:
            event.accept()
            self._select(candle.local_date)
            self.date_selected.emit(candle.local_date)

    def _mouse_moved(self, event: tuple[object, ...]) -> None:
        if (
            pg is None
            or self._plot is None
            or self._v_line is None
            or self._h_line is None
            or not self._data
            or not event
        ):
            return
        scene_pos = event[0]
        view = self._plot.getViewBox()
        if not view.sceneBoundingRect().contains(scene_pos):
            self._clear_cursor()
            return
        view_pos = view.mapSceneToView(scene_pos)
        index = int(round(view_pos.x()))
        candle = self._by_offset.get(index)
        if candle is None:
            self._clear_cursor()
            return
        self._v_line.setPos(index)
        self._h_line.setPos(view_pos.y())
        self._v_line.show()
        self._h_line.show()
        viewport_pos = self._plot.mapFromScene(scene_pos)
        QToolTip.showText(self._plot.mapToGlobal(viewport_pos), self._tooltip(candle), self._plot)

    def _tooltip(self, candle: CandlePoint) -> str:
        opening = _SOURCE_LABELS.get(candle.open_source, candle.open_source)
        closing = _SOURCE_LABELS.get(candle.close_source, candle.close_source)
        return (
            f"{candle.local_date.isoformat()} · {candle.direction_text}\n"
            f"O {candle.open_kg:.2f}  H {candle.high_kg:.2f}  "
            f"L {candle.low_kg:.2f}  C {candle.close_kg:.2f} kg\n"
            f"摄入 {format_energy(candle.intake_kj, self._display_unit)}  "
            f"消耗 {format_energy(candle.burn_kj, self._display_unit)}\n"
            f"余额 {format_energy(candle.balance_kj, self._display_unit, signed=True)}  "
            f"实际称重 {candle.actual_weight_count} 次\n来源：O {opening} / C {closing}"
        )


__all__ = ["CandlePoint", "CandlestickChart", "ColorMode"]
