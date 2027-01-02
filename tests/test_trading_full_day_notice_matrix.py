"""M12-B: every way a held position loses its protection, in every state automatic trading can be in.

The position is the morning long of the rehearsed day. A cell is one state with one thing going wrong, on the real loops; it
has to end in an urgent notice that names the affected position. The same states with nothing wrong stay silent.
"""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import full_day_rehearsal as rehearsal
from test_trading_adapters import instrument
from test_trading_full_day_notices import DAY, LOGGER, SPEC, Day
from desktop_app.strings.m12_notices import ENTRIES
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_book import MANUAL_PREFIX
from quantlab.trading.application.daily_state import DailyIntent
from quantlab.trading.domain.auto_cycle import EvaluationCursor, quote_usable
from quantlab.trading.domain.models import HoldingKind, HoldingPolicy, Market, PositionLot
from quantlab.trading.domain.validation import DomainError

START = 58  # the minute from which something is wrong
FALLING = (19900, 19910, 19890, 19900)  # below the stop of the long
TEXTS = {key.lower(): text for _phase, _number, key, text in ENTRIES}
STATES = ('running', 'stopped by the owner', 'paused by a fault', 'restarted and not resumed')


class Matrix(Day):
    def held(self, state):
        self.begin(50)
        app = self.app
        app.feed.trading = True  # the indices go on whatever happens to the contract
        app.run(DAY, self.path, 50, 51)
        if state == 'stopped by the owner':
            app.accepted(UiAction.STOP_NEW)
        elif state == 'paused by a fault':
            app.feed.fault = KeyError('rehearsal')
            with self.assertLogs(LOGGER, 'ERROR'):
                app.trade()
            app.feed.fault = None
        elif state == 'restarted and not resumed':
            app.restart(rehearsal.minute_start(DAY, 53))
            app.feed.trading = True
        app.run(DAY, self.path, 53 if state == 'restarted and not resumed' else 51, START)
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual(app.automatic().auto_paused, state != 'running')
        self.assertEqual([row for row in self.told().values() if row.level == 'URGENT'], [])

    def lot(self):
        return next(lot for lot in self.app.engine.state.positions if lot.quantity)

    def hold(self, **values):
        """The same position under another holding policy."""
        engine, lot = self.app.engine, self.lot()
        changed = replace(lot, **values)
        engine.state = replace(engine.state, positions=tuple(changed if row is lot else row for row in engine.state.positions))

    def refused(self):
        """The engine cannot send the exit, for a reason of its own."""
        return patch.object(self.app.engine, 'exit_lot', side_effect=DomainError('risk_rejected'))

    def each(self, wrong, code, position='YES'):
        for state in STATES:
            with self.subTest(state):
                self.held(state)
                wrong()
                rows = [row for row in self.board().notices if row.code == code]
                self.assertEqual(
                    [(row.level, row.position, row.ended_at, row.subject) for row in rows],
                    [('URGENT', position, None, SPEC if code != 'RECONCILE_INTERRUPTED' else '')],
                )
                self.assertEqual(self.app.broker.net(), 4)
                self.app.close()


class SilentTests(Matrix):
    def test_nothing_wrong_tells_nothing_urgent(self):
        for state in STATES:
            with self.subTest(state):
                self.held(state)
                self.app.run(DAY, self.path, START, START + 12)
                self.assertEqual({row.code for row in self.told().values()} - {'AUTOMATIC_PAUSED', 'BACKGROUND_FAULT'}, set())
                self.app.close()

    def test_the_time_exit_of_a_running_day_is_no_notice(self):
        self.held('running')
        self.app.run(DAY, self.path, START, 145)
        self.assertEqual((self.app.broker.net(), self.told()), (0, {}))


