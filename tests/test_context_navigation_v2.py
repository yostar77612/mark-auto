"""Application-only navigation races; these stubs make no broker claim."""

from dataclasses import replace
from decimal import Decimal
from threading import Event, Thread
import unittest

from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.screener_contracts import ScreenerQuery
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.application.contracts import AccountView, ContextNavigationRequest, ContextOption, UiAction, UiCommand, UiReceipt, UiState
from quantlab.trading.domain.models import Environment, Market


class ViewStub:
    def __init__(self, environment, account, version, marker):
        local = environment is Environment.LOCAL
        self.state = UiState(
            environment,
            account,
            'STOPPED' if local else 'DISCONNECTED',
            '',
            Decimal('100000'),
            Decimal('0') if local else None,
            Decimal('2000') if local else None,
            'NO_DATA',
            version,
            '',
            local,
            accounts=(AccountView(account, environment, Market.STOCK, Decimal('100000'), 'EXTERNAL_REQUIRED'),),
            events=(marker,),
            financial_facts_verified=local,
        )
        self.commands = []

    def snapshot(self):
        return self.state

    def execute(self, command):
        self.commands.append(command)
        self.state = replace(self.state, version=self.state.version + 1)
        return UiReceipt(True, 'completed', '')


class NavigationStub:
    def __init__(self):
        self.options = (
            ContextOption('local', '', Environment.LOCAL, ('local-stock',)),
            ContextOption('broker', 'explicit-broker', Environment.BROKER_SIMULATION, ('test-stock',)),
        )
        self.facades = {
            'local': ViewStub(Environment.LOCAL, 'local-stock', 90, 'LOCAL_BOOK'),
            'broker': ViewStub(Environment.BROKER_SIMULATION, 'test-stock', 1, 'BROKER_BOOK'),
        }
        self.fail_open = self.fail_save = False
        self.entered = self.release = None
        self.opened = []
        self.selected = ('local', 'local-stock')

    def list_contexts(self):
        return self.options

    def open_context(self, context_id, account_ref):
        self.opened.append((context_id, account_ref))
        if self.entered:
            self.entered.set()
            if not self.release.wait(2):
                raise TimeoutError('owned fixture release missing')
        if self.fail_open:
            raise ConnectionError('synthetic target unavailable')
        return self.facades[context_id]

    def persist_selection(self, context_id, account_ref):
        if self.fail_save:
            raise OSError('synthetic registry disk error')
        self.selected = context_id, account_ref

    def register_profile(self, profile_ref, environment):
        return self.options[1]


