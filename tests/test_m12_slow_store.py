"""A K-line store, a history sync or a broker subscription that takes long holds back no stop, no snapshot and no exit."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_m2_automatic_runtime as automatic
import test_manual_runtime_integration as built
from quantlab.trading.application.contracts import MarketSeriesQuery, UiAction, UiCommand, UiReceipt
from quantlab.trading.application.market_settings import MarketDataSettings
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.bootstrap import Beside
from quantlab.trading.runtime.protocol import Operation
from quantlab.trading.runtime.server import _coordinate

INDEX = 'INDEX:IX0001'
LIMIT = 1.0


def bar(start, key=INDEX, price='100'):
    value, start = Decimal(price), start.replace(second=0)
    return LiveBar(key, start, start + timedelta(minutes=1), start.date(), 'DAY', value, value, value, value, 2, final=True)


class Slow:
    """A call that begins and does not end before it is told to."""

    def __init__(self, real):
        self.real, self.entered, self.release = real, Event(), Event()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.release.wait(20)
        return self.real(*args, **kwargs)


class SlowStoreTests(unittest.TestCase):
    def setUp(self):
        self.host = built.ManualRuntimeIntegrationTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        self.host.ready()
        self.bundle = self.host.bundle
        self.market, self.store = self.bundle.market_terminal, self.bundle.kline_store
        self.session = self.bundle.sinopac_connection.session
        self.session.subscribe = self.session.unsubscribe = lambda item: None
        self.session.subscribe_bidask = self.session.unsubscribe_bidask = lambda item: None
        self.session.history = lambda instrument, start, end: ()
        self.session.tick_stream = SimpleNamespace(lag=lambda instrument_id: timedelta(0))
        self.now = datetime(2026, 10, 30, 2, tzinfo=timezone.utc)  # 10:00 in Taipei
        self.market.now = lambda: self.now
        self.market.active = True
        self.market.connected()
        self.store.upsert(tuple(bar(self.now - timedelta(minutes=back)) for back in range(1, 60)))
        self.pending = [Tick(INDEX, Decimal('101'), 1, self.now, self.now, self.now.date())]
        self.session.drain_ticks = lambda limit: [self.pending.pop() for _ in range(len(self.pending))]
        self.market.poll()
        self.host.state()

    @contextmanager
    def held(self, name):
        """One of the ways the store, or what waits for it, is busy; every one of them really holds its lock."""
        store, history = self.store, self.bundle.market_history
        if name in ('minute chart', 'daily chart'):
            target, attribute = store, '_decoded_rows' if name == 'minute chart' else 'read_daily'
            if name == 'daily chart':
                target, attribute = store.daily, 'observed_revisions'  # read_daily asks the connection under the lock
            store._forget_decoded()
            work = lambda: self.market.series(MarketSeriesQuery(INDEX, '1m' if name == 'minute chart' else '1d'))
        elif name == 'import':
            target, attribute = store.daily, 'import_daily'
            work = lambda: store.import_daily(None)
        elif name == 'end of the full check':
            target, attribute = store, '_record_open'
            store._checking = True
            work = store._run_background_check
        else:  # the sync publishes what it fetched under its own lock, which the terminal needs for its state
            target, attribute = store, 'mark_coverage'

            def work():
                with history._condition:
                    store.mark_coverage(INDEX, self.now - timedelta(days=1), self.now)

        real = getattr(target, attribute)
        slow = Slow((lambda batch: None) if name == 'import' else real)
        with patch.object(target, attribute, slow):
            thread = Thread(target=work, daemon=True)
            thread.start()
            self.assertTrue(slow.entered.wait(5))
            try:
                yield
                self.assertTrue(thread.is_alive())
            finally:
                slow.release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())

    BUSY = ('minute chart', 'daily chart', 'import', 'end of the full check', 'history sync')

    def test_stops_and_snapshots_answer_at_once_while_the_store_is_busy(self):
        for name in self.BUSY:
            with self.subTest(name), self.held(name):
                for action in (UiAction.STOP_NEW, UiAction.CANCEL_ENTRIES, UiAction.FLATTEN):
                    waiting = Thread(target=self.host.state, daemon=True)  # the every-second snapshot is under way
                    waiting.start()
                    began, reached = monotonic(), []
                    execute = self.bundle.execute

                    def reaching(command):
                        receipt = execute(command)
                        reached.append(monotonic() - began)
                        return receipt

                    with patch.object(self.bundle, 'execute', reaching):
                        version = self.host.state().version
                        answer = self.host.request(
                            Operation.COMMAND, UiCommand(action, version, environment=Environment.BROKER_SIMULATION, account_ref=self.host.alias)
                        )
                    self.assertLess(reached[0], LIMIT, action)
                    self.assertIsNotNone(answer.state)
                    self.assertNotEqual(answer.receipt.code, 'operation_failed')
                    if action is not UiAction.FLATTEN:  # the fixture has nothing to flatten: the refusal is what it answers
                        self.assertTrue(answer.receipt.accepted, answer.receipt)
                    waiting.join(5)
                self.assertTrue(self.bundle.engine.state.stopped)

    def test_the_trading_loop_goes_on_while_the_store_is_busy(self):
        for name in self.BUSY:
            with self.subTest(name), self.held(name):
                rounds = []
                self.now += timedelta(minutes=1)
                self.pending[:] = [Tick(INDEX, Decimal('102'), 1, self.now, self.now, self.now.date())]  # ends a minute, which is written
                with patch.object(self.bundle, 'pump', lambda: rounds.append(monotonic())):
                    began = monotonic()
                    _coordinate(self.bundle, built.Rounds(*[lambda: None] * 5))
                self.assertEqual(len(rounds), 5)
                self.assertLess(rounds[0] - began, LIMIT)
                self.assertLess(rounds[-1] - rounds[0], 0.3)  # only the first round waits, and not for long
            self.until(lambda: not self.waiting('markauto-market-poll'))

    def waiting(self, name):
        from threading import enumerate as threads

        return any(thread.name == name for thread in threads())

    def until(self, condition):
        deadline = monotonic() + 10
        while not condition():
            self.assertLess(monotonic(), deadline)
            sleep(0.01)

    def test_an_earlier_quote_is_shown_with_its_time_and_never_as_live(self):
        quote = lambda state: next(view for view in state.market_watch if view.instrument_id == INDEX)
        before = self.host.state()
        self.assertEqual((quote(before).price, quote(before).health.freshness, before.market_connection), (Decimal('101'), 'LIVE', 'CONNECTED'))
        with self.held('import'):
            received = self.now
            for seconds, freshness in ((5, 'LIVE'), (30, 'DELAYED'), (90, 'STOPPED')):
                self.now = received + timedelta(seconds=seconds)
                state = self.host.state()
                self.assertEqual((quote(state).price, quote(state).received_at, quote(state).health.freshness), (Decimal('101'), received, freshness))
                self.assertEqual(state.market_health.has_warning, True)
                self.assertEqual({row.freshness for row in state.market_health.instruments}, {view.health.freshness for view in state.market_watch})
            self.now = received + timedelta(seconds=5)
            self.session.connected = False
            state = self.host.state()
            self.assertEqual(quote(state).health.freshness, 'STOPPED')
            self.session.connected = True

    def test_without_an_earlier_round_the_quotes_are_unknown_and_not_invented(self):
        self.bundle.market_seen = None
        with self.held('import'):
            state = self.host.state()
        self.assertEqual({(view.price, view.health.freshness) for view in state.market_watch}, {(None, 'UNKNOWN')})

    def test_a_snapshot_shows_what_the_terminal_shows(self):
        rng = random.Random(20261225)
        keys = tuple(f'TWSE:{number}' for number in range(2300, 2306))
        self.store.upsert(tuple(bar(self.now - timedelta(days=1), key) for key in keys))
        for number in range(120):
            action = rng.choice(('tick', 'store', 'watch', 'select', 'clock', 'fail', 'poll', 'lost'))
            if action == 'tick':
                key = rng.choice((INDEX, *self.market.subscriptions))
                self.pending.append(Tick(key, Decimal(rng.randrange(50, 150)), 1, self.now, self.now, self.now.date()))
                self.market.poll()
            elif action == 'store':
                self.store.upsert((bar(self.now - timedelta(minutes=rng.randrange(1, 3000)), rng.choice(keys), str(rng.randrange(50, 150))),))
            elif action == 'watch':
                self.market.set_watchlist(tuple(rng.sample(keys, rng.randrange(0, 5))))
            elif action == 'select':
                self.market.select(rng.choice((INDEX, *keys)))
            elif action == 'clock':
                self.now += timedelta(seconds=rng.choice((1, 15, 61, 3600)))
            elif action == 'fail':
                self.market.poll_failed('operation_failed')
            elif action == 'lost':
                self.session.connected = not self.session.connected
            else:
                self.market.poll()
            with patch.object(
                self.bundle.market_beside, 'run', side_effect=lambda work, seconds: Beside('exact').run(work, 20)
            ):  # however busy this computer is
                state = self.host.state()
            views = self.market.views()
            with self.subTest(round=number, action=action):
                self.assertEqual(state.market_watch, views)
                self.assertEqual((state.market_health, state.market_revision), (self.market.health(views), self.market.market_revision))
                self.assertEqual(state.watchlist, self.market.watchlist)

    def test_the_lock_of_the_terminal_is_free_while_a_chart_or_the_quote_table_reads_the_store(self):
        def free():
            taken = []
            thread = Thread(target=lambda: taken.append(self.market.lock.acquire(timeout=1)) or taken[0] and self.market.lock.release())
            thread.start()
            thread.join()
            return taken[0]

        seen = []
        for name in ('read_cached', 'read_daily', 'read_watched', 'last_bar', 'instrument_ids'):
            real = getattr(self.store, name)

            def reading(*args, _real=real, _name=name, **kwargs):
                seen.append((_name, free()))
                return _real(*args, **kwargs)

            patcher = patch.object(self.store, name, reading)
            patcher.start()
            self.addCleanup(patcher.stop)
        for period in ('1m', '5m', '1d', '1w'):
            self.market.series(MarketSeriesQuery(INDEX, period))
        self.market.views()
        self.market.select(INDEX)
        self.market.connected()
        self.now += timedelta(hours=5)  # after the close the poll asks for the last stored minute
        self.market._ticks.clear()
        self.market.poll()
        self.assertEqual({name for name, _ in seen}, {'read_cached', 'read_daily', 'read_watched', 'last_bar', 'instrument_ids'})
        self.assertEqual([name for name, was_free in seen if not was_free], [])

    def test_no_lock_of_a_command_is_held_while_a_snapshot_looks_at_the_market(self):
        look, free = self.bundle._look_at_market, []

        def take(lock, taken):
            with lock:
                taken.set()

        def looking():
            for lock in (self.bundle.lock, self.bundle.engine.lock, self.bundle.sinopac_connection.lock):
                taken = Event()
                Thread(target=take, args=(lock, taken), daemon=True).start()
                free.append(taken.wait(0.09))  # the snapshot goes on without the market a little later
            look()

        with patch.object(self.bundle, '_look_at_market', looking):
            self.host.state()
        self.assertEqual(free, [True] * 3)

    def test_a_failed_poll_is_reported_without_waiting_and_the_next_poll_applies_it_first(self):
        taken, release = Event(), Event()

        def hold():
            with self.market.lock:
                taken.set()
                release.wait(10)

        self.now += timedelta(minutes=1)
        self.pending[:] = [Tick(INDEX, Decimal('102'), 1, self.now, self.now, self.now.date())]
        self.market.poll()
        self.assertFalse(self.market._minutes[INDEX].bar.incomplete)
        holder = Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(taken.wait(5))
        began = monotonic()
        self.bundle.market_failed('operation_failed')
        self.assertLess(monotonic() - began, 0.5)
        self.assertTrue(self.bundle.automatic_runtime.gap)
        release.set()
        holder.join(5)
        self.now += timedelta(minutes=1)
        self.market.poll()
        self.assertNotEqual(self.store.last_bar(INDEX).close, Decimal('102'))  # that minute may lack a trade
        self.assertTrue(self.market._minutes[INDEX].bar.incomplete)

    def test_a_poll_that_fails_late_is_still_a_gap_for_trading(self):
        slow = Slow(lambda: (_ for _ in ()).throw(DomainError('kline_store_unavailable')))
        gaps, automatic_runtime = [], self.bundle.automatic_runtime
        automatic_runtime.gap = False

        def pump():
            gaps.append(automatic_runtime.gap)
            automatic_runtime.gap = False

        def let_go():
            slow.release.set()
            self.until(lambda: not self.waiting('markauto-market-poll'))

        with (
            patch.object(self.market, 'poll', slow),
            patch.object(automatic_runtime, 'pump', pump),
            self.assertLogs('quantlab.trading.runtime.server', 'ERROR'),
        ):
            _coordinate(self.bundle, built.Rounds(lambda: None, lambda: None, let_go))
        self.assertEqual(gaps, [False, False, True])

    def test_a_watchlist_change_that_waits_for_the_broker_holds_back_no_stop_and_changes_keep_their_order(self):
        slow = Slow(lambda watches: None)
        version = self.host.state().version
        save = UiCommand(UiAction.SAVE_SETTINGS, version, watchlist=())
        receipts = []
        with patch.object(self.market, 'set_watchlist', slow):
            changes = [Thread(target=lambda: receipts.append(self.bundle.execute(save)), daemon=True) for _ in range(2)]
            changes[0].start()
            self.assertTrue(slow.entered.wait(5))
            changes[1].start()  # reviewed at the same version: only one of them may count
            began = monotonic()
            self.assertTrue(self.bundle.execute(UiCommand(UiAction.STOP_NEW, self.host.state().version)).accepted)
            self.assertLess(monotonic() - began, LIMIT)
            slow.release.set()
            for change in changes:
                change.join(5)
        self.assertEqual([receipt.code for receipt in receipts], ['completed', 'state_conflict'])


class SlowConnectionTests(unittest.TestCase):
    def test_a_market_connection_that_is_being_made_holds_back_no_stop(self):
        """The local engine's own connection subscribes under its lock."""
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from quantlab.trading.runtime.bootstrap import build_runtime
        from quantlab.trading.runtime.config import RuntimeLaunch

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bundle = build_runtime(RuntimeLaunch(Path(folder.name)))
        self.addCleanup(bundle.close)
        settings = MarketDataSettings(Environment.BROKER_SIMULATION, enabled=True)
        self.assertTrue(bundle.execute(UiCommand(UiAction.SAVE_MARKET_DATA_SETTINGS, bundle.snapshot().version, market_data_settings=settings)).accepted)
        slow = Slow(lambda session: None)
        bundle.market_connection.on_connected = slow
        bundle.market_connection.factory = lambda *_: SimpleNamespace(
            connect=lambda: None, disconnect=lambda: None, connected=True, quote_details=lambda key: {}, drain_ticks=lambda n: ()
        )
        self.assertTrue(bundle.execute(UiCommand(UiAction.CONNECT_MARKET_DATA, bundle.snapshot().version)).accepted)
        self.assertTrue(slow.entered.wait(5))
        blocked = Thread(target=lambda: bundle.execute(UiCommand(UiAction.DISCONNECT_MARKET_DATA, bundle.snapshot().version)), daemon=True)
        blocked.start()
        began = monotonic()
        state = bundle.snapshot()
        self.assertEqual(state.market_connection, 'CONNECTING')
        self.assertIsInstance(receipt := bundle.execute(UiCommand(UiAction.STOP_NEW, state.version)), UiReceipt)
        self.assertTrue(receipt.accepted)
        self.assertLess(monotonic() - began, LIMIT)
        slow.release.set()
        blocked.join(5)
        self.assertFalse(blocked.is_alive())


