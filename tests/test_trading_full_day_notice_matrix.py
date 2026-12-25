"""M12-B: every way a held position loses its protection, in every state automatic trading can be in.

The position is the morning long of the rehearsed day. A cell is one state with one thing going wrong, on the real loops; it
has to end in an urgent notice that names the affected position. The same states with nothing wrong stay silent.
"""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
import unittest

import full_day_rehearsal as rehearsal
from test_trading_full_day_notices import DAY, LOGGER, SPEC, Day
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.daily_state import DailyIntent
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.models import HoldingKind
from quantlab.trading.domain.validation import DomainError

START = 58  # the minute from which something is wrong
FALLING = (19900, 19910, 19890, 19900)  # below the stop of the long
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


del Day, Matrix


if __name__ == '__main__':
    unittest.main()
