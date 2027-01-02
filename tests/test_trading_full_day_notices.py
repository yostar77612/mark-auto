"""M12-B on the rehearsed day: what goes wrong is told, with whether a position is affected, and a good day tells nothing wrong.

The notice loop of runtime/server.py runs on its own thread beside the three others, on the same bundle.
"""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import full_day_rehearsal as rehearsal
from test_trading_adapters import instrument
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import HoldingKind, Market, OrderStatus
from quantlab.trading.runtime import notices
from quantlab.trading.runtime.notice_exits import ExitWatch
from quantlab.trading.runtime.protocol import Operation, Request

DAY = rehearsal.TODAY
LOGGER = 'quantlab.trading.runtime.server'
SPEC = rehearsal.rehearsal_spec().instrument_id


class Day(unittest.TestCase):
    def begin(self, last=50):
        """The morning long is held since minute 46 and automatic execution runs."""
        self.app, self.path = rehearsal.installed(self, notices=True), rehearsal.day_path()
        self.app.open_running(DAY, self.path)
        self.app.run(DAY, self.path, 1, last)

    def board(self, kind='CURRENT'):
        """As the screen asks for it."""
        app = self.app
        request = Request(
            'q', rehearsal.SIM, app.alias, rehearsal.datetime.now(rehearsal.UTC) + timedelta(seconds=20), Operation.NOTICES, notices=NoticeQuery(kind)
        )
        return rehearsal.loads(rehearsal.dumps(rehearsal.server._dispatch(app.bundle, request))).notices

    def told(self):
        """What is wrong or was; entries, exits and the summary are not."""
        return {row.code: row for row in reversed(self.board().notices) if row.level != 'INFO'}  # the newest of each

    def infos(self):
        return [row.code for row in reversed(self.board().notices) if row.level == 'INFO']


class GoodDayTests(Day):
    def test_a_normal_day_tells_its_trades_and_its_summary_and_nothing_wrong(self):
        self.begin(1)
        app = self.app
        app.feed.trading = True  # the indices of the screen trade as well
        app.run(DAY, self.path, 1, rehearsal.MINUTES)
        self.assertNotIn(DAY, {row.trade_date for row in self.board('CLOSES').closes})  # the day is not closed yet
        app.close_of_day(DAY)
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual(self.told(), {})
        fills = [code for code in self.infos() if code.startswith('SIMULATED')]
        self.assertEqual(fills, ['SIMULATED_ENTRY', 'SIMULATED_EXIT'] * 2)
        app.clock.value = rehearsal.taipei(DAY, 14, 31)
        app.cycle()
        summary = self.board('SUMMARY').summary
        self.assertEqual((summary.trade_date, summary.complete), (DAY, False))  # the rehearsal downloads no history
        self.assertEqual({row.model_net_pnl for row in summary.strategies}, {None})
        self.assertIn('SUMMARY_PARTIAL', self.infos())
        self.assertEqual(self.told(), {})
        app.clock.value = rehearsal.taipei(DAY, 21, 0)
        app.cycle()
        self.assertEqual(self.told(), {})  # the market is closed: no interruption
        points = self.board('CLOSES').closes
        self.assertTrue(points)
        self.assertEqual(
            {(row.trade_date, row.source, row.version, row.unrealized) for row in points},
            {(DAY, 'BROKER_SIMULATION', '1', 0), *({(rehearsal.YESTERDAY, 'BROKER_SIMULATION', '1', 0)} if len(points) > 1 else set())},
        )
        value = app.engine.catalog.resolve(SPEC).multiplier
        filled = [(1 if row[1] == 'Sell' else -1) * row[2] * row[3] for row in app.orders()]
        costs = sum(order.costs for order in app.engine.state.orders if order.filled)
        self.assertEqual((points[-1].equity, points[-1].costs), (sum(filled) * value - costs, costs))  # from what the broker filled

    def test_the_first_day_of_a_version_begins_from_nothing(self):
        app = rehearsal.installed(self)
        reader = rehearsal.server.NoticeReader(app.bundle)
        self.assertEqual([(row.model, row.began) for row in reader._broker_closes(app.engine, app.engine.state)], [('DS18', True)])
        app.open_running(DAY, rehearsal.day_path())
        app.close_of_day(DAY)
        self.assertEqual([(row.model, row.began) for row in reader._broker_closes(app.engine, app.engine.state)], [('DS18', False)])

    def test_only_a_close_the_engine_stands_by_gives_a_point(self):
        self.begin(1)
        self.app.close_of_day(DAY)
        engine, reader = self.app.engine, rehearsal.server.NoticeReader(self.app.bundle)
        state = engine.state
        self.assertEqual([row.point.trade_date for row in reader._broker_closes(engine, state)], [DAY])
        self.assertEqual(reader._revoked(state), ())
        doubted = replace(state, daily_account_closes=tuple(replace(row, invalidated=True) for row in state.daily_account_closes))
        self.assertEqual(reader._broker_closes(engine, doubted), ())
        self.assertIn(DAY.isoformat(), {row[0] for row in reader._revoked(doubted)})
        self.assertEqual(reader._broker_closes(engine, replace(state, daily_account_closes=())), ())
        order, record = state.orders[-1], next(row for row in state.strategies if row.parameters is not None)
        plan = replace(order.plan, strategy_id=record.strategy_id, strategy_version=record.version)
        for minutes, points in ((-1, 1), (1, 0)):  # an order after the close: these are no longer the books of that close
            moment = rehearsal.taipei(DAY, 13, 45) + timedelta(minutes=minutes)
            later = replace(order, plan=replace(plan, decision_at=moment, deadline=moment + timedelta(seconds=30)))
            self.assertEqual(len(reader._broker_closes(engine, replace(state, orders=(later,)))), points)

    def test_a_restart_before_the_open_tells_nothing_wrong_until_the_owner_resumes(self):
        self.begin(1)
        app = self.app
        app.run(DAY, self.path, 1, 3)
        app.close_of_day(DAY)
        monday = rehearsal.date(2026, 10, 27)
        app.restart(rehearsal.taipei(monday, 8, 20))
        app.look()
        self.assertEqual(self.told(), {})
        app.open_after_restart(monday, self.path)
        app.run(monday, self.path, 16, 20)
        self.assertEqual(self.told(), {})
        self.assertIn('UNOBSERVED_SESSIONS', self.infos())


