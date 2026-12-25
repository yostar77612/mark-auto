"""Whatever hangs, a stop goes out at once: past the facade of the window, the client of the engine and the engine's places."""

from dataclasses import replace
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import tempfile
from threading import BoundedSemaphore, Event, Lock, Thread, enumerate as threads
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_context_navigation_v2 as navigation
from quantlab.trading.application.alert_contracts import AlertCommand, AlertOperation
from quantlab.trading.application.contracts import ContextNavigationRequest, MarketSeriesQuery, UiAction, UiCommand, UiReceipt
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
from quantlab.trading.application.screener_contracts import ScreenerQuery
from quantlab.trading.application.sector_contracts import SectorGroupsCommand, SectorHistoryQuery, SectorQuery
from quantlab.trading.application.shadow_contracts import ShadowQuery, ShadowView
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.domain.sector_alerts import SectorAlertParams
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import ipc, server
from quantlab.trading.runtime.protocol import Operation, Response

READS = {
    'shadow_record': (ShadowQuery(),),
    'research_strategies': (ResearchStrategyQuery(),),
    'symbol_directory': (),
    'market_status': (),
    'market_preferences': (),
    'order_book': ('TWSE:2330',),
    'sector_board': (SectorQuery(),),
    'sector_history': (SectorHistoryQuery('2026-12-24'),),
    'sector_settings': (),
    'sector_groups': (SectorGroupsCommand(),),
    'screener': (ScreenerQuery(),),
    'screener_settings': (),
    'alerts': (AlertCommand(),),
    'market_series': (MarketSeriesQuery('TWSE:2330'),),
}


WRITES = {
    'select_market_instrument': ('TWSE:2330', '1m'),
    'sector_groups': (SectorGroupsCommand('CREATE', name='x'),),
    'sector_settings': (SectorAlertParams(),),
    'screener': (ScreenerQuery(download_id='TWSE:2330'),),
    'screener_settings': (ScreenerParams(),),
    'alerts': (AlertCommand(AlertOperation.CLEAR),),
}