class SlowStoreExitTests(unittest.TestCase):
    """The order that reaches the fake SDK, from the real loop with an open position."""

    def test_a_stop_loss_is_sent_at_once_while_the_store_is_busy(self):
        case = automatic.HeldSettingsFileTests()
        self.addCleanup(case.doCleanups)
        case.open_position()
        store, entered, release = case.bundle.kline_store, Event(), Event()

        def hold():
            with store._lock:
                entered.set()
                release.wait(20)

        case.fall_through_the_stop()
        before = case.placed()
        holder = Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 5)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(5))
        began = monotonic()
        case.trade()
        self.assertEqual(case.placed(), before + 1)
        self.assertLess(monotonic() - began, LIMIT)
        self.assertTrue(holder.is_alive())


class BesideTests(unittest.TestCase):
    def test_one_piece_at_a_time_and_nobody_waits_for_a_late_one(self):
        beside, slow, order = Beside('fixture'), Slow(lambda: order.append('late')), []
        self.assertEqual(beside.run(lambda: 1, 5).result(), 1)
        self.assertIsNone(beside.run(slow, 0.05))
        began = monotonic()
        self.assertIsNone(beside.run(lambda: order.append('never'), 5))
        self.assertLess(monotonic() - began, 1)
        slow.release.set()
        deadline = monotonic() + 5
        while beside.run(lambda: order.append('next'), 5) is None:
            self.assertLess(monotonic(), deadline)
        self.assertEqual(order, ['late', 'next'])
        with self.assertRaises(ZeroDivisionError):
            beside.run(lambda: 1 / 0, 5).result()


if __name__ == '__main__':
    unittest.main()
