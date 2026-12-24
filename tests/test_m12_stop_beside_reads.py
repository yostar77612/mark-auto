"""A read that hangs must not hold back a stop: neither in the facade of the window nor in the client of the engine."""

from multiprocessing.connection import Listener
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_context_navigation_v2 as navigation
from quantlab.trading.application.alert_contracts import AlertCommand
from quantlab.trading.application.contracts import MarketSeriesQuery, UiAction, UiCommand, UiReceipt
from quantlab.trading.application.notice_contracts import NoticeBoard, NoticeQuery
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
from quantlab.trading.application.screener_contracts import ScreenerQuery
from quantlab.trading.application.sector_contracts import SectorGroupsCommand, SectorHistoryQuery, SectorQuery
from quantlab.trading.application.shadow_contracts import ShadowQuery
from quantlab.trading.domain.models import Environment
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


class Hanging:
    """A read of the engine that answers when it is told to."""

    def __init__(self, answer='old'):
        self.entered, self.release, self.answer = Event(), Event(), answer

    def __call__(self, *_args):
        self.entered.set()
        self.release.wait(20)
        return self.answer


class FacadeTests(unittest.TestCase):
    def setUp(self):
        self.port = navigation.NavigationStub()
        self.client = navigation.CompositeFacade(self.port, 'local', self.port.facades['local'])

    def ask(self, name, hanging):
        setattr(self.client._connection or self.client._current, name, hanging)
        result = []

        def run():
            try:
                result.append(getattr(self.client, name)(*READS[name]))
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

    def test_an_answer_of_the_engine_left_meanwhile_is_not_taken_for_one_of_the_new(self):
        for name in READS:
            with self.subTest(name):
                self.setUp()
                hanging = Hanging()
                thread, result = self.ask(name, hanging)
                receipt = self.client.execute(
                    UiCommand(
                        UiAction.SWITCH_CONTEXT, 90, environment=Environment.BROKER_SIMULATION, account_ref='test-stock', context_id='broker', context_epoch=0
                    )
                )
                self.assertTrue(receipt.accepted, receipt)
                hanging.release.set()
                thread.join(5)
                self.assertEqual(result, ['state_conflict'])

    def test_an_answer_of_a_replaced_connection_is_not_taken_either(self):
        self.client._connection = SimpleNamespace()
        hanging = Hanging()
        thread, result = self.ask('notices', hanging)
        with self.client._lock:
            self.client._connection = SimpleNamespace(notices=lambda query: 'new')  # as _sinopac does it
        hanging.release.set()
        thread.join(5)
        self.assertEqual((result, self.client.notices(NoticeQuery())), (['state_conflict'], 'new'))


class ClientTests(unittest.TestCase):
    """Each request has a connection of its own, and the engine a thread for each: nothing queues behind a slow one."""

    def test_a_stop_reaches_the_engine_while_its_answer_to_the_notices_hangs(self):
        hanging, stopped = Hanging(NoticeBoard('RECORDING')), []

        def dispatch(bundle, request, executed=None):
            if request.operation is Operation.NOTICES:
                return Response(request.request_id, notices=hanging())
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
                reader = Thread(target=lambda: boards.append(facade.notices(NoticeQuery())), daemon=True)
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
        self.assertEqual(boards, [NoticeBoard('RECORDING')])


if __name__ == '__main__':
    unittest.main()
