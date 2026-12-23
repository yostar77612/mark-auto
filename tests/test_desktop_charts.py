"""Frozen preimplementation acceptance: synthetic engineering fixtures only.
Golden: index50 O150 H153 L148 C152 V50; delta +2; no fabricated times.
Viewport renders <=600/10,000; wheel zoom, drag pan, hover payload exact.
Trace mismatch rejects atomically; signal never presented as price/fill;
None gaps remain gaps; daily labels use explicit trade_date; no bars empty.
"""

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import unittest
import importlib.util
from types import SimpleNamespace
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

HAS_QT = importlib.util.find_spec('PySide6') is not None
if HAS_QT:
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QFontMetrics, QWheelEvent
    from PySide6.QtTest import QTest
    from quantlab.market import InstrumentRef, MarketBar
    from desktop_app.components.charts import CandlestickChart
    from desktop_app.strings.catalog import ui_text
    from desktop_app.components.chart_annotations import ChartTrace, ChartMarker, ReferenceLine


def fixture(n=100):
    instrument = InstrumentRef('TAIFEX', 'TMF', 'TAIFEX:TMF:202610', '202610')
    return tuple(
        MarketBar(
            instrument,
            (datetime(2000, 1, 1) + timedelta(days=i)).date().isoformat(),
            'day',
            Decimal(100 + i),
            Decimal(103 + i),
            Decimal(98 + i),
            Decimal(102 + i),
            i,
            interval='1d',
        )
        for i in range(n)
    )


