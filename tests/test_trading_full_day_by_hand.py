"""M12-B: what a notice tells the owner to do at the broker is safe, in every state automatic trading can be in.

The engine and the owner may both close the position, and then it is the other way round. So he closes the engine first,
cancels what still waits at the broker, and closes the position last. Each case follows the notice on the rehearsed day while the
price stays below the stop, and starts the program again afterwards: the broker holds nothing at the end, and never the opposite.
"""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import re
from unittest.mock import patch
import unittest

import full_day_rehearsal as rehearsal
from test_trading_full_day_notice_matrix import DAY, FALLING, START, STATES, TEXTS, InFlightTests, SentExitTests
from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.contracts import ContextNavigationRequest, ContextOption, UiAction, UiCommand
from quantlab.trading.application.manual_contracts import ManualBookForm
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.domain.models import Environment, HoldingKind
from quantlab.trading.domain.notices import KINDS
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.protocol import Operation, Request

NEXT = rehearsal.date(2026, 10, 27)  # 2026-10-26 is a holiday in built_in_calendar()
WORKING = ('Submitted', 'PartFilled')
SELECT_SIM, CLOSE_ENGINE, ENGINE_CLOSED = '券商模擬', '檢查並關閉引擎', '引擎：已關閉'
CANCEL, FLATTEN = '到券商端取消還沒成交的委託', ('把部位平到 0', '最後才平倉')