class ConnectionTests(Matrix):
    def test_reconciliation_stops(self):
        def wrong():
            with patch.object(self.app.broker, 'list_positions', side_effect=ConnectionError('rehearsal')):
                self.app.run(DAY, self.path, START, START + 3)

        self.each(wrong, 'RECONCILE_INTERRUPTED')

    def test_reconciliation_never_succeeds_after_a_restart(self):
        """No answer at all, or one that does not fit the ledger."""
        for name in ('no answer', 'another quantity'):
            with self.subTest(name):
                self.begin(50)
                app = self.app
                app.close()
                app.clock.value = rehearsal.minute_start(DAY, 54)
                app.broker.elsewhere = 1 if name == 'another quantity' else 0
                silent = patch.object(app.broker, 'list_positions', side_effect=ConnectionError('rehearsal'))
                with silent if name == 'no answer' else nullcontext():
                    app.start()
                    app.run(DAY, self.path, 54, 58)
                    self.assertNotIn('RECONCILE_INTERRUPTED', self.told())  # still starting
                    app.run(DAY, self.path, 58, 61)
                    row = self.told()['RECONCILE_INTERRUPTED']
                    self.assertEqual((row.level, row.position, row.ended_at), ('URGENT', 'YES', None))
                self.app.close()

    def test_the_quotes_of_the_contract_stop_while_the_indices_go_on(self):
        def wrong():
            app = self.app
            app.broker.quotes_down = True
            app.broker.callbacks.pop('fop')
            app.run(DAY, self.path, START, START + 3)
            self.assertNotIn('MARKET_INTERRUPTED', self.told())

        self.each(wrong, 'QUOTE_INTERRUPTED')


class DueExitTests(Matrix):
    """Every reason of the engine to close the position, while the exit does not go out."""

    def test_the_stop(self):
        def wrong():
            with self.refused():
                for index in range(START, START + 2):
                    self.app.minute(DAY, index, FALLING)

        self.each(wrong, 'EXIT_UNSENT')

    def test_the_time_limit_of_the_model(self):
        def wrong():
            app = self.app
            running = not app.automatic().auto_paused
            with self.refused() if running else nullcontext():  # paused, the engine does not even try
                app.run(DAY, self.path, START, 140)
                self.assertNotIn('EXIT_UNSENT', self.told())
                app.run(DAY, self.path, 140, 144)

        self.each(wrong, 'EXIT_UNSENT')

    def test_the_forced_exit_of_the_day(self):
        def wrong():
            app = self.app
            app.silence(DAY, START, 141)
            app.broker.quotes_down = False
            with self.refused():
                app.run(DAY, self.path, 289, 292)

        for state in STATES[1:]:  # running, the time limit of the model comes first
            with self.subTest(state):
                self.held(state)
                wrong()
                self.assertEqual(self.told()['EXIT_UNSENT'].level, 'URGENT')
                self.app.close()

    def test_the_longest_holding_time(self):
        def wrong():
            lot = self.lot()
            policy = replace(lot.policy, kind=HoldingKind.SWING, min_days=1, max_days=2)
            self.hold(policy=policy, holding_origin_trade_date=rehearsal.date(2026, 10, 1))
            with self.refused():
                self.app.run(DAY, self.path, START, START + 2)

        self.each(wrong, 'EXIT_UNSENT')

    def test_the_expiry_of_the_contract(self):
        def wrong():
            engine, lot = self.app.engine, self.lot()
            self.hold(policy=replace(lot.policy, kind=HoldingKind.SWING, min_days=1, max_days=60))
            expiring = replace(engine.catalog.resolve(SPEC), expiry=DAY, delivery_month='202610')
            catalog = type(engine.catalog)(tuple(expiring if row.instrument_id == SPEC else row for row in engine.catalog.instruments))
            with self.refused(), patch.object(engine, 'catalog', catalog), patch.object(engine, 'official_expiries', {}):
                self.app.run(DAY, self.path, START, START + 2)

        self.each(wrong, 'EXIT_UNSENT')

    def test_an_exit_decided_at_the_close_before(self):
        def wrong():
            engine, lot = self.app.engine, self.lot()
            opens = rehearsal.minute_start(DAY, 0)
            cursor = EvaluationCursor(lot.strategy_id, lot.strategy_version, SPEC, '1d', opens - timedelta(hours=19))
            session = engine.calendar.day_session(DAY)
            intent = DailyIntent(
                cursor,
                lot.account_ref,
                'EXIT',
                SPEC,
                lot.lot_id,
                'f' * 64,
                'c',
                'v',
                DAY,
                opens,
                session.closes_at,
                opens - timedelta(hours=18),
                phase='KNOWN_NO_ORDER',
            )
            daily = replace(engine.state.automatic.daily, intents=(intent,))
            engine.state = replace(engine.state, automatic=replace(engine.state.automatic, daily=daily))
            self.app.run(DAY, self.path, START, START + 2)

        self.each(wrong, 'EXIT_UNSENT')


