"""UX-2 section 3: what trades, in its own session, with its own quote, decides whether trading is possible."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest

from desktop_app.features.trading import market_judgement as judgement
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AutomaticView, MarketView, OrderView
from quantlab.trading.application.preflight import PreflightView
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, QuantityUnit, Side
from quantlab.trading.domain.watch import FUTURE_NAMES
from tests.test_ux2_conclusion import ACCOUNT, AT, answer, checks, health, impacts, position, preflight, state, strategy

TAIPEI = judgement._TAIPEI
STOCK, NEAR, NEXT, ROW = 'TWSE:2330', 'TMF:202701', 'TMF:202702', 'TAIFEX:TMFR1'
EXPIRY = {'TMF:202612': '2026-12-16', NEAR: '2027-01-20', NEXT: '2027-02-17'}
STALE, UNPROVEN, STOPPED = (ui_text('ux2.item.' + key) for key in ('quote_stale', 'market_unproven', 'market'))

# (Taipei time, engine trading day, the stock is in session, the contract is in session)
MOMENTS = {
    '08:40': ('2026-12-23 08:40', '2026-12-22', False, False),
    '08:50': ('2026-12-23 08:50', '2026-12-23', False, True),
    '09:10': ('2026-12-23 09:10', '2026-12-23', True, True),
    '13:27': ('2026-12-23 13:27', '2026-12-23', True, True),
    '13:35': ('2026-12-23 13:35', '2026-12-23', False, True),
    '13:50': ('2026-12-23 13:50', '2026-12-23', False, False),
    '20:00': ('2026-12-23 20:00', '2026-12-23', False, False),
    'weekend': ('2026-12-26 10:00', '2026-12-24', False, False),
    'holiday': ('2026-12-25 10:00', '2026-12-24', False, False),
    'settlement 13:35': ('2027-01-20 13:35', '2027-01-20', False, False),
}
PORTFOLIOS = {
    'stock': {'strategies': (strategy(),)},
    'contract': {'strategies': (strategy(NEAR),)},
    'both': {'strategies': (strategy(), strategy(NEAR))},
    'nothing': {},
    'held without a strategy': {'positions': (position(), position(lot_id='lot-2', instrument_id=NEAR, unit=QuantityUnit.CONTRACT, quantity=1))},
}


def moment(text):
    return datetime.fromisoformat(text).replace(tzinfo=TAIPEI)


def quote(instrument, availability='FRESH'):
    stock = instrument.startswith('TWSE')
    return MarketView(
        instrument,
        Market.STOCK if stock else Market.INDEX_FUTURE,
        QuantityUnit.SHARE if stock else QuantityUnit.CONTRACT,
        None,
        '',
        availability,
        'SHIOAJI',
        delivery_month='' if stock else instrument[-6:],
        expiry_day=EXPIRY.get(instrument, ''),
    )


def order(status, instrument=STOCK):
    return OrderView('o1', instrument, Side.BUY, 1000, 0, QuantityUnit.SHARE, status, False)


def ask(when, trading_day=None, *, checklist=..., previewing=False, waiting=None, **changes):
    now = moment(when)
    day = trading_day or now.date().isoformat()
    changes.setdefault('quote_status', 'STALE')  # one cold product of the catalogue is enough for the engine to say so
    changes.setdefault('markets', (quote(STOCK), quote(NEAR), quote(NEXT)))
    if waiting is not None:
        changes['automatic'] = AutomaticView('WAITING_SESSION', ('daily_waiting_session',), next_session_at=waiting)
    today = PreflightView(ACCOUNT, date.fromisoformat(day), AT, checks(), False)
    return answer(state(trading_day=day, **changes), checklist=today if checklist is ... else checklist, now=now, previewing=previewing)


class TableTests(unittest.TestCase):
    def test_every_session_portfolio_and_freshness(self):
        """A row out of its session reads CLOSED or, when no tick ever came, UNKNOWN; the near-month row also runs at night."""
        seen = 0
        for clock, (when, day, stock_open, contract_open) in MOMENTS.items():
            for portfolio, holdings in PORTFOLIOS.items():
                for freshness in ('LIVE', 'DELAYED', 'STOPPED', 'UNKNOWN'):
                    stock_row = freshness if stock_open or freshness == 'UNKNOWN' or clock == 'holiday' and freshness == 'STOPPED' else 'CLOSED'
                    # The engine's hours of the near-month row know neither holidays nor the last day of a contract.
                    wide = contract_open or clock in ('20:00', 'settlement 13:35') or clock == 'holiday' and freshness == 'STOPPED'
                    contract_row = freshness if wide or freshness == 'UNKNOWN' else 'CLOSED'
                    current = (stock_open, contract_open) if portfolio in ('both', 'held without a strategy') else None
                    current = current or {'stock': (stock_open,), 'contract': (contract_open,)}.get(portfolio, (stock_open, contract_open))
                    if clock == 'settlement 13:35' and portfolio == 'nothing':
                        current = (True,)  # without a contract nobody can say that the near-month row has ended
                    expected = 'closed' if not any(current) else 'ready' if freshness == 'LIVE' else 'pending'
                    with self.subTest(clock=clock, portfolio=portfolio, freshness=freshness):
                        seen += 1
                        fresh = 'FRESH' if freshness == 'LIVE' else 'STALE'
                        result = ask(
                            when,
                            day,
                            market_health=health((STOCK, stock_row), (ROW, contract_row)),
                            markets=(quote(STOCK, fresh if stock_open else 'STALE'), quote(NEAR, fresh if contract_open else 'STALE'), quote(NEXT, 'NO_DATA')),
                            **holdings,
                        )
                        self.assertEqual(result.kind, expected, result)
                        self.assertEqual(STOPPED in impacts(result), expected == 'pending' and freshness == 'STOPPED')
        self.assertEqual(seen, 200)


class NothingTradesTests(unittest.TestCase):
    def test_without_any_quote_the_day_is_not_ready(self):
        live = health((STOCK, 'LIVE'), (ROW, 'LIVE'))
        for status, expected in (('FRESH', 'ready'), ('STALE', 'ready'), ('NO_DATA', 'pending'), ('SOMETHING', 'pending')):
            with self.subTest(status=status):
                result = ask('2026-12-23 09:10', market_health=live, quote_status=status)
                self.assertEqual(result.kind, expected, result)
                self.assertEqual(UNPROVEN in impacts(result), expected == 'pending')

    def test_a_feed_that_stopped_before_nine_is_an_outage_and_no_holiday(self):
        rows = health((STOCK, 'CLOSED'), (ROW, 'STOPPED'))
        result = ask('2026-12-23 08:50', '2026-12-22', market_health=rows)
        self.assertEqual(result.kind, 'pending', result)
        self.assertIn(STOPPED, impacts(result))

    def test_a_row_that_runs_outside_its_day_session_proves_nothing(self):
        result = ask('2026-12-23 20:00', market_health=health((STOCK, 'DELAYED'), (ROW, 'LIVE')))
        self.assertEqual(result.kind, 'pending', result)

    def test_the_wait_for_a_named_session_closes_a_market_that_never_ticked(self):
        later = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        rows = health((STOCK, 'UNKNOWN'), (ROW, 'UNKNOWN'))
        self.assertEqual(ask('2026-12-23 09:10', market_health=rows, waiting=later).kind, 'closed')
        self.assertEqual(ask('2026-12-23 09:10', market_health=rows).kind, 'pending')


class SessionTests(unittest.TestCase):
    def test_the_contract_session_hides_neither_a_stale_quote_nor_a_failed_check(self):
        for when in ('2026-12-23 08:50', '2026-12-23 13:35'):
            for name, holdings in {key: PORTFOLIOS[key] for key in ('contract', 'both')}.items():
                for rows in (((STOCK, 'CLOSED'), (ROW, 'STOPPED')), ((STOCK, 'CLOSED'),)):
                    with self.subTest(when=when, portfolio=name, rows=rows):
                        failed = preflight(market='preflight_market')
                        result = ask(when, checklist=failed, market_health=health(*rows), markets=(quote(STOCK, 'STALE'), quote(NEAR, 'STALE')), **holdings)
                        self.assertEqual(result.kind, 'pending')
                        self.assertIn(STALE, impacts(result))
                        self.assertIn(ui_text('ux2.item.preflight_failed').format(ui_text('u4.check_market')), impacts(result))

    def test_a_contract_without_the_near_month_row_is_judged_by_its_own_quote(self):
        holdings = PORTFOLIOS['contract']
        for when, rows, availability, expected in (
            ('2026-12-23 08:50', ((STOCK, 'CLOSED'),), 'FRESH', 'ready'),
            ('2026-12-23 08:50', ((STOCK, 'UNKNOWN'),), 'FRESH', 'ready'),  # no tick yet, and none is due
            ('2026-12-23 08:50', ((STOCK, 'CLOSED'),), 'STALE', 'pending'),
            ('2026-12-23 09:10', ((STOCK, 'LIVE'),), 'FRESH', 'ready'),
            ('2026-12-23 09:10', ((STOCK, 'STOPPED'),), 'FRESH', 'pending'),  # nothing at all runs
            ('2026-12-23 09:10', (), 'FRESH', 'pending'),
            ('2026-12-23 13:50', ((STOCK, 'CLOSED'),), 'STALE', 'closed'),
        ):
            with self.subTest(when=when, rows=rows, availability=availability):
                result = ask(when, market_health=health(*rows), markets=(quote(NEAR, availability),), **holdings)
                self.assertEqual(result.kind, expected, result)

    def test_a_feed_that_stopped_everywhere_is_named_for_a_contract_without_a_row(self):
        result = ask('2026-12-23 09:10', market_health=health((STOCK, 'STOPPED')), markets=(quote(NEAR),), **PORTFOLIOS['contract'])
        self.assertIn(STOPPED, impacts(result))

    def test_a_session_named_by_the_engine_does_not_close_a_contract_that_is_open(self):
        later = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)
        result = ask('2026-12-23 08:50', waiting=later, market_health=health((STOCK, 'CLOSED')), **PORTFOLIOS['both'])
        self.assertEqual((result.kind, impacts(result)), ('pending', [ui_text('ux2.item.waiting')]))

    def test_a_closed_stock_keeps_its_old_quote_while_the_contract_trades(self):
        rows = health((STOCK, 'CLOSED'), (ROW, 'LIVE'))
        result = ask('2026-12-23 13:35', market_health=rows, markets=(quote(STOCK, 'STALE'), quote(NEAR)), **PORTFOLIOS['both'])
        self.assertEqual(result.kind, 'ready', result)
        result = ask('2026-12-23 13:35', market_health=rows, markets=(quote(STOCK), quote(NEAR, 'STALE')), **PORTFOLIOS['both'])
        self.assertEqual(impacts(result), [STALE])

    def test_a_restart_in_the_evening_reads_closed_and_still_lists_what_is_open(self):
        evening = {'market_health': health((STOCK, 'UNKNOWN'), (ROW, 'UNKNOWN')), 'markets': (quote(STOCK, 'NO_DATA'), quote(NEAR, 'NO_DATA'))}
        self.assertEqual(ask('2026-12-23 20:00', **evening, **PORTFOLIOS['both']).kind, 'closed')
        self.assertEqual(ask('2026-12-23 20:00', market_connection='DISCONNECTED', **evening, **PORTFOLIOS['both']).kind, 'pending')
        self.assertEqual(ask('2026-12-23 20:00', reconciliation_verified=False, **evening, positions=(position(),)).kind, 'emergency')

    def test_only_the_expiring_contract_ends_early_on_the_settlement_day(self):
        rows = health((STOCK, 'CLOSED'), (ROW, 'LIVE'))
        for instrument, when, expected in (
            (NEAR, '2027-01-20 13:29', 'ready'),
            (NEAR, '2027-01-20 13:35', 'closed'),
            (NEXT, '2027-01-20 13:35', 'ready'),
            (NEAR, '2027-01-19 13:35', 'ready'),
        ):
            with self.subTest(instrument=instrument, when=when):
                self.assertEqual(ask(when, market_health=rows, strategies=(strategy(instrument),)).kind, expected)


class NearMonthTests(unittest.TestCase):
    def test_only_the_near_month_follows_the_continuous_row(self):
        cold = (quote(NEAR), quote(NEXT))
        for product in ('TMF', 'MXF', 'TXF'):
            for prefix in ('', 'TAIFEX:'):
                near, later = f'{prefix}{product}:202701', f'{prefix}{product}:202702'
                listed = (replace(quote(NEXT), instrument_id=later), replace(quote(NEAR), instrument_id=near))
                rows = health((STOCK, 'LIVE'), (f'TAIFEX:{product}R1', 'DELAYED'))
                with self.subTest(near=near):
                    result = ask('2026-12-23 10:00', market_health=rows, markets=listed, strategies=(strategy(near),))
                    self.assertEqual(impacts(result), [UNPROVEN])
                    result = ask('2026-12-23 10:00', market_health=rows, markets=listed, strategies=(strategy(later),))
                    self.assertEqual(result.kind, 'ready', 'its own fresh quote, and the feed runs')
        result = ask(
            '2026-12-23 10:00', market_health=health((STOCK, 'STOPPED'), (ROW, 'LIVE')), markets=(cold[0], quote(NEXT, 'STALE')), strategies=(strategy(NEXT),)
        )
        self.assertEqual(impacts(result), [STALE], 'the live near-month row does not prove the next month')
        other = health((STOCK, 'LIVE'), ('TAIFEX:MXFR1', 'STOPPED'))
        self.assertEqual(ask('2026-12-23 10:00', market_health=other, strategies=(strategy(NEAR),)).kind, 'ready', 'another product')

    def test_an_expired_contract_is_no_longer_the_near_month(self):
        listed = (quote('TMF:202612', 'STALE'), quote(NEAR), quote(NEXT))
        value = state(markets=listed)
        self.assertEqual(judgement.front_contract(value, 'TMF', '2026-12-16'), 'TMF:202612')
        self.assertEqual(judgement.front_contract(value, 'TMF', '2026-12-17'), NEAR)
        self.assertEqual(judgement.front_contract(value, 'MXF', '2026-12-17'), '')

    def test_the_own_row_of_a_contract_wins_in_either_spelling(self):
        rows = health(('TAIFEX:' + NEAR, 'DELAYED'), (ROW, 'LIVE'))
        self.assertEqual(impacts(ask('2026-12-23 10:00', market_health=rows, strategies=(strategy(NEAR),))), [UNPROVEN])

    def test_a_near_month_strategy_the_engine_cannot_resolve_today_is_judged_by_the_expiring_contract(self):
        rule = SimpleNamespace(instrument_rule='TMF_NEAR')
        row = replace(strategy('TMF:202612'), market=Market.INDEX_FUTURE, parameters=rule)
        self.assertEqual(judgement.trading_instruments(state(strategies=(row,), markets=(quote(NEXT), quote(NEAR))), '2027-01-20'), {NEAR})


class TradingInstrumentTests(unittest.TestCase):
    def test_only_enabled_strategies_positions_and_open_orders_trade(self):
        cold = health(('INDEX:IX0001', 'LIVE'), (STOCK, 'STOPPED'))
        for stage in ('DRAFT', 'RULE_VALID', 'RESEARCHED', 'DISABLED', 'RETIRED', 'DELETED'):
            with self.subTest(stage=stage):
                self.assertEqual(ask('2026-12-23 10:00', market_health=cold, strategies=(strategy(stage=stage),)).kind, 'ready')
        for name, changes in {
            'enabled': {'strategies': (strategy(),)},
            'held': {'positions': (position(),)},
            'held by a stopped strategy': {'positions': (position(),), 'strategies': (strategy(stage='DISABLED'),)},
            'open order': {'orders': (order('ACCEPTED'),)},
        }.items():
            with self.subTest(case=name):
                self.assertEqual(impacts(ask('2026-12-23 10:00', market_health=cold, **changes)), [STOPPED, UNPROVEN])
        for changes in ({'orders': (order('FILLED'),)}, {'positions': (position(quantity=0),)}):
            self.assertEqual(ask('2026-12-23 10:00', market_health=cold, **changes).kind, 'ready')

    def test_a_quiet_stock_that_does_not_trade_never_changes_the_answer(self):
        for trading, live in (((strategy(),), STOCK), ((), 'INDEX:IX0001')):
            for quiet in ('LIVE', 'DELAYED', 'STOPPED', 'UNKNOWN', 'CLOSED'):
                with self.subTest(trading=bool(trading), quiet=quiet):
                    result = ask('2026-12-23 10:00', strategies=trading, market_health=health((live, 'LIVE'), ('TWSE:9999', quiet)))
                    self.assertEqual(result.kind, 'ready', result)

    def test_nothing_trades_and_the_whole_feed_stopped_is_never_ready(self):
        for rows in ((('INDEX:IX0001', 'STOPPED'), (STOCK, 'STOPPED')), (('INDEX:IX0001', 'STOPPED'), (STOCK, 'UNKNOWN'))):
            self.assertEqual(impacts(ask('2026-12-23 10:00', market_health=health(*rows))), [STOPPED, UNPROVEN])
        self.assertEqual(ask('2026-12-23 10:00', market_connection='DISCONNECTED', market_health=health((STOCK, 'LIVE'))).kind, 'pending')

    def test_the_local_engine_ignores_the_clock(self):
        local = {'environment': Environment.LOCAL, 'market_health': health(), 'strategies': (strategy(),)}
        self.assertEqual(ask('2026-12-26 22:00', **local).kind, 'ready')
        self.assertEqual(impacts(ask('2026-12-26 22:00', markets=(quote(STOCK, 'STALE'),), **local)), [STALE])
        self.assertEqual(impacts(ask('2026-12-26 22:00', **{**local, 'strategies': ()})), [STALE], 'the summary of everything it quotes')


class EngineParityTests(unittest.TestCase):
    """The presentation layer may not import these engine rules, so they are compared here."""

    def spec(self, instrument, market, **changes):
        unit = QuantityUnit.SHARE if market is Market.STOCK else QuantityUnit.CONTRACT
        return InstrumentSpec(instrument, market, 'TWD', unit, 1, Decimal('1'), Decimal('1'), 'X', 'v1', 'fixture', AT, **changes)

    def test_the_hours_are_those_the_engine_trades_in(self):
        days = [date(2027, 1, day) for day in (19, 20, 21)]
        base = TradingCalendar(
            'c',
            'v',
            's',
            tuple(TradingSession(d, datetime(d.year, d.month, d.day, 9, tzinfo=TAIPEI), datetime(d.year, d.month, d.day, 13, tzinfo=TAIPEI)) for d in days),
        )
        contract = self.spec(NEAR, Market.INDEX_FUTURE, expiry=date(2027, 1, 20), exchange='TAIFEX', delivery_month='202701')
        for spec in (self.spec(STOCK, Market.STOCK), contract):
            sessions = calendar_for_instrument(base, spec).sessions
            expiry = spec.expiry.isoformat() if spec.expiry else ''
            now, end = datetime(2027, 1, 19, tzinfo=TAIPEI), datetime(2027, 1, 22, tzinfo=TAIPEI)
            while now < end:
                expected = any(row.opens_at <= now <= row.closes_at for row in sessions)
                self.assertEqual(judgement.within_hours(spec.instrument_id, now, expiry), expected, (spec.instrument_id, now))
                now += timedelta(minutes=1)

    def test_open_orders_and_near_month_codes_are_those_of_the_engine(self):
        self.assertEqual(judgement.OPEN_ORDERS, {status.value for status in ACTIVE})
        for code in FUTURE_NAMES:
            self.assertEqual(judgement.contract_of(f'{code[:-2]}:202701'), (code[:-2], '202701'))
            self.assertIsNone(judgement.contract_of('TAIFEX:' + code))
        self.assertIsNone(judgement.contract_of('TAIFEX:2330F:202701'))
        self.assertIsNone(judgement.within_hours('TAIFEX:2330F:202701', AT))


if __name__ == '__main__':
    unittest.main()
