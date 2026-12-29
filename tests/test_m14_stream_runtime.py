"""M14 runtime integration: authentic scope, cache fencing, priorities and immediate coverage notices."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
import unittest

import test_manual_runtime_integration as manual_cases
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.notices import Episodes, Snapshot, URGENT, judge
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.manual_trading import ManualRuntime, _ObservationRound
from test_trading_adapters import instrument


class StreamRuntimeTests(unittest.TestCase):
    def test_missing_native_registration_never_borrows_ordinary_snapshots_or_an_old_quote(self):
        case = manual_cases.ManualRuntimeIntegrationTests()
        self.addCleanup(case.doCleanups)
        case.native_streaming = False
        case.setUp()  # The account-only venue intentionally has no quote callback registry.
        self.assertIsNone(case.market)
        self.assertFalse(hasattr(case.bundle.sinopac_connection.shared.facade._module, 'QuoteType'))
        bundle = case.bundle
        bundle.poll_ports()
        engine, runtime, key = bundle.engine, bundle.manual_runtime, case.spec.instrument_id
        self.assertIsNotNone(engine)
        for _ in range(3):
            bundle.pump()
            bundle.poll_ports()
        self.assertEqual(runtime.error, '')  # Account and quote permissions remain independent.
        self.assertIn(key, runtime.notice_facts.subscription_failures)
        self.assertNotIn(key, engine.quotes)
        self.assertFalse(any(row[0] in ('snapshots', 'place_order') for row in case.native._seen))

    def test_urgent_stop_does_not_initialize_unrelated_candidate_research_runtime(self):
        case = manual_cases.ManualRuntimeIntegrationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.ready()
        engine = case.bundle.engine
        self.assertIsNone(engine.auto_runtime)
        receipt = case.request(manual_cases.Operation.COMMAND, case.command(UiAction.STOP_NEW)).receipt
        self.assertTrue(receipt.accepted, receipt)
        self.assertTrue(engine.state.stopped)
        self.assertIsNone(engine.auto_runtime)
        # Actual candidate listing still initializes it on explicit request.
        with self.assertRaises(DomainError) as error:
            case.bundle.candidates()
        self.assertEqual(error.exception.code, 'candidate_unavailable')
        self.assertIsNotNone(engine.auto_runtime)
        self.assertFalse(any(row[0] == 'place_order' for row in case.native._seen))

    def test_slow_native_position_read_cannot_hold_or_overwrite_the_command_cache(self):
        case = manual_cases.ManualRuntimeIntegrationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.bundle.poll_ports()
        runtime = case.bundle.manual_runtime
        adapter, gateway = runtime.adapter, case.bundle.engine.gateways[case.alias]
        entered, resume = Event(), Event()
        original = case.native.list_positions

        def slow(*args, **kwargs):
            entered.set()
            if not resume.wait(3):
                raise TimeoutError('fake account read not released')
            return original(*args, **kwargs)

        case.native.list_positions = slow
        projection = _ObservationRound(adapter, runtime.order_fence)
        projection.reader.read_positions = lambda *_: True  # force this read of the private artificial account
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(projection.reader.observe_manual, case.alias)
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(DomainError):
                    gateway.adopt_order('nonexistent', 'observed')  # original cache guard; no native command
                self.assertFalse(pending.done())
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=2).account_ref, case.alias)
        self.assertFalse(projection.publish())
        self.assertFalse(any(row[0] in ('place_order', 'cancel_order', 'update_order') for row in case.native._seen))

    def test_owner_correction_mapping_cannot_be_discarded_by_older_observation(self):
        case = manual_cases.ManualRuntimeIntegrationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.bundle.poll_ports()
        runtime = case.bundle.manual_runtime
        projection = _ObservationRound(runtime.adapter, runtime.order_fence)
        marker = object()
        with runtime.port_lock:
            runtime.adapter.orders['corrected'] = marker  # emulate only M13's post-commit cache publication
        self.assertFalse(projection.publish())
        self.assertIs(runtime.adapter.orders['corrected'], marker)
        del runtime.adapter.orders['corrected']

    def test_priority_keeps_holding_and_open_order_first_then_active_near_and_roll_then_catalog(self):
        future = instrument(Market.INDEX_FUTURE)

        def contract(root, month):
            return replace(future, instrument_id=f'{root}:2026{month:02}', expiry=date(2026, month, 17), delivery_month=f'2026{month:02}')

        specs = tuple(contract(root, month) for root, month in [('MXF', 12), ('TMF', 12), ('MXF', 11), ('TMF', 11), ('TMF', 10), ('MXF', 10)])
        ids = tuple(s.instrument_id for s in specs)

        def strategy(state, instrument_id, rule, roll=''):
            return SimpleNamespace(
                state=state, form=SimpleNamespace(instrument_id=instrument_id, roll_contract_id=roll), parameters=SimpleNamespace(instrument_rule=rule)
            )

        strategies = (strategy('ACTIVE', 'TMF:202610', 'TMF_NEAR'), strategy('DISABLED', 'MXF:202611', 'MXF_NEAR'))
        engine = SimpleNamespace(catalog=SimpleNamespace(instruments=specs), state=SimpleNamespace(strategies=strategies, trading_day=date(2026, 10, 6)))
        self.assertEqual(
            ManualRuntime._stream_priority(engine, ids, frozenset(('MXF:202610', 'MXF:202612'))),
            ('MXF:202612', 'MXF:202610', 'TMF:202611', 'TMF:202610', 'TMF:202612', 'MXF:202611'),
        )

    def test_confirmed_held_subscription_failure_is_urgent_on_first_notice_turn(self):
        now = datetime(2026, 12, 28, tzinfo=timezone.utc)
        for session in (False, True):
            facts = Snapshot(now=now, in_session=session, quotes=(('TMF', False),), subscription_failures=frozenset(('TMF',)))
            conditions = [row for row in judge(facts).raised if row.code == 'QUOTE_INTERRUPTED']
            self.assertEqual([(row.subject, row.level, row.confirm) for row in conditions], [('TMF', URGENT, timedelta(0))])
            started = [row for action, row in Episodes().step(judge(facts), now) if action == 'START']
            self.assertEqual([(row.code, row.subject, row.level) for row in started], [('QUOTE_INTERRUPTED', 'TMF', URGENT)])
