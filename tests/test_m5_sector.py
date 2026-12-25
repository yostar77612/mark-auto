"""M5-2: sector statistics, snapshot normalisation, directory v2, the sector service and the board tab."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import time
import unittest

from PySide6.QtCore import Qt

from quantlab.trading.adapters.shioaji.snapshot_poller import BATCH, ShioajiSnapshotSource, normalise_snapshot
from quantlab.trading.adapters.shioaji.symbol_directory import SymbolDirectory
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.sector_contracts import MemberView, SectorBoardView, SectorHistoryView, SectorQuery, ShareBaseline
from quantlab.trading.application.sector_service import STALE_SECONDS, SectorService, in_session, industry_groups
from quantlab.trading.domain.concept_groups import BUILTIN_GROUPS
from quantlab.trading.domain.industry_names import industry_name
from quantlab.trading.domain.sector import QuoteRow, SectorGroup, compute_stats, eligible_stock, sort_stats
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind

import quantlab.trading.runtime.protocol  # noqa: F401  (registers wire types)
from desktop_app.features.trading.sector_board import SERIES_TAIL_BARS, _detail_series
from desktop_app.features.trading.market_watch_rows import series_bars
from desktop_app.features.trading.series_reader import read_series
from tests import series_read_simulator as simulator
from tests.market_time_fixtures import wall_ns

TAIPEI = timezone(timedelta(hours=8))
OPEN = datetime(2026, 11, 9, 10, 0, tzinfo=TAIPEI)  # a Monday, in session
CLOSED = datetime(2026, 11, 9, 15, 0, tzinfo=TAIPEI)
WEEKEND = datetime(2026, 11, 14, 10, 0, tzinfo=TAIPEI)


def row(code, pct, amount=100_000_000, limit='', price='100', ratio='1.5', at=OPEN):
    return QuoteRow(code, Decimal(price), Decimal(pct), limit, 1000, amount, Decimal(ratio) if ratio is not None else None, at)


def release(case, widget):
    """Delete a top-level widget when the test ends (repo convention: shiboken6.delete in tearDown).

    Widgets left alive until interpreter exit are torn down in an unspecified order against QApplication
    ("QObject: shared QObject was deleted directly", segfault after a fully green shard).
    """

    def delete():
        import shiboken6
        from PySide6.QtWidgets import QApplication

        QApplication.processEvents()
        if shiboken6.isValid(widget):
            shiboken6.delete(widget)
        QApplication.processEvents()

    case.addCleanup(delete)
    return widget


def stock(code, category='24', exchange='TSE'):
    prefix = 'TWSE' if exchange == 'TSE' else 'TPEX'
    return WatchInstrument(f'{prefix}:{code}', WatchKind.STOCK, exchange, code, 'N' + code, category)


class DomainTests(unittest.TestCase):
    def test_equal_weight_breadth_limits_amount_share_and_valid_counts_match_hand_calculation(self):
        rows = {
            '2330': row('2330', '2.00', 300, 'UP'),
            '2454': row('2454', '-1.00', 100),
            '3034': row('3034', '0.00', 100),
            '2317': row('2317', '5.00', 500),  # outside the group, still market turnover
        }
        group = SectorGroup('g', 'G', 'CONCEPT', ('2330', '2454', '3034', '9999'))
        (stat,) = compute_stats((group,), rows)
        self.assertEqual(stat.equal_pct, Decimal('1.00') / 3)
        self.assertEqual((stat.up_count, stat.valid_count, stat.listed_count), (1, 3, 4))
        self.assertEqual((stat.limit_up, stat.limit_down), (1, 0))
        self.assertEqual(stat.amount, 500)
        self.assertEqual(stat.share, Decimal(500) / Decimal(1000))
        self.assertEqual(stat.breadth, Decimal(1) / 3)
        self.assertTrue(stat.few_members)

    def test_empty_group_has_no_percent_and_sorts_last_either_direction(self):
        rows = {'1101': row('1101', '1.0'), '1102': row('1102', '3.0')}
        groups = (SectorGroup('a', 'A', 'CONCEPT', ('1101',)), SectorGroup('b', 'B', 'CONCEPT', ('9998',)), SectorGroup('c', 'C', 'INDUSTRY', ('1102',)))
        stats = compute_stats(groups, rows)
        self.assertIsNone(stats[1].equal_pct)
        self.assertEqual([item.group_id for item in sort_stats(stats)], ['c', 'a', 'b'])
        self.assertEqual([item.group_id for item in sort_stats(stats, descending=False)], ['a', 'c', 'b'])
        with self.assertRaises(DomainError):
            sort_stats(stats, 'nope')

    def test_duplicate_codes_in_a_group_count_once_and_stock_filter_excludes_etf_and_preferred(self):
        rows = {'2330': row('2330', '1.0')}
        (stat,) = compute_stats((SectorGroup('g', 'G', 'CONCEPT', ('2330', '2330')),), rows)
        self.assertEqual((stat.valid_count, stat.listed_count), (1, 1))
        self.assertTrue(eligible_stock('2330'))
        for code in ('0050', '006208', '2882A', '030001', ''):
            self.assertFalse(eligible_stock(code))

    def test_builtin_groups_match_the_spec_appendix(self):
        self.assertEqual(len(BUILTIN_GROUPS), 17)
        self.assertEqual(len({group.id for group in BUILTIN_GROUPS}), 17)
        self.assertEqual(len(next(group for group in BUILTIN_GROUPS if group.id == 'builtin.cooling').codes), 7)
        for group in BUILTIN_GROUPS:
            self.assertTrue(group.codes and all(eligible_stock(code) for code in group.codes), group.id)
            self.assertEqual(len(set(group.codes)), len(group.codes), group.id)
        self.assertIn('2330', next(group for group in BUILTIN_GROUPS if group.id == 'builtin.adv_packaging').codes)

    def test_industry_names_and_unknown_codes(self):
        self.assertEqual(industry_name('24'), '半導體')
        self.assertEqual(industry_name('99'), '產業 99')

    def test_quote_row_rejects_non_positive_price_and_bad_limit(self):
        with self.assertRaises(DomainError):
            row('2330', '1', price='0')
        with self.assertRaises(DomainError):
            row('2330', '1', limit='SIDEWAYS')


def raw_snapshot(code='2330', close=100, rate=1.5, change_type='Up', volume_ratio=1.2, ts=None, amount=123456789, volume=2000, **extra):
    stamp = ts or wall_ns(datetime(2026, 11, 9, 2, 0, tzinfo=timezone.utc))
    return SimpleNamespace(
        code=code,
        close=close,
        change_rate=rate,
        change_type=change_type,
        volume_ratio=volume_ratio,
        ts=stamp,
        total_amount=amount,
        total_volume=volume,
        **extra,
    )


class SnapshotTests(unittest.TestCase):
    def test_normalises_limit_states_ratio_and_time(self):
        up = normalise_snapshot(raw_snapshot(change_type=SimpleNamespace(value='LimitUp')))
        self.assertEqual((up.limit, up.price, up.change_pct, up.volume_ratio), ('UP', Decimal('100'), Decimal('1.5'), Decimal('1.2')))
        self.assertEqual(up.at, datetime(2026, 11, 9, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(normalise_snapshot(raw_snapshot(change_type='LimitDown')).limit, 'DOWN')
        self.assertEqual(normalise_snapshot(raw_snapshot(change_type='Unchanged')).limit, '')

    def test_rows_without_a_price_are_dropped_and_negative_ratio_is_unknown(self):
        self.assertIsNone(normalise_snapshot(raw_snapshot(close=0)))
        self.assertIsNone(normalise_snapshot(raw_snapshot(volume_ratio=-1)).volume_ratio)
        self.assertIsNone(normalise_snapshot(raw_snapshot(volume_ratio=None)).volume_ratio)

    def test_extreme_optional_values_are_unknown_too_with_the_same_bounds_as_the_row(self):
        for bad in (1e30, 1e-70, 1e19, 10**400, -1e30):
            with self.subTest(price=bad):
                row = normalise_snapshot(raw_snapshot(open=bad, high=bad, low=bad))
                self.assertEqual((row.price, row.open, row.high, row.low), (Decimal('100'), None, None, None))
        for bad in (2e12, 1e300, 10**400, -1):
            with self.subTest(lots=bad):
                row = normalise_snapshot(raw_snapshot(yesterday_volume=bad))
                self.assertEqual((row.price, row.yesterday_volume), (Decimal('100'), None))

    def test_screener_fields_are_read_and_unusable_ones_are_unknown_without_dropping_the_row(self):
        full = normalise_snapshot(raw_snapshot(open=98.5, high=101, low=97.5, yesterday_volume=1234))
        self.assertEqual((full.open, full.high, full.low, full.yesterday_volume), (Decimal('98.5'), Decimal('101'), Decimal('97.5'), 1234))
        bare = normalise_snapshot(raw_snapshot())  # an older SDK or fixture without the fields
        self.assertEqual((bare.open, bare.high, bare.low, bare.yesterday_volume), (None, None, None, None))
        for bad in (0, -1, None, 'x', True, float('nan'), float('inf')):
            with self.subTest(bad=bad):
                row = normalise_snapshot(raw_snapshot(open=bad, high=bad, low=bad, yesterday_volume=bad))
                self.assertEqual((row.price, row.open, row.high, row.low), (Decimal('100'), None, None, None))
                self.assertEqual(row.yesterday_volume, 0 if bad == 0 else None)  # no trade yesterday is a real 0

    def test_the_screener_fields_do_not_change_the_sector_statistics(self):
        plain = {'2330': row('2330', '2.00', 300, 'UP'), '2454': row('2454', '-1.00', 100)}
        rich = {code: replace(item, open=Decimal(90), high=Decimal(120), low=Decimal(80), yesterday_volume=999) for code, item in plain.items()}
        group = SectorGroup('g', 'G', 'CONCEPT', ('2330', '2454'))
        self.assertEqual(compute_stats((group,), plain), compute_stats((group,), rich))

    def test_one_malformed_row_does_not_discard_the_round(self):
        class Facade:
            def market_contract(self, code):
                return SimpleNamespace(code=code)

            def snapshots(self, contracts):
                rows = [raw_snapshot(contract.code) for contract in contracts]
                rows[0].total_amount = None
                return rows

        source = ShioajiSnapshotSource(SimpleNamespace(connected=True, facade=Facade()))
        self.assertEqual(len(source.snapshots((stock('2330'), stock('2454'), stock('3034')))), 2)
        with self.assertRaises(DomainError):
            source.snapshots((stock('2330'),))

    def test_source_batches_at_500_resolves_contracts_once_and_cleans_vendor_errors(self):
        calls, lookups = [], []

        class Facade:
            def market_contract(self, code):
                lookups.append(code)
                return SimpleNamespace(code=code)

            def snapshots(self, contracts):
                calls.append(len(contracts))
                return [raw_snapshot(contract.code) for contract in contracts]

        session = SimpleNamespace(connected=True, facade=Facade())
        source = ShioajiSnapshotSource(session)
        items = tuple(stock(f'{1000 + index}') for index in range(BATCH + 50))
        self.assertEqual(len(source.snapshots(items)), BATCH + 50)
        self.assertEqual(calls, [BATCH, 50])
        source.snapshots(items)
        self.assertEqual(len(lookups), BATCH + 50)

        def boom(contracts):
            raise RuntimeError('SECRET vendor text')

        session.facade.snapshots = boom
        with self.assertRaises(DomainError) as caught:
            source.snapshots(items[:1])
        self.assertNotIn('SECRET', str(caught.exception))
        session.connected = False
        with self.assertRaises(DomainError):
            source.snapshots(items[:1])


class DirectoryTests(unittest.TestCase):
    def facade(self):
        stocks = [SimpleNamespace(code='2330', exchange='TSE', category='24'), SimpleNamespace(code='6104', exchange='OTC', category='')]
        return SimpleNamespace(
            market_contracts=lambda kind: stocks if kind == 'STK' else [],
            market_contract_info=lambda base: SimpleNamespace(name='Name ' + base.code),
        )

    def test_refresh_stores_category_and_a_version_1_cache_is_refetched(self):
        now = datetime(2026, 11, 9, 0, tzinfo=timezone.utc)
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / 'symbol_directory.json'
            directory = SymbolDirectory(path)
            items = {item.code: item for item in directory.refresh(self.facade(), now)}
            self.assertEqual(items['2330'].category, '24')
            self.assertEqual(items['6104'].category, '')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['version'], 3)
            self.assertEqual({item.code: item.category for item in SymbolDirectory(path).items}['2330'], '24')
            old = json.loads(path.read_text(encoding='utf-8'))
            old['version'] = 1
            old['items'] = [item[:5] for item in old['items']]
            path.write_text(json.dumps(old), encoding='utf-8')
            reloaded = SymbolDirectory(path)
            self.assertIsNone(reloaded.fetched_at)
            self.assertEqual({item.code: item.category for item in reloaded.refresh(self.facade(), now)}['2330'], '24')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['version'], 3)


class Source:
    def __init__(self, rows):
        self.rows, self.connected, self.fail, self.calls = rows, True, False, 0

    def snapshots(self, instruments):
        self.calls += 1
        if self.fail:
            raise DomainError('market_data_snapshot_failed')
        return tuple(self.rows)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.now = OPEN
        self.stocks = (stock('2330'), stock('2454', '24'), stock('3034', '24'), stock('1101', '01'), stock('2317', '13'))
        self.rows = [
            row('2330', '3.00', 400, 'UP', at=OPEN),
            row('2454', '1.00', 300),
            row('3034', '-2.00', 200),
            row('1101', '0.50', 100),
            row('2317', '2.00', 100),
        ]
        self.source = Source(self.rows)
        self.service = SectorService(lambda: self.stocks, self.source, lambda: self.now)

    def test_industry_groups_come_from_directory_categories(self):
        groups = {group.id: group for group in industry_groups(self.stocks)}
        self.assertEqual(groups['industry.24'].name, '半導體')
        self.assertEqual(groups['industry.24'].codes, ('2330', '2454', '3034'))
        self.assertEqual(groups['industry.01'].name, '水泥工業')

    def test_a_weekday_holiday_is_not_stored_judged_or_shown_as_live(self):
        calls = []
        self.service.on_round = lambda now, stats: calls.append(now) or ()
        yesterday = OPEN - timedelta(days=1)  # every quote still carries the last trading day's time
        self.rows[:] = [replace(item, at=yesterday) for item in self.rows]
        self.service.refresh()
        self.assertEqual(calls, [])  # no minute rows, no burst or flow judging, no tick subscriptions
        view = self.service.board()
        self.assertEqual(view.state, 'CLOSED')
        self.assertTrue(view.groups)  # the last close is still readable
        self.rows[0] = replace(self.rows[0], at=OPEN)  # the first quote of today arrives
        self.service.refresh()
        self.assertEqual(calls, [OPEN])
        self.assertEqual(self.service.board().state, 'LIVE')
        self.service.disconnected()
        self.assertTrue(self.service._data_is_today)

    def test_one_fresh_row_among_stale_ones_keeps_the_round_and_a_future_row_does_not_switch_it_off(self):
        calls = []
        self.service.on_round = lambda now, stats: calls.append(now) or ()
        yesterday = OPEN - timedelta(days=1)
        self.rows[:] = [replace(item, at=yesterday) for item in self.rows]
        self.rows[0] = replace(self.rows[0], at=OPEN)  # thinly traded stocks keep old timestamps all day
        self.service.refresh()
        self.assertEqual(calls, [OPEN])
        self.rows[1] = replace(self.rows[1], at=OPEN + timedelta(days=1))  # a stray future-dated row
        self.service.refresh()
        self.assertEqual(calls, [OPEN, OPEN])
        self.assertEqual(self.service.board().state, 'LIVE')

    def test_a_round_without_any_rows_is_not_judged_in_session(self):
        calls = []
        self.service.on_round = lambda now, stats: calls.append(now) or ()
        self.rows[:] = []
        self.service.refresh()
        self.assertEqual(calls, [])
        view = self.service.board()
        self.assertEqual((view.state, view.failed, view.notice), ('EMPTY', True, 'NO_DATA'))  # a failure, never a closed market

    def test_live_board_ranks_by_equal_weight_and_lists_members_with_leader(self):
        self.service.refresh()
        view = self.service.board('industry.24')
        self.assertEqual(view.state, 'LIVE')
        stat = next(item for item in view.groups if item.group_id == 'industry.24')
        self.assertEqual(stat.equal_pct, Decimal('2.00') / 3)
        self.assertEqual(
            [item.equal_pct for item in view.groups if item.equal_pct is not None],
            sorted((item.equal_pct for item in view.groups if item.equal_pct is not None), reverse=True),
        )
        self.assertEqual([member.code for member in view.members], ['2330', '2454', '3034'])
        self.assertTrue(view.members[0].is_leader)
        self.assertEqual(view.members[0].leader_at, OPEN)
        self.assertEqual(view.members[0].instrument_id, 'TWSE:2330')
        self.assertEqual(view.stock_count, 5)
        self.assertEqual(view.data_at, OPEN)

    def test_leader_is_the_earliest_limit_up_and_resets_when_it_opens(self):
        self.service.refresh()
        later = OPEN + timedelta(minutes=5)
        self.rows[1] = row('2454', '9.90', 300, 'UP', at=later)
        self.now = later
        self.service.refresh()
        members = {member.code: member for member in self.service.board('industry.24').members}
        self.assertTrue(members['2330'].is_leader)
        self.assertFalse(members['2454'].is_leader)
        self.assertEqual(members['2454'].leader_at, later)
        self.rows[0] = row('2330', '8.00', 400, '', at=later)
        self.service.refresh()
        members = {member.code: member for member in self.service.board('industry.24').members}
        self.assertTrue(members['2454'].is_leader)
        self.assertIsNone(members['2330'].leader_at)

    def test_state_machine_offline_empty_live_stale_closed(self):
        self.source.connected = False
        self.assertEqual(self.service.board().state, 'OFFLINE')
        self.source.connected = True
        self.assertEqual(self.service.board().state, 'EMPTY')
        self.service.refresh()
        self.assertEqual(self.service.board().state, 'LIVE')
        self.now = OPEN + timedelta(seconds=STALE_SECONDS + 15)
        stale = self.service.board()
        self.assertEqual((stale.state, stale.age_seconds), ('STALE', STALE_SECONDS + 15))
        self.now = CLOSED
        self.assertEqual(self.service.board().state, 'CLOSED')
        self.assertTrue(self.service.board().groups)
        self.source.connected = False
        offline = self.service.board()
        self.assertEqual((offline.state, offline.groups, offline.members), ('OFFLINE', (), ()))

    def test_disconnect_drops_data_so_old_numbers_are_never_shown_as_live(self):
        self.service.refresh()
        self.service.disconnected()
        self.assertEqual(self.service.board().state, 'EMPTY')
        self.assertEqual(self.service.board().groups, ())

    def test_failed_round_keeps_data_marks_failure_and_is_due_again(self):
        self.service.refresh()
        self.source.fail = True
        self.now = OPEN + timedelta(seconds=40)
        self.service.refresh()
        self.assertEqual(self.service.board().state, 'STALE')
        self.assertTrue(self.service.due())

    def test_polling_is_due_only_connected_in_session_and_once_after_the_close_after_the_first_round(self):
        self.assertTrue(self.service.due())
        self.service.refresh()
        self.assertTrue(self.service.due())
        self.now = CLOSED
        self.assertTrue(self.service.due())  # the one extra round after the close (M6 screener)
        self.service.refresh()
        self.assertFalse(self.service.due())
        self.now = WEEKEND
        self.assertFalse(self.service.due())
        self.source.connected = False
        self.now = OPEN
        self.assertFalse(self.service.due())

    def test_one_extra_round_after_each_weekday_close_marks_itself_for_the_hooks(self):
        flags = []
        self.service.on_round = lambda now, stats: flags.append(self.service.after_close_round) or ()
        self.service.refresh()  # in session
        self.now = OPEN.replace(hour=13, minute=36)
        self.assertTrue(self.service.due())
        self.service.refresh()  # the closing round
        self.assertFalse(self.service.due())
        self.now = OPEN + timedelta(days=1, hours=5)  # the next day, after the close
        self.assertTrue(self.service.due())
        self.service.refresh()
        self.assertEqual(flags, [False, True, True])
        self.assertFalse(self.service.due())

    def test_a_failed_extra_close_round_is_retried_as_the_extra_close_round(self):
        flags = []
        self.service.on_round = lambda now, stats: flags.append(self.service.after_close_round) or ()
        self.service.refresh()  # in session
        self.now = OPEN.replace(hour=13, minute=40)
        self.source.fail = True
        self.service.refresh()  # the extra close round fails
        self.assertTrue(self.service.due())
        self.source.fail = False
        self.now = OPEN.replace(hour=13, minute=40, second=10)
        self.service.refresh()
        self.assertEqual(flags, [False, True])  # the retry skips the sector hooks too
        self.assertFalse(self.service.due())

    def test_an_in_session_failure_retried_after_the_close_still_runs_the_sector_hooks_as_before(self):
        flags = []
        self.service.on_round = lambda now, stats: flags.append(self.service.after_close_round) or ()
        self.service.refresh()
        self.now = OPEN.replace(hour=13, minute=30)
        self.source.fail = True
        self.service.refresh()  # fails in session
        self.source.fail = False
        self.now = OPEN.replace(hour=13, minute=40)
        self.service.refresh()  # the retry lands after the close: the pre-existing behaviour, hooks included
        self.assertEqual(flags, [False, False])

    def test_the_extra_close_round_is_not_due_before_the_close_or_on_a_weekend_and_a_first_load_is_not_extra(self):
        flags = []
        self.service.on_round = lambda now, stats: flags.append(self.service.after_close_round) or ()
        self.now = CLOSED
        self.service.refresh()  # nothing loaded yet: an ordinary first-load round that also counts as the closing round
        self.assertEqual(flags, [False])
        self.assertFalse(self.service.due())
        self.now = WEEKEND.replace(hour=15)
        self.assertFalse(self.service.due())

    def test_status_names_the_same_state_the_board_shows(self):
        self.assertEqual(self.service.status(), 'EMPTY')
        self.service.refresh()
        self.assertEqual(self.service.status(), self.service.board().state)
        self.assertEqual(self.service.status(), 'LIVE')
        self.now = OPEN + timedelta(seconds=STALE_SECONDS + 5)
        self.assertEqual(self.service.status(), 'STALE')
        self.now = CLOSED
        self.assertEqual(self.service.status(), 'CLOSED')
        self.source.connected = False
        self.assertEqual(self.service.status(), 'OFFLINE')

    def test_quotes_returns_a_copy_of_the_last_round(self):
        self.assertEqual(self.service.quotes(), {})
        self.service.refresh()
        quotes = self.service.quotes()
        self.assertEqual(set(quotes), {'2330', '2454', '3034', '1101', '2317'})
        quotes.clear()
        self.assertEqual(len(self.service.quotes()), 5)

    def test_after_hours_with_nothing_loaded_still_takes_one_round(self):
        self.now = CLOSED
        self.assertTrue(self.service.due())
        self.service.refresh()
        self.assertEqual(self.service.board().state, 'CLOSED')
        self.assertFalse(self.service.due())

    def test_session_window_is_0855_to_1335_on_weekdays(self):
        for hour, minute, expected in ((8, 54, False), (8, 55, True), (13, 35, True), (13, 36, False)):
            self.assertEqual(in_session(datetime(2026, 11, 9, hour, minute, tzinfo=TAIPEI)), expected)
        self.assertFalse(in_session(WEEKEND))

    def test_leader_ignores_a_round_of_old_rows_and_a_future_outlier(self):
        old = OPEN - timedelta(days=3)
        self.rows[0] = row('2330', '9.90', 400, 'UP', at=old)
        self.service.refresh()
        self.assertTrue(all(member.leader_at is None for member in self.service.board('industry.24').members))
        self.rows[0] = row('2330', '9.90', 400, 'UP', at=OPEN)
        self.rows[1] = row('2454', '1.00', 300, '', at=OPEN + timedelta(days=1))
        self.service.refresh()
        members = {member.code: member for member in self.service.board('industry.24').members}
        self.assertEqual(members['2330'].leader_at, OPEN)

    def test_unknown_group_selection_is_ignored(self):
        self.service.refresh()
        view = self.service.board('does-not-exist')
        self.assertEqual((view.selected_group_id, view.members), ('', ()))

    def test_concept_group_with_missing_codes_counts_valid_over_listed(self):
        self.service.refresh()
        view = self.service.board()
        stat = next(item for item in view.groups if item.group_id == 'builtin.container_shipping')
        self.assertEqual((stat.valid_count, stat.listed_count, stat.equal_pct), (0, 3, None))
        ai = next(item for item in view.groups if item.group_id == 'builtin.ai_server')
        self.assertEqual((ai.valid_count, ai.listed_count), (1, 9))

    def test_round_finishing_after_a_disconnect_cannot_repopulate_the_board(self):
        class Slow(Source):
            def snapshots(inner, instruments):
                self.service.disconnected()
                return super().snapshots(instruments)

        self.service.source = Slow(self.rows)
        self.service.refresh()
        self.assertEqual(self.service.board().state, 'EMPTY')

    def test_a_row_from_another_day_never_sets_the_leader_time(self):
        yesterday = OPEN - timedelta(days=1)
        self.rows[0] = row('2330', '9.90', 400, 'UP', at=yesterday)
        self.rows[1] = row('2454', '9.90', 300, 'UP', at=OPEN)
        self.service.refresh()
        members = {member.code: member for member in self.service.board('industry.24').members}
        self.assertIsNone(members['2330'].leader_at)
        self.assertTrue(members['2454'].is_leader)

    def test_failed_latest_round_is_visible_on_the_board(self):
        self.service.refresh()
        self.assertFalse(self.service.board().failed)
        self.source.fail = True
        self.service.refresh()
        self.assertTrue(self.service.board().failed)

    def test_wire_roundtrip_for_board_query_and_members(self):
        self.service.refresh()
        view = self.service.board('industry.24')
        self.assertEqual(loads(dumps(view)), view)
        self.assertEqual(loads(dumps(SectorQuery('industry.24'))), SectorQuery('industry.24'))
        self.assertEqual(loads(dumps(SectorBoardView())), SectorBoardView())
        self.service.share_baselines = lambda: (ShareBaseline('industry.24', 1200, 4),)
        with_baseline = self.service.board()
        self.assertEqual(with_baseline.baselines, (ShareBaseline('industry.24', 1200, 4),))
        self.assertEqual(loads(dumps(with_baseline)), with_baseline)
        member = view.members[0]
        self.assertIsInstance(member, MemberView)


class BoardWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        from desktop_app.components.charts import CandlestickChart
        from desktop_app.features.trading.sector_board import SectorBoardWidget

        service = SectorService(
            lambda: (stock('2330'), stock('2454'), stock('3034'), stock('1101', '01')),
            Source([row('2330', '3.00', 400, 'UP'), row('2454', '1.00', 300), row('3034', '-2.00', 200), row('1101', '0.50', 100)]),
            lambda: OPEN,
        )
        service.refresh()
        facade = SimpleNamespace(sector_board=lambda query: service.board(query.group_id))
        return release(self, SectorBoardWidget(facade, CandlestickChart())), service

    def test_ranking_renders_filters_sorts_and_selects_group_members(self):
        widget, service = self.make()
        widget.render_board(service.board())
        names = [widget.rank.item(row, 0).text() for row in range(widget.rank.rowCount())]
        self.assertTrue(any('半導體' in name for name in names))
        self.assertEqual(widget.rank.rowCount(), len(service.board().groups))
        widget.set_filter('CONCEPT')
        self.assertTrue(all(widget.rank.item(row, 1).text() == '概念' for row in range(widget.rank.rowCount())))
        widget.set_filter('INDUSTRY')
        self.assertTrue(all(widget.rank.item(row, 1).text() == '產業' for row in range(widget.rank.rowCount())))
        pcts = [widget.rank.item(row, 2).text() for row in range(widget.rank.rowCount())]
        self.assertEqual(pcts[0], '+0.67%')
        widget.group_id = 'industry.24'
        widget.render_board(service.board('industry.24'))
        self.assertEqual([widget.members.item(row, 0).text().lstrip('★') for row in range(widget.members.rowCount())], ['2330', '2454', '3034'])
        self.assertTrue(widget.members.item(0, 0).text().startswith('★'))
        self.assertIn('領頭羊', widget.members.item(0, 0).toolTip())
        self.assertFalse(widget.members_hint.isVisibleTo(widget))

    def test_detail_chart_offers_the_weekly_period_after_the_daily_one(self):
        widget, _ = self.make()
        self.assertEqual(tuple(widget.period_buttons), ('1m', '5m', '15m', '1d', '1w'))
        weekly = widget.period_buttons['1w']
        self.assertEqual((weekly.text(), weekly.objectName(), weekly.accessibleName()), ('週K', 'sector_period_1w', '週K'))
        widget.select_period('1w')
        self.assertEqual(widget.period, '1w')
        self.assertEqual([name for name, item in widget.period_buttons.items() if item.isChecked()], ['1w'])

    def test_status_text_for_offline_stale_and_closed_and_empty_tables(self):
        widget, service = self.make()
        widget.render_board(SectorBoardView('OFFLINE'))
        self.assertIn('行情未連線', widget.status.text())
        self.assertEqual(widget.rank.rowCount(), 0)
        widget.render_board(SectorBoardView('EMPTY'))
        self.assertIn('載入', widget.status.text())
        widget.render_board(SectorBoardView('CLOSED', OPEN, 5, 10, 1, service.board().groups))
        self.assertIn('非交易時段', widget.status.text())
        widget.render_board(SectorBoardView('STALE', OPEN, 45, 10, 1, service.board().groups))
        self.assertIn('資料延遲 45 秒', widget.status.text())
        groups = service.board().groups
        widget.render_board(SectorBoardView('LIVE', OPEN, 5, 120, 1, groups, notice='QUOTA_SLOWED'))
        self.assertIn('每 120 秒 · 流量吃緊，已放慢；爆量警示暫停判斷', widget.status.text())
        self.assertIn('最快每 60 秒更新', widget.status.toolTip())
        self.assertIn('爆量警示暫停判斷', widget.status.toolTip())
        self.assertNotIn('才會出現', widget.status.toolTip())  # no alert is on its way
        widget.render_board(SectorBoardView('LIVE', OPEN, 5, 60, 1, groups))
        self.assertIn('約 40–60 秒才會出現', widget.status.toolTip())
        self.assertNotIn('暫停判斷', widget.status.text() + widget.status.toolTip())
        paused = SectorBoardView('STALE', OPEN, 900, 60, 1, groups, notice='QUOTA_PAUSED', resume_at=OPEN.replace(hour=8) + timedelta(days=1))
        widget.render_board(paused)
        self.assertIn('資料延遲 900 秒', widget.status.text())
        self.assertIn('預計 11/10 08:00 恢復', widget.status.text())
        self.assertIn('預計 11/10 08:00 恢復', widget.status.toolTip())
        self.assertNotIn('每', widget.status.text())  # a paused board has no pace
        self.assertGreater(widget.rank.rowCount(), 0)  # the last round stays on screen
        widget.render_board(SectorBoardView('STALE', OPEN, 900, 60, 1, groups, failed=True, notice='NO_DATA'))
        self.assertIn('券商沒有回傳報價', widget.status.text())

    def test_a_long_status_wraps_inside_the_page_instead_of_widening_it(self):
        widget, service = self.make()
        widget.render_board(SectorBoardView('OFFLINE'))
        narrow = widget.minimumSizeHint().width()
        paused = SectorBoardView('STALE', OPEN, 9000, 60, 1, notice='QUOTA_PAUSED', resume_at=OPEN)
        widget.render_board(paused)
        self.assertEqual(widget.minimumSizeHint().width(), narrow)
        self.assertTrue(widget.status.wordWrap())

    def test_groups_without_a_value_sort_last_in_both_directions(self):
        widget, service = self.make()
        widget.render_board(service.board())
        column = 2
        for order in (Qt.SortOrder.DescendingOrder, Qt.SortOrder.AscendingOrder):
            widget.rank_sort = (column, order)
            widget.render_board(service.board())
            texts = [widget.rank.item(row, column).text() for row in range(widget.rank.rowCount())]
            known = [text for text in texts if text != '—']
            self.assertEqual(texts[: len(known)], known)
            self.assertTrue(all(text == '—' for text in texts[len(known) :]))
            values = [Decimal(text.rstrip('%')) for text in known]
            self.assertEqual(values, sorted(values, reverse=order == Qt.SortOrder.DescendingOrder))
        self.assertIn('—', texts)

    def test_share_versus_five_days_column_shows_the_multiple_and_partial_days(self):
        from dataclasses import replace

        from desktop_app.features.trading.sector_board import RANK_COLUMNS

        widget, service = self.make()
        board = service.board()
        groups = {stat.group_id: stat for stat in board.groups if stat.share is not None}
        full, partial = sorted(groups, key=lambda group: groups[group].share, reverse=True)[:2]
        bps = {group: int(groups[group].share * 10000) for group in (full, partial)}
        view = replace(board, baselines=(ShareBaseline(full, bps[full] // 2, 5), ShareBaseline(partial, bps[partial], 3)))
        self.assertEqual(loads(dumps(view)), view)
        widget.render_board(view)
        column = RANK_COLUMNS.index('share_vs')
        texts = {widget.rank.item(row, 0).data(Qt.ItemDataRole.UserRole): widget.rank.item(row, column).text() for row in range(widget.rank.rowCount())}
        self.assertRegex(texts[full], r'^[12]\.\d×$')
        self.assertEqual(texts[partial], '1.0×（3 日）')
        self.assertTrue(all(text == '—' for group, text in texts.items() if group not in (full, partial)))
        self.assertIn('前 5 個交易日', widget.rank.horizontalHeaderItem(column).toolTip())

    def test_replay_dialog_loads_newest_day_steps_plays_and_keeps_only_the_latest_answer(self):
        from PySide6.QtWidgets import QHeaderView

        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import HistoryRow, SectorHistoryQuery, SectorHistoryView

        minutes = ('09:00', '09:01', '09:02')

        def history(query):
            sent.append(query)
            if not query.trade_date:
                return SectorHistoryView(('2026-11-12', '2026-11-11'))
            minute = query.minute or minutes[-1]
            pct = {'09:00': 10, '09:01': -20, '09:02': 30}[minute]
            rows = (HistoryRow('a', 'A', pct, 500, 6000, 1, 300_000_000, 5, True), HistoryRow('b', 'B', -pct, 400, 2000, 0, 0, 4, False))
            return SectorHistoryView(('2026-11-12', '2026-11-11'), query.trade_date, minutes, minute, rows)

        sent, pending = [], []
        facade = SimpleNamespace(sector_history=history)
        dialog = release(self, SectorReplayDialog(facade, lambda operation, completed: pending.append((operation, completed))))

        def answer_all():
            while pending:
                operation, completed = pending.pop(0)
                completed(operation(), None)

        answer_all()
        self.assertEqual(sent[:2], [SectorHistoryQuery(), SectorHistoryQuery('2026-11-12')])
        self.assertEqual([dialog.days.itemText(index) for index in range(dialog.days.count())], ['2026-11-12', '2026-11-11'])
        self.assertEqual((dialog.slider.maximum(), dialog.slider.value()), (2, 2))
        self.assertEqual([dialog.table.item(row, 0).text() for row in range(2)], ['A', 'B'])  # equal gain, highest first
        self.assertEqual(dialog.table.item(0, 1).text(), '+0.30%')
        self.assertIn('不完整', dialog.table.item(1, 5).text())
        count = len(sent)
        for index in (1, 0, 1, 2, 1, 0):  # dragged about while the engine is slow
            dialog.slider.setValue(index)
        self.assertEqual(len(pending), 1)
        operation, completed = pending.pop()
        completed(operation(), None)
        self.assertEqual(dialog.table.item(0, 1).text(), '+0.30%')  # 09:01 was passed meanwhile and is not shown
        answer_all()
        self.assertEqual([query.minute for query in sent[count:]], ['09:01', '09:00'])  # one at a time, and only the last one
        self.assertEqual(dialog.table.item(0, 1).text(), '+0.10%')  # 09:00 (A +0.10%), not the stale 09:01 (B +0.20%)
        self.assertEqual(dialog.time.text(), '2026-11-12 09:00')
        header, fill, modes = dialog.table.horizontalHeader(), dialog.table.setItem, set()
        dialog.table.setItem = lambda *args: (modes.update(header.sectionResizeMode(n) for n in range(header.count())), fill(*args))
        dialog.step(1)
        answer_all()
        self.assertTrue(modes)
        self.assertNotIn(QHeaderView.ResizeMode.ResizeToContents, modes)  # the replay fills it several times a second
        dialog.step(-1)
        answer_all()
        dialog.toggle_play()
        self.assertTrue(dialog.timer.isActive())
        dialog._advance()
        dialog._advance()  # the engine has not answered yet
        self.assertEqual((dialog.slider.value(), len(pending)), (1, 1))
        for _ in range(2):
            answer_all()
            dialog._advance()
        self.assertFalse(dialog.timer.isActive())  # stops at the last minute
        self.assertEqual(dialog.slider.value(), 2)

    def test_a_late_answer_after_the_dialog_is_closed_or_deleted_is_ignored(self):
        import shiboken6

        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import HistoryRow, SectorHistoryView

        row = HistoryRow('a', 'A', 10, 500, 6000, 1, 300_000_000, 5, True)
        answer = SectorHistoryView(('2026-11-12',), '2026-11-12', ('09:00', '09:01'), '09:01', (row,))
        for how in ('close', 'delete'):
            pending = []
            facade = SimpleNamespace(sector_history=lambda query: answer)
            dialog = SectorReplayDialog(facade, lambda operation, completed: pending.append((operation, completed)))
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self.assertEqual(len(pending), 1)  # the first load is in flight
            operation, completed = pending.pop()
            if how == 'close':
                dialog.show()
                dialog.close()
            else:
                shiboken6.delete(dialog)
            self.app.processEvents()
            completed(operation(), None)  # arrives late: must neither raise nor touch the dialog
            completed(None, RuntimeError('late failure'))
            self.assertEqual(pending, [], how)

    def test_escape_stops_playback_and_a_late_answer_does_not_touch_the_hidden_dialog(self):
        from PySide6.QtTest import QTest

        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import HistoryRow, SectorHistoryView

        row = HistoryRow('a', 'A', 10, 500, 6000, 1, 300_000_000, 5, True)
        view = SectorHistoryView(('2026-11-12',), '2026-11-12', ('09:00', '09:01'), '09:01', (row,))
        pending = []
        dialog = release(self, SectorReplayDialog(SimpleNamespace(sector_history=lambda query: view), lambda op, done: pending.append((op, done))))
        while pending:
            operation, completed = pending.pop(0)
            completed(operation(), None)
        dialog.show()
        dialog.toggle_play()
        self.assertTrue(dialog.timer.isActive())
        dialog.slider.setValue(0)
        late = pending.pop()  # the minute read this move started is still in flight
        before = dialog.table.item(0, 1).text()
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.timer.isActive())  # closed by Esc must not keep playing in the background
        late[1](SectorHistoryView(('2026-11-12',), '2026-11-12', ('09:00', '09:01'), '09:00', (HistoryRow('z', 'Z', 99, 500, 6000, 1, 0, 5, True),)), None)
        self.assertEqual(dialog.table.item(0, 1).text(), before)  # the stale answer was dropped

    def test_closing_the_dialog_marks_in_flight_answers_stale(self):
        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import HistoryRow, SectorHistoryView

        row = HistoryRow('a', 'A', 10, 500, 6000, 1, 300_000_000, 5, True)
        view = SectorHistoryView(('2026-11-12',), '2026-11-12', ('09:00',), '09:00', (row,))
        pending = []
        dialog = release(self, SectorReplayDialog(SimpleNamespace(sector_history=lambda query: view), lambda op, done: pending.append((op, done))))
        dialog.show()
        generation = dialog._generation
        dialog.close()
        self.assertGreater(dialog._generation, generation)
        operation, completed = pending.pop()
        completed(operation(), None)
        self.assertEqual(dialog.table.rowCount(), 0)  # nothing was rendered into the closed dialog

    def test_a_failed_minute_read_clears_the_previous_rows_and_a_new_day_keeps_the_selection(self):
        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import HistoryRow, SectorHistoryView

        row = HistoryRow('a', 'A', 10, 500, 6000, 1, 300_000_000, 5, True)
        minutes = ('09:00', '09:01')
        views = {'days': SectorHistoryView(('2026-11-11', '2026-11-10'))}
        facade = SimpleNamespace(sector_history=lambda query: views['next'] if 'next' in views else views['days'])
        views['next'] = SectorHistoryView(('2026-11-11', '2026-11-10'), '2026-11-11', minutes, '09:01', (row,))
        dialog = release(self, SectorReplayDialog(facade, lambda operation, completed: completed(operation(), None)))
        dialog.days.setCurrentIndex(1)  # the older day
        self.assertEqual(dialog.table.rowCount(), 1)
        views['next'] = SectorHistoryView(failed=True)
        dialog.slider.setValue(0)
        self.assertEqual(dialog.table.rowCount(), 0)  # no stale rows under the failure message
        self.assertIn('讀取歷史資料失敗', dialog.message.text())
        dialog.render(SectorHistoryView(('2026-11-12', '2026-11-11', '2026-11-10'), '2026-11-10', minutes, '09:00', (row,)))
        self.assertEqual([dialog.days.itemText(index) for index in range(dialog.days.count())], ['2026-11-12', '2026-11-11', '2026-11-10'])
        self.assertEqual(dialog.days.currentData(), '2026-11-10')  # the new trading day joined; the selection stayed

    def test_replay_button_reuses_an_open_dialog(self):
        widget, service = self.make()
        widget.facade.sector_history = lambda query: SectorHistoryView()
        widget.replay_button.click()
        first = widget.replay_dialog
        widget.replay_button.click()
        self.assertIs(widget.replay_dialog, first)
        first.close()

    def test_replay_dialog_explains_an_empty_history_and_a_failed_read(self):
        from desktop_app.features.trading.sector_replay import SectorReplayDialog
        from quantlab.trading.application.sector_contracts import SectorHistoryView

        empty = release(self, SectorReplayDialog(SimpleNamespace(sector_history=lambda query: SectorHistoryView()), lambda op, done: done(op(), None)))
        self.assertIn('尚無歷史資料', empty.message.text())
        self.assertFalse(empty.play.isEnabled())
        failed = release(
            self, SectorReplayDialog(SimpleNamespace(sector_history=lambda query: SectorHistoryView(failed=True)), lambda op, done: done(op(), None))
        )
        self.assertIn('讀取歷史資料失敗', failed.message.text())
        broken = release(self, SectorReplayDialog(SimpleNamespace(sector_history=lambda query: None), lambda op, done: done(None, RuntimeError('x'))))
        self.assertIn('讀取歷史資料失敗', broken.message.text())

    def test_replay_button_opens_the_dialog_on_the_board(self):
        widget, service = self.make()
        widget.facade.sector_history = lambda query: __import__(
            'quantlab.trading.application.sector_contracts', fromlist=['SectorHistoryView']
        ).SectorHistoryView()
        widget.replay_button.click()
        self.assertTrue(widget.replay_dialog.isVisible())
        widget.replay_dialog.close()

    def test_destroying_the_board_cancels_a_request_still_in_flight(self):
        import threading

        import shiboken6

        from desktop_app.features.trading import market_watch

        widget, service = self.make()
        gate, seen = threading.Event(), []
        widget._submit(lambda: gate.wait(5), lambda value, error: seen.append(value))
        token = next(iter(widget._requests)).token
        shiboken6.delete(widget)
        gate.set()
        deadline = time.monotonic() + 3
        while token in market_watch._LIVE_RESULTS and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertNotIn(token, market_watch._LIVE_RESULTS)
        self.assertEqual(seen, [])

    def test_failed_read_clears_the_tables_instead_of_keeping_old_numbers(self):
        widget, service = self.make()
        widget.render_board(service.board('industry.24'))
        self.assertGreater(widget.rank.rowCount(), 0)
        widget.render_failure()
        self.assertEqual((widget.rank.rowCount(), widget.members.rowCount()), (0, 0))
        self.assertIn('讀取失敗', widget.status.text())

    def test_the_latest_stock_click_during_a_selection_is_not_lost(self):
        widget, service = self.make()
        widget.render_board(service.board('industry.24'))
        chosen = []
        widget._submit = lambda operation, completed: chosen.append(completed)
        widget.select_stock('TWSE:2330')
        widget.select_stock('TWSE:2454')
        self.assertEqual(widget.stock_id, 'TWSE:2330')
        chosen.pop(0)(True, None)
        self.assertEqual(widget.stock_id, 'TWSE:2454')

    def test_failed_selection_can_be_retried_and_does_not_drop_the_queued_click(self):
        widget, service = self.make()
        widget.render_board(service.board('industry.24'))
        calls = []
        widget._submit = lambda operation, completed: calls.append(completed)
        widget.select_stock('TWSE:2330')
        widget.select_stock('TWSE:2454')
        calls.pop(0)(None, RuntimeError('x'))
        self.assertEqual(widget.stock_id, 'TWSE:2454')
        calls.pop(0)(None, RuntimeError('x'))
        self.assertEqual(widget.stock_id, '')
        widget.select_stock('TWSE:2454')
        self.assertEqual((widget.stock_id, len(calls)), ('TWSE:2454', 1))

    def test_stale_detail_fetch_does_not_block_the_next_stock(self):
        widget, service = self.make()
        widget.render_board(service.board('industry.24'))
        calls = []
        widget._submit = lambda operation, completed: calls.append((operation, completed))
        widget.stock_id = 'TWSE:2330'
        widget._refresh_detail()
        widget.stock_id = 'TWSE:2454'
        widget._refresh_detail()
        self.assertEqual(len(calls), 2)
        calls[0][1](None, RuntimeError('late'))
        self.assertEqual(widget._detail_loading, ('TWSE:2454', '1m'))

    def test_first_round_failure_is_visible_instead_of_loading_forever(self):
        widget, service = self.make()
        service.disconnected()
        service.source.fail = True
        service.refresh()
        view = service.board()
        self.assertEqual((view.state, view.failed), ('EMPTY', True))
        widget.render_board(view)
        self.assertIn('失敗', widget.status.text())

    def test_a_failed_selection_is_reported_not_left_blank(self):
        widget, service = self.make()
        widget.render_board(service.board('industry.24'))
        chosen = []
        widget._submit = lambda operation, completed: chosen.append(completed)
        widget.select_stock('TWSE:2330')
        chosen.pop(0)(None, RuntimeError('x'))
        self.assertIn('失敗', widget.detail_title.text())

    def test_amount_and_percent_formatting(self):
        from desktop_app.features.trading.sector_board import amount_text, percent_text

        self.assertEqual(amount_text(320_000_000), '3.2 億')
        self.assertEqual(percent_text(Decimal('1.234')), '+1.23%')
        self.assertEqual(percent_text(None), '—')


class _SeriesFacade:
    """The two facade reads the detail chart uses, served by a real LiveMarketService."""

    def __init__(self, service):
        self.service = service
        self.reads = []

    def market_series(self, query):
        self.reads.append((query.offset, query.market_revision))
        return self.service.series(query)


class _LossMarket:
    """History stub plus a tick-loss source, over the simulated live tick feed."""

    def __init__(self, broker, history):
        from test_live_market_service import HistoryMarketStub

        self.inner = HistoryMarketStub(broker, history)
        self.pending = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def drain_tick_losses(self):
        losses, self.pending = tuple(self.pending), []
        return losses


class DetailSeriesEquivalenceTests(unittest.TestCase):
    """OPT-1 P8: the cached detail read must equal a fresh whole-series read bar for bar, every round."""

    KEY = 'WATCH:0'

    def setUp(self):
        from quantlab.trading.application.live_market import LiveMarketService
        from quantlab.trading.ports.contracts import DataBatch, HistoryBar
        from test_tick_adapters_contract import simulated_connector
        from test_trading_adapters import NOW, D

        self.now, self.D = NOW, D
        self.broker, self.clock, resolver = simulated_connector()
        self.depth, self.shift = 600, 0

        def history(instrument_id, start, end):
            bars = tuple(
                HistoryBar(
                    self.KEY,
                    NOW - timedelta(minutes=m),
                    NOW - timedelta(minutes=m - 1),
                    D('100'),
                    D('103'),
                    D('99'),
                    D(100 + (m + (self.shift if m > 400 else 0)) % 3),
                    1 + m % 5,
                    'TEST',
                )
                for m in range(self.depth, 0, -1)
            )
            return DataBatch(self.KEY, tuple(bar for bar in bars if start <= bar.start < end), 'TEST', True)

        self.feed = _LossMarket(self.broker, history)
        self.service = LiveMarketService(self.feed, self.clock, resolver)
        self.service.allocate((self.KEY,))
        self.backfill()
        self.facade = _SeriesFacade(self.service)

    def backfill(self):
        self.service.backfill(self.KEY, self.now - timedelta(days=2), self.now + timedelta(minutes=1))

    def step(self, seconds=10):
        self.clock.value = self.clock.value + timedelta(seconds=seconds)
        self.service.poll(in_session=True)

    def lose_recent(self, minutes):
        from quantlab.trading.ports.tick_stream import TickLoss

        end = self.clock.value
        self.feed.pending.append(TickLoss(self.KEY, end - timedelta(minutes=minutes), end, 7))

    def assertSameSeries(self, cached_page_bars, period):
        page, bars = cached_page_bars[:2]
        full_page, full_bars, whole = _detail_series(self.facade, self.KEY, period, None)
        self.assertTrue(whole)
        self.assertEqual(repr(bars), repr(full_bars))  # repr keeps Decimal exponents and every flag
        self.assertEqual((page.instrument_id, page.period, page.gaps, page.total), (full_page.instrument_id, full_page.period, full_page.gaps, full_page.total))

    def test_cached_reads_equal_whole_reads_through_ticks_backfills_and_losses(self):
        cache, wholes = {}, []
        for round_number in range(90):
            period = '1m' if round_number < 60 else '5m'
            self.step()
            if round_number % 17 == 5:
                self.depth += 45  # older history arrives: every index after it shifts
                self.backfill()
            if round_number % 11 == 3:
                self.lose_recent(2)
            if round_number == 40:
                self.lose_recent(30)  # a long loss marks many recent bars incomplete
            result = _detail_series(self.facade, self.KEY, period, cache.get(period))
            with self.subTest(round=round_number, period=period):
                self.assertSameSeries(result, period)
            cache[period] = result[:2]
            wholes.append((round_number, result[2]))
        self.assertGreater(len(cache['1m'][1]), 600)
        whole_rounds = {number for number, whole in wholes if whole}
        # The first read of each period, and every backfill that shifted the indexes, read the whole series.
        self.assertLessEqual({0, 60, 5, 22, 39, 56, 73}, whole_rounds)
        self.assertGreater(len(wholes) - len(whole_rounds), 70)  # every other round only re-read the tail

    def test_same_size_rewrite_of_older_bars_is_shown_after_the_next_whole_read(self):
        cached = _detail_series(self.facade, self.KEY, '1m', None)[:2]
        self.step()
        self.shift = 1  # same window and count, different closes only for bars older than the tail window
        self.backfill()
        page, bars, whole = _detail_series(self.facade, self.KEY, '1m', cached)
        full_bars = _detail_series(self.facade, self.KEY, '1m', None)[1]
        self.assertFalse(whole)
        self.assertNotEqual(repr(bars[:-SERIES_TAIL_BARS]), repr(full_bars[:-SERIES_TAIL_BARS]))  # the documented bound
        self.assertEqual(repr(bars[-SERIES_TAIL_BARS:]), repr(full_bars[-SERIES_TAIL_BARS:]))
        self.assertSameSeries(_detail_series(self.facade, self.KEY, '1m', None), '1m')  # the resync read

    def test_stale_or_missing_cache_still_reads_the_whole_series(self):
        first = _detail_series(self.facade, self.KEY, '1m', None)
        self.assertSameSeries(first, '1m')
        self.step(120)
        self.assertSameSeries(_detail_series(self.facade, self.KEY, '1m', first[:2]), '1m')

    def test_widget_reuses_the_cache_resyncs_after_the_bound_and_drops_it_on_error(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QApplication

        from desktop_app.components.charts import CandlestickChart
        from desktop_app.features.trading import sector_board

        QApplication.instance() or QApplication([])
        self.facade.order_book = lambda key: None
        self.facade.sector_board = lambda query: None
        widget = release(self, sector_board.SectorBoardWidget(self.facade, CandlestickChart()))
        widget._submit = lambda operation, completed: completed(operation(), None)
        widget.order_book.render_view = lambda *args: None
        widget.stock_id = self.KEY
        clock = [1000.0]
        with patch.object(sector_board, 'monotonic', lambda: clock[0]):
            widget._refresh_detail()
            whole = list(self.facade.reads)
            self.assertEqual(whole[0], (0, None))
            self.step()
            del self.facade.reads[:]
            widget._refresh_detail()
            # A one-bar first-page read takes a snapshot, then one tail page is read from it (the terminal engine only serves that way).
            self.assertEqual(len(self.facade.reads), 2)
            self.assertEqual(self.facade.reads[0], (0, None))
            self.assertGreater(self.facade.reads[1][0], 0)
            self.assertIsNotNone(self.facade.reads[1][1])
            self.assertEqual(repr(widget._detail_cache[2][1]), repr(_detail_series(self.facade, self.KEY, '1m', None)[1]))
            clock[0] += sector_board.SERIES_RESYNC_SECONDS
            del self.facade.reads[:]
            widget._refresh_detail()
            self.assertEqual(self.facade.reads[0], (0, None))  # the periodic whole read
            self.assertEqual(len(self.facade.reads), 1)  # the whole series is one page here; a pinned tail would be two reads
            widget._submit = lambda operation, completed: completed(None, RuntimeError('lost'))
            widget._refresh_detail()
            self.assertIsNone(widget._detail_cache)


class PinnedTailOnLiveEngineTests(unittest.TestCase):
    """OPT-1 P11: the legacy live path (LiveMarketService) has no snapshots; the pinned tail only needs the market not to move between its two reads."""

    # The fixture of the detail-series tests above (a real LiveMarketService over the simulated tick feed), borrowed method by method.
    KEY = DetailSeriesEquivalenceTests.KEY
    setUp = DetailSeriesEquivalenceTests.setUp
    backfill = DetailSeriesEquivalenceTests.backfill
    step = DetailSeriesEquivalenceTests.step
    lose_recent = DetailSeriesEquivalenceTests.lose_recent
    assertSameSeries = DetailSeriesEquivalenceTests.assertSameSeries

    def test_pinned_reads_equal_whole_reads_when_the_market_holds_still_between_the_two_reads(self):
        cache = {}
        for number in range(40):
            period = '1m' if number < 30 else '5m'
            self.step()
            if number % 13 == 4:
                self.depth += 45
                self.backfill()
            if number % 7 == 2:
                self.lose_recent(2)
            result = read_series(self.facade, self.KEY, period, cache.get(period), pinned_tail=True)
            with self.subTest(round=number):
                self.assertSameSeries(result, period)
            cache[period] = result[:2]

    def test_a_tick_between_the_two_reads_falls_back_to_the_whole_series(self):
        from quantlab.trading.application.contracts import MarketSeriesQuery

        cached = read_series(self.facade, self.KEY, '1m', None, pinned_tail=True)[:2]
        test, facade = self, self.facade

        class Racing:
            def __init__(self):
                self.reads = []

            def market_series(self, query):
                page = facade.market_series(query)
                self.reads.append((query.offset, query.limit))
                if query.limit == 1:
                    test.step()  # the market moves between the first-page read and the tail read
                return page

        racing = Racing()
        result = read_series(racing, self.KEY, '1m', cached, pinned_tail=True)
        self.assertTrue(result[2])
        # The first-page read, then the whole read; the refused tail read is not recorded (it raised).
        self.assertEqual(racing.reads, [(0, 1), (0, MarketSeriesQuery(self.KEY).limit)])
        self.assertSameSeries(result, '1m')


class SectorDetailOnTerminalEngineTests(unittest.TestCase):
    """The detail chart refreshed against the market terminal's engine, which serves a tail only from a named snapshot.

    That engine answers every chart read once the terminal has selected anything, so the detail refresh must work with it.
    """

    def setUp(self):
        self.temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.feed = simulator.TerminalFeed(self.temp.name)
        self.addCleanup(self.feed.close)
        self.key = simulator.STOCK.instrument_id

    def make_widget(self):
        from PySide6.QtWidgets import QApplication

        from desktop_app.components.charts import CandlestickChart
        from desktop_app.features.trading import sector_board

        QApplication.instance() or QApplication([])
        facade = SimpleNamespace(market_series=self.feed.facade.market_series, order_book=lambda key: None, sector_board=lambda query: None)
        widget = release(self, sector_board.SectorBoardWidget(facade, CandlestickChart()))
        self.errors = []

        def submit(operation, completed):
            def done(value, error):
                if error is not None:
                    self.errors.append(error)
                completed(value, error)

            simulator.run_inline(operation, done)

        widget._submit = submit
        widget.order_book.render_view = lambda *args: None
        widget.stock_id = self.key
        return widget

    def shows_whole_read(self, widget):
        return repr(widget.chart.bars) == repr(series_bars(self.feed.whole(widget.stock_id, widget.period)))

    def test_a_conflict_is_read_again_from_the_start_once_and_then_shown(self):
        """A switch between two pages leaves the engine they came from; the other one knows nothing of that read."""
        widget = self.make_widget()
        real, label = widget.facade.market_series, widget._label_chart
        for failures in (1, 2):
            answers, queries = [DomainError('state_conflict')] * failures, []

            def series(query):
                queries.append(query)
                if answers:
                    raise answers.pop()
                return real(query)

            widget.facade.market_series, failed = series, []
            widget._label_chart = lambda: (failed.append(widget._detail_failed), label())
            widget._refresh_detail()
            self.assertEqual(failed, [failures == 2])
            self.assertIsNone(widget._detail_loading)
            if failures == 1:
                self.assertEqual((queries[1].offset, queries[1].market_revision), (0, None))
                self.assertTrue(self.shows_whole_read(widget))

    def test_a_busy_engine_is_named_and_what_was_asked_is_not_called_unknown(self):
        from desktop_app.strings.catalog import ui_text

        widget = self.make_widget()

        def busy(*_):
            raise DomainError('engine_busy')

        widget.facade.sector_board = widget.facade.select_market_instrument = busy
        widget.refresh()
        self.assertEqual((widget.status.text(), widget.members_hint.text()), (ui_text('engine.busy'), ui_text('engine.busy')))
        widget.select_stock('TWSE:2317')
        self.assertEqual(widget.detail_title.text(), ui_text('engine.busy'))

    def play(self, rounds=60):
        from unittest.mock import patch

        from desktop_app.features.trading import sector_board

        widget = self.make_widget()
        clock, mismatches, tails = [1000.0], [], 0
        with patch.object(sector_board, 'monotonic', lambda: clock[0]):
            widget._refresh_detail()
            for number in range(rounds):
                clock[0] += 1.0
                self.feed.tick()
                if number % 17 == 5:
                    self.feed.backfill_older()  # older history arrives: every index shifts
                if number == 30:
                    widget.period = '5m'
                del self.feed.facade.queries[:]
                widget._refresh_detail()
                if not self.shows_whole_read(widget):
                    mismatches.append(number)
                tails += not simulator.whole_round(self.feed.facade.queries, self.key)
        return mismatches, tails

    def test_every_refresh_shows_the_whole_series_without_a_read_error(self):
        mismatches, tails = self.play()
        self.assertEqual(self.errors, [])
        self.assertEqual(mismatches, [])
        self.assertGreater(tails, 40)  # the other rounds only re-read the tail


if __name__ == '__main__':
    unittest.main()