class FaultTests(Day):
    def assert_urgent(self, code, position='YES'):
        row = self.told()[code]
        self.assertEqual((row.level, row.position, row.ended_at), ('URGENT', position, None))
        return row

    def test_ten_minutes_without_the_broker_with_a_position(self):
        self.begin()
        app = self.app
        app.broker.offline = True
        app.run(DAY, self.path, 50, 53)
        self.assert_urgent('RECONCILE_INTERRUPTED')
        self.assertIn('AUTOMATIC_PAUSED', self.told())
        first = self.told()['RECONCILE_INTERRUPTED'].notified_at
        app.run(DAY, self.path, 53, 62)
        self.assertTrue(timedelta(minutes=10) <= self.told()['RECONCILE_INTERRUPTED'].notified_at - first <= timedelta(minutes=11))
        app.broker.offline = False
        app.run(DAY, self.path, 62, 65)
        self.assertIsNotNone(self.told()['RECONCILE_INTERRUPTED'].ended_at)
        self.assertIsNone(self.told()['AUTOMATIC_PAUSED'].ended_at)  # that one waits for the owner

    def test_a_lost_connection_with_a_position(self):
        self.begin()
        self.app.feed.connected = False  # the session of the owner is gone
        for index in range(50, 52):
            self.app.minute(DAY, index, self.path[index])
        self.assert_urgent('BROKER_DISCONNECTED')
        self.assertEqual(self.told()['MARKET_INTERRUPTED'].level, 'WARNING')
        self.assertNotIn('RECONCILE_INTERRUPTED', self.told())  # one trouble, one urgent notice

    def test_the_same_without_a_position_is_not_urgent(self):
        self.begin(20)
        self.app.feed.connected = False
        self.app.run(DAY, self.path, 20, 23)
        self.assertEqual({row.level for row in self.told().values()}, {'WARNING'})
        self.assertEqual({row.position for row in self.told().values()}, {'NO'})

    def test_the_market_stops(self):
        self.begin(20)
        app = self.app
        app.feed.trading = True
        app.run(DAY, self.path, 20, 25)
        app.feed.trading = False
        app.run(DAY, self.path, 25, 28)
        self.assertEqual(set(self.told()), {'MARKET_INTERRUPTED'})
        app.feed.trading = True
        app.run(DAY, self.path, 28, 31)
        self.assertIsNotNone(self.told()['MARKET_INTERRUPTED'].ended_at)

    def test_recovered_writer_reports_both_ends_of_the_pause_once(self):
        self.begin()
        app = self.app
        app.beat()
        start = rehearsal.datetime.fromtimestamp(app.lease.seconds, rehearsal.TAIPEI)
        app.lease.seconds += 31
        app.beat()
        app.run(DAY, self.path, 50, 52)
        (row,) = (item for item in self.board().notices if item.code == 'ENGINE_RECOVERED')
        self.assertEqual(row.level, 'INFO')
        self.assertEqual(row.action_code, 'PREPARE_AND_RESUME')
        self.assertEqual(row.subject, f'{start:%Y-%m-%d %H:%M:%S} – {start + timedelta(seconds=31):%Y-%m-%d %H:%M:%S}')
        self.assertFalse({'ENGINE_STALLED', 'LEDGER_FAILED', 'ENGINE_FAULT'} & set(self.told()))

    def test_another_writer_took_over_during_the_pause(self):
        self.begin()
        app = self.app
        app.lease.seconds += 31
        journal = app.engine.journal
        with closing(rehearsal.Ledger(journal.path, journal.scope, app.engine.ownership_clock())):
            with self.assertLogs(LOGGER, 'ERROR'):
                app.beat()
        app.run(DAY, self.path, 50, 52)
        self.assertNotIn('ENGINE_RECOVERED', self.infos())
        row = self.assert_urgent('ENGINE_STALLED')
        self.assertEqual(row.action_code, 'RESTART_AND_RECONCILE')
        self.assertFalse({'LEDGER_FAILED', 'ENGINE_FAULT'} & set(self.told()))
        app.restart(rehearsal.minute_start(DAY, 54))
        app.run(DAY, self.path, 54, 58)
        self.assertIsNotNone(self.told()['ENGINE_STALLED'].ended_at)

    def test_the_ledger_cannot_be_written(self):
        self.begin()
        app = self.app
        app.engine.journal.fail_writes = True
        with self.assertLogs(LOGGER, 'ERROR'):
            app.beat()
            app.run(DAY, self.path, 50, 52)
        self.assert_urgent('LEDGER_FAILED')
        self.assertNotIn('ENGINE_FAULT', self.told())
        for index in range(52, 54):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))  # below the long's stop, and nothing can be sent
        self.assertEqual(self.assert_urgent('EXIT_UNSENT').subject, SPEC)

    def test_an_unexpected_exception_in_the_trading_loop(self):
        self.begin()
        app = self.app
        with patch.object(app.bundle, 'pump', side_effect=KeyError('rehearsal')), self.assertLogs(LOGGER, 'ERROR'):
            app.run(DAY, self.path, 50, 52)
        self.assert_urgent('ENGINE_FAULT')
        self.assertNotIn('BACKGROUND_FAULT', self.told())

    def test_an_exception_in_the_other_loops_is_told_even_when_one_round_meets_it(self):
        self.begin()
        app = self.app
        with patch.object(app.bundle, 'poll_ports', side_effect=KeyError('rehearsal')), self.assertLogs(LOGGER, 'ERROR'):
            app.query()
        app.feed.fault = KeyError('rehearsal')
        with self.assertLogs(LOGGER, 'ERROR'):
            app.trade()
        app.feed.fault = None
        app.run(DAY, self.path, 50, 51)
        subjects = {row.subject: row for row in self.board().notices if row.code == 'BACKGROUND_FAULT'}
        self.assertEqual(set(subjects), {'BROKER_QUERY', 'MARKET'})
        app.run(DAY, self.path, 51, 53)
        self.assertTrue(all(row.ended_at for row in self.board().notices if row.code == 'BACKGROUND_FAULT'))

    def test_a_forced_exit_without_a_quote_is_told_until_it_was_sent(self):
        self.app, self.path = rehearsal.installed(self, notices=True), rehearsal.day_path()
        app = self.app
        app.open_running(DAY, self.path)
        app.run(DAY, self.path, 1, 50)
        app.silence(DAY, 50, 290)
        self.assertNotIn('EXIT_UNSENT', self.told())
        app.broker.quotes_down = True
        app.broker.callbacks.pop('fop')  # the forced exit is due at 13:35 and has no price
        app.run(DAY, self.path, 290, 293)
        self.assert_urgent('EXIT_UNSENT')
        self.assertEqual(app.broker.net(), 4)

    def test_an_exit_at_the_broker_is_sent_until_the_market_closes_over_it(self):
        self.begin()
        engine, reader = self.app.engine, rehearsal.server.NoticeReader(self.app.bundle)
        state = engine.state
        (lot,) = (lot for lot in state.positions if lot.quantity)
        entry = next(order for order in state.orders if order.order_id == lot.lot_id)
        for clock, alone, with_order in (((10, 0), (), ()), ((13, 36), ('EXIT_UNSENT',), ()), ((13, 46), ('EXIT_UNSENT',), ('EXIT_OVERDUE',))):
            self.app.clock.value = now = rehearsal.taipei(DAY, *clock)
            plan = replace(entry.plan, reduce_only=True, exit_lot_id=lot.lot_id, decision_at=now - timedelta(seconds=30), deadline=now)
            order = replace(entry, order_id='exit', key=f'exit:{lot.lot_id}:1', status=OrderStatus.ACCEPTED, filled=0, plan=plan)
            sent = replace(state, orders=(*state.orders, order))
            self.assertEqual(tuple(code for _subject, code in reader._exits(engine, state)[0]), alone, clock)
            self.assertEqual(tuple(code for _subject, code in reader._exits(engine, sent)[0]), with_order, clock)

    def test_what_became_of_an_exit_that_was_sent(self):
        self.begin()
        engine, reader = self.app.engine, rehearsal.server.NoticeReader(self.app.bundle)
        (held,) = (lot for lot in engine.state.positions if lot.quantity)
        entry = next(order for order in engine.state.orders if order.order_id == held.lot_id)
        swing = replace(held, policy=replace(held.policy, kind=HoldingKind.SWING, min_days=1, max_days=60))
        monday = rehearsal.date(2026, 10, 27)

        def found(now, *exits, lot=swing, answering=True):
            """``exits``: when each was sent, its status and what it filled."""
            orders = []
            for index, (sent, status, filled) in enumerate(exits):
                plan = replace(entry.plan, reduce_only=True, exit_lot_id=lot.lot_id, decision_at=sent, deadline=sent + timedelta(seconds=30))
                orders.append(replace(entry, order_id=f'exit{index}', key=f'exit:{lot.lot_id}:{index + 1}', status=status, filled=filled, plan=plan))
            left = replace(lot, quantity=4 - sum(row[2] for row in exits), sellable_quantity=0)
            self.app.clock.value = now
            state = replace(engine.state, orders=(*engine.state.orders, *orders), positions=(left,))
            return [(subject.removeprefix(SPEC).strip(), code) for subject, code in reader._exits(engine, state, answering)[0]]

        def at(*clock, day=DAY):
            return rehearsal.taipei(day, *clock)

        accepted, partly, gone, refused = OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED
        self.assertEqual(found(at(10, 0, 30), (at(10), accepted, 0)), [])
        self.assertEqual(found(at(10, 0, 31), (at(10), accepted, 0)), [('', 'EXIT_UNFILLED')])
        self.assertEqual(found(at(10, 0, 31), (at(10), accepted, 0), answering=False), [])  # it may be filled by now
        self.assertEqual(found(at(10, 0, 31), (at(10), partly, 1)), [('3/4', 'EXIT_PARTLY_FILLED')])
        self.assertEqual(found(at(10, 0, 10), (at(9), gone, 0), (at(10), accepted, 0)), [])  # the one before is another exit
        self.assertEqual(found(at(8, 45, 20), (at(8), accepted, 0)), [])  # nothing trades before the open
        self.assertEqual(found(at(13, 45), (at(10), accepted, 0)), [('', 'EXIT_LEFT_OPEN')])
        self.assertEqual(found(at(13, 45), (at(10), gone, 1)), [('3/4', 'EXIT_LEFT_OPEN')])  # the broker took back the rest
        self.assertEqual(found(at(13, 45), (at(10), gone, 0), lot=held), [('', 'EXIT_OVERDUE')])
        self.assertEqual(found(at(8, 0, day=monday), (at(10), gone, 0)), [('', 'EXIT_LEFT_OPEN')])
        self.assertEqual(found(at(9, 0, day=monday), (at(10), gone, 0)), [])
        # The forced exit is one, however often it is priced again; an order from before it is not part of it.
        self.assertEqual(found(at(13, 36, 5), (at(13, 35), gone, 0), (at(13, 36), accepted, 0), lot=held), [('', 'EXIT_UNFILLED')])
        self.assertEqual(found(at(13, 35, 20), (at(11), gone, 0), (at(13, 35), accepted, 0), lot=held), [])
        # Refused today, the exit is due again whatever the price does now.
        self.assertEqual(found(at(10, 0, 31), (at(10), refused, 0)), [('', 'EXIT_UNSENT')])
        self.assertEqual(found(at(9, 0, day=monday), (at(10), refused, 0)), [])

    def test_an_exit_of_a_stock_waits_for_the_match_of_the_closing_auction(self):
        self.begin()
        engine, stock = self.app.engine, instrument(Market.STOCK)
        calendar = calendar_for_instrument(engine.calendar, stock)
        lot = SimpleNamespace(lot_id='lot', quantity=1000)
        entry = engine.state.orders[-1]

        def sent(at, now):
            plan = replace(entry.plan, reduce_only=True, exit_lot_id='lot', decision_at=at, deadline=at + timedelta(seconds=30))
            order = replace(entry, status=OrderStatus.ACCEPTED, filled=0, plan=plan)
            return ExitWatch._sent(SimpleNamespace(orders=(order,)), lot, [order], stock, calendar, None, now)

        clock = lambda *value: rehearsal.taipei(DAY, *value)  # noqa: E731
        self.assertEqual(sent(clock(13, 24, 50), clock(13, 29, 59)), '')
        self.assertEqual(sent(clock(13, 27), clock(13, 29, 59)), '')
        self.assertEqual(sent(clock(13, 24), clock(13, 24, 31)), 'EXIT_UNFILLED')
        self.assertEqual(sent(clock(13, 27), clock(13, 30)), 'EXIT_LEFT_OPEN')

    def test_an_exit_whose_result_is_unknown(self):
        self.begin()
        app = self.app
        app.broker.before_reply = ConnectionError('rehearsal')
        app.broker.hold = True
        with patch.object(app.broker, 'list_trades', return_value=[]):
            for index in range(50, 53):
                app.minute(DAY, index, (19900, 19910, 19890, 19900))
        self.assertTrue([order for order in app.engine.state.orders if order.status.value == 'UNKNOWN' and order.plan.reduce_only])
        self.assert_urgent('EXIT_UNKNOWN', 'UNKNOWN')
        self.assertNotIn('ORDER_UNKNOWN', self.told())

    def test_an_entry_whose_result_is_unknown_leaves_the_position_unknown(self):
        self.begin(45)
        app = self.app
        app.broker.before_reply = ConnectionError('rehearsal')
        app.broker.hold = True
        with patch.object(app.broker, 'list_trades', return_value=[]):
            app.run(DAY, self.path, 45, 49)
            self.assert_urgent('ORDER_UNKNOWN', 'UNKNOWN')
            self.assertNotIn('NO', {row.position for row in self.told().values() if row.level == 'URGENT'})