class Hanging:
    """A read of the engine that answers when it is told to."""

    def __init__(self, answer='old'):
        self.entered, self.release, self.answer = Event(), Event(), answer

    def __call__(self, *_args):
        self.entered.set()
        self.release.wait(20)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FacadeTests(unittest.TestCase):
    def setUp(self):
        self.port = navigation.NavigationStub()
        self.client = navigation.CompositeFacade(self.port, 'local', self.port.facades['local'])

    def ask(self, name, hanging, arguments=None):
        arguments = READS[name] if arguments is None else arguments
        setattr(self.client._connection or self.client._current, name, hanging)
        result = []

        def run():
            try:
                result.append(getattr(self.client, name)(*arguments))
            except DomainError as error:
                result.append(error.code)

        thread = Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(hanging.entered.wait(5))
        self.addCleanup(hanging.release.set)
        return thread, result

    def stop(self):
        """As the window presses it, on a thread of its own: the version from a fresh snapshot, then the command."""
        receipts = []

        def run():
            state = self.client.snapshot()
            receipts.append(self.client.execute(UiCommand(UiAction.STOP_NEW, state.version, context_id=state.context_id, context_epoch=state.context_epoch)))

        thread = Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), 'the stop waits for the read')
        return receipts[0]

    def test_a_stop_goes_out_while_a_read_hangs(self):
        for name in READS:
            with self.subTest(name):
                self.setUp()
                hanging = Hanging()
                thread, result = self.ask(name, hanging)
                self.assertTrue(self.stop().accepted)
                self.assertTrue(thread.is_alive())
                hanging.release.set()
                thread.join(5)
                self.assertEqual(result, ['old'])  # nothing changed meanwhile: the answer is good

    def switch(self):
        return self.client.execute(
            UiCommand(UiAction.SWITCH_CONTEXT, 90, environment=Environment.BROKER_SIMULATION, account_ref='test-stock', context_id='broker', context_epoch=0)
        )

    def test_after_a_switch_the_new_engine_answers_what_was_asked_of_the_old(self):
        for name in READS:
            for old in ('old', DomainError('operation_failed'), EOFError()):  # it is left: neither its answer nor its failure counts
                with self.subTest(name, old=old):
                    self.setUp()
                    setattr(self.port.facades['broker'], name, lambda *_: 'new')
                    hanging = Hanging(old)
                    thread, result = self.ask(name, hanging)
                    self.assertTrue(self.switch().accepted)
                    hanging.release.set()
                    thread.join(5)
                    self.assertEqual(result, ['new'])

    def test_another_selection_of_the_same_engine_object_is_another_engine_for_a_read(self):
        same = self.port.facades['broker'] = self.port.facades['local']
        hanging = Hanging()
        thread, result = self.ask('order_book', hanging)
        same.state = replace(same.state, environment=Environment.BROKER_SIMULATION, account_ref='test-stock')
        request = ContextNavigationRequest('local', 0, 'broker', Environment.BROKER_SIMULATION, 'test-stock')
        self.assertTrue(self.client.navigate_context(request).accepted)
        same.order_book = lambda *_: 'new'
        hanging.release.set()
        thread.join(5)
        self.assertEqual(result, ['new'])

    def test_a_second_change_during_the_second_ask_is_a_conflict_and_a_page_of_an_earlier_read_is_never_asked_of_another_engine(self):
        def replaced(*_):
            self.client._connection = SimpleNamespace(order_book=replaced)
            return 'old'

        self.client._connection = SimpleNamespace(order_book=replaced)
        with self.assertRaises(DomainError) as raised:
            self.client.order_book('TWSE:2330')
        self.assertEqual(raised.exception.code, 'state_conflict')
        self.setUp()
        asked = self.port.facades['broker'].market_series = Hanging('new')
        hanging = Hanging()
        thread, result = self.ask('market_series', hanging, (MarketSeriesQuery('TWSE:2330', offset=500, market_revision=7),))
        self.assertTrue(self.switch().accepted)
        hanging.release.set()
        thread.join(5)
        self.assertEqual((result, asked.entered.is_set()), (['state_conflict'], False))

    def test_a_stop_goes_out_while_a_change_hangs(self):
        for name, arguments in WRITES.items():
            with self.subTest(name):
                self.setUp()
                hanging = Hanging()
                thread, result = self.ask(name, hanging, arguments)
                began = monotonic()
                self.assertTrue(self.stop().accepted)
                self.assertLess(monotonic() - began, 1)
                hanging.release.set()
                thread.join(5)
                self.assertEqual(result, ['old'])

    def test_changes_keep_their_order_and_an_engine_is_not_left_before_it_answered_one(self):
        for name, arguments in WRITES.items():
            with self.subTest(name):
                self.setUp()
                order, hanging = [], Hanging()
                old, new = self.port.facades['local'], self.port.facades['broker']
                thread, _ = self.ask(name, hanging, arguments)
                receipts, second = [], []
                switching = Thread(target=lambda: receipts.append(self.switch()), daemon=True)
                switching.start()
                switching.join(0.1)
                self.assertTrue(switching.is_alive())
                self.assertIs(self.client._current, old)  # still selected: the change is under way there
                setattr(old, name, lambda *_: order.append('old'))
                setattr(new, name, lambda *_: order.append('new'))
                later = Thread(target=lambda: second.append(getattr(self.client, name)(*arguments)), daemon=True)
                later.start()
                later.join(0.05)
                self.assertEqual(order, [])  # it waits for the first
                hanging.release.set()
                for worker in (thread, switching, later):
                    worker.join(5)
                self.assertTrue(receipts[0].accepted)
                self.assertEqual(len(order), 1)
                getattr(self.client, name)(*arguments)
                self.assertEqual(order[-1], 'new')  # left only then, and never asked again

    def test_a_stop_cancels_a_switch_that_waits_for_a_change(self):
        hanging = Hanging()
        self.ask('select_market_instrument', hanging, WRITES['select_market_instrument'])
        receipts = []
        switching = Thread(target=lambda: receipts.append(self.switch()), daemon=True)
        switching.start()
        switching.join(0.1)
        self.assertTrue(self.stop().accepted)
        hanging.release.set()
        switching.join(5)
        self.assertFalse(receipts[0].accepted)
        self.assertEqual([command.action for command in self.port.facades['local'].commands], [UiAction.STOP_NEW])

    def test_a_stop_goes_out_while_a_switch_reads_the_version_of_the_engine_it_leaves(self):
        current, real = self.port.facades['local'], self.port.facades['local'].snapshot
        hanging = Hanging(current.state)
        current.snapshot = hanging
        receipts = []
        switching = Thread(target=lambda: receipts.append(self.switch()), daemon=True)
        switching.start()
        self.assertTrue(hanging.entered.wait(5))
        current.snapshot = real
        self.assertTrue(self.stop().accepted)
        hanging.release.set()
        switching.join(5)
        self.assertFalse(receipts[0].accepted)

    def test_a_snapshot_asks_again_when_the_context_was_changed_meanwhile(self):
        hanging, states = Hanging(self.port.facades['local'].state), []
        self.port.facades['local'].snapshot = hanging
        reader = Thread(target=lambda: states.append(self.client.snapshot()), daemon=True)
        reader.start()
        self.assertTrue(hanging.entered.wait(5))
        request = ContextNavigationRequest('local', 0, 'broker', Environment.BROKER_SIMULATION, 'test-stock')
        self.assertTrue(self.client.navigate_context(request).accepted)
        hanging.release.set()
        reader.join(5)
        self.assertEqual((states[0].context_id, states[0].context_epoch), ('broker', 1))

    def test_after_a_new_connection_that_one_answers(self):
        self.client._connection = SimpleNamespace()
        hanging = Hanging()
        thread, result = self.ask('shadow_record', hanging)
        with self.client._lock:
            self.client._connection = SimpleNamespace(shadow_record=lambda query: 'new')  # as _sinopac does it
        hanging.release.set()
        thread.join(5)
        self.assertEqual((result, self.client.shadow_record(ShadowQuery())), (['new'], 'new'))