class ByHand(InFlightTests, SentExitTests):
    def seconds(self, count):
        app = self.app
        for _ in range(count // 2):
            app.clock.value += timedelta(seconds=2)
            app.native_market_tick(19895)  # only the execution venue; no unrelated display/index event
            app.cycle()

    def urgent(self):
        return {row.code: row for row in reversed(self.board().notices) if row.level == 'URGENT' and row.ended_at is None}

    # What the owner does at the broker.

    def cancel(self):
        for trade in self.app.broker.trades:
            if trade.status.status in WORKING:
                trade.status.status = 'Cancelled'

    def flatten(self):
        broker = self.app.broker
        self.assertGreaterEqual(broker.net(), 0)
        if broker.net():
            broker.fill(broker.order_from_elsewhere('Sell', broker.net()), broker.net(), rehearsal.D(19895))
        self.assertEqual(broker.net(), 0)

    # What went wrong. Each leaves the position open and ends when what it returns is called.

    def resting(self):
        self.app.broker.hold = True
        self.falling(START, START + 3)

    def partly(self):
        self.app.broker.fill_quantity = 2
        self.falling(START, START + 3)
        self.app.broker.hold = True

    def refused_by_the_broker(self):
        self.app.broker.place_mode = 'Failed'
        self.falling(START, START + 3)
        return lambda: setattr(self.app.broker, 'place_mode', 'Submitted')

    def lost_on_the_way(self):
        self.app.broker.before_reply = ConnectionError('rehearsal')
        self.app.broker.hold = True
        unlisted = patch.object(self.app.broker, 'list_trades', return_value=[])
        unlisted.start()
        self.addCleanup(unlisted.stop)
        self.falling(START, START + 2)
        return unlisted.stop

    def offline(self):
        self.resting()
        self.app.feed.connected = False
        self.falling(START + 3, START + 5)
        return lambda: setattr(self.app.feed, 'connected', True)

    def unreconciled(self):
        silent = patch.object(self.app.broker, 'list_positions', side_effect=ConnectionError('rehearsal'))
        silent.start()
        self.addCleanup(silent.stop)
        self.falling(START, START + 3)
        return silent.stop

    def without_quotes(self):
        app = self.app
        app.broker.quotes_down = True
        app.broker.callbacks.pop('fop')
        self.falling(START, START + 3)
        return lambda: setattr(app.broker, 'quotes_down', False)

    CASES = (
        ('resting', 'EXIT_UNFILLED', 'CHECK_EXIT_ORDER'),
        ('partly', 'EXIT_PARTLY_FILLED', 'CHECK_EXIT_ORDER'),
        ('refused_by_the_broker', 'EXIT_REJECTED', 'CHECK_REJECTED_EXIT'),
        ('lost_on_the_way', 'EXIT_UNKNOWN', 'CHECK_BROKER_ORDER'),
        ('offline', 'BROKER_DISCONNECTED', 'RECONNECT_BROKER'),
        ('unreconciled', 'RECONCILE_INTERRUPTED', 'CHECK_BROKER_POSITION'),
        ('without_quotes', 'QUOTE_INTERRUPTED', 'CHECK_BROKER_POSITION'),
    )


class AdviceTests(ByHand):
    def test_the_engine_first_then_the_orders_then_the_position(self):
        for name, code, action in self.CASES:
            for state in STATES if action == 'CHECK_EXIT_ORDER' else STATES[:2]:
                with self.subTest(name, state=state):
                    self.held(state)
                    app = self.app
                    cured = getattr(self, name)() or (lambda: None)
                    self.assertEqual(self.urgent()[code].action_code, action)
                    self.assertTrue(app.do(UiAction.SHUTDOWN_ENGINE).accepted)
                    sent = app.broker.requests
                    cured()  # and whatever held the engine back is over
                    self.seconds(16)
                    self.cancel()
                    self.seconds(16)
                    app.close()
                    self.flatten()
                    app.broker.hold = False
                    app.start()
                    self.seconds(60)
                    self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))
                    self.assertFalse(app.engine.state.reconciled)  # as the notice says, the ledger still holds the position
                    app.close()

    def test_nothing_is_sent_for_it_the_next_day_either(self):
        self.held('running')
        self.resting()
        app = self.app
        app.do(UiAction.SHUTDOWN_ENGINE)
        app.close()
        self.cancel()
        self.flatten()
        app.broker.hold = False
        sent = app.broker.requests
        app.clock.value = rehearsal.taipei(NEXT, 8, 20)
        app.start()
        app.before_open(NEXT)
        for index in range(20):
            app.minute(NEXT, index, FALLING)
        self.assertEqual(app.engine.state.trading_day, NEXT)
        self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))

    def test_a_position_left_open_over_night_sends_an_exit_on_the_next_session(self):
        """Positive control for NEXT: 2026-10-26 is a holiday; on 2026-10-27 an unclosed swing position gets an exit order."""
        for flattened in (False, True):
            with self.subTest(flattened=flattened):
                self.held('running')
                app = self.app
                engine, lot = app.engine, self.lot()
                swing = replace(lot.policy, kind=HoldingKind.SWING, min_days=1, max_days=60)
                with engine.lock:
                    engine._persist(
                        'rehearsal',
                        replace(engine.state, positions=tuple(replace(row, policy=swing) if row is lot else row for row in engine.state.positions)),
                    )
                self.assertNotIn(rehearsal.date(2026, 10, 26), engine.calendar.days)
                self.assertIn(NEXT, engine.calendar.days)
                app.broker.hold = True
                app.silence(DAY, START, 285)
                app.broker.quotes_down = False
                for index in range(296, 300):
                    app.minute(DAY, index, FALLING)
                for second in (0, 6, 12, 20, 40, 60):
                    app.clock.value = rehearsal.taipei(DAY, 13, 45) + timedelta(seconds=second)
                    app.cycle()
                self.assertEqual(self.told()['EXIT_LEFT_OPEN'].action_code, 'WATCH_NEXT_SESSION')
                self.assertTrue(app.do(UiAction.SHUTDOWN_ENGINE).accepted)
                app.close()
                self.cancel()
                if flattened:
                    self.flatten()
                app.broker.hold = False
                sent = app.broker.requests
                app.clock.value = rehearsal.taipei(NEXT, 8, 20)
                app.start()
                app.before_open(NEXT)
                for index in range(8):
                    app.minute(NEXT, index, FALLING)
                self.assertEqual(app.engine.state.trading_day, NEXT)
                self.assertEqual((app.broker.requests - sent, app.broker.net()), (0 if flattened else 1, 0))
                app.close()

    def test_a_position_left_over_night_is_closed_by_hand_before_the_program_starts(self):
        """The last urgent notice of the day; the owner acts at the next open."""
        for overnight in ('stopped by the owner', 'paused by a fault'):
            with self.subTest(overnight):
                self.held(overnight)
                app = self.app
                app.silence(DAY, START, 285)
                app.broker.quotes_down, app.broker.hold = False, True
                app.run(DAY, self.path, 288, rehearsal.MINUTES)
                for second in (0, 6, 12):
                    app.clock.value = rehearsal.taipei(DAY, 13, 45, second)
                    app.cycle()
                self.assertEqual(self.urgent()['EXIT_OVERDUE'].action_code, 'CLOSE_AT_BROKER')
                self.assertTrue(app.do(UiAction.SHUTDOWN_ENGINE).accepted)
                app.close()
                self.cancel()
                self.flatten()
                app.broker.hold = False
                sent = app.broker.requests
                app.clock.value = rehearsal.minute_start(NEXT, 5)
                app.start()
                for index in range(5, 15):
                    app.minute(NEXT, index, FALLING)
                self.assertEqual(app.engine.state.trading_day, NEXT)
                self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))
                app.close()

    def test_a_locked_engine_sends_nothing_until_it_is_started_again(self):
        def ledger(app):
            app.engine.storage_failed = True

        def control(app):
            app.bundle.control_failed = True

        def stalled(app):
            app.lease.seconds += 31
            journal = app.engine.journal
            with closing(rehearsal.Ledger(journal.path, journal.scope, app.engine.ownership_clock())):
                app.beat()

        for lock, code in ((ledger, 'ENGINE_FAULT'), (control, 'LEDGER_FAILED'), (stalled, 'ENGINE_STALLED')):
            for state in STATES[:1] if lock is not stalled else STATES:
                for resting in (True, False) if state == 'running' else (True,):
                    with self.subTest(lock.__name__, state=state, resting=resting):
                        self.held(state)
                        app = self.app
                        if resting:
                            self.resting()
                        lock(app)
                        sent = app.broker.requests
                        self.falling(START + 3, START + 5)
                        self.assertEqual(self.urgent()[code].action_code, 'RESTART_AND_RECONCILE')
                        self.cancel()
                        self.seconds(60)
                        self.flatten()
                        app.broker.hold = False
                        self.seconds(60)
                        app.close()
                        app.start()
                        self.seconds(60)
                        self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))
                        app.close()

    def test_leaving_the_order_alone_closes_the_position(self):
        for state in STATES:
            for name in ('resting', 'partly'):
                with self.subTest(name, state=state):
                    self.held(state)
                    getattr(self, name)()
                    app = self.app
                    self.seconds(60)
                    app.broker.hold = False
                    for trade in app.broker.trades:  # somebody buys at last
                        if trade.status.status in WORKING:
                            app.broker.fill(trade, trade.order.quantity, rehearsal.D(str(trade.order.price)))
                    self.seconds(80)  # over after a minute
                    self.assertEqual((app.broker.net(), self.urgent(), app.engine.state.reconciled), (0, {}, True))
                    app.close()

    def test_every_text_that_sends_the_owner_to_the_broker_keeps_the_order(self):
        texts = {kind.action: TEXTS['notice.action.' + kind.action.lower()] for kind in KINDS.values()}
        for action, text in texts.items():
            if not re.search('平倉|平到', text):
                self.assertNotIn('券商端', text)
                continue
            with self.subTest(action):
                last = max(text.find(words) for words in FLATTEN) if action != 'RESTART_AND_RECONCILE' else text.index('把部位平到 0')
                self.assertGreater(last, text.index(CANCEL))
                self.assertGreater(text.index(CLOSE_ENGINE), text.index(SELECT_SIM))
                if action != 'RESTART_AND_RECONCILE':  # that engine is locked
                    self.assertGreater(text.index(ENGINE_CLOSED), text.index(CLOSE_ENGINE))
                    self.assertGreater(text.index(CANCEL), text.index(ENGINE_CLOSED))
                    self.assertGreater(text.index(CANCEL), text.index(CLOSE_ENGINE))


