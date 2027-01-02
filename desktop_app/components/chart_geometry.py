"""desktop_app components chart_geometry responsibilities."""

from desktop_app.strings.catalog import ui_text
from PySide6.QtCore import Qt


def _prepare_bar_line(fm, detail, bar, room, *, daily, one_day=False):
    """The bar's figures matter more than the zone and the year of its time, which the tooltip keeps.

    A daily or weekly bar is known by its date; its clock only says when the market opened. The date of a minute bar goes
    only when the chart shows one day, which the times below the plot name.
    """
    without_zone = bar['time'].replace(ui_text('charts.display_time.taipei_time').format(''), '')
    dated = len(without_zone) > 10
    shorter = () if not dated else (without_zone[:10],) if daily else (without_zone[5:], without_zone[11:]) if one_day else (without_zone[5:],)
    for time in (bar['time'], without_zone, *shorter):
        line = detail.replace(bar['time'], time, 1)
        if fm.horizontalAdvance(line) <= room:
            break
    return line


def _prepare_chart_geometry(self, fm, text, start, end, visible, r):
    idx = self.crosshair_index if self.crosshair_index is not None else end - 1
    d = self.bar_details(idx)
    detail = ui_text('charts.paint_event.ohlcv').format(
        d['time'],
        self.price_text(d['open']),
        self.price_text(d['high']),
        self.price_text(d['low']),
        self.price_text(d['close']),
        self.price_text(d['change_text']),
        d['volume'] if d['volume'] is not None else ui_text('charts.paint_event.unknown'),
    ) + (ui_text('charts.paint_event.incomplete') if d['partial'] else '')
    if self.show_volume and not self._compact_header:
        text(12, 65, fm.elidedText(detail, Qt.TextElideMode.ElideRight, self.width() - 24))
    elif self.show_volume:
        left = 12 + self._title_width + 18  # the bar's figures continue the source line
        room = max(0, self.width() - left - 12)
        daily = getattr(self.bars[idx], 'interval', '') in ('session', '1d', '1w')
        text(
            left,
            22,
            fm.elidedText(
                _prepare_bar_line(fm, detail, d, room, daily=daily, one_day=self.bars[start].trade_date == self.bars[end - 1].trade_date),
                Qt.TextElideMode.ElideRight,
                room,
            ),
        )
    low = min(float(b.low) for b in visible)
    high = max(float(b.high) for b in visible)
    extras = [float(v) for seq in self.overlays.values() for v in seq[start:end] if v is not None]
    references = self.visible_reference_lines()
    extras.extend(float(line.price) for line in references)
    marker_index = self._marker_index
    extras.extend(float(m.price) for i in range(start, end) for m in marker_index.get(i, ()) if m.kind == 'fill' and self.layer_visibility['fill'])
    if extras:
        low = min(low, min(extras))
        high = max(high, max(extras))
    pad = (high - low) * 0.06 if high != low else max(abs(low) * 0.001, 0.01)
    low -= pad
    high += pad
    low, high = self.paper_orders.price_bounds(self, visible, start, end, references, marker_index, low, high)
    y = lambda value: r.bottom() - (float(value) - float(low)) / float(high - low) * r.height()
    step = r.width() / len(visible)
    x = lambda i: r.left() + (i - start + 0.5) * step
    return detail, low, high, references, marker_index, y, step, x