class ClientTests(unittest.TestCase):
    """Each request has a connection of its own, and the engine a thread for each: nothing queues behind a slow one."""

    def test_a_stop_reaches_the_engine_while_its_answer_to_a_read_hangs(self):
        hanging, stopped = Hanging(ShadowView('ES10', 'OFFLINE')), []

        def dispatch(bundle, request, executed=None):
            if request.operation is Operation.SHADOW_RECORD:
                return Response(request.request_id, shadow=hanging())
            stopped.append(request.command.action)
            return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''))

        with tempfile.TemporaryDirectory() as folder:
            family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
            address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else str(Path(folder) / 's')
            key, listener = os.urandom(32), Listener(address, family=family)
            handlers = server._Handlers(SimpleNamespace(), key)

            def accept():
                for _ in range(2):
                    handlers.start(listener.accept())

            Thread(target=accept, daemon=True).start()
            session = ipc.Session(address, family, key, os.getpid())
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', return_value=session):
                facade, boards = ipc.IpcFacade(Path(folder)), []
                reader = Thread(target=lambda: boards.append(facade.shadow_record(ShadowQuery())), daemon=True)
                reader.start()
                self.assertTrue(hanging.entered.wait(5))
                began = monotonic()
                self.assertTrue(facade.execute(UiCommand(UiAction.STOP_NEW, 1)).accepted)
                self.assertLess(monotonic() - began, 5)
                self.assertEqual((stopped, reader.is_alive()), ([UiAction.STOP_NEW], True))
                hanging.release.set()
                reader.join(5)
                handlers.join()
            listener.close()
        self.assertEqual(boards, [ShadowView('ES10', 'OFFLINE')])


class OldHandlers(server._Handlers):
    """As up to 0.4: 8 places for all requests, and a connection too many is closed unread."""

    def __init__(self, bundle, key):
        super().__init__(bundle, key)
        self.slots = BoundedSemaphore(8)
        self.shares = {name: BoundedSemaphore(99) for name in self.shares}

    def start(self, connection):
        if self.slots._value:
            super().start(connection)
        else:
            connection.close()