class HarmlessTests(Day):
    """The notices only look: whatever happens to them, orders and exits go on."""

    def stop(self):
        for index in range(50, 52):
            self.app.minute(DAY, index, (19900, 19910, 19890, 19900))
        self.assertEqual((self.app.orders()[-1][1:3], self.app.broker.net()), (('Sell', 4), 0))

    def test_a_look_writes_nothing_and_calls_nothing_of_the_trading_side(self):
        self.begin()
        app = self.app
        refuse = AssertionError('a notice reached the trading side')
        engine, runtime = app.engine, app.bundle.automatic_runtime
        before = app.engine.state, app.broker.requests, len(app.broker._seen)
        targets = [(engine, name) for name in ('_persist', 'fence', 'submit', 'exit_lot', 'cancel', 'quote') if hasattr(engine, name)]
        targets += [
            (runtime, 'pump'),
            (runtime, 'execute'),
            (app.bundle, 'execute'),
            (app.bundle, 'pump'),
            (app.bundle, 'poll_ports'),
            (app.bundle.sinopac_connection, 'snapshot'),
        ]
        targets += [(app.bundle.manual_runtime, 'refresh'), (app.bundle.manual_runtime, 'execute'), (app.bundle.manual_runtime.adapter, 'submit')]
        patches = [patch.object(target, name, side_effect=refuse) for target, name in targets]
        for each in patches:
            each.start()
        try:
            app.clock.value += timedelta(minutes=2)
            app.look()
            app.clock.value += timedelta(hours=5)
            app.look()
        finally:
            for each in patches:
                each.stop()
        self.assertNotIn('NOTICES', {row.subject for row in self.board().notices})  # every part could be read without them
        self.assertEqual((app.engine.state, app.broker.requests, len(app.broker._seen)), before)

    def test_it_waits_for_no_trading_lock(self):
        self.begin()
        app = self.app
        rehearsal.ROUND_DEADLINE, old = 5, rehearsal.ROUND_DEADLINE
        self.addCleanup(setattr, rehearsal, 'ROUND_DEADLINE', old)
        app.clock.value += timedelta(minutes=2)
        with app.bundle.lock, app.engine.lock, app.bundle.alerts.lock, app.bundle.market_terminal.lock, app.bundle.sinopac_connection.lock:
            app.look()  # on its own thread: it would hang
            self.assertEqual(self.board().state, 'RECORDING')

    def test_a_reader_that_fails_is_seen_and_the_stop_is_sent(self):
        self.begin()
        app = self.app
        with patch.object(notices.NoticeRuntime, 'turn', side_effect=KeyError('rehearsal')), self.assertLogs(LOGGER, 'ERROR') as logs:
            self.stop()
            self.assertIn('notice watch failed with KeyError', logs.output[0])
            with patch.object(notices, 'SILENT_SECONDS', 0):
                board = self.board()
            self.assertEqual((board.state, board.code), ('STOPPED', 'notice_thread_stopped'))
        app.run(DAY, self.path, 52, 53)
        self.assertIn('NOTICES', {row.subject for row in self.board().notices if row.code == 'BACKGROUND_FAULT'})

    def test_one_part_that_cannot_be_read_hides_none_of_the_others(self):
        self.begin()
        app = self.app
        app.feed.connected = False
        with patch.object(rehearsal.server.NoticeReader, '_exits', side_effect=KeyError('x')):
            with self.assertLogs('quantlab.trading.runtime.notice_reader', 'ERROR') as logs:
                app.run(DAY, self.path, 50, 52)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('BROKER_DISCONNECTED', self.told())
        self.assertEqual(self.told()['BACKGROUND_FAULT'].subject, 'NOTICES')

    def test_a_disk_that_refuses_the_notices_costs_no_exit(self):
        self.begin()
        app = self.app
        from quantlab.trading.domain.validation import DomainError

        with patch.object(app.bundle.notices.center.store, 'add', side_effect=DomainError('journal_failed')), self.assertLogs(level='ERROR'):
            self.stop()
            self.assertEqual(self.board().state, 'UNSAVED')
            self.assertIn('SIMULATED_EXIT', self.infos())

    def test_the_owner_stopping_is_no_notice(self):
        self.begin()
        self.app.accepted(UiAction.STOP_NEW)
        self.app.run(DAY, self.path, 50, 52)
        self.assertEqual(self.told(), {})


if __name__ == '__main__':
    unittest.main()
