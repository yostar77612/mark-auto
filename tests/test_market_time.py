"""Market-data times are the Taipei wall clock. Read as UTC they were 8 hours in the future and every quote was refused."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from quantlab.trading.adapters.shioaji.mapping import history_from_sdk
from quantlab.trading.adapters.shioaji.market_data import history
from quantlab.trading.adapters.shioaji.market_session import WatchSessionResolver
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding, market_time, sdk_time
from quantlab.trading.adapters.shioaji.snapshot_poller import normalise_snapshot
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.live_market import CalendarResolver
from tests.market_time_fixtures import TAIPEI, true_epoch_ns, wall_clock, wall_ns
from tests.shioaji_tick_fakes import tick_gateway
from tests.test_trading_adapters import instrument

DOCUMENTED_TS = 1779114600000000000  # 2330 after its close, the same integer in the snapshot and in the historical ticks
DOCUMENTED_AT = datetime(2026, 5, 18, 14, 30, tzinfo=TAIPEI)
LOG = 'quantlab.trading.adapters.shioaji.market_data'


def at(day, hour, minute=0, second=0, month=11):
    return datetime(2026, month, day, hour, minute, second, tzinfo=TAIPEI)


def fresh(quote, now):
    """The 30 seconds of the risk check, on both times."""
    return quote is not None and all(0 <= (now - stamp).total_seconds() <= 30 for stamp in (quote.source_at, quote.received_at))


def raw_quote(ts, **changes):
    return SimpleNamespace(**{'ts': ts, 'buy_price': 99, 'sell_price': 101, 'close': 100, **changes})


# Thursday and Friday of one week and the Monday after it. A night belongs to the next trading day.
SESSIONS = (
    TradingSession(date(2026, 11, 19), at(19, 8, 45), at(19, 13, 45)),
    TradingSession(date(2026, 11, 20), at(19, 15), at(20, 5), 'NIGHT'),
    TradingSession(date(2026, 11, 20), at(20, 8, 45), at(20, 13, 45)),
    TradingSession(date(2026, 11, 23), at(20, 15), at(21, 5), 'NIGHT'),
    TradingSession(date(2026, 11, 23), at(23, 8, 45), at(23, 13, 45)),
)


def verified_sessions(sessions):
    engine = SimpleNamespace(
        calendar=TradingCalendar('test', 'v1', 'TEST', sessions),
        catalog=SimpleNamespace(resolve=lambda key: SimpleNamespace(market='INDEX_FUTURE')),
        state=SimpleNamespace(manual_books=(), strategies=()),
    )
    return CalendarResolver(engine)


class MarketTimeTests(unittest.TestCase):
    def test_the_documented_integer_is_the_documented_taipei_time(self):
        self.assertEqual(market_time(DOCUMENTED_TS), DOCUMENTED_AT)
        self.assertEqual(market_time(float(DOCUMENTED_TS)), DOCUMENTED_AT)
        self.assertEqual(wall_ns(DOCUMENTED_AT), DOCUMENTED_TS)

    def test_a_callback_datetime_is_the_same_wall_clock_and_an_aware_one_is_kept(self):
        self.assertEqual(market_time(datetime(2026, 5, 18, 14, 30)), DOCUMENTED_AT)
        self.assertEqual(market_time(DOCUMENTED_AT), DOCUMENTED_AT)
        self.assertEqual(market_time(DOCUMENTED_AT).utcoffset(), timedelta(0))

    def test_what_is_not_a_time_is_refused(self):
        for value in (None, True, '2026-05-18', float('nan'), float('inf'), 10**40):
            with self.subTest(value=value), self.assertRaises(DomainError):
                market_time(value)

    def test_a_number_without_a_known_encoding_is_not_read_as_an_exact_time(self):
        for value in (DOCUMENTED_TS, 1779249680.0, datetime(2026, 5, 18, 14, 30)):
            with self.subTest(value=value), self.assertRaises(DomainError):
                sdk_time(value)

    def test_the_market_wide_row_has_the_documented_time(self):
        raw = SimpleNamespace(code='2330', close=100, change_rate=1, change_type='Up', volume_ratio=1, ts=DOCUMENTED_TS, total_amount=1, total_volume=1)
        self.assertEqual(normalise_snapshot(raw).at, DOCUMENTED_AT)

    def test_the_minute_history_of_the_engine_has_the_documented_time(self):
        columns = {name: [100] for name in ('Open', 'High', 'Low', 'Close', 'Volume')}
        # The first bar of 2330 in the documentation, printed as 2026-05-18 09:01:00.
        (bar,) = history_from_sdk(SimpleNamespace(ts=[1779094860000000000], **columns), InstrumentBinding(instrument(), '0050'))
        self.assertEqual((bar.start, bar.available_at), (at(18, 9, 0, month=5), at(18, 9, 1, month=5)))

    def test_the_engine_asks_for_history_by_taipei_dates(self):
        gateway, sdk, _, _ = tick_gateway()
        asked = []
        columns = {name: [100] for name in ('Open', 'High', 'Low', 'Close', 'Volume')}
        moment = at(20, 0, 31)

        def kbars(*, contract, start, end, timeout):
            asked.append((start, end))
            return SimpleNamespace(ts=[wall_ns(moment)], **columns)

        sdk.kbars = kbars
        batch = history(gateway, 'WATCH:0', at(20, 0, 10).astimezone(timezone.utc), at(20, 1).astimezone(timezone.utc))
        self.assertEqual(asked, [('2026-11-20', '2026-11-20')])  # still the 19th in UTC
        self.assertEqual([bar.available_at for bar in batch.bars], [moment])


class EngineQuoteTests(unittest.TestCase):
    def setUp(self):
        self.gateway, self.sdk, self.clock, _ = tick_gateway()
        self.gateway.session_resolver = verified_sessions(SESSIONS)

    def latest(self, ts, now):
        self.clock.value = now.astimezone(timezone.utc)
        self.sdk.snapshots = lambda contracts, **_: [raw_quote(ts)]
        return self.gateway.latest('WATCH:0')

    def test_a_trade_of_this_second_is_a_fresh_quote_of_its_session(self):
        for moment, expected in (
            (at(19, 8, 45), (date(2026, 11, 19), 'DAY')),
            (at(19, 13, 45), (date(2026, 11, 19), 'DAY')),
            (at(19, 15), (date(2026, 11, 20), 'NIGHT')),
            (at(19, 23, 59, 59), (date(2026, 11, 20), 'NIGHT')),
            (at(20, 0), (date(2026, 11, 20), 'NIGHT')),
            (at(20, 5), (date(2026, 11, 20), 'NIGHT')),
            (at(20, 10), (date(2026, 11, 20), 'DAY')),
            (at(20, 20), (date(2026, 11, 23), 'NIGHT')),
            (at(21, 4, 59), (date(2026, 11, 23), 'NIGHT')),
        ):
            with self.subTest(moment=moment):
                now = moment + timedelta(milliseconds=300)
                quote = self.latest(wall_ns(moment), now)
                self.assertEqual((quote.source_at, quote.trade_date, quote.session), (moment, *expected))
                self.assertTrue(fresh(quote, now))
                watched = WatchSessionResolver().session_at('TAIFEX:TMFR1', market_time(wall_ns(moment)))
                self.assertEqual(watched, expected)

    def test_a_trade_between_the_sessions_is_no_quote_at_all(self):
        for moment in (at(19, 8, 44, 59), at(19, 13, 45, 1), at(19, 14, 30), at(20, 5, 0, 1), at(21, 10), at(22, 20)):
            with self.subTest(moment=moment), self.assertRaises(DomainError) as caught:
                self.latest(wall_ns(moment), moment + timedelta(milliseconds=300))
            self.assertEqual(caught.exception.code, 'session_closed')

    def test_the_after_hours_trade_of_a_stock_is_never_a_quote_of_the_day(self):
        day = (TradingSession(date(2026, 5, 18), at(18, 9, month=5), at(18, 13, 30, month=5)),)
        self.gateway.session_resolver = verified_sessions(day)
        self.assertEqual(self.latest(wall_ns(at(18, 13, 30, month=5)), at(18, 13, 30, 1, month=5)).session, 'DAY')
        for now in (DOCUMENTED_AT, DOCUMENTED_AT + timedelta(seconds=5)):
            with self.assertRaises(DomainError) as caught:
                self.latest(DOCUMENTED_TS, now)
            self.assertEqual(caught.exception.code, 'session_closed')

    def test_no_encoding_makes_an_old_trade_look_new(self):
        """If the ts were a true epoch after all, every quote would look 8 hours old and be refused, never the reverse."""
        accepted = {wall_ns: 0, true_epoch_ns: 0}
        for encode in accepted:
            for hour in range(48):
                now = at(19, 8, 50) + timedelta(hours=hour)
                for age in (0, 1, 29, 31, 60, 3600, 7 * 3600, 8 * 3600 - 10, 8 * 3600, 8 * 3600 + 10, 16 * 3600, 24 * 3600):
                    self.gateway.waiting_quotes.clear()
                    try:
                        quote = self.latest(encode(now - timedelta(seconds=age)), now)
                    except DomainError:
                        continue
                    if fresh(quote, now):
                        self.assertLessEqual(age, 30, (encode.__name__, now, age))
                        accepted[encode] += 1
        self.assertGreater(accepted[wall_ns], 0)
        self.assertEqual(accepted[true_epoch_ns], 0)

    def test_a_time_that_is_hours_off_says_so_once_with_its_direction(self):
        now = at(19, 10)
        with self.assertLogs(LOG, 'WARNING') as logs:
            for _ in range(3):
                with self.assertRaises(DomainError):
                    self.latest(wall_ns(now + timedelta(hours=8)), now)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('quote_time_ahead', logs.output[0])
        self.assertIn('8.00 h', logs.output[0])
        self.assertIn('WATCH:0', logs.output[0])
        with self.assertLogs(LOG, 'WARNING') as logs:
            for _ in range(3):
                with self.assertRaises(DomainError):  # 02:00 of a day whose night session is not in this calendar
                    self.latest(true_epoch_ns(now), now)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('quote_time_behind', logs.output[0])
        with self.assertLogs(LOG, 'WARNING') as logs:
            self.assertTrue(fresh(self.latest(wall_ns(now), now), now))
            self.latest(wall_ns(now), now)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('quote_time_current', logs.output[0])

    def test_a_time_in_the_future_is_refused_by_that_reason_in_every_session(self):
        for now in (at(19, 10), at(19, 13, 30), at(19, 22), at(20, 0, 30)):  # 8 hours later: night, night, closed, closed
            for ahead in (timedelta(seconds=2, milliseconds=1), timedelta(hours=8)):
                with self.subTest(now=now, ahead=ahead), self.assertRaises(DomainError) as caught:
                    self.latest(wall_ns(now + ahead), now)
                self.assertEqual((caught.exception.code, caught.exception.detail), ('validation_failed', 'quote time is ahead of this computer'))
        self.assertIsNone(self.latest(wall_ns(at(19, 10, 0, 2)), at(19, 10)))  # up to 2 seconds it waits, as before

    def test_a_current_time_says_nothing(self):
        with self.assertNoLogs(LOG, 'WARNING'):
            self.latest(wall_ns(at(19, 10)), at(19, 10, 0, 1))
            self.latest(wall_ns(at(19, 10)), at(19, 11))  # an hour without a trade is stale, not a wrong clock


class QuoteRoundTests(unittest.TestCase):
    KEYS = ('WATCH:0', 'WATCH:1', 'WATCH:2')
    NOW = at(19, 10)

    def setUp(self):
        self.gateway, self.sdk, self.clock, _ = tick_gateway()
        self.gateway.session_resolver = verified_sessions(SESSIONS)
        self.clock.value = self.NOW.astimezone(timezone.utc)
        self.asked = []

    def row(self, code, moment=None, **changes):
        return raw_quote(wall_ns(moment or self.NOW), code=code, close=100 + int(code), buy_price=99 + int(code), sell_price=101 + int(code), **changes)

    def round(self, *rows, keys=KEYS):
        def snapshots(contracts, **_):
            self.asked.append([item.code for item in contracts])
            return list(rows)

        self.sdk.snapshots = snapshots
        return self.gateway.latest_many(keys)

    def told(self, answers):
        return {key: value.detail if isinstance(value, DomainError) else value and value.last for key, value in answers.items()}

    def test_one_query_and_every_row_goes_to_the_contract_it_names(self):
        answers = self.round(self.row('2'), self.row('0'), self.row('1'))
        self.assertEqual(self.asked, [['0', '1', '2']])
        self.assertEqual(self.told(answers), {'WATCH:0': 100, 'WATCH:1': 101, 'WATCH:2': 102})
        for key, quote in answers.items():
            self.sdk.snapshots = lambda contracts, **_: [self.row(contracts[0].code)]
            self.assertEqual(self.gateway.latest(key), quote)  # the same checks and the same quote as one at a time

    def test_a_missing_repeated_foreign_or_nameless_row_refuses_only_its_own_instrument(self):
        good = {'WATCH:0': 100, 'WATCH:2': 102}
        nameless = raw_quote(wall_ns(self.NOW))
        for extra, detail in (
            ((), 'quote missing'),
            ((self.row('1'), self.row('1')), 'quote count'),
            ((self.row('7'),), 'quote missing'),
            ((nameless,), 'quote missing'),
            ((raw_quote(wall_ns(self.NOW), code=None),), 'quote missing'),
        ):
            with self.subTest(detail=detail, extra=len(extra)):
                self.assertEqual(self.told(self.round(self.row('0'), *extra, self.row('2'))), {**good, 'WATCH:1': detail})
        self.assertEqual(self.told(self.round(self.row('0'), self.row('7'), self.row('1'), self.row('2'))), {**good, 'WATCH:1': 101})

    def test_every_check_of_one_row_leaves_the_others_alone(self):
        soon = self.NOW + timedelta(milliseconds=300)
        answers = self.round(self.row('0', self.NOW + timedelta(seconds=3)), self.row('1', soon), self.row('2'))
        self.assertEqual(self.told(answers), {'WATCH:0': 'quote time is ahead of this computer', 'WATCH:1': None, 'WATCH:2': 102})
        self.clock.value += timedelta(milliseconds=500)
        closed = self.row('0', at(19, 14))
        self.gateway.waiting_quotes['WATCH:0'] = answers['WATCH:2']
        answers = self.round(closed, self.row('1', self.NOW + timedelta(milliseconds=800)), self.row('2'))
        self.assertEqual(answers['WATCH:0'].code, 'validation_failed')
        self.assertEqual((answers['WATCH:1'].source_at, answers['WATCH:1'].received_at), (soon, self.clock.now()))
        self.assertNotIn('WATCH:0', self.gateway.waiting_quotes)
        self.assertEqual(self.round(self.row('0', at(19, 8)), self.row('1'), self.row('2'))['WATCH:0'].code, 'session_closed')

    def test_an_unknown_contract_is_refused_and_the_others_are_still_asked_for(self):
        get = self.sdk.contracts.get

        def missing(code):
            if code == '1':
                raise KeyError('vendor text')
            return get(code)

        self.sdk.contracts.get = missing
        answers = self.round(self.row('0'), self.row('2'))
        self.assertEqual(self.asked, [['0', '2']])
        self.assertEqual(self.told(answers), {'WATCH:0': 100, 'WATCH:1': 'broker contract query failed', 'WATCH:2': 102})

    def test_a_failed_query_refuses_all_and_an_empty_answer_is_no_quote(self):
        self.assertEqual(self.told(self.round()), dict.fromkeys(self.KEYS))

        def broken(contracts, **_):
            raise TimeoutError('vendor text')

        self.sdk.snapshots = broken
        answers = self.gateway.latest_many(self.KEYS)
        self.assertEqual({(value.code, value.detail) for value in answers.values()}, {('reconciliation_required', 'quote query failed')})
        self.gateway.connected = False
        with self.assertRaises(DomainError):
            self.gateway.latest_many(self.KEYS)


class EngineTickTests(unittest.TestCase):
    def test_the_engine_accepts_the_naive_wall_clock_of_a_trade(self):
        """It builds the minutes of the automatic strategies. Every real trade was refused as a naive timestamp."""
        gateway, sdk, clock, _ = tick_gateway()
        gateway.session_resolver = gateway.tick_stream.resolver = verified_sessions(SESSIONS)
        moment = at(20, 0, 0, 1)
        clock.value = moment.astimezone(timezone.utc) + timedelta(milliseconds=30)
        gateway.subscribe(('WATCH:0',))
        sdk.callbacks['fop'](SimpleNamespace(code='0', datetime=wall_clock(moment), close=100, volume=1))
        (tick,) = gateway.drain_ticks(9)
        self.assertEqual((tick.source_at, tick.trade_date, tick.session), (moment, date(2026, 11, 20), 'NIGHT'))

    def test_a_refused_trade_names_its_reason_once(self):
        gateway, sdk, _, _ = tick_gateway()
        gateway.session_resolver = gateway.tick_stream.resolver = verified_sessions(SESSIONS)
        gateway.subscribe(('WATCH:0',))
        with self.assertLogs('quantlab.trading.adapters.shioaji.tick_stream', 'ERROR') as logs:
            for _ in range(3):
                sdk.callbacks['fop'](SimpleNamespace(code='0', datetime=wall_clock(at(19, 14)), close=100, volume=1))
                sdk.callbacks['fop'](SimpleNamespace(code='other', datetime=wall_clock(at(19, 14)), close=100, volume=1))
        self.assertEqual(len(logs.output), 2)
        self.assertIn('session_closed', logs.output[0])
        self.assertIn('KeyError', logs.output[1])


if __name__ == '__main__':
    unittest.main()