@unittest.skipUnless(HAS_QT, 'Install pinned desktop requirements to test Qt widgets')
class ChartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.widget = CandlestickChart()
        self.widget.resize(1000, 640)
        self.widget.show()
        self.trace = ChartTrace('TAIFEX:TMF:202610', 'a' * 64, 'b' * 64, '回測')
        self.widget.set_series(fixture(), trace=self.trace, source_label='測試資料', status_label='歷史')
        self.app.processEvents()
        self.addCleanup(self.widget.close)

    def test_golden_crosshair_daily(self):
        data = self.widget.bar_details(50)
        self.assertEqual((data['open'], data['high'], data['low'], data['close'], data['volume']), (Decimal(150), Decimal(153), Decimal(148), Decimal(152), 50))
        self.assertEqual(data['change_text'], '+2')
        self.assertEqual(data['time'], '2000-02-20')
        point = self.widget.bar_point(50)
        QTest.mouseMove(self.widget, point)
        self.app.processEvents()
        self.assertEqual(self.widget.crosshair_index, 50)

    def invalid_bars(self):
        values = {name: getattr(fixture(1)[0], name) for name in ('contract_id', 'interval', 'open', 'high', 'low', 'close', 'volume')}
        return tuple(
            SimpleNamespace(**(values | change))
            for change in (
                {'open': True},
                {'high': float('inf')},
                {'low': Decimal('NaN')},
                {'close': '100'},
                {'low': 200},
                {'high': 99},
                {'volume': -1},
                {'volume': True},
                {'volume': 1.5},
                {'contract_id': 'OTHER'},
                {'interval': '5m'},
            )
        )

    def test_set_series_validation_characterization(self):
        before = self.widget.bars
        for bar in self.invalid_bars():
            with self.subTest(bar=bar), self.assertRaises(ValueError):
                self.widget.set_series((before[0], bar), trace=self.trace)
            self.assertEqual(self.widget.bars, before)
        with self.assertRaises(ValueError):
            self.widget.set_series(before, trace=ChartTrace('OTHER', 'a' * 64, 'b' * 64, self.trace.mode))
        self.assertEqual(self.widget.bars, before)
        self.widget.set_series(())
        self.assertEqual(self.widget.bars, ())

    def test_set_series_limit_characterization(self):
        bars = (fixture(1)[0],) * 100000
        self.widget.set_series(bars, trace=self.trace)
        self.assertEqual(self.widget.bars, bars)
        with self.assertRaises(ValueError):
            self.widget.set_series((*bars, bars[0]), trace=self.trace)
        self.assertEqual(self.widget.bars, bars)

    def test_incremental_matches_full_series_and_rejects_invalid(self):
        bars = fixture(3)
        for method, initial, bar, expected in (
            ('append_bar', (), bars[0], bars[:1]),
            ('append_bar', bars[:2], bars[2], bars),
            ('replace_last_bar', bars, bars[1], (*bars[:2], bars[1])),
            ('replace_last_bar', bars[:1], bars[1], bars[1:2]),
        ):
            with self.subTest(method=method, initial=len(initial)):
                self.widget.set_series(initial, trace=self.trace)
                getattr(self.widget, method)(bar)
                actual = self.widget.bars
                details = tuple(self.widget.bar_details(i) for i in range(len(actual)))
                self.widget.set_series(expected, trace=self.trace)
                self.assertEqual(actual, self.widget.bars)
                self.assertEqual(details, tuple(self.widget.bar_details(i) for i in range(len(expected))))
        for method in ('append_bar', 'replace_last_bar'):
            for bar in self.invalid_bars():
                with self.subTest(method=method, bar=bar):
                    self.widget.set_series(bars, trace=self.trace)
                    with self.assertRaises(ValueError):
                        getattr(self.widget, method)(bar)
                    self.assertEqual(self.widget.bars, bars)
        self.widget.set_series(())
        with self.assertRaises(ValueError):
            self.widget.replace_last_bar(bars[0])
        full = (bars[0],) * 100000
        self.widget.set_series(full)
        with self.assertRaises(ValueError):
            self.widget.append_bar(bars[1])
        self.assertEqual(self.widget.bars, full)
        self.widget.replace_last_bar(bars[1])
        self.assertEqual(self.widget.bars, (*full[:-1], bars[1]))

    def test_taipei_cross_midnight_display_preserves_utc(self):
        from dataclasses import replace
        from desktop_app.components.chart_footer import _display_time

        utc = datetime(2026, 10, 8, 16, 5, tzinfo=timezone.utc)
        bar = replace(
            fixture(1)[0],
            trade_date='2026-10-09',
            interval='1m',
            timestamp=utc,
            end=utc + timedelta(minutes=1),
            session_open=utc - timedelta(hours=8),
            session_end=utc + timedelta(hours=5),
        )
        self.widget.set_series((bar,), trace=self.trace)
        self.assertEqual(self.widget.bar_details(0)['time'], '2026/10/09 00:05 台北時間')
        self.assertEqual(bar.timestamp, utc)
        self.assertEqual(bar.timestamp.utcoffset(), timedelta(0))
        self.assertEqual(_display_time(utc.isoformat()), '2026/10/09 00:05 台北時間')
        self.assertEqual(_display_time(None, '2026-10-09'), '2026-10-09')
        self.assertEqual(_display_time(datetime(2026, 10, 9)), '時間未提供／未驗證')

    def test_compact_header_gives_the_plot_more_room_and_keeps_the_legend_for_tall_charts(self):
        plain, compact = self.widget, CandlestickChart(compact_header=True)
        self.addCleanup(compact.close)
        compact.set_series(fixture(), trace=self.trace, source_label='測試資料', status_label='歷史')
        for height, rows in ((420, 1), (700, 2)):
            plain.resize(1000, height)
            compact.resize(1000, height)
            self.assertEqual(plain.price_rect.top(), 86)  # the default header is unchanged
            self.assertEqual(compact._collect_header_rows(), rows)
            self.assertEqual(compact.price_rect.top(), 22 + 21 * rows)
            self.assertGreater(compact.price_rect.height(), plain.price_rect.height())
        compact.paper_orders.notice = '委託處理中'
        compact.resize(1000, 420)
        self.assertEqual(compact._collect_header_rows(), 2)  # a pending-order notice takes its own row
        compact.show()
        compact.repaint()
        self.app.processEvents()
        self.assertGreater(compact.last_rendered_bar_count, 0)

    def test_the_small_chart_without_volume_keeps_its_plot_clear_of_the_time_labels(self):
        chart = CandlestickChart(show_volume=False)
        self.addCleanup(chart.close)
        chart.setMinimumSize(100, 90)
        for height in (90, 110, 160, 400):
            chart.resize(500, height)
            self.assertLessEqual(chart.price_rect.bottom(), height - 12 - QFontMetrics(chart.font()).ascent(), height)

    def test_the_volume_of_a_low_chart_stays_above_the_time_labels(self):
        from unittest.mock import patch
        import desktop_app.components.charts as charts_module

        chart = CandlestickChart(compact_header=True)
        self.addCleanup(chart.close)
        chart.setMinimumSize(100, 90)
        chart.set_series(fixture())
        original, drawn = charts_module._paint_chart_bars, []

        def recording(self, p, text, *args):
            labels = []
            bottom = original(self, p, lambda x, y, value: (labels.append((y, value)), text(x, y, value)), *args)
            drawn.append((bottom, labels))
            return bottom

        line, room = QFontMetrics(chart.font()).height(), {}
        with patch('desktop_app.components.charts._paint_chart_bars', recording):
            for height in (90, 120, 150, 200, 226, 270, 340, 600):
                with self.subTest(height=height):
                    chart.resize(480, height)
                    chart.grab()
                    bottom, labels = drawn[-1]
                    price, times = chart.price_rect, height - 12 - QFontMetrics(chart.font()).ascent()
                    volume = [y for y, value in labels if value == ui_text('charts.paint_event.volume')]
                    self.assertGreaterEqual(price.height(), 16)
                    self.assertLessEqual(price.bottom(), times, 'the price is what a low chart keeps')
                    if volume:
                        room[height] = bottom - price.bottom() - 30  # below the line that names it
                        self.assertGreaterEqual(room[height], 16)
                        self.assertLessEqual(bottom, times)
                    rows = sorted(y for y, value in labels if value != ui_text('charts.paint_event.volume'))
                    self.assertGreaterEqual(min((b - a for a, b in zip(rows, rows[1:])), default=line), line - 1)
        self.assertIn(270, room)
        self.assertNotIn(90, room)
        self.assertAlmostEqual(drawn[-1][0], 600 * 0.91)
        self.assertAlmostEqual(chart.price_rect.bottom(), 600 * 0.71)

    def test_price_labels_of_a_low_chart_leave_room_for_each_other(self):
        from unittest.mock import patch
        import desktop_app.components.charts as charts_module

        chart = CandlestickChart(show_volume=False)
        self.addCleanup(chart.close)
        chart.setMinimumSize(100, 90)
        font = chart.font()
        font.setPixelSize(16)
        chart.setFont(font)
        chart.set_series(fixture())
        line = QFontMetrics(chart.font()).height()
        for height, count in ((90, 3), (130, None), (400, 5)):
            chart.resize(500, height)
            painted = []
            original = charts_module._paint_chart_bars

            def recording(self, p, text, *args):
                return original(self, p, lambda x, y, value: (painted.append((x, y)), text(x, y, value)), *args)

            with patch('desktop_app.components.charts._paint_chart_bars', recording):
                chart.grab()
            rows = sorted(y for x, y in painted if x > chart.price_rect.right())
            self.assertIn(len(rows), (count,) if count else (3, 5), height)
            self.assertGreaterEqual(min(b - a for a, b in zip(rows, rows[1:])), line - 1, height)

    def test_a_narrow_compact_header_gives_up_the_zone_and_the_year_before_any_figure(self):
        from desktop_app.components.chart_geometry import _prepare_chart_geometry

        chart = CandlestickChart(compact_header=True)
        self.addCleanup(chart.close)
        start = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)
        bars = tuple(
            replace(
                bar,
                timestamp=start + timedelta(minutes=index),
                end=start + timedelta(minutes=index + 1),
                session_open=start,
                session_end=start + timedelta(hours=5),
                interval='1m',
            )
            for index, bar in enumerate(fixture())
        )
        chart.set_series(bars, source_label='永豐模擬', status_label='即時')
        metrics = QFontMetrics(chart.font())
        full = chart.bar_details(99)

        def drawn(width):
            chart.resize(width, 420)
            chart._title_width = metrics.horizontalAdvance('永豐模擬   |   即時')
            texts = []
            _prepare_chart_geometry(chart, metrics, lambda x, y, value: texts.append(value), 0, 100, chart.bars, chart.price_rect)
            return texts[-1]

        wide = drawn(2000)
        self.assertTrue(wide.startswith(full['time']))
        self.assertIn('台北時間', wide)
        figures = wide[len(full['time']) :]
        room = chart._title_width + 42 + metrics.horizontalAdvance(wide)
        self.assertEqual(drawn(room - 4), full['time'].replace(' 台北時間', '') + figures)
        without_zone = metrics.horizontalAdvance(full['time'].replace(' 台北時間', '') + figures)
        self.assertEqual(drawn(chart._title_width + 42 + without_zone - 4), full['time'].replace(' 台北時間', '')[5:] + figures)
        without_year = metrics.horizontalAdvance(full['time'].replace(' 台北時間', '')[5:] + figures)
        self.assertTrue(drawn(chart._title_width + 42 + without_year - 4).startswith('12/22 '), 'several days are shown')
        chart.set_series([replace(bar, trade_date='2026-12-22') for bar in bars], source_label='永豐模擬', status_label='即時')
        self.assertEqual(
            drawn(chart._title_width + 42 + without_year - 4), full['time'].replace(' 台北時間', '')[11:] + figures, 'the date is below the plot too'
        )
        self.assertTrue(drawn(200).endswith('…'))

    def test_a_narrow_header_of_daily_bars_keeps_the_date_and_gives_up_the_clock(self):
        from desktop_app.components.chart_geometry import _prepare_bar_line

        chart = CandlestickChart(compact_header=True)
        self.addCleanup(chart.close)
        chart.set_series(fixture())
        metrics = QFontMetrics(chart.font())
        for timestamp, narrow in ((True, '2026/12/22 09:00 台北時間'), (False, '2026-12-22')):
            bar = {'time': narrow}
            shown = _prepare_bar_line(metrics, narrow + ' 開 1', bar, 0, daily=True)
            self.assertEqual(shown, ('2026/12/22' if timestamp else narrow) + ' 開 1')
        minute = '2026/12/22 09:00 台北時間'
        for one_day, narrow in ((True, '09:00 開 1'), (False, '12/22 09:00 開 1')):  # among several days the date says which one
            self.assertEqual(_prepare_bar_line(metrics, minute + ' 開 1', {'time': minute}, 0, daily=False, one_day=one_day), narrow)

    def test_the_period_of_the_bars_decides_what_a_narrow_header_keeps(self):
        from unittest.mock import patch

        chart = CandlestickChart(compact_header=True)
        self.addCleanup(chart.close)
        chart.setMinimumSize(100, 90)
        start = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)
        for interval, daily in (('1m', False), ('15m', False), ('1d', True), ('1w', True), ('session', True)):
            with self.subTest(interval=interval), patch('desktop_app.components.chart_geometry._prepare_bar_line', return_value='') as line:
                chart.set_series(
                    [
                        SimpleNamespace(
                            **{
                                **{name: getattr(bar, name) for name in ('open', 'high', 'low', 'close', 'volume', 'trade_date', 'contract_id')},
                                'interval': interval,
                            },
                            timestamp=start + timedelta(minutes=index),
                            partial=False,
                        )
                        for index, bar in enumerate(fixture(3))
                    ]
                )
                chart.resize(480, 300)
                chart.grab()
                self.assertEqual(line.call_args.kwargs['daily'], daily)

    def test_a_narrow_chart_gives_up_the_zone_before_it_cuts_the_times(self):
        from unittest.mock import patch

        import desktop_app.components.chart_paint_footer as footer

        chart = CandlestickChart(compact_header=True)
        self.addCleanup(chart.close)
        chart.setMinimumSize(100, 90)
        start = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)
        minutes = {'session_open': start, 'session_end': start + timedelta(hours=5), 'interval': '1m'}
        chart.set_series(
            [replace(bar, timestamp=start + timedelta(minutes=n), end=start + timedelta(minutes=n + 1), **minutes) for n, bar in enumerate(fixture(9))]
        )
        advance = QFontMetrics(chart.font()).horizontalAdvance
        full = [chart.bar_details(n)['time'] for n in (0, 8)]
        short = [time.replace(' 台北時間', '') for time in full]
        for expected in (full, short):
            with self.subTest(expected=expected), patch.object(footer, '_footer_items', return_value=()) as items:
                chart.resize(102 + 8 + sum(map(advance, expected)), 300)
                chart.grab()
                self.assertEqual(list(items.call_args.args[2:4]), expected)
                self.assertIn('台北時間', chart.toolTip())

    def test_unavailable_legend_does_not_hide_zero(self):
        self.widget.set_overlays({'MA60': (None,) * 100, '零值': (Decimal(0),) * 100}, panes={'RSI14': (None,) * 100})
        self.assertEqual(self.widget._legend_label('MA60'), 'MA60 · 資料不足')
        self.assertEqual(self.widget._legend_label('零值'), '零值')
        self.assertEqual(self.widget._legend_label('RSI14', pane=True), 'RSI14 · 資料不足')
        self.widget.repaint()
        self.app.processEvents()

    def test_bounded_render_zoom_pan(self):
        self.widget.set_series(fixture(10000), trace=self.trace)
        self.app.processEvents()
        self.assertLessEqual(self.widget.last_rendered_bar_count, 600)
        before = self.widget.visible_range
        p = self.widget.price_rect.center()
        event = QWheelEvent(p, p, QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.widget, event)
        self.app.processEvents()
        self.assertLess(self.widget.visible_range[1] - self.widget.visible_range[0], before[1] - before[0])
        start = self.widget.visible_range
        QTest.mousePress(self.widget, Qt.MouseButton.LeftButton, pos=p.toPoint())
        QTest.mouseMove(self.widget, (p + QPointF(130, 0)).toPoint())
        QTest.mouseRelease(self.widget, Qt.MouseButton.LeftButton, pos=(p + QPointF(130, 0)).toPoint())
        self.assertLess(self.widget.visible_range[0], start[0])

    def test_trace_layers_and_reference(self):
        signal = ChartMarker(50, 'signal', '買進目標 1', reason='交叉')
        fill = ChartMarker(51, 'fill', '買進成交', price=Decimal(154), quantity=1, cost=Decimal(20))
        self.widget.set_markers((signal, fill), trace=self.trace)
        self.widget.set_reference_lines((ReferenceLine('停損', Decimal(140)),))
        self.assertEqual(len(self.widget.markers), 2)
        with self.assertRaises(ValueError):
            self.widget.set_markers((fill,), trace=ChartTrace(self.trace.contract_id, 'c' * 64, self.trace.strategy_hash, '回測'))
        self.assertEqual(len(self.widget.markers), 2)
        with self.assertRaises(ValueError):
            ChartMarker(1, 'fill', '成交')

    def test_series_change_clears_all_trace_layers(self):
        self.widget.set_markers((ChartMarker(50, 'signal', '目標1', target_position=1),), trace=self.trace)
        self.widget.set_series(fixture(20), trace=self.trace)
        self.assertEqual(self.widget.markers, ())
        self.assertEqual(self.widget.bar_details(10)['markers'], ())
        self.widget.repaint()
        self.app.processEvents()

    def test_overlays_gaps_and_atomic_validation(self):
        values = (None,) * 20 + tuple(Decimal(100 + i) for i in range(80))
        self.widget.set_overlays({'MA20（20根）': values})
        self.assertIsNone(self.widget.overlays['MA20（20根）'][0])
        with self.assertRaises(ValueError):
            self.widget.set_overlays({'壞': (Decimal('NaN'),) * 100})
        self.assertIn('MA20（20根）', self.widget.overlays)

    def test_histogram_pane_keeps_missing_values(self):
        values = (None,) * 50 + tuple(Decimal(i - 25) for i in range(50))
        self.widget.set_overlays({}, panes={'MACD 柱（1倍）': values}, pane_styles={'MACD 柱（1倍）': 'histogram'})
        self.widget.repaint()
        self.app.processEvents()
        self.assertIsNone(self.widget.panes['MACD 柱（1倍）'][0])
        with self.assertRaises(ValueError):
            self.widget.set_overlays({}, panes={'指標': values}, pane_styles={'指標': 'invalid'})

    def test_empty_error_resize_and_host_timeframes(self):
        self.assertEqual(self.widget.timeframes, ('1m', '3m', '5m', '15m', '30m', '60m', '1d', '1w'))
        changes = []
        self.widget.timeframe_changed.connect(changes.append)
        self.widget.set_timeframe('5m')
        self.assertEqual(changes, ['5m'])
        self.widget.set_series((), source_label='無資料')
        self.widget.set_error('來源不可用')
        for size in ((640, 400), (1366, 768), (1920, 1080)):
            self.widget.resize(*size)
            self.app.processEvents()
            self.assertFalse(self.widget.grab().isNull())
        self.assertEqual(self.widget.last_rendered_bar_count, 0)


if __name__ == '__main__':
    unittest.main()