class WhyTests(ByHand):
    """The ways that are not advised."""

    def test_an_exit_cancelled_at_the_broker_is_sent_again_and_the_opposite_position_is_told(self):
        for state in STATES:
            with self.subTest(state):
                self.held(state)
                self.resting()
                app = self.app
                sent = app.broker.requests
                self.cancel()
                self.seconds(4)
                self.assertEqual(app.broker.requests, sent + 1)
                self.flatten()
                app.broker.hold = False
                app.broker.fill_working()
                self.seconds(60)
                self.assertEqual((app.broker.net(), self.lots()), (-4, 0))
                row = self.urgent()['POSITION_MISMATCH']
                self.assertEqual((row.position, row.subject, row.action_code), ('YES', rehearsal.rehearsal_spec().instrument_id, 'CLOSE_AT_BROKER'))
                self.seconds(700)
                self.assertGreater(self.urgent()['POSITION_MISMATCH'].notified_at, row.notified_at)  # not over because the ledger holds nothing
                app.close()

    def lots(self):
        return sum(lot.quantity for lot in self.app.engine.state.positions)

    def test_the_program_itself_closes_no_position_of_a_strategy_on_request(self):
        self.held('running')
        self.resting()
        app = self.app
        form = ManualBookForm(app.state().manual.scope, app.engine.state.manual_books[0].capital, True)
        receipt = app.do(UiAction.FLATTEN, target_id=self.lot().lot_id, manual_book=form)
        self.assertEqual((receipt.accepted, receipt.code, app.broker.net()), (False, 'exit_unavailable', 4))


