"""The chart of the performance page: equity above, drawdown below, one time axis. It draws what it is given.

The reusable chart of the research pages joins every point and measures the drawdown in percent; here a missing day has
to break the line and the figures are money. The colours come from theme.py through the Qt properties of this widget.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from math import ceil, floor, log10

from PySide6.QtCore import Property, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from desktop_app.features.trading.performance_series import Curves, Line
from desktop_app.strings.catalog import ui_text

_DASHES = (Qt.PenStyle.SolidLine, Qt.PenStyle.DashLine, Qt.PenStyle.DotLine, Qt.PenStyle.DashDotLine)
_LINE_COLOURS = 5
_MARKED_SLOT = 8  # from this width on every close gets its dot; one without neighbours always has it


def money(value: Decimal) -> str:
    """With its sign: a loss is told by it, not by a colour."""
    return f'{value:+,.0f}' if round(value) else '0'


def ticks(low: float, high: float, wanted: int = 4) -> list[float]:
    """Round values around the range in whole dollars; there are always at least two."""
    span = max(high - low, 1.0)
    unit = 10 ** floor(log10(span / wanted))
    step = max(1, next(factor * unit for factor in (1, 2, 5, 10) if span / (factor * unit) <= wanted))
    first, last = floor(low / step), ceil(high / step)
    return [index * step for index in range(first, max(last, first + 1) + 1)]


def _colour(name: str) -> Property:
    def read(self):
        return self._colours[name]

    def write(self, value):
        self._colours[name] = QColor(value)
        self.update()

    return Property(QColor, read, write)


class PerformanceChart(QWidget):
    gridColour = _colour('grid')
    textColour = _colour('text')
    mutedColour = _colour('muted')
    line1 = _colour('line1')
    line2 = _colour('line2')
    line3 = _colour('line3')
    line4 = _colour('line4')
    line5 = _colour('line5')

    def __init__(self, parent=None):
        super().__init__(parent)
        text = self.palette().text().color()
        self._colours = dict.fromkeys(('grid', 'text', 'muted', *(f'line{index + 1}' for index in range(_LINE_COLOURS))), text)
        self.curves, self.message = Curves(), ''
        self.describe: Callable[[date], str] = lambda day: ''
        self.cursor_day: date | None = None
        self._told_at = None  # where the words of that day are shown
        self.setObjectName('performance_chart')
        self.setAccessibleName(ui_text('ux2.performance.chart_name'))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        return QSize(560, 15 * self.fontMetrics().height() + 50)

    def minimumSizeHint(self):
        return QSize(260, self.sizeHint().height())

    def show_curves(self, curves: Curves, message: str) -> None:
        """With a message there is no line to draw: it says why."""
        if (curves, message) != (self.curves, self.message):
            self.curves, self.message = curves, message
            self.update()
        # The figures of the chosen day may have been corrected, and its strategies may have other names now.
        words = self.accessibleDescription()
        self._choose(None if message or self.cursor_day not in curves.slots else self.cursor_day)
        if self.accessibleDescription() != words and QToolTip.isVisible():
            if self.cursor_day is None:
                QToolTip.hideText()
            elif self._told_at is not None:
                QToolTip.showText(self._told_at, self.accessibleDescription(), self)

    def pen(self, line: Line) -> QPen:
        """Colour and dash together: neither carries the difference alone."""
        pen = QPen(self._colours[f'line{line.look % _LINE_COLOURS + 1}'], 2, _DASHES[line.look % len(_DASHES)])
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        return pen

    # ---- Geometry.

    def scales(self) -> tuple[list[float], list[float]]:
        points = [point for line in self.curves.lines for point in line.points]
        values = [float(point.equity) for point in points]
        return ticks(min(0.0, *values), max(0.0, *values)), ticks(0.0, float(max(point.drawdown for point in points)), 2)

    def areas(self) -> tuple[QRectF, QRectF]:
        """The two panels; the labels of the axes are left of them and below."""
        line = self.fontMetrics().height()
        labels = [format(value, ',.0f') for scale in self.scales() for value in scale]
        left = max(self.fontMetrics().horizontalAdvance(text) for text in labels) + 14
        width = max(1.0, self.width() - left - 14)
        room = self.height() - 5 * line - 20
        upper = QRectF(left, 1.75 * line, width, room * 0.66)
        return upper, QRectF(left, upper.bottom() + 2.25 * line, width, room * 0.34)

    def x_of(self, area: QRectF, index: float) -> float:
        return area.left() + (index + 0.5) * area.width() / len(self.curves.slots)

    def day_at(self, x: float) -> date | None:
        if self.message or not self.curves.slots:
            return None
        area = self.areas()[0]
        index = int((x - area.left()) * len(self.curves.slots) / area.width())
        return self.curves.slots[min(max(index, 0), len(self.curves.slots) - 1)]

    # ---- The day under the pointer or the arrow keys.

    def _choose(self, day: date | None) -> None:
        words = self.describe(day) if day is not None else ''
        if self.accessibleDescription() != words:
            self.setAccessibleDescription(words)
        if day != self.cursor_day:
            self.cursor_day = day
            self.update()

    def _point_at(self, day: date | None, position=None) -> None:
        self._choose(day)
        if day is not None:
            if position is None:
                area = self.areas()[0]
                position = self.mapToGlobal(QPointF(self.x_of(area, self.curves.slots.index(day)), area.top())).toPoint()
            self._told_at = position
            QToolTip.showText(position, self.accessibleDescription(), self)

    def mouseMoveEvent(self, event):
        self._point_at(self.day_at(event.position().x()), event.globalPosition().toPoint())

    def leaveEvent(self, event):
        self._point_at(None)
        QToolTip.hideText()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._point_at(None)

    def keyPressEvent(self, event):
        slots = () if self.message else self.curves.slots
        moves = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Home: -len(slots), Qt.Key.Key_End: len(slots)}
        if not slots or event.key() not in moves:
            super().keyPressEvent(event)
            return
        index = slots.index(self.cursor_day) + moves[event.key()] if self.cursor_day is not None else len(slots) - 1
        self._point_at(slots[min(max(index, 0), len(slots) - 1)])

    # ---- Painting.

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.hasFocus():
            painter.setPen(QPen(self._colours['line2'], 2))
            painter.drawRect(self.rect().adjusted(1, 1, -1, -1))
        painter.setPen(self._colours['text'])
        if self.message:
            painter.drawText(self.rect().adjusted(16, 16, -16, -16), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)
            return
        if not self.curves.slots:
            return
        upper, lower = self.areas()
        self._paint_gaps(painter, (upper, lower))
        equity, drawdown = self.scales()
        self._paint_panel(painter, upper, 'ux2.performance.chart_equity', equity, lambda point: float(point.equity))
        self._paint_panel(painter, lower, 'ux2.performance.chart_drawdown', drawdown[::-1], lambda point: float(point.drawdown))
        self._paint_dates(painter, lower)
        if self.cursor_day is not None:
            x = self.x_of(upper, self.curves.slots.index(self.cursor_day))
            painter.setPen(QPen(self._colours['text'], 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(x, upper.top()), QPointF(x, lower.bottom()))

    def _paint_gaps(self, painter: QPainter, areas: tuple[QRectF, QRectF]) -> None:
        missing = {day for line in self.curves.lines for day in (*line.missing, *line.after)}
        brush = QBrush(self._colours['muted'], Qt.BrushStyle.BDiagPattern)
        for index, day in enumerate(self.curves.slots):
            if day in missing:
                for area in areas:
                    width = max(area.width() / len(self.curves.slots), 2.0)
                    painter.fillRect(QRectF(self.x_of(area, index) - width / 2, area.top(), width, area.height()), brush)

    def _paint_panel(self, painter: QPainter, area: QRectF, title: str, scale: list[float], value: Callable) -> None:
        """``scale`` runs from the bottom to the top: the drawdown hangs from its zero."""
        line = self.fontMetrics().height()
        bottom, top = scale[0], scale[-1]

        def y(amount: float) -> float:
            return area.bottom() - (amount - bottom) * area.height() / (top - bottom)

        painter.setPen(self._colours['text'])
        painter.drawText(QPointF(8, area.top() - line * 0.8), ui_text(title))
        for tick in scale:
            painter.setPen(QPen(self._colours['text' if tick == 0 else 'grid'], 1))
            painter.drawLine(QPointF(area.left(), y(tick)), QPointF(area.right(), y(tick)))
            painter.setPen(self._colours['text'])
            painter.drawText(
                QRectF(0, y(tick) - line / 2, area.left() - 8, line), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, format(tick, ',.0f')
            )
        slots = {day: index for index, day in enumerate(self.curves.slots)}
        marked = area.width() / len(slots) >= _MARKED_SLOT
        for row in self.curves.lines:
            pen = self.pen(row)
            for segment in row.segments:
                places = [QPointF(self.x_of(area, slots[point.day]), y(value(point))) for point in segment]
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPolyline(QPolygonF(places))
                if marked or len(places) == 1:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(pen.color())
                    for place in places:
                        painter.drawEllipse(place, 3, 3)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    def _paint_dates(self, painter: QPainter, area: QRectF) -> None:
        slots, metrics = self.curves.slots, self.fontMetrics()
        pattern = '%Y/%m/%d' if slots[0].year != slots[-1].year else '%m/%d'
        width = metrics.horizontalAdvance(slots[0].strftime(pattern)) + 18
        step = max(1, ceil(width * len(slots) / area.width()))
        painter.setPen(self._colours['text'])
        for index in range(len(slots) - 1, -1, -step):  # the newest day always has its date
            x = self.x_of(area, index)
            painter.drawLine(QPointF(x, area.bottom()), QPointF(x, area.bottom() + 4))
            box = QRectF(min(max(x - width / 2, 0), self.width() - width), area.bottom() + 5, width, metrics.height())
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, slots[index].strftime(pattern))
