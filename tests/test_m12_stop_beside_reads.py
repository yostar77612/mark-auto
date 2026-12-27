"""Whatever hangs, a stop goes out at once: past the facade of the window, the client of the engine and the engine's places."""

from dataclasses import replace
from decimal import Decimal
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
from quantlab.trading.application.manual_contracts import ManualOrderForm, ManualScope
from quantlab.trading.application.notice_contracts import NoticeBoard, NoticeQuery
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
from quantlab.trading.application.screener_contracts import ScreenerQuery
from quantlab.trading.application.sector_contracts import SectorGroupsCommand, SectorHistoryQuery, SectorQuery
from quantlab.trading.application.shadow_contracts import ShadowQuery, ShadowView
from quantlab.trading.domain.models import Environment, Side
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.domain.sector_alerts import SectorAlertParams
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import ipc, server
from quantlab.trading.runtime.protocol import Operation, Response

READS = {
    'notices': (NoticeQuery(),),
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
            if name == 'notices':
                continue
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

    def test_an_answer_of_the_engine_left_meanwhile_is_not_taken_for_one_of_the_new(self):
        for old in ('old', DomainError('operation_failed'), EOFError()):
            with self.subTest('notices', old=old):
                self.setUp()
                asked = self.port.facades['broker'].notices = Hanging('new')
                hanging = Hanging(old)
                thread, result = self.ask('notices', hanging)
                receipt = self.client.execute(
                    UiCommand(
                        UiAction.SWITCH_CONTEXT, 90, environment=Environment.BROKER_SIMULATION, account_ref='test-stock', context_id='broker', context_epoch=0
                    )
                )
                self.assertTrue(receipt.accepted, receipt)
                hanging.release.set()
                thread.join(5)
                self.assertEqual((result, asked.entered.is_set()), (['state_conflict'], False))
                self.port.facades['broker'].notices = lambda *_: 'new'
                self.assertEqual(self.client.notices(NoticeQuery()), 'new')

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

    def test_a_new_broker_connection_is_not_taken_up_before_a_change_is_answered(self):
        old = self.client._connection = navigation.ViewStub(Environment.BROKER_SIMULATION, 'test-stock', 1, 'OLD')
        new = navigation.ViewStub(Environment.LIVE, 'live-stock', 1, 'NEW')
        opened = Event()
        self.port.open_sinopac = lambda environment: opened.set() or new
        hanging = Hanging()
        writing, _ = self.ask('select_market_instrument', hanging, WRITES['select_market_instrument'])
        view = self.client.snapshot().sinopac_connection
        settings = SimpleNamespace(environment=Environment.LIVE)
        old_execute = old.execute

        def disconnect(command):
            old.state = replace(old.state, sinopac_connection=replace(old.state.sinopac_connection, phase='DISCONNECTED'))
            return old_execute(command)

        old.execute = disconnect
        command = UiCommand(
            UiAction.SAVE_AND_CONNECT_SINOPAC, 90, sinopac_settings=settings, connection_revision=view.revision, connection_generation=view.generation
        )
        connecting = Thread(target=lambda: self.client.execute(command), daemon=True)
        connecting.start()
        self.assertTrue(opened.wait(5))
        connecting.join(0.1)
        self.assertIs(self.client._connection, old)
        hanging.release.set()
        writing.join(5)
        connecting.join(5)
        self.assertIs(self.client._connection, new)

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

    def test_an_answer_of_a_replaced_connection_is_not_taken_either(self):
        self.client._connection = SimpleNamespace()
        hanging = Hanging()
        thread, result = self.ask('notices', hanging)
        asked = Hanging('new')
        with self.client._lock:
            self.client._connection = SimpleNamespace(notices=asked)  # as _sinopac does it
        hanging.release.set()
        thread.join(5)
        self.assertEqual((result, asked.entered.is_set()), (['state_conflict'], False))
        with self.client._lock:
            self.client._connection = SimpleNamespace(notices=lambda query: 'new')
        self.assertEqual((result, self.client.notices(NoticeQuery())), (['state_conflict'], 'new'))


class ClientTests(unittest.TestCase):
    """Each request has a connection of its own, and the engine a thread for each: nothing queues behind a slow one."""

    def _assert_stop_beside_hanging_read(self, operation, field, expected, read):
        hanging, stopped = Hanging(expected), []

        def dispatch(bundle, request, executed=None):
            if request.operation is operation:
                return Response(request.request_id, **{field: hanging()})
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
                reader = Thread(target=lambda: boards.append(read(facade)), daemon=True)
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
        if isinstance(expected, NoticeBoard):
            self.assertEqual(len(boards), 1)
            self.assertEqual(replace(boards[0], engine='', run=''), expected)
            self.assertEqual(boards[0].engine, facade.notice_source())
            self.assertTrue(boards[0].engine)
            self.assertEqual(boards[0].run, ipc._run_token(ipc._session_identity(session)))
            self.assertTrue(boards[0].run)
        else:
            self.assertEqual(boards, [expected])

    def test_a_stop_reaches_the_engine_while_its_answer_to_a_read_hangs(self):
        self._assert_stop_beside_hanging_read(
            Operation.SHADOW_RECORD, 'shadow', ShadowView('ES10', 'OFFLINE'), lambda facade: facade.shadow_record(ShadowQuery())
        )

    def test_a_stop_reaches_the_engine_while_its_answer_to_the_notices_hangs(self):
        self._assert_stop_beside_hanging_read(Operation.NOTICES, 'notices', NoticeBoard('RECORDING'), lambda facade: facade.notices(NoticeQuery()))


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

    def refused(self, command):
        """What the engine says to it: '' when it was let in."""
        try:
            self.port.facades['local'].execute(command)
        except DomainError as error:
            return error.code
        return ''

    def test_hanging_research_leaves_every_other_command_its_place(self):
        self.start()
        self.local.hangs = lambda request: request.command is not None and request.command.action is UiAction.RESEARCH
        results = self.ask(20, lambda: self.port.facades['local'].execute(UiCommand(UiAction.RESEARCH, 1)))
        self.until(lambda: self.local.active == 4 and len(results) == 16)
        self.assertEqual(set(results), {'engine_busy'})
        self.assertEqual(sum(request.command is not None for request in self.local.asked), 4)  # busy is: not executed
        for action in UiAction:
            if server._ACTION_SHARES[action] != 'research':
                self.assertEqual(self.refused(UiCommand(action, 1)), '', action)
        self.stop()

    def test_closing_a_position_is_let_in_beside_hanging_commands_and_an_entry_is_not(self):
        """In the broker simulation the window closes a position with a manual order in two steps, not with FLATTEN."""
        self.start()
        scope = ManualScope('sinopac-simulation', 0, Environment.BROKER_SIMULATION, 'test-stock', 'g', 1)
        entry = ManualOrderForm(scope, 'r', 'TMF:202611', Side.SELL, 1, Decimal(1), Decimal(1))
        self.local.hangs = lambda request: request.command is not None and request.command.action is UiAction.RESUME
        self.ask(4, lambda: self.port.facades['local'].execute(UiCommand(UiAction.RESUME, 1)))
        self.until(lambda: self.local.active == 4)
        for action in (UiAction.PREVIEW_MANUAL, UiAction.SUBMIT_MANUAL):
            self.assertEqual(self.refused(UiCommand(action, 1, manual_order=replace(entry, exit_lot_id='lot-1'))), '')
            self.assertEqual(self.refused(UiCommand(action, 1, manual_order=entry)), 'engine_busy')
            self.assertEqual(self.refused(UiCommand(action, 1)), 'engine_busy')
        for action in (UiAction.TEST_SIM_ORDER, UiAction.AMEND_MANUAL):  # these close nothing, whatever they name
            self.assertEqual(self.refused(UiCommand(action, 1, manual_order=replace(entry, exit_lot_id='lot-1'))), 'engine_busy')

    def test_hanging_snapshots_leave_room_for_the_one_of_a_stop(self):
        self.start()
        self.local.hangs = lambda request: request.operation is Operation.SNAPSHOT
        self.ask(7, self.port.facades['local'].snapshot)
        self.until(lambda: self.local.active == 7)
        self.local.hangs = lambda request: False
        self.stop()

    def test_with_every_share_full_a_request_is_still_read_and_answered(self):
        self.start()
        self.unlimited()
        self.local.hangs = lambda request: True
        execute = self.port.facades['local'].execute
        for name, size in server._SHARES.items():
            action = {'safety': UiAction.STOP_NEW, 'command': UiAction.RESUME, 'research': UiAction.RESEARCH}.get(name)
            before = self.local.active
            self.ask(size, self.port.facades['local'].snapshot if name == 'snapshot' else None if name == 'read' else lambda a=action: execute(UiCommand(a, 1)))
            self.until(lambda: self.local.active == before + size)
        for ask in (self.port.facades['local'].snapshot, lambda: execute(UiCommand(UiAction.STOP_NEW, 1))):
            with self.assertRaises(DomainError) as raised:  # not an EOFError: that would read as a dead engine
                ask()
            self.assertEqual(raised.exception.code, 'engine_busy')

    def test_the_share_of_every_command_is_decided(self):
        expected = {
            'safety': 'STOP_NEW CANCEL_ENTRIES FLATTEN CANCEL_MANUAL PAUSE_AUTO_STRATEGY RETIRE_AUTO_STRATEGY DISABLE_STRATEGY RECONCILE '
            'AUTO_RECONCILE DISCONNECT_MARKET_DATA DISCONNECT_SINOPAC SHUTDOWN_ENGINE',
            'research': 'RESEARCH RESEARCH_MINUTES BUILD_AUTO_STRATEGY',
            'command': 'RESUME_AUTO_STRATEGY APPROVE_LIVE_INTENT AUTO_RESUME DECLARE_DAILY_NOT_SENT CHECK_PREFLIGHT PREVIEW_PREFLIGHT '
            'PREPARE_AUTOMATIC CONFIRM_AUTOMATIC CLEAR_STATE_CONFLICT SURVEY_LEDGER_CORRECTION CONFIRM_LEDGER_CORRECTION '
            'SAVE_ACCOUNT_RISK CREATE_TYPED_STRATEGY CLONE_STRATEGY REVISE_STRATEGY '
            'DELETE_STRATEGY ENABLE_MANUAL_BOOK PREVIEW_MANUAL SUBMIT_MANUAL AMEND_MANUAL ADOPT_MANUAL_ORDER DECLARE_MANUAL_NOT_SENT '
            'TEST_SIM_ORDER CREATE_STRATEGY VALIDATE DEPLOY STEP RESUME TRANSFER SAVE_SETTINGS SWITCH_CONTEXT SAVE_BROKER_SETTINGS '
            'CHECK_READINESS CONNECT_READ_ONLY ADD_CONTEXT SAVE_MARKET_DATA_SETTINGS CONNECT_MARKET_DATA SAVE_AND_CONNECT_SINOPAC '
            'SELECT_SINOPAC_ACCOUNTS ACTIVATE_SINOPAC_CA',
        }
        named = {UiAction[name]: share for share, names in expected.items() for name in names.split()}
        self.assertEqual(set(named), set(UiAction), 'decide where a new action belongs')
        self.assertEqual(server._ACTION_SHARES, named)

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


class RealResearchTests(unittest.TestCase):
    """The real runtime behind the real handlers, with a research child that does not end."""

    def test_stops_and_exits_are_let_in_while_four_researches_wait(self):
        from quantlab.trading.application.contracts import StrategyForm
        from quantlab.trading.domain.models import HoldingKind, Market
        from quantlab.trading.runtime.bootstrap import build_runtime
        from quantlab.trading.runtime.config import RuntimeLaunch
        from quantlab.trading.runtime.research_worker import SpawnResearchRunner, WorkerFault

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bundle = build_runtime(RuntimeLaunch(Path(folder.name)))
        self.addCleanup(bundle.close)
        engine = Engine(folder.name, bundle.snapshot())
        engine.handlers.bundle = bundle
        self.addCleanup(engine.close)
        sessions = patch.object(ipc, 'read_session', return_value=engine.session)
        sessions.start()
        self.addCleanup(sessions.stop)
        facade = ipc.IpcFacade(engine.root)

        def execute(action, target='', **values):
            return facade.execute(UiCommand(action, facade.snapshot().version, target, **values))

        references = []
        for number in range(4):
            form = StrategyForm(
                f's{number}',
                Market.STOCK,
                HoldingKind.SWING,
                3,
                5,
                Side.BUY,
                'TWSE:2330',
                'local-stock',
                Environment.LOCAL,
                Decimal(30000),
                Decimal('.02'),
                'BUY_AND_HOLD',
            )
            references.append(execute(UiAction.CREATE_STRATEGY, strategy=form).reference)
            self.assertTrue(execute(UiAction.VALIDATE, references[-1]).accepted)
        runner = bundle.engine.research_runner = SpawnResearchRunner(max_seconds=60, diagnostic_fault=WorkerFault.STALL_AFTER_DECODE)
        workers = [Thread(target=lambda r=reference: execute(UiAction.RESEARCH, r), daemon=True) for reference in references]
        try:
            for count, worker in enumerate(workers, 1):
                worker.start()
                deadline = monotonic() + 10
                while engine.handlers.shares['research']._value != 4 - count or not runner.last_child_ready:
                    self.assertLess(monotonic(), deadline)
                    sleep(0.01)
            scope = ManualScope('sinopac-simulation', 0, Environment.BROKER_SIMULATION, 'local-stock', 'g', 1)
            close = ManualOrderForm(scope, 'r', 'TWSE:2330', Side.SELL, 1, Decimal(1), Decimal(1), exit_lot_id='lot-1')
            began = monotonic()
            answer = execute(UiAction.PREVIEW_MANUAL, manual_order=close)
            self.assertEqual(answer.code, 'validation_failed')  # the engine's own answer: a local book has no manual orders
            self.assertTrue(execute(UiAction.STOP_NEW).accepted)
            execute(UiAction.FLATTEN)  # there is nothing to flatten; a busy engine would raise
            self.assertLess(monotonic() - began, 3)
            self.assertTrue(all(worker.is_alive() for worker in workers))
        finally:
            runner.close()
            for worker in workers:
                worker.join(10)

    def test_an_entry_that_names_a_position_it_does_not_have_is_refused_by_the_engine(self):
        """The share is chosen by what the order says of itself; whether that is true is judged where it always was."""
        import test_manual_runtime_integration as built

        host = built.ManualRuntimeIntegrationTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        host.ready()
        order = ManualOrderForm(
            host.state().manual.scope, 'forged', host.spec.instrument_id, Side.BUY, 1, Decimal(25000), Decimal(24950), exit_lot_id='no-such-lot'
        )
        command = host.command(UiAction.PREVIEW_MANUAL, manual_order=order)
        self.assertEqual(server._share(SimpleNamespace(operation=Operation.COMMAND, command=command)), 'safety')
        answer = host.request(Operation.COMMAND, command)
        preview = answer.state.manual.preview
        self.assertTrue(not answer.receipt.accepted or not preview.allowed, answer.receipt)
        confirmed = replace(order, confirmed=True, preview_id=preview.preview_id if preview is not None else 'none')
        self.assertFalse(host.request(Operation.COMMAND, host.command(UiAction.SUBMIT_MANUAL, manual_order=confirmed)).receipt.accepted)
        self.assertFalse(any(row[0] == 'place_order' for row in host.native._seen))

    def test_an_action_of_another_type_is_refused_as_before(self):
        with self.assertRaises(DomainError) as raised:
            server._share(SimpleNamespace(operation=Operation.COMMAND, command=UiCommand('stop_new', 1)))
        self.assertEqual(raised.exception.code, 'validation_failed')


class NoticeErrorStopAdmissionTests(unittest.TestCase):
    """Transient error reporting must never run owner maintenance I/O or block STOP_NEW on owner/composition locks."""

    def _start_offline_ipc(self, host):
        family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
        address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else str(Path(host.temp.name) / 's')
        key = os.urandom(32)
        listener = Listener(address, family=family, backlog=16)
        handlers = server._Handlers(host.bundle, key)
        closed = Event()

        def accept():
            while not closed.is_set():
                try:
                    connection = listener.accept()
                except (OSError, EOFError):
                    continue
                if closed.is_set():
                    connection.close()
                    return
                handlers.start(connection)

        acceptor = Thread(target=accept, daemon=True)
        acceptor.start()
        session = ipc.Session(address, family, key, os.getpid())

        def cleanup():
            closed.set()
            try:
                with Client(address, family=family):
                    pass
            except (OSError, EOFError):
                pass
            acceptor.join(5)
            handlers.join()
            listener.close()

        self.addCleanup(cleanup)
        facade = ipc.IpcFacade(Path(host.temp.name), environment=Environment.BROKER_SIMULATION, account_ref=host.alias)
        return session, facade

    def test_stop_new_returns_immediately_when_transient_error_path_faces_slow_maintenance_or_held_owner_lock(self):
        from datetime import timedelta
        from threading import current_thread

        import test_manual_runtime_integration as built
        from quantlab.trading.runtime.notice_reader import NoticeReader

        # 1. Genuine offline IPC STOP_NEW with a gated fake maintenance.pre_open latch on both transient error paths.
        for mode in ('query_failed', 'refresh_transient_error'):
            with self.subTest(mode=mode):
                host = built.ManualRuntimeIntegrationTests()
                self.addCleanup(host.doCleanups)
                host.setUp()
                host.ready()
                host.bundle.market_terminal.now = host.clock.now
                reader = NoticeReader(host.bundle)
                host.bundle.notices.turn(reader)
                session, facade = self._start_offline_ipc(host)

                owner = host.bundle.sinopac_connection
                manual = host.bundle.manual_runtime
                original_pre_open = owner.maintenance.pre_open
                original_failed = manual._failed
                after_failed = Event()
                maintenance_entered = Event()
                error_done = Event()
                reached = Event()
                release = Event()
                self.addCleanup(release.set)
                error_thread_holder = []

                def track_failed(*args, **kwargs):
                    result = original_failed(*args, **kwargs)
                    after_failed.set()
                    return result

                def gated_pre_open(*args, **kwargs):
                    if error_thread_holder and current_thread() is error_thread_holder[0] and (mode == 'query_failed' or after_failed.is_set()):
                        maintenance_entered.set()
                        reached.set()
                        release.wait(5.0)
                    return original_pre_open(*args, **kwargs)

                with (
                    patch.object(ipc, 'read_session', return_value=session),
                    patch.object(owner.maintenance, 'pre_open', side_effect=gated_pre_open),
                    patch.object(manual, '_failed', side_effect=track_failed),
                ):

                    def run_error():
                        try:
                            if mode == 'query_failed':
                                manual.query_failed()
                            else:
                                owner.query_ready = False
                                host.clock.value += timedelta(seconds=16)
                                manual.refresh()
                        finally:
                            error_done.set()
                            reached.set()

                    error_thread = Thread(target=run_error, daemon=True)
                    error_thread_holder.append(error_thread)
                    error_thread.start()
                    self.assertTrue(reached.wait(5.0))

                    receipts, stop_errors = [], []

                    def send_stop():
                        try:
                            current = facade.snapshot()
                            receipts.append(facade.execute(UiCommand(UiAction.STOP_NEW, current.version)))
                        except Exception as exc:
                            stop_errors.append(exc)

                    began = monotonic()
                    stopper = Thread(target=send_stop, daemon=True)
                    stopper.start()
                    stopper.join(1.0)
                    elapsed = monotonic() - began
                    stopped_in_time = not stopper.is_alive()
                    release.set()
                    stopper.join(5.0)
                    error_thread.join(5.0)

                self.assertTrue(
                    stopped_in_time,
                    f'{mode}: STOP_NEW over IPC did not finish within 1.0s (elapsed={elapsed:.3f}s, maintenance_entered={maintenance_entered.is_set()})',
                )
                self.assertEqual(stop_errors, [])
                self.assertEqual(len(receipts), 1)
                self.assertTrue(receipts[0].accepted, receipts[0])
                self.assertLess(elapsed, 1.0)
                self.assertFalse(maintenance_entered.is_set(), f'{mode}: error reporting called maintenance.pre_open')
                self.assertTrue(error_done.is_set())
                self.assertTrue(host.bundle.engine.state.stopped)
                expected_code = 'operation_failed' if mode == 'query_failed' else 'manual_account_observation_required'
                self.assertEqual(manual.notice_facts.error, expected_code)
                self.assertEqual(dict(manual.notice_facts.adopted_as_of), {})
                self.assertIsNone(reader._unrecognized())

        # 2. Held owner.lock (slow owner maintenance/snapshot I/O elsewhere): error reporting must not wait on
        # owner.lock while holding bundle.lock, and RuntimeBundle.execute(STOP_NEW) stays independent and fast.
        with self.subTest(mode='held_owner_lock'):
            host = built.ManualRuntimeIntegrationTests()
            self.addCleanup(host.doCleanups)
            host.setUp()
            host.ready()
            host.bundle.market_terminal.now = host.clock.now
            reader = NoticeReader(host.bundle)
            host.bundle.notices.turn(reader)
            owner = host.bundle.sinopac_connection
            manual = host.bundle.manual_runtime

            owner_locked = Event()
            release_owner = Event()
            self.addCleanup(release_owner.set)

            def hold_owner_lock():
                with owner.lock:
                    owner_locked.set()
                    release_owner.wait(5.0)

            holder = Thread(target=hold_owner_lock, daemon=True)
            holder.start()
            self.assertTrue(owner_locked.wait(5.0))

            error_thread = Thread(target=manual.query_failed, daemon=True)
            error_thread.start()
            error_thread.join(0.25)
            error_finished = not error_thread.is_alive()

            receipts, stop_errors = [], []

            def direct_stop():
                try:
                    current_version = host.bundle.engine.state.version + host.bundle.version_offset
                    receipts.append(host.bundle.execute(UiCommand(UiAction.STOP_NEW, current_version)))
                except Exception as exc:
                    stop_errors.append(exc)

            began = monotonic()
            stopper = Thread(target=direct_stop, daemon=True)
            stopper.start()
            stopper.join(1.0)
            elapsed = monotonic() - began
            stopped_in_time = not stopper.is_alive()

            release_owner.set()
            stopper.join(5.0)
            error_thread.join(5.0)
            holder.join(5.0)

            self.assertTrue(error_finished, 'query_failed blocked on held owner.lock')
            self.assertTrue(stopped_in_time, f'RuntimeBundle.execute(STOP_NEW) blocked while owner.lock held (elapsed={elapsed:.3f}s)')
            self.assertEqual(stop_errors, [])
            self.assertEqual(len(receipts), 1)
            self.assertTrue(receipts[0].accepted, receipts[0])
            self.assertLess(elapsed, 1.0)
            self.assertTrue(host.bundle.engine.state.stopped)
            self.assertEqual(manual.notice_facts.error, 'operation_failed')
            self.assertEqual(dict(manual.notice_facts.adopted_as_of), {})
            self.assertIsNone(reader._unrecognized())


if __name__ == '__main__':
    unittest.main()