class MismatchTests(ByHand):
    def test_more_than_the_ledger_holds_or_the_opposite_is_told_and_goes(self):
        for elsewhere in (1, -5):
            with self.subTest(elsewhere):
                self.held('running')
                app = self.app
                app.broker.elsewhere = elsewhere
                self.seconds(8)
                self.assertNotIn('POSITION_MISMATCH', self.urgent())
                self.seconds(8)
                self.assertIn('POSITION_MISMATCH', self.urgent())
                app.broker.elsewhere = 0
                self.seconds(70)
                self.assertNotIn('POSITION_MISMATCH', self.urgent())
                app.close()

    def test_less_is_an_interrupted_reconciliation_only(self):
        for elsewhere in (-1, -4):
            with self.subTest(elsewhere):
                self.held('running')
                self.app.broker.elsewhere = elsewhere
                self.seconds(60)
                self.assertIn('RECONCILE_INTERRUPTED', self.urgent())
                self.assertNotIn('POSITION_MISMATCH', self.urgent())
                self.app.close()

    def test_an_answer_that_does_not_come_ends_nothing(self):
        self.held('running')
        app = self.app
        app.broker.elsewhere = -8
        self.seconds(20)
        with patch.object(app.broker, 'list_positions', side_effect=ConnectionError('rehearsal')):
            self.seconds(200)
            self.assertIn('POSITION_MISMATCH', self.urgent())


class _BrokerHost:
    """How CompositeFacade talks to the rehearsed broker simulation engine."""

    def __init__(self, app):
        self.app = app

    def snapshot(self):
        return self.app.state()

    def execute(self, command):
        return self.app.request(Operation.COMMAND, command).receipt

    def notices(self, query):
        app = self.app
        request = Request(
            'q',
            rehearsal.SIM,
            app.alias,
            rehearsal.datetime.now(rehearsal.UTC) + timedelta(seconds=20),
            Operation.NOTICES,
            notices=query,
        )
        return rehearsal.loads(rehearsal.dumps(rehearsal.server._dispatch(app.bundle, request))).notices


class _DualEnginePort:
    """Two engines behind real CompositeFacade: local selected first, broker simulation connected."""

    def __init__(self, local, broker, broker_account):
        local_accounts = tuple(row.account_ref for row in local.snapshot().accounts) or ('local-stock',)
        self.options = (
            ContextOption('local', '', Environment.LOCAL, local_accounts),
            ContextOption('broker', 'rehearsal', rehearsal.SIM, (broker_account,)),
        )
        self.facades = {'local': local, 'broker': broker}
        self.selected = ('local', local_accounts[0])

    def list_contexts(self):
        return self.options

    def current_sinopac(self):
        return self.facades['broker']

    def open_context(self, context_id, account_ref):
        return self.facades[context_id]

    def persist_selection(self, context_id, account_ref):
        self.selected = context_id, account_ref