class Engine:
    """The real handlers behind a real pipe; what hangs is up to the test."""

    def __init__(self, folder, state, handlers=server._Handlers):
        self.root, self.state = Path(folder), state
        self.release, self.lock, self.asked, self.stops, self.peak, self.active = Event(), Lock(), [], [], 0, 0
        self.hangs = lambda request: server._share(request) == 'read'
        family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
        address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else str(self.root / 's')
        self.listener = Listener(address, family=family, backlog=64)
        self.session = ipc.Session(address, family, os.urandom(32), os.getpid())
        self.handlers, self.closed = handlers(self, self.session.key), False
        self.acceptor = Thread(target=self.accept, daemon=True)
        self.acceptor.start()

    def accept(self):
        while not self.closed:
            try:
                connection = self.listener.accept()
            except (OSError, EOFError):
                continue
            if self.closed:
                connection.close()
            else:
                self.handlers.start(connection)

    def dispatch(self, request):
        with self.lock:
            self.asked.append(request)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.hangs(request):
                self.release.wait(30)
            if request.command is not None:
                self.stops.append(request.command.action)
                return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''))
            if request.operation is Operation.SNAPSHOT:
                return Response(request.request_id, state=self.state)
            if request.operation is Operation.MARKET_SELECT:
                return Response(request.request_id, receipt=UiReceipt(True, 'completed', '', 'LIVE'))
            return Response(request.request_id, shadow=ShadowView('ES10', self.state.environment.value), market_selected=self.state.environment.value)
        finally:
            with self.lock:
                self.active -= 1

    def close(self):
        self.release.set()
        self.closed = True
        try:
            with Client(self.session.address, family=self.session.family):
                pass
        except (OSError, EOFError):
            pass
        self.acceptor.join(5)
        self.handlers.join()
        self.listener.close()


