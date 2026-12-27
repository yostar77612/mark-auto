"""The curves of the performance page (UX-2 section 5): no Qt, table driven."""

from datetime import date
from decimal import Decimal
import unittest

from desktop_app.features.trading.performance_series import MAX_LINES, build_curves
from quantlab.trading.application.notice_contracts import ClosingPoint
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar

CALENDAR = tuple(built_in_calendar().days)
OPEN = Decimal('13')  # an open position, so that the realized part is never the whole
TODAY = date(2026, 12, 25)  # a holiday; the last trading day before it is the 24th


def day(text: str) -> date:
    return date.fromisoformat('2026-' + text)


def close(when, equity, *, source='BROKER_SIMULATION', strategy_id='A', version='1') -> ClosingPoint:
    value = Decimal(equity)
    return ClosingPoint(when if isinstance(when, date) else day(when), source, strategy_id, version, value - OPEN, OPEN, Decimal('3'), value)


def curves(closes, period='all', *, source='BROKER_SIMULATION', strategy_id='', today=TODAY, calendar=CALENDAR, **options):
    return build_curves(tuple(closes), source, strategy_id, period, today, calendar, **options)


def runs(line) -> list[list[str]]:
    return [[point.day.strftime('%m-%d') for point in part] for part in line.segments]