class SelectedEnvironmentTests(ByHand):
    """B1: notices come from the broker engine, while SHUTDOWN_ENGINE targets the selected environment."""

    def dual_engines(self):
        self.held('running')
        self.resting()
        local = build_runtime(RuntimeLaunch(rehearsal.temporary_root(self)))
        self.addCleanup(local.close)
        host = _BrokerHost(self.app)
        port = _DualEnginePort(local, host, self.app.alias)
        facade = CompositeFacade(port, 'local', local)
        return facade, local, host, port

    def test_selecting_broker_simulation_before_shutdown_prevents_reversal(self):
        facade, local, host, port = self.dual_engines()
        app = self.app
        before = facade.snapshot()
        self.assertEqual((before.environment, before.positions), (Environment.LOCAL, ()))
        urgent = {row.code: row for row in facade.notices(NoticeQuery('CURRENT')).notices if row.level == 'URGENT' and row.ended_at is None}
        self.assertEqual(urgent['EXIT_UNFILLED'].action_code, 'CHECK_EXIT_ORDER')
        switched = facade.navigate_context(ContextNavigationRequest('local', before.context_epoch, 'broker', rehearsal.SIM, app.alias))
        self.assertTrue(switched.accepted, switched)
        selected = facade.snapshot()
        self.assertEqual((selected.environment, selected.account_ref, port.selected), (rehearsal.SIM, app.alias, ('broker', app.alias)))
        self.assertNotEqual(selected.engine_state, 'CLOSED')
        self.assertEqual(len(selected.positions), 1)
        receipt = facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, selected.version, context_id=selected.context_id, context_epoch=selected.context_epoch))
        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual((facade.snapshot().engine_state, host.snapshot().engine_state), ('CLOSED', 'CLOSED'))
        self.assertTrue(app.engine.state.engine_closed)
        self.assertNotEqual(local.snapshot().engine_state, 'CLOSED')
        # Even without closing the program (or with a leftover broker engine process), cancelling and flattening cannot reverse.
        sent = app.broker.requests
        self.seconds(10)
        self.cancel()
        self.seconds(10)
        self.assertEqual(app.broker.requests, sent)
        self.flatten()
        app.broker.hold = False
        app.broker.fill_working()
        self.seconds(30)
        self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))
        app.close()
        app.start()
        self.seconds(30)
        self.assertEqual((app.broker.requests, app.broker.net()), (sent, 0))
        self.assertFalse(app.engine.state.reconciled)
        app.close()

    def test_shutting_down_while_local_is_selected_leaves_the_broker_engine_running_and_reverses(self):
        facade, local, host, _port = self.dual_engines()
        app = self.app
        before = facade.snapshot()
        self.assertEqual(before.environment, Environment.LOCAL)
        urgent = {row.code: row for row in facade.notices(NoticeQuery('CURRENT')).notices if row.level == 'URGENT' and row.ended_at is None}
        self.assertEqual(urgent['EXIT_UNFILLED'].action_code, 'CHECK_EXIT_ORDER')
        receipt = facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, before.version, context_id=before.context_id, context_epoch=before.context_epoch))
        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual((facade.snapshot().engine_state, local.snapshot().engine_state), ('CLOSED', 'CLOSED'))
        self.assertFalse(app.engine.state.engine_closed)
        self.assertNotEqual(host.snapshot().engine_state, 'CLOSED')
        sent = app.broker.requests
        self.cancel()
        self.seconds(6)
        self.assertEqual(app.broker.requests, sent + 1)
        self.flatten()
        app.broker.hold = False
        app.broker.fill_working()
        self.seconds(30)
        self.assertEqual((app.broker.net(), sum(lot.quantity for lot in app.engine.state.positions)), (-4, 0))
        self.assertIn('POSITION_MISMATCH', self.urgent())
        app.close()


for case in (ByHand, AdviceTests, WhyTests, MismatchTests, SelectedEnvironmentTests):  # the tests of the borrowed cases run where they are written
    for name in dir(case):
        if name.startswith('test_') and not any(name in vars(own) for own in (AdviceTests, WhyTests, MismatchTests, SelectedEnvironmentTests)):
            setattr(case, name, None)
del ByHand, InFlightTests, SentExitTests, case


if __name__ == '__main__':
    unittest.main()