class PlacesTests(unittest.TestCase):
    """CompositeFacade, IpcFacade and the engine's handlers together."""

    def setUp(self):
        self.port, self.engines, self.workers = navigation.NavigationStub(), {}, []
        engines = self.engines
        for target, name, value in (
            (server, '_dispatch', lambda engine, request, executed=None: engine.dispatch(request)),
            (ipc, 'read_session', lambda root: engines[root].session),
        ):
            replaced = patch.object(target, name, value)
            replaced.start()
            self.addCleanup(replaced.stop)
        self.addCleanup(lambda workers=self.workers: [worker.join(10) for worker in workers])  # after the engines are closed

    def start(self, handlers=server._Handlers):
        for name, stub in tuple(self.port.facades.items()):
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            engine = Engine(folder.name, stub.snapshot(), handlers)
            self.addCleanup(engine.close)
            self.engines[engine.root] = engine
            self.port.facades[name] = ipc.IpcFacade(engine.root, environment=engine.state.environment, account_ref=engine.state.account_ref)
        self.client = navigation.CompositeFacade(self.port, 'local', self.port.facades['local'])
        self.local, self.broker = self.engines.values()

    def again(self, handlers=server._Handlers):
        self.doCleanups()
        self.setUp()
        self.start(handlers)

    def ask(self, count, operation=None):
        """count requests at once, each on a thread of its own as the panels send them."""
        results = []

        def run():
            try:
                results.append((operation or (lambda: self.client.shadow_record(ShadowQuery())))())
            except (DomainError, OSError, EOFError) as error:
                results.append(getattr(error, 'code', type(error).__name__))

        workers = [Thread(target=run, daemon=True) for _ in range(count)]
        self.workers += workers
        for worker in workers:
            worker.start()
        return results

    def until(self, condition):
        deadline = monotonic() + 10
        while not condition():
            self.assertLess(monotonic(), deadline)
            sleep(0.005)

    def stop(self, engine=None):
        engine = engine or self.local
        before, began = len(engine.stops), monotonic()
        state = self.client.snapshot()
        receipt = self.client.execute(UiCommand(UiAction.STOP_NEW, state.version, context_id=state.context_id, context_epoch=state.context_epoch))
        self.assertTrue(receipt.accepted, receipt)
        self.assertLess(monotonic() - began, 1)
        self.assertEqual(engine.stops[before:], [UiAction.STOP_NEW])  # it arrived, and once

    def unlimited(self):
        """An earlier desktop: nothing holds its reads back."""
        for facade in self.port.facades.values():
            facade.desk = SimpleNamespace(enter=lambda request: None)

    def test_a_stop_arrives_at_once_however_many_reads_hang(self):
        for handlers in (server._Handlers, OldHandlers):
            for count in (1, 7, 8, 20):
                with self.subTest(handlers.__name__, count=count):
                    self.again(handlers)
                    results = self.ask(count)
                    self.until(lambda: self.local.active == min(count, 4))
                    self.stop()
                    self.assertEqual((self.local.active, results), (min(count, 4), []))
                    self.local.release.set()
                    self.until(lambda: len(results) == count)
                    self.assertEqual({view.state for view in results}, {'LOCAL'})  # all answered, those that waited too

    def test_the_reads_of_an_earlier_desktop_fill_only_their_own_share(self):
        for count in (1, 7, 8, 20):
            with self.subTest(count=count):
                self.again()
                self.unlimited()
                results = self.ask(count)
                self.until(lambda: self.local.active == min(count, 8) and len(results) == max(0, count - 8))
                self.assertEqual(results, ['engine_busy'] * max(0, count - 8))  # told so, not cut off
                self.stop()

    def test_hanging_work_and_snapshots_leave_the_places_of_a_stop_alone(self):
        self.start()
        research = UiCommand(UiAction.RESEARCH, 1)
        self.local.hangs = lambda request: request.command is not None and request.command.action is UiAction.RESEARCH
        results = self.ask(20, lambda: self.port.facades['local'].execute(research))
        self.until(lambda: self.local.active == 4 and len(results) == 16)
        self.assertEqual(set(results), {'engine_busy'})
        self.assertEqual(sum(request.command is not None for request in self.local.asked), 4)  # busy is: not executed
        self.stop()
        self.local.hangs = lambda request: request.command is None
        self.ask(20)
        self.ask(20, self.port.facades['local'].snapshot)
        self.until(lambda: self.local.active == 4 + 4 + 4)
        began = monotonic()
        self.assertTrue(self.client.execute(UiCommand(UiAction.STOP_NEW, 90)).accepted)
        self.assertLess(monotonic() - began, 1)

    def test_a_read_given_up_keeps_its_place_until_the_engine_is_done_with_it(self):
        for handlers in (server._Handlers, OldHandlers):
            with self.subTest(handlers.__name__):
                self.again(handlers)
                with patch.object(ipc, '_ANSWER_SECONDS', 0.3):
                    for _ in range(4):  # the panels ask again and again
                        results = self.ask(6)
                        self.until(lambda: len(results) == 6)
                        self.assertLessEqual(set(results), {'outcome_unknown', 'engine_busy'})
                    self.assertEqual(self.local.peak, 4)
                self.stop()
                self.local.release.set()
                self.until(lambda: not any(thread.name == 'markauto-late-answer' for thread in threads()))
                self.assertEqual(self.client.shadow_record(ShadowQuery()).state, 'LOCAL')

    def test_a_change_that_hangs_leaves_room_for_reads_and_a_stop(self):
        self.start(OldHandlers)
        with patch.object(ipc, '_ANSWER_SECONDS', 0.3):
            for _ in range(3):
                results = self.ask(1, lambda: self.client.select_market_instrument('TWSE:2330'))
                self.until(lambda: results)
        self.ask(20)
        self.until(lambda: self.local.active == 5)
        self.stop()
        self.assertEqual(sum(request.operation is Operation.MARKET_SELECT for request in self.local.asked), 1)

    def test_switching_context_with_reads_hanging_and_then_stopping(self):
        self.start()
        self.broker.release.set()
        results = self.ask(20)
        self.until(lambda: self.local.active == 4)
        request = ContextNavigationRequest('local', 0, 'broker', Environment.BROKER_SIMULATION, 'test-stock')
        began = monotonic()
        self.assertTrue(self.client.navigate_context(request).accepted)
        self.assertLess(monotonic() - began, 1)
        self.stop(self.broker)
        self.assertEqual(self.local.stops, [])
        self.local.release.set()
        self.until(lambda: len(results) == 20)
        self.assertEqual({view.state for view in results}, {'BROKER_SIMULATION'})

    def test_closing_with_reads_hanging_takes_no_longer_and_leaves_no_thread(self):
        self.start()
        self.ask(20)
        self.until(lambda: self.local.active == 4)
        self.assertTrue(all(thread.daemon for thread in threads() if thread.name.startswith('markauto-')))  # the desktop does not wait for them
        began = monotonic()
        with self.assertRaises(DomainError):  # as before: the engine says so, and ends
            self.local.handlers.join()
        self.assertLess(monotonic() - began, 4)
        self.local.release.set()
        for worker in self.workers:
            worker.join(5)
        self.local.handlers.join()
        self.assertFalse(self.local.handlers.threads)
        self.assertFalse(any(worker.is_alive() for worker in self.workers))


if __name__ == '__main__':
    unittest.main()