class InFlightTests(Matrix):
    def exit_during(self, look):
        """The stop is reached; ``look`` runs inside the call that hands the exit to the broker."""
        app, original = self.app, self.app.broker.place_order

        def slow(*args, **named):
            look()
            return original(*args, **named)

        with patch.object(app.broker, 'place_order', slow):
            for index in range(START, START + 2):
                app.minute(DAY, index, FALLING)

    def test_an_exit_on_its_way_is_not_in_doubt(self):
        self.held('running')
        seen = []
        self.exit_during(lambda: (self.app.look(), seen.append(set(self.told()))))
        self.assertEqual((seen, self.app.broker.net(), self.told()), ([set()], 0, {}))

    def test_one_that_stays_there_is(self):
        self.held('running')
        seen = []

        def look():
            for _ in range(3):
                self.app.look()
                self.app.clock.value += timedelta(seconds=6)
            seen.append({row.code: (row.level, row.position) for row in self.told().values()})

        self.exit_during(look)
        self.assertEqual(seen[0]['EXIT_UNKNOWN'], ('URGENT', 'UNKNOWN'))


class SentExitTests(Matrix):
    """The exit is at the broker and is not filled: the position is as unprotected as without one."""

    def falling(self, first, last):
        for index in range(first, last):
            self.app.minute(DAY, index, FALLING)

    def test_an_exit_that_rests(self):
        for state in STATES:
            with self.subTest(state):
                self.held(state)
                app = self.app
                app.broker.hold = True
                self.falling(START, START + 1)
                self.assertEqual([row for row in self.told().values() if row.level == 'URGENT'], [])  # it was sent a moment ago
                self.falling(START + 1, START + 4)
                (row,) = (row for row in self.board().notices if row.level == 'URGENT')
                self.assertEqual((row.code, row.position, row.subject, row.ended_at, row.action_code), ('EXIT_UNFILLED', 'YES', SPEC, None, 'CHECK_EXIT_ORDER'))
                self.assertIn('一直沒有成交', TEXTS['notice.what.exit_unfilled'])
                self.assertEqual(app.broker.net(), 4)
                app.broker.hold = False
                app.broker.fill_working()
                self.falling(START + 4, START + 7)
                self.assertEqual(app.broker.net(), 0)
                self.assertIsNotNone(self.told()['EXIT_UNFILLED'].ended_at)
                app.close()

    def test_an_exit_filled_in_part_tells_what_is_left(self):
        for state in STATES[:2]:
            with self.subTest(state):
                self.held(state)
                self.app.broker.fill_quantity = 2
                self.falling(START, START + 4)
                (row,) = (row for row in self.board().notices if row.level == 'URGENT')
                self.assertEqual((row.code, row.position, row.subject, row.ended_at), ('EXIT_PARTLY_FILLED', 'YES', SPEC + ' 2/4', None))
                self.assertIn('剩餘/全部', TEXTS['notice.what.exit_partly_filled'])
                self.app.close()

    def test_a_forced_exit_priced_again_and_again_is_one_exit_until_the_close(self):
        self.held('stopped by the owner')
        app = self.app
        app.silence(DAY, START, 285)
        app.broker.quotes_down, app.broker.hold = False, True
        app.run(DAY, self.path, 288, rehearsal.MINUTES)
        forced = [row for row in app.broker.arrived if rehearsal.minute_index(row[0]) >= 290]
        self.assertGreater(len(forced), 3)  # the engine cancels it and sends it again
        (row,) = (row for row in self.board().notices if row.code == 'EXIT_UNFILLED')
        self.assertIsNone(row.ended_at)
        self.assertNotIn('EXIT_UNSENT', {row.code for row in self.board().notices if row.started_at > rehearsal.minute_start(DAY, 291)})
        for second in (0, 6, 12):
            app.clock.value = rehearsal.taipei(DAY, 13, 45, second)
            app.cycle()
        rows = self.told()
        self.assertEqual((rows['EXIT_OVERDUE'].level, rows['EXIT_OVERDUE'].ended_at), ('URGENT', None))
        self.assertIn('還沒平掉', TEXTS['notice.what.exit_overdue'])
        self.assertTrue(rows['EXIT_UNFILLED'].superseded)