class SeriesTests(unittest.TestCase):
    def test_a_line_breaks_at_a_missing_trading_day_and_only_there(self):
        for name, days, expected, missing in (
            ('none', (), None, 0),
            ('one', ('12-22',), [['12-22']], 0),
            ('two', ('12-22', '12-23'), [['12-22', '12-23']], 0),
            ('a weekend is no gap', ('12-17', '12-18', '12-21', '12-22'), [['12-17', '12-18', '12-21', '12-22']], 0),
            ('a holiday is no gap', ('10-08', '10-12'), [['10-08', '10-12']], 0),
            ('several holidays and a weekend', ('09-24', '09-29'), [['09-24', '09-29']], 0),
            ('one day missing', ('12-21', '12-23', '12-24'), [['12-21'], ['12-23', '12-24']], 1),
            ('Friday missing before a weekend', ('12-17', '12-21'), [['12-17'], ['12-21']], 1),
            ('two gaps', ('12-15', '12-17', '12-18', '12-24'), [['12-15'], ['12-17', '12-18'], ['12-24']], 4),
        ):
            with self.subTest(name):
                view = curves(close(when, '100') for when in days)
                if expected is None:
                    self.assertEqual(view.lines, ())
                    continue
                (line,) = view.lines
                self.assertEqual(runs(line), expected)
                self.assertEqual(len(line.missing), missing)
                self.assertTrue(set(line.missing) <= set(view.slots), 'a missing day keeps its place on the axis')
                self.assertTrue(view.verified)

    def test_a_missing_day_gets_no_value(self):
        (line,) = curves((close('12-21', '100'), close('12-23', '300'))).lines
        self.assertEqual([(point.day, point.equity) for point in line.points], [(day('12-21'), Decimal('100')), (day('12-23'), Decimal('300'))])
        self.assertEqual(line.missing, (day('12-22'),))

    def test_sources_are_never_joined_or_added(self):
        closes = (
            close('12-22', '100'),
            close('12-23', '200'),
            close('12-22', '-7', source='SHADOW'),
            close('12-23', '-9', source='SHADOW'),
            close('12-23', '5000', source='LOCAL'),
        )
        for source, expected in (('BROKER_SIMULATION', ['100', '200']), ('SHADOW', ['-7', '-9']), ('LOCAL', ['5000'])):
            with self.subTest(source):
                (line,) = curves(closes, source=source).lines
                self.assertEqual([str(point.equity) for point in line.points], expected)

    def test_each_version_accumulates_on_its_own(self):
        view = curves((close('12-18', '900'), close('12-21', '1000'), close('12-22', '-50', version='2'), close('12-23', '-20', version='2')))
        first, second = view.lines
        self.assertEqual((first.version, runs(first), first.missing), ('1', [['12-18', '12-21']], ()))
        self.assertEqual((second.version, runs(second)), ('2', [['12-22', '12-23']]))
        self.assertEqual([point.drawdown for point in second.points], [Decimal('50'), Decimal('20')])  # not from the 1000 of version 1

    def test_versions_are_ordered_as_numbers(self):
        view = curves(close('12-22', '1', version=version) for version in ('10', '2', '1'))
        self.assertEqual([line.version for line in view.lines], ['1', '2', '10'])

    def test_drawdown_starts_at_the_beginning_of_the_version(self):
        for name, values, expected in (
            ('only losses', ('-500', '-800', '-600'), ('500', '800', '600')),
            ('only gains', ('100', '200', '300'), ('0', '0', '0')),
            ('from the highest close', ('300', '100', '400'), ('0', '200', '0')),
            ('unchanged', ('0', '0', '0'), ('0', '0', '0')),
        ):
            with self.subTest(name):
                (line,) = curves(close(when, value) for when, value in zip(('12-21', '12-22', '12-23'), values)).lines
                self.assertEqual([str(point.drawdown) for point in line.points], list(expected))
                self.assertEqual(line.max_drawdown, max(map(Decimal, expected)))

    def test_a_period_only_crops_and_its_first_day_belongs_to_it(self):
        closes = [close('01-02', '5'), close('12-01', '900'), close('12-18', '400'), close('12-21', '600'), close('12-24', '500')]
        closes.append(close(date(2025, 12, 31), '1000'))
        for period, first, count, worst in (('7d', '12-21', 2, '500'), ('30d', '12-01', 4, '600'), ('year', '01-02', 5, '995'), ('all', None, 6, '995')):
            with self.subTest(period):
                (line,) = curves(closes, period).lines
                self.assertEqual(line.points[0].day, day(first) if first else date(2025, 12, 31))
                self.assertEqual((len(line.points), line.recorded, str(line.max_drawdown)), (count, 6, worst))
        for today, inside in ((date(2026, 12, 27), True), (date(2026, 12, 28), False)):
            with self.subTest(today=today):
                (line,) = curves(closes, '7d', today=today).lines
                self.assertEqual(day('12-21') in [point.day for point in line.points], inside)

    def test_a_gap_that_began_before_the_period_is_seen_in_it(self):
        view = curves((close('12-10', '1'), close('12-23', '2'), close('12-24', '3')), '7d')
        self.assertEqual(view.lines[0].missing, (day('12-21'), day('12-22')))
        self.assertEqual(view.slots, (day('12-21'), day('12-22'), day('12-23'), day('12-24')))

    def test_the_axis_starts_with_the_record_and_ends_with_the_last_finished_trading_day(self):
        view = curves((close('12-15', '1'), close('12-16', '2')), 'year')
        self.assertEqual((view.slots[0], view.slots[-1]), (day('12-15'), day('12-24')))
        self.assertEqual((view.lines[0].missing, len(view.lines[0].after)), ((), 6))
        view = curves((close('12-22', '1'), close('12-23', '2')), today=day('12-24'))
        self.assertEqual(view.slots[-1], day('12-23'), 'the close of today is not late yet')

    def test_trading_days_after_the_last_close_are_counted_apart_from_the_gaps(self):
        both = ('12-09', '12-10')
        for name, closes, period, today, closed, after, slots in (
            ('two weeks', both, 'all', day('12-25'), False, 10, 12),
            ('a period shows a part and counts all', both, '7d', day('12-25'), False, 10, 0),
            ('up to date', ('12-23', '12-24'), 'all', day('12-25'), True, 0, 2),
            ('today before the close', ('12-22', '12-23'), 'all', day('12-24'), False, 0, 2),
            ('today after the close', ('12-22', '12-23'), 'all', day('12-24'), True, 1, 3),
            ('over a weekend', ('12-17', '12-18'), 'all', day('12-20'), True, 0, 2),
        ):
            with self.subTest(name):
                view = curves((close(when, '1') for when in closes), period, today=today, today_closed=closed)
                (line,) = view.lines
                self.assertEqual((len(line.after), line.missing, len(view.slots)), (after, (), slots))

    def test_a_replaced_version_is_not_late_but_the_one_that_replaced_it_can_be(self):
        view = curves((close('12-08', '1'), close('12-09', '2'), close('12-10', '3', version='2'), close('12-09', '3', strategy_id='B')))
        self.assertEqual([(line.strategy_id, line.version, len(line.after)) for line in view.lines], [('A', '1', 0), ('A', '2', 10), ('B', '1', 11)])
        for older, newer in (('1', '2'), ('9', '10')):
            with self.subTest(older=older, newer=newer):
                same_day = curves((close('12-08', '1', version=older), close('12-09', '2', version=older), close('12-09', '3', version=newer)))
                self.assertEqual([(line.strategy_id, line.version, len(line.after)) for line in same_day.lines], [('A', older, 0), ('A', newer, 11)])

    def test_today_between_close_and_summary_is_pending_without_hatching(self):
        pair = (close('12-22', '1'), close('12-23', '2'))
        for name, rows, source, today, closed, pending, local_day, expected_pending, expected_after, expected_slots in (
            ('trading day pending', pair, 'BROKER_SIMULATION', day('12-24'), False, True, None, True, (), 2),
            ('already closed today', (*pair, close('12-24', '3')), 'BROKER_SIMULATION', day('12-24'), False, True, None, False, (), 3),
            ('holiday is not pending', pair, 'BROKER_SIMULATION', day('12-25'), False, True, None, False, (day('12-24'),), 3),
            ('weekend is not pending', (close('12-17', '1'), close('12-18', '2')), 'BROKER_SIMULATION', day('12-20'), False, True, None, False, (), 2),
            ('after summary due', pair, 'BROKER_SIMULATION', day('12-24'), True, False, None, False, (day('12-24'),), 3),
            (
                'local simulation is never wall-clock pending',
                (close('12-22', '1', source='LOCAL'), close('12-23', '2', source='LOCAL')),
                'LOCAL',
                day('12-24'),
                False,
                True,
                day('12-25'),
                False,
                (day('12-24'),),
                3,
            ),
        ):
            with self.subTest(name):
                view = curves(rows, source=source, today=today, today_closed=closed, today_pending=pending, local_day=local_day)
                (line,) = view.lines
                self.assertEqual((line.pending_today, line.after, len(view.slots)), (expected_pending, expected_after, expected_slots))
        replaced = curves((close('12-22', '1'), close('12-23', '2', version='2')), today=day('12-24'), today_pending=True)
        self.assertEqual([(line.version, line.pending_today) for line in replaced.lines], [('1', False), ('2', True)])

    def test_the_days_of_the_local_simulation_after_its_last_close(self):
        closes = (close('12-08', '1', source='LOCAL'), close('12-09', '2', source='LOCAL'))
        for name, local_day, after in (('unknown', None, ()), ('the next day runs', day('12-10'), ()), ('two days on', day('12-11'), (day('12-10'),))):
            with self.subTest(name):
                view = curves(closes, source='LOCAL', local_day=local_day)
                self.assertEqual(view.lines[0].after, after)
                self.assertEqual(view.slots, (day('12-08'), day('12-09'), *after))

    def test_without_records_in_the_period_the_versions_are_still_known(self):
        view = curves((close('11-02', '1'), close('11-03', '2')), '7d')
        self.assertEqual((view.lines[0].points, view.lines[0].recorded, view.lines[0].max_drawdown), ((), 2, None))
        self.assertEqual(view.slots, ())

    def test_the_local_simulation_lives_in_its_own_days(self):
        # Its calendar has every weekday, also the 9th of October, and its days run ahead of the clock.
        closes = [close('10-08', '1', source='LOCAL'), close('10-12', '2', source='LOCAL'), close(date(2027, 3, 1), '3', source='LOCAL')]
        self.assertEqual(curves(closes[:2], source='LOCAL').lines[0].missing, (day('10-09'),))
        view = curves(closes, '7d', source='LOCAL')
        self.assertEqual([point.day for point in view.lines[0].points], [date(2027, 3, 1)])
        self.assertTrue(view.verified)

    def test_without_a_calendar_weekdays_count_and_the_view_says_so(self):
        for name, calendar, closes, verified, missing in (
            ('no calendar', (), ('10-08', '10-12'), False, 1),
            ('inside', CALENDAR, ('10-08', '10-12'), True, 0),
            ('beyond its end', CALENDAR[:10], ('12-22', '12-24'), False, 1),
        ):
            with self.subTest(name):
                view = curves((close(when, '1') for when in closes), calendar=calendar)
                self.assertEqual((view.verified, len(view.lines[0].missing)), (verified, missing))

    def test_filter_keeps_the_look_and_too_many_lines_keep_the_newest(self):
        closes = [close('12-21' if number == 3 else '12-22', '1', strategy_id=f'S{number:02d}') for number in range(MAX_LINES + 2)]
        view = curves(closes)
        self.assertEqual((len(view.lines), view.hidden), (MAX_LINES, 2))
        self.assertNotIn('S03', [line.strategy_id for line in view.lines])
        (only,) = curves(closes, strategy_id='S05').lines
        self.assertEqual(only.look, next(line.look for line in view.lines if line.strategy_id == 'S05'))
        self.assertEqual(curves(closes, strategy_id='absent').lines, ())


if __name__ == '__main__':
    unittest.main()