class ContextNavigationTests(unittest.TestCase):
    def setUp(self):
        self.port = NavigationStub()
        self.client = CompositeFacade(self.port, 'local', self.port.facades['local'])

    def switch(self):
        return self.client.execute(
            UiCommand(UiAction.SWITCH_CONTEXT, 90, environment=Environment.BROKER_SIMULATION, account_ref='test-stock', context_id='broker', context_epoch=0)
        )

    def test_screener_reads_and_settings_reach_the_current_context_facade_with_their_arguments(self):
        seen = []
        current = self.port.facades['local']
        current.screener = lambda query: seen.append(('screener', query)) or 'view'
        current.screener_settings = lambda params=None: seen.append(('settings', params)) or 'params'
        current.research_strategies = lambda query: seen.append(('research', query)) or 'research_view'
        query, params = ScreenerQuery('SURGE', 'RED', 'TWSE:1234'), ScreenerParams(surge_ratio=Decimal(4))
        rq = ResearchStrategyQuery('TAIFEX:TMFR1')
        self.assertEqual(self.client.screener(query), 'view')
        self.assertEqual(self.client.screener_settings(), 'params')
        self.assertEqual(self.client.screener_settings(params), 'params')
        self.assertEqual(self.client.research_strategies(rq), 'research_view')
        self.assertEqual(seen, [('screener', query), ('settings', None), ('settings', params), ('research', rq)])

    def test_lower_target_version_is_a_new_epoch_without_book_data_union(self):
        result = self.switch()
        self.assertTrue(result.accepted, result)
        after = self.client.snapshot()
        self.assertEqual((after.context_id, after.context_epoch, after.version), ('broker', 1, 1))
        self.assertEqual(after.events, ('BROKER_BOOK',))
        self.assertIsNone(after.daily_pnl)
        self.assertFalse(after.financial_facts_verified)
        self.assertEqual(self.port.selected, ('broker', 'test-stock'))
        self.assertEqual(self.port.facades['local'].commands, [])

    def test_target_unavailable_or_wrong_mode_retains_original_context(self):
        before = self.client.snapshot()
        self.port.fail_open = True
        self.assertFalse(self.switch().accepted)
        self.assertEqual(self.client.snapshot(), before)
        self.port.fail_open = False
        self.port.facades['broker'].state = replace(self.port.facades['broker'].state, environment=Environment.LIVE)
        self.assertFalse(self.switch().accepted)
        self.assertEqual(self.client.snapshot(), before)

    def test_registry_commit_failure_does_not_replace_current(self):
        before = self.client.snapshot()
        self.port.fail_save = True
        self.assertFalse(self.switch().accepted)
        self.assertEqual(self.client.snapshot(), before)

    def test_old_account_epoch_cannot_mutate_current_book(self):
        self.assertTrue(self.switch().accepted)
        receipt = self.client.execute(UiCommand(UiAction.SAVE_SETTINGS, 1, context_id='broker', context_epoch=0))
        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.code, 'state_conflict')
        self.assertEqual(self.port.facades['broker'].commands, [])

    def test_stop_during_target_start_is_current_scoped_and_prevents_hiding_old_book(self):
        self.port.entered, self.port.release = Event(), Event()
        results = []
        worker = Thread(target=lambda: results.append(self.switch()))
        worker.start()
        try:
            self.assertTrue(self.port.entered.wait(1))
            stopped = self.client.execute(UiCommand(UiAction.STOP_NEW, 90, context_id='local', context_epoch=0))
            self.assertTrue(stopped.accepted)
        finally:
            self.port.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0].accepted)
        self.assertEqual((self.client.snapshot().context_id, self.client.snapshot().version), ('local', 91))
        self.assertEqual(self.port.selected, ('local', 'local-stock'))
        self.assertEqual(self.port.facades['broker'].commands, [])

    def test_legal_background_book_update_does_not_cancel_pure_navigation(self):
        self.port.entered, self.port.release = Event(), Event()
        results = []
        worker = Thread(target=lambda: results.append(self.switch()))
        worker.start()
        try:
            self.assertTrue(self.port.entered.wait(1))
            local = self.port.facades['local']
            local.state = replace(local.state, version=91, events=('LEGAL_BACKGROUND_REPORT',))
        finally:
            self.port.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(results[0].accepted, results)
        self.assertEqual(self.client.snapshot().context_id, 'broker')
        self.assertEqual(self.port.facades['local'].state.events, ('LEGAL_BACKGROUND_REPORT',))

    def test_stop_during_typed_navigation_cancels_selection_without_retargeting_stop(self):
        self.port.entered, self.port.release = Event(), Event()
        results = []
        request = ContextNavigationRequest('local', 0, 'broker', Environment.BROKER_SIMULATION, 'test-stock')
        worker = Thread(target=lambda: results.append(self.client.navigate_context(request)))
        worker.start()
        try:
            self.assertTrue(self.port.entered.wait(1))
            stopped = self.client.execute(UiCommand(UiAction.STOP_NEW, 90, context_id='local', context_epoch=0))
            self.assertTrue(stopped.accepted)
        finally:
            self.port.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0].accepted)
        self.assertEqual(self.port.selected, ('local', 'local-stock'))
        self.assertEqual([command.action for command in self.port.facades['local'].commands], [UiAction.STOP_NEW])
        self.assertEqual(self.port.facades['broker'].commands, [])

    def test_second_switch_cannot_commit_while_first_target_is_opening(self):
        self.port.entered, self.port.release = Event(), Event()
        results = []
        worker = Thread(target=lambda: results.append(self.switch()))
        worker.start()
        try:
            self.assertTrue(self.port.entered.wait(1))
            self.assertFalse(self.switch().accepted)
        finally:
            self.port.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(results[0].accepted)
        self.assertEqual(self.client.snapshot().context_epoch, 1)
        self.assertEqual(self.port.opened, [('broker', 'test-stock')])

    def test_the_engine_of_a_book_is_named_only_while_that_book_is_selected(self):
        for name, facade in self.port.facades.items():
            facade.notice_source = lambda name=name: name
        self.assertEqual(self.client.book_source('local', 0), 'local')
        self.assertEqual(self.client.book_source('broker', 0), '')
        self.assertTrue(self.switch().accepted)
        self.assertEqual(self.client.book_source('broker', 1), 'broker')
        for stale in (('local', 0), ('local', 1), ('broker', 0)):
            self.assertEqual(self.client.book_source(*stale), '', stale)
        self.client._connection = self.port.facades['local']  # another engine answers for the notices by now
        self.assertEqual((self.client.notice_source(), self.client.book_source('broker', 1)), ('local', 'broker'))

    def test_optional_notice_source_book_source_and_read_availability_handle_partial_invalid_and_mid_read_switch(self):
        # Legacy ViewStub has neither notice_source nor notices: must return '' / False without AttributeError.
        self.assertEqual(self.client.notice_source(), '')
        self.assertEqual(self.client.book_source('local', 0), '')
        self.assertFalse(self.client.notice_read_available())

        # Noncallable, blank, empty, and non-string inner notice_source all fail closed to ''.
        for label, attr in (
            ('noncallable_str', 'raw-string'),
            ('noncallable_int', 42),
            ('empty', lambda: ''),
            ('blank', lambda: '   '),
            ('none', lambda: None),
            ('int_return', lambda: 123),
            ('bool_return', lambda: True),
        ):
            with self.subTest(case=label):
                self.port.facades['local'].notice_source = attr
                self.assertEqual(self.client.notice_source(), '')
                self.assertEqual(self.client.book_source('local', 0), '')

        # Genuine nonempty string is preserved verbatim even when notices query is absent; read availability stays False.
        self.port.facades['local'].notice_source = lambda: 'engine-local-exact'
        self.assertEqual(self.client.notice_source(), 'engine-local-exact')
        self.assertEqual(self.client.book_source('local', 0), 'engine-local-exact')
        self.assertFalse(self.client.notice_read_available())

        # Adding callable notices makes notice_read_available True; notices-only without notice_source stays False.
        self.port.facades['local'].notices = lambda query: None
        self.assertTrue(self.client.notice_read_available())
        delattr(self.port.facades['local'], 'notice_source')
        self.assertEqual(self.client.notice_source(), '')
        self.assertFalse(self.client.notice_read_available())

        # Connection vs selected book remain independent: book_source never falls back to _connection.
        self.port.facades['broker'].notice_source = lambda: 'engine-broker-conn'
        self.port.facades['broker'].notices = lambda query: None
        self.client._connection = self.port.facades['broker']
        self.assertEqual(self.client.notice_source(), 'engine-broker-conn')
        self.assertTrue(self.client.notice_read_available())
        self.assertEqual(self.client.book_source('local', 0), '')
        self.assertEqual(self.client.book_source('broker', 0), '')
        self.client._connection = None

        # Authentic runtime error inside getter is not silently swallowed.
        def failing_source():
            raise RuntimeError('authentic getter failure')

        self.port.facades['local'].notice_source = failing_source
        with self.assertRaisesRegex(RuntimeError, 'authentic getter failure'):
            self.client.notice_source()
        with self.assertRaisesRegex(RuntimeError, 'authentic getter failure'):
            self.client.book_source('local', 0)

        # Mid-read view/epoch switch fails closed to '' on both book_source and notice_source.
        def switch_during_book_read():
            self.client._epoch += 1
            return 'stale-before-switch'

        self.port.facades['local'].notice_source = switch_during_book_read
        self.assertEqual(self.client.book_source('local', 0), '')
        self.assertEqual(self.client.notice_source(), '')

        # Stale/foreign queries never invoke the inner getter.
        calls = []
        self.port.facades['local'].notice_source = lambda: calls.append(1) or 'engine-local'
        self.assertEqual(self.client.book_source('local', 0), '')
        self.assertEqual(self.client.book_source('broker', self.client._epoch), '')
        self.assertEqual(calls, [])

    def test_nested_notice_read_available_predicate_can_only_narrow_never_confer_missing_callables(self):
        # 1. Lying nested predicate claiming True while missing or having noncallable notices / notice_source must fail closed.
        for label, has_notices, notices_val, has_source, source_val, expected_source in (
            ('missing_notices', False, None, True, lambda: 'engine-truthful', 'engine-truthful'),
            ('noncallable_notices', True, 'not-callable', True, lambda: 'engine-truthful', 'engine-truthful'),
            ('missing_notice_source', True, lambda query: None, False, None, ''),
            ('noncallable_notice_source', True, lambda query: None, True, 'not-callable', ''),
        ):
            with self.subTest(lying=label):
                probe_calls = []
                inner = ViewStub(Environment.LOCAL, 'local-stock', 90, 'LOCAL_BOOK')
                if has_notices:
                    inner.notices = notices_val
                if has_source:
                    inner.notice_source = source_val
                inner.notice_read_available = lambda calls=probe_calls: calls.append(1) or True
                port = NavigationStub()
                port.facades['local'] = inner
                client = CompositeFacade(port, 'local', inner)
                self.assertFalse(client.notice_read_available())
                self.assertEqual(probe_calls, [])
                self.assertEqual(client.notice_source(), expected_source)
                self.assertEqual(client.book_source('local', 0), expected_source)

        # 2. Optional nested predicate narrows to False when both callables exist, and returns True when nested view is capable.
        capable = ViewStub(Environment.LOCAL, 'local-stock', 90, 'LOCAL_BOOK')
        capable.notices = lambda query: None
        capable.notice_source = lambda: 'engine-capable'
        capable.notice_read_available = lambda: False
        port = NavigationStub()
        port.facades['local'] = capable
        client = CompositeFacade(port, 'local', capable)
        self.assertFalse(client.notice_read_available())
        self.assertEqual(client.notice_source(), 'engine-capable')
        capable.notice_read_available = lambda: True
        self.assertTrue(client.notice_read_available())

        # 3. Genuine nested CompositeFacade: capable inner passes True, partial inner narrows to False.
        outer_port = NavigationStub()
        outer_port.facades['local'] = client
        outer = CompositeFacade(outer_port, 'local', client)
        self.assertTrue(outer.notice_read_available())
        self.assertEqual(outer.notice_source(), 'engine-capable')
        capable.notice_read_available = lambda: False
        self.assertFalse(outer.notice_read_available())

        # 4. Mid-read epoch switch inside nested predicate fails closed to False.
        def switch_during_probe():
            client._epoch += 1
            return True

        capable.notice_read_available = switch_during_probe
        self.assertFalse(client.notice_read_available())


if __name__ == '__main__':
    unittest.main()