class StockQuoteTests(Day):
    """A stock held over the hours of the stock market, thinly traded or not at all, against quotes that really are gone.

    The account of the rehearsal holds futures only. So the loops ask for the quotes of the future as ever, and the notices are
    shown the engine with one stock in its book, whose quotes these are."""

    STOCK = instrument(Market.STOCK)

    def begin(self):
        app = self.app = rehearsal.installed(self, notices=True)
        app.before_open(DAY)
        self.engine, self.strategy, self.last = app.engine, 'swing', None
        self.native_answer = None

    def look(self):
        engine, key, runtime = self.engine, self.STOCK.instrument_id, self.app.bundle.manual_runtime
        policy = HoldingPolicy(HoldingKind.SWING, 1, 60)
        lot = PositionLot('stock', self.app.alias, key, self.strategy, 1, policy, 1000, rehearsal.D(20000), DAY, 0, holding_origin_trade_date=DAY)
        shown = SimpleNamespace(
            state=replace(engine.state, positions=(lot,)),
            quotes={key: replace(engine.quotes[SPEC], instrument_id=key)} if SPEC in engine.quotes else {},
            catalog=Catalog((self.STOCK,)),
            calendar=engine.calendar,
            clock=engine.clock,
            gateways=engine.gateways,
            manual_observations=engine.manual_observations,
            ledger_usage=engine.ledger_usage,
            storage_failed=False,
            fees=engine.fees,
            mxf_fee_per_contract=None,
        )
        source_refusals = runtime.notice_facts.quote_refusals
        refusals = {key: source_refusals[SPEC]} if SPEC in source_refusals else {}
        projected = replace(runtime.notice_facts, quote_refusals=refusals)
        # Match the original projection, but copy the real product's observed activity of
        # the future to the stock-notice projection. No artificial market timestamps.
        original = runtime.notice_book_activity

        def activity(projected_engine, stamp, instruments):
            with patch.object(self.app.bundle, 'engine', engine):
                observed = original(engine, stamp, (SPEC,))
            return {key: observed[SPEC]} if SPEC in observed and key in instruments else {}

        with (
            patch.object(self.app.bundle, 'engine', shown),
            patch.object(runtime, 'notice_facts', projected),
            patch.object(runtime, 'notice_book_activity', activity),
        ):
            self.app.look()

    def watch(self, start, end, traded=None):
        """``traded``: the time of the last trade at a moment; every moment has one without it."""
        app, (hour, minute), (last_hour, last_minute) = self.app, start, end
        now, until = rehearsal.taipei(DAY, hour, minute), rehearsal.taipei(DAY, last_hour, last_minute)
        while now < until:
            app.clock.value = now
            last = traded(now) if traded is not None else now
            prior = self.last
            app.broker.last_trade = self.last = max(last, prior) if prior is not None else last
            # A thin venue publishes fewer trade events; frequent book updates must
            # not manufacture newer trades or refresh the executable receipt.
            broker = app.broker
            if not broker.quotes_down and broker.quote_fault is None and not broker.offline:
                bid, ask, price, ahead = self.native_answer if self.native_answer is not None else (broker.price - 1, broker.price + 1, broker.price, 0)
                stamp = now + timedelta(seconds=ahead)
                market = app.original_market
                market.emit(rehearsal.CODE, 'bid_ask', stamp, bid=bid, ask=ask)
                if self.last != prior or ahead:
                    market.emit(rehearsal.CODE, 'tick', self.last + timedelta(seconds=ahead), price=price)
            app.query()
            self.look()
            now += timedelta(seconds=2)

    def quotes(self):
        return [row for row in self.board().notices if row.code.startswith('QUOTE')]

    def assert_quiet(self):
        self.assertEqual([(row.code, row.started_at) for row in self.board().notices if row.level != 'INFO'], [])

    @staticmethod
    def every(seconds):
        return lambda now: now - timedelta(seconds=now.timestamp() % seconds)

    def test_the_closing_auction_is_no_interruption(self):
        self.begin()
        self.watch((13, 20), (13, 32), lambda now: min(now, rehearsal.taipei(DAY, 13, 24, 59)))
        self.assert_quiet()

    def test_no_trade_in_the_first_five_minutes_is_none(self):
        before = rehearsal.taipei(rehearsal.YESTERDAY, 13, 30)
        for name, last in (('at the close before', before), ('after it, outside of any session', before + timedelta(hours=1))):
            with self.subTest(name):
                self.begin()
                self.engine.quotes.clear()  # the future traded until 13:45
                self.watch((8, 58), (9, 8), lambda now, last=last: last if now < rehearsal.taipei(DAY, 9, 5) else now)
                self.assert_quiet()
                self.app.close()

    def test_a_contract_that_has_no_price_yet_is_none(self):
        self.begin()
        self.engine.quotes.clear()
        self.app.broker.price = 0
        self.watch((8, 58), (9, 5))
        self.assert_quiet()
        self.app.broker.price = 20000
        self.watch((9, 5), (9, 8))
        self.assert_quiet()

    def test_a_thin_contract_is_told_once_and_not_as_an_interruption(self):
        for seconds in (45, 120):
            with self.subTest(seconds):
                self.begin()
                self.watch((10, 0), (10, 20), self.every(seconds))
                (row,) = self.quotes()
                self.assertEqual((row.code, row.level, row.position, row.action_code), ('QUOTE_UNTRADED', 'WARNING', 'YES', 'WATCH_PRICE'))
                self.assertEqual((row.notified_at, row.ended_at), (row.started_at, None))
                self.assertIn('最近沒有新的成交價', TEXTS['notice.what.quote_untraded'])
                self.watch((10, 20), (10, 31))
                self.assertIsNotNone(self.quotes()[0].ended_at)
                self.watch((10, 31), (10, 36), self.every(seconds))
                self.assertEqual(len(self.quotes()), 1)  # the same thing again
                self.assertEqual({row.level for row in self.board().notices} & {'URGENT'}, set())
                self.app.close()

    def test_the_first_trade_that_never_comes_is_told_after_the_opening(self):
        """The broker answers with the last trade, which may lie outside of any session, as the closing match of a stock does."""
        before = rehearsal.taipei(rehearsal.YESTERDAY, 13, 30)
        for last in (before, before + timedelta(hours=1)):
            with self.subTest(last=last):
                self.begin()
                self.engine.quotes.clear()
                broker = self.app.broker
                calls = ('place_order', 'update_order', 'cancel_order')
                before_calls = [row[0] for row in broker._seen if row[0] in calls]
                before_requests, before_arrived = broker.requests, len(broker.arrived)
                with patch.object(broker, 'snapshots', wraps=broker.snapshots) as snapshot_calls:
                    self.watch((8, 58), (9, 17), lambda now, last=last: last)
                    snapshot_calls.assert_not_called()
                (row,) = self.quotes()
                # A historical timestamp without proven current-session provenance cannot certify a quiet feed.
                self.assertEqual((row.code, row.level), ('QUOTE_INTERRUPTED', 'URGENT'))
                self.assertTrue(rehearsal.taipei(DAY, 9, 5) <= row.started_at <= rehearsal.taipei(DAY, 9, 6))
                self.assertFalse(quote_usable(self.engine.quotes.get(SPEC), self.app.clock.now()))
                self.assertEqual([row[0] for row in broker._seen if row[0] in calls], before_calls)
                self.assertEqual((broker.requests, len(broker.arrived)), (before_requests, before_arrived))
                self.app.close()

    def answers(self, bid, ask, last, ahead=0):
        """What the broker says of the contract from now on."""

        self.native_answer = bid, ask, last, ahead

    def test_quotes_refused_since_the_start_are_an_interruption(self):
        for name, answer in (
            ('no price', (0, 0, 0)),
            ('a minute ahead of the clock', (19999, 20001, 20000, 60)),
            ('eight hours ahead', (19999, 20001, 20000, 8 * 3600)),
        ):
            with self.subTest(name):
                self.begin()
                self.engine.quotes.clear()
                self.answers(*answer)
                self.watch((8, 58), (9, 5))
                self.assert_quiet()
                self.watch((9, 5), (9, 7))
                (row,) = self.quotes()
                self.assertEqual((row.code, row.level, row.ended_at), ('QUOTE_INTERRUPTED', 'URGENT', None))
                self.app.close()

    def test_quotes_from_the_future_are_an_interruption_after_a_good_one_as_well(self):
        for ahead in (60, 8 * 3600):
            with self.subTest(ahead):
                self.begin()
                self.watch((10, 0), (10, 2))
                self.answers(19999, 20001, 20000, ahead)
                self.watch((10, 2), (10, 4))
                (row,) = self.quotes()
                self.assertEqual((row.code, row.level, row.ended_at), ('QUOTE_INTERRUPTED', 'URGENT', None))
                self.app.close()

    def test_a_contract_locked_at_its_limit_is_told_as_that(self):
        for name, answer in (('down', (0, 18000, 18000)), ('up', (22000, 0, 22000))):
            for seen in (True, False):
                with self.subTest(name, seen=seen):
                    self.begin()
                    if seen:
                        self.watch((10, 0), (10, 2))
                    else:
                        self.engine.quotes.clear()
                    self.answers(*answer)
                    self.watch((10, 2), (10, 14))
                    (row,) = self.quotes()
                    self.assertEqual((row.code, row.level, row.position, row.action_code), ('QUOTE_LIMIT_LOCKED', 'URGENT', 'YES', 'WATCH_PRICE'))
                    self.assertGreater(row.notified_at, row.started_at)  # again after ten minutes
                    self.answers(19999, 20001, 20000)
                    self.watch((10, 14), (10, 16))
                    self.assertIsNotNone(self.quotes()[0].ended_at)
                    self.app.close()

    def test_a_one_sided_quote_without_a_last_price_is_an_interruption_not_a_limit(self):
        for name, answer in (('ask only without last', (0, 18000, 0)), ('bid only without last', (22000, 0, 0))):
            with self.subTest(name):
                self.begin()
                self.watch((10, 0), (10, 2))
                self.answers(*answer)
                self.watch((10, 2), (10, 4))
                (row,) = self.quotes()
                self.assertEqual((row.code, row.level, row.position, row.ended_at), ('QUOTE_INTERRUPTED', 'URGENT', 'YES', None))
                self.app.close()

    def test_the_closing_auction_without_a_buyer_is_no_limit(self):
        self.begin()
        self.watch((13, 20), (13, 25))
        self.answers(0, 20001, 20000)
        self.watch((13, 25), (13, 32))
        self.assert_quiet()

    def test_the_owner_watches_the_thin_contract_he_bought_himself(self):
        self.begin()
        self.strategy = MANUAL_PREFIX + "owner"
        self.watch((10, 0), (10, 10), self.every(120))
        self.assert_quiet()

    def test_queries_that_fail_or_come_back_empty_are_an_interruption(self):
        def fails():
            self.app.broker.quote_fault = ConnectionError('rehearsal')

        def empty():
            self.app.broker.quotes_down = True

        def unpriced():
            self.app.broker.price = 0

        for wrong in (fails, empty, unpriced):
            for thin in (None, self.every(45)):
                with self.subTest(wrong.__name__, thin=thin is not None):
                    self.begin()
                    self.watch((10, 0), (10, 4), thin)
                    wrong()
                    self.watch((10, 4), (10, 6), thin)
                    row = next(row for row in self.quotes() if row.level == 'URGENT')
                    self.assertEqual((row.code, row.position, row.ended_at), ('QUOTE_INTERRUPTED', 'YES', None))
                    self.assertTrue(all(row.superseded for row in self.quotes() if row.code == 'QUOTE_UNTRADED'))
                    self.assertIn('報價中斷，程式無法判斷停損', TEXTS['notice.what.quote_interrupted'])
                    self.app.close()

    def test_an_interruption_in_the_auction_ends_with_the_stock_market_unresolved(self):
        self.begin()
        self.watch((13, 20), (13, 26))
        self.app.broker.quote_fault = ConnectionError('rehearsal')
        self.watch((13, 26), (13, 33))
        (row,) = self.quotes()
        self.assertEqual((row.code, row.level, row.ended_at, row.unresolved), ('QUOTE_INTERRUPTED', 'URGENT', rehearsal.taipei(DAY, 13, 30), True))

    def test_a_lost_connection_is_told_as_that(self):
        self.begin()
        self.watch((10, 0), (10, 2), self.every(45))
        self.app.feed.connected = False
        self.watch((10, 2), (10, 4), self.every(45))
        self.assertEqual([row.code for row in self.board().notices if row.level == 'URGENT'], ['BROKER_DISCONNECTED'])


del Day, Matrix


if __name__ == '__main__':
    unittest.main()
