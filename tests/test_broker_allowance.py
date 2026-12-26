"""The real query worker against a counting fake broker: what a whole day costs, and that nothing protective waits for it."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.account_quota import MOST
from quantlab.trading.domain.models import Environment, OrderStatus
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import manual_trading as manual_runtime_module
from quantlab.trading.runtime.sinopac_transition import select_accounts
import test_manual_runtime_integration as integration
from tests.market_time_fixtures import wall_ns

TAIPEI = ZoneInfo('Asia/Taipei')
OPEN = datetime(2026, 10, 23, 9, tzinfo=TAIPEI)  # the clock of the fixture, a Friday
LOGGER = 'quantlab.trading.runtime.manual_trading'


class AllowanceTests(unittest.TestCase):
    def setUp(self):
        self.case = case = integration.ManualRuntimeIntegrationTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        expires = OPEN + timedelta(days=30)
        case.resources = replace(case.resources, capabilities=tuple(replace(row, expires_at=expires) for row in case.resources.capabilities))
        self.clock, self.native, self.bundle, self.manual = case.clock, case.native, case.bundle, case.bundle.manual_runtime

    def contracts(self, count):
        items = {'TMFL6': self.native.item}
        specs, bindings = [self.case.spec], list(self.case.resources.bindings)
        for index in range(count - 1):
            code = f'TMF{chr(65 + index)}7'
            items[code] = SimpleNamespace(**{**vars(self.native.info), 'code': code})
            specs.append(replace(self.case.spec, instrument_id=f'TMF:OTHER{index}'))
            bindings.append(replace(bindings[0], spec=specs[-1], sdk_code=code))
        self.native._contracts = SimpleNamespace(get=lambda code: items[code], info=lambda item: self.native.info if item.code == 'TMFL6' else item)
        self.case.resources = replace(self.case.resources, catalog=Catalog(tuple(specs)), bindings=tuple(bindings))

    def asked(self, name):
        return sum(row[0] == name for row in self.native._seen)

    def rounds(self, seconds, step=0.5):
        end = self.clock.value + timedelta(seconds=seconds)
        while self.clock.value < end:
            self.clock.value += timedelta(seconds=step)
            self.bundle.poll_ports()

    def observation(self):
        return self.bundle.engine.manual_observations[self.case.alias]

    def test_the_end_of_the_watch_neither_halts_the_book_nor_writes_to_the_ledger(self):
        self.case.ready()
        self.clock.value = OPEN.replace(hour=13, minute=50) + timedelta(days=3)
        self.rounds(30)
        self.native._seen.clear()
        ages = []
        while self.clock.value < OPEN.replace(hour=14, minute=20) + timedelta(days=3):
            self.rounds(5, step=5)
            ages.append((self.clock.now().astimezone(TAIPEI).hour, (self.clock.now() - self.observation().as_of).total_seconds()))
            if ages[-1][0] == 13:
                version = self.bundle.engine.state.version
        self.assertLessEqual(max(age for hour, age in ages if hour == 13), 15)
        self.assertEqual(max(age for hour, age in ages if hour == 14), 55)
        self.assertIn(self.asked('list_positions'), range(56, 62))
        self.assertEqual((self.manual.error, self.bundle.engine.state.version), ('', version))
        self.assertFalse(any(row.halted for row in self.bundle.engine.state.manual_books))

    def test_resting_facts_are_refused_for_their_age_and_a_command_wakes_them(self):
        self.case.ready()
        self.clock.value = OPEN.replace(hour=21)
        self.rounds(45)
        self.assertGreater((self.clock.now() - self.observation().as_of).total_seconds(), 30)
        self.assertIn('manual_account_observation_required', self.case.state().manual.reasons)
        self.assertFalse(self.manual.facts_awake.is_set())
        before = self.asked('list_positions')
        self.manual.facts_awake.wait = lambda seconds: self.rounds(0.5)  # the query worker, in the place of its thread
        self.case.request(integration.Operation.COMMAND, self.case.command(UiAction.TEST_SIM_ORDER))
        self.assertEqual(self.asked('list_positions'), before + 1)
        self.assertLess((self.clock.now() - self.observation().as_of).total_seconds(), 1)
        self.assertEqual(self.asked('place_order'), 0)

    def order(self):
        """A working order and its request, as the diagnostic order of the owner leaves them."""
        self.native.cancel_mode = 'TIMEOUT'
        prepared = self.case.request(integration.Operation.COMMAND, self.case.command(UiAction.TEST_SIM_ORDER))
        preview = prepared.state.manual.preview
        form = integration.ManualOrderForm(
            preview.scope,
            preview.request_id,
            preview.instrument_id,
            preview.side,
            preview.quantity,
            preview.limit_price,
            preview.stop_price,
            preview.purpose,
            True,
            preview.preview_id,
        )
        self.case.request(integration.Operation.COMMAND, self.case.command(UiAction.TEST_SIM_ORDER, manual_order=form))
        self.assertEqual(len(self.native.trades), 1)

    def test_an_order_and_a_fill_are_followed_by_a_read_in_the_same_round(self):
        self.case.ready()
        self.rounds(5)
        before = self.asked('list_positions')
        self.order()
        self.rounds(0.5)
        self.assertEqual(self.asked('list_positions'), before + 1)
        self.rounds(3)
        settled = self.asked('list_positions')
        trade = self.native.trades[0]
        self.native.fill(trade, trade.order.quantity, Decimal(str(trade.order.price)))
        self.rounds(0.5)
        self.assertGreater(self.asked('list_positions'), settled)
        self.assertEqual(sum(row.quantity for row in self.bundle.engine.state.positions), 1)
        self.assertEqual(self.bundle.engine.state.orders[0].status, OrderStatus.FILLED)
        self.assertEqual((self.manual.error, self.observation().positions[0].quantity), ('', trade.order.quantity * (1 if trade.order.action == 'Buy' else -1)))
        self.native._seen.clear()
        self.rounds(10)
        self.assertEqual(self.asked('snapshots'), 20)  # a position is priced in every round

    def test_a_position_changed_elsewhere_is_found_within_fifteen_seconds_and_stays_refused(self):
        self.case.ready()
        self.rounds(20)
        self.native.list_positions = lambda *args, **kwargs: [SimpleNamespace(code='TMFL6', direction='Buy', quantity=1, price=25000)]
        waited = 0
        while not self.manual.error:
            self.rounds(0.5)
            waited += 0.5
        self.assertLessEqual(waited, 15)
        self.assertEqual(self.manual.error, 'reconciliation_required')
        self.assertFalse(self.bundle.engine.state.reconciled)
        self.rounds(120)
        self.assertEqual(self.manual.error, 'reconciliation_required')

    def test_the_last_query_of_the_day_is_kept_and_what_is_held_back_is_written_down(self):
        self.case.ready()
        while self.manual.queries.left() > 5:
            self.manual.queries.count()
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            self.rounds(60)
        self.assertTrue(any('nearly used up (5 left): no new positions' in line for line in logs.output))
        self.assertIn('manual_account_observation_required', self.case.state().manual.reasons)
        self.assertEqual(self.manual.queries.left(), 5)
        self.assertLess(self.manual.queries.tally.asked_today, MOST)

    def test_five_contracts_cost_a_quarter_of_the_rounds_and_nearly_nothing_out_of_the_session(self):
        self.contracts(5)
        self.case.ready()
        rows = []
        answer = self.native.snapshots
        self.native.snapshots = lambda contracts, **options: rows.append(len(contracts)) or answer(contracts, **options)
        self.rounds(600)
        self.assertEqual((len(rows), set(rows)), (300, {5}))
        rows.clear()
        self.clock.value = OPEN.replace(hour=20)
        self.rounds(600)
        self.assertLessEqual(len(rows), 3)
        self.clock.value = OPEN.replace(hour=8, minute=50) + timedelta(days=3)
        self.rounds(400)
        rows.clear()
        self.rounds(120)  # the last minutes before the open
        self.assertEqual(len(rows), 60)

    def test_an_empty_answer_is_written_down_once_and_the_quote_ages_as_before(self):
        self.contracts(5)
        self.case.ready()
        before = dict(self.bundle.engine.quotes)
        self.native.snapshots = lambda contracts, **options: []
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            self.rounds(35)
        self.assertEqual([line for line in logs.output if 'empty answer' in line], logs.output)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('5 contracts; the daily market-data allowance may be used up', logs.output[0])
        self.assertEqual((self.bundle.engine.quotes, self.manual.error), (before, ''))
        self.assertIn('stale_quote', self.case.state().manual.reasons)

    def test_a_contract_the_joint_answer_leaves_out_gets_its_quote_alone_without_another_query_in_the_round(self):
        self.contracts(5)
        self.case.ready()
        joint, seen = self.native.snapshots, []

        def snapshots(contracts, **options):
            seen.append((self.clock.now(), len(contracts)))
            rows = joint(contracts, **options)
            return rows if len(rows) == 1 else rows[1:]

        self.native.snapshots = snapshots
        with self.assertLogs(LOGGER, 'WARNING'):
            self.rounds(12)
        self.assertEqual(len({moment for moment, _ in seen}), len(seen))
        self.assertIn(1, {count for _, count in seen})
        self.assertLessEqual((self.clock.now() - self.bundle.engine.quotes[self.case.spec.instrument_id].source_at).total_seconds(), 10)
        self.assertEqual(self.bundle.engine.quotes[self.case.spec.instrument_id].source_at.microsecond % 500000, 0)

    def test_a_missing_neighbour_does_not_take_a_round_from_a_held_contract(self):
        self.contracts(5)
        self.case.ready()
        original = self.native.snapshots
        seen = []

        def snapshots(contracts, **options):
            seen.append(tuple(item.code for item in contracts))
            return [row for row in original(contracts, **options) if row.code != 'TMFA7']

        self.native.snapshots = snapshots
        held = frozenset((self.case.spec.instrument_id,))
        with self.assertLogs(LOGGER, 'WARNING'):
            for _ in range(30):
                self.clock.value += timedelta(seconds=0.5)
                self.manual._ask_quotes(self.manual.adapter, tuple(self.manual.adapter.bindings), held)
        self.assertEqual(len(seen), 30)
        self.assertTrue(all('TMFL6' in query for query in seen))

    def test_two_held_contracts_keep_both_fresh_when_the_joint_answer_drops_one(self):
        self.contracts(2)
        self.case.ready()
        bindings = tuple(self.manual.adapter.bindings)
        held = frozenset(bindings)
        original = self.native.snapshots
        seen = []
        quotes = {}

        def snapshots(contracts, **options):
            codes = tuple(item.code for item in contracts)
            seen.append((self.clock.now(), codes))
            rows = original(contracts, **options)
            if len(contracts) > 1:
                return [row for row in rows if row.code != 'TMFA7']
            return rows

        self.native.snapshots = snapshots
        start = self.clock.now()
        with self.assertLogs(LOGGER, 'WARNING'):
            for _ in range(62):
                self.clock.value += timedelta(seconds=0.5)
                for quote in self.manual._ask_quotes(self.manual.adapter, bindings, held):
                    quotes[quote.instrument_id] = quote
                if self.clock.now() - start >= timedelta(seconds=10):
                    for key in held:
                        self.assertIn(key, quotes)
                        quote = quotes[key]
                        self.assertGreater(quote.source_at, start)
                        self.assertLessEqual((self.clock.now() - quote.source_at).total_seconds(), 10)
        queries = [codes for _, codes in seen]
        solo = [codes for codes in queries if codes == ('TMFA7',)]
        remaining = [codes for codes in queries if codes != ('TMFA7',)]
        self.assertEqual(set(quotes), set(held))
        self.assertEqual(len(seen), 62)
        self.assertEqual(len({moment for moment, _ in seen}), 62)
        self.assertGreaterEqual(len(solo), 2)
        self.assertTrue(remaining)
        self.assertTrue(all('TMFL6' in codes for codes in remaining))
        for key in held:
            self.assertLessEqual((self.clock.now() - quotes[key].source_at).total_seconds(), 10)

    def test_single_retry_requires_the_requested_contract_code_and_recovers(self):
        self.contracts(5)
        self.case.ready()
        key = self.case.spec.instrument_id
        before = self.bundle.engine.quotes[key]
        original = self.native.snapshots
        retries = []

        def snapshots(contracts, **options):
            rows = original(contracts, **options)
            if len(contracts) > 1:
                return rows[1:]
            self.assertEqual(contracts[0].code, 'TMFL6')
            retries.append(self.clock.now())
            if len(retries) == 1:
                rows[0].code = 'TMFA7'
            elif len(retries) == 2:
                del rows[0].code
            return rows

        self.native.snapshots = snapshots
        with self.assertLogs(LOGGER, 'WARNING'):
            self.rounds(6.5)
            self.assertEqual(len(retries), 1)
            self.assertEqual(self.bundle.engine.quotes[key], before)
            self.rounds(5)
            self.assertEqual(len(retries), 2)
            self.assertEqual(self.bundle.engine.quotes[key], before)
            self.rounds(5)
        self.assertEqual(len(retries), 3)
        self.assertEqual(self.bundle.engine.quotes[key].source_at, retries[-1])

    def test_a_joint_query_that_always_fails_leaves_each_contract_a_quote_of_its_own(self):
        self.contracts(5)
        self.case.ready()
        joint = self.native.snapshots

        def snapshots(contracts, **options):
            if len(contracts) > 1:
                raise TimeoutError('private')
            return [SimpleNamespace(code=contracts[0].code, ts=wall_ns(self.clock.now()), buy_price=24999, sell_price=25000, close=25000)]

        self.native.snapshots = snapshots
        start = self.clock.now()
        with self.assertLogs(LOGGER, 'WARNING'):
            self.rounds(20)
        self.assertTrue(all(quote.source_at > start for quote in self.bundle.engine.quotes.values()))
        self.native.snapshots = joint

    def _preference_files(self, preferences):
        found = {}
        queue = [preferences]
        seen = set()
        while queue:
            current = queue.pop()
            if id(current) in seen or current is None:
                continue
            seen.add(id(current))
            if isinstance(current, Path):
                if current.is_file():
                    found[current] = current.read_bytes()
                continue
            mapping = getattr(current, '__dict__', None)
            if not isinstance(mapping, dict):
                continue
            for value in mapping.values():
                if isinstance(value, Path):
                    if value.is_file():
                        found[value] = value.read_bytes()
                elif hasattr(value, '__dict__'):
                    queue.append(value)
        return found

    def test_rate_limited_position_read_still_refreshes_held_quote_and_recovers_after_five_seconds(self):
        self.case.ready()
        self.order()
        trade = self.native.trades[0]
        self.native.fill(trade, trade.order.quantity, Decimal(str(trade.order.price)))
        self.rounds(0.5)
        specimen = self.case.spec.instrument_id
        self.assertTrue(any(lot.instrument_id == specimen and lot.quantity for lot in self.bundle.engine.state.positions))
        # The first post-fill round can reread because the observed lot changes the local fingerprint.
        self.rounds(1)
        position_time = self.manual.adapter.positions_read[self.case.alias][1]
        wait = (position_time + timedelta(seconds=14.5) - self.clock.now()).total_seconds()
        if wait > 0:
            self.rounds(wait)
        baseline_reasons = ('manual_test_required', 'manual_unprotected_position', 'outcome_unknown')
        self.assertEqual(self.manual.adapter.positions_read[self.case.alias][1], position_time)
        self.assertEqual(self.manual.error, '')
        baseline_state = self.case.state().manual
        self.assertEqual(tuple(baseline_state.reasons), baseline_reasons)
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertFalse(baseline_state.can_submit)

        daily_before = self.manual.queries.tally.asked_today
        positions_before = self.asked('list_positions')
        snapshots_before = self.asked('snapshots')
        placed_before = self.asked('place_order')
        observed_before = self.observation().as_of
        quote_before = self.bundle.engine.quotes[specimen]

        for _ in range(25):
            self.manual.queries.reserve(futures=False)
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.manual.queries.tally.asked_today, daily_before)

        self.rounds(0.5)
        quote_after_fault = self.bundle.engine.quotes[specimen]
        fault_state = self.case.state().manual
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.asked('snapshots'), snapshots_before + 1)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)
        self.assertGreater(quote_after_fault.source_at, quote_before.source_at)
        self.assertEqual(self.bundle.engine.manual_observations, {})
        self.assertEqual(self.manual.adapter.positions_read[self.case.alias][1], observed_before)
        self.assertFalse(self.bundle.engine.state.reconciled)
        self.assertEqual(self.manual.error, 'rate_limited')
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertFalse(fault_state.can_submit)
        self.assertTrue(fault_state.halted)
        self.assertEqual(self.manual.queries.tally.asked_today, daily_before)
        self.assertEqual(
            tuple(fault_state.reasons),
            ('manual_account_observation_required', 'manual_test_required', 'manual_unprotected_position', 'outcome_unknown', 'rate_limited'),
        )
        self.assertNotIn('stale_quote', fault_state.reasons)

        self.clock.value += timedelta(seconds=4.5)
        self.rounds(0.5)
        recovered_state = self.case.state().manual
        self.assertEqual(self.asked('list_positions'), positions_before + 1)
        self.assertEqual(self.asked('snapshots'), snapshots_before + 2)
        self.assertEqual(self.manual.error, '')
        self.assertTrue(self.bundle.engine.state.reconciled)
        self.assertGreater(self.observation().as_of, observed_before)
        self.assertEqual(self.manual.adapter.positions_read[self.case.alias][1], self.observation().as_of)
        self.assertGreater(self.bundle.engine.quotes[specimen].source_at, quote_after_fault.source_at)
        self.assertGreater(self.manual.queries.tally.asked_today, daily_before)
        self.assertNotIn('rate_limited', recovered_state.reasons)
        self.assertNotIn('stale_quote', recovered_state.reasons)
        self.assertEqual(
            tuple(recovered_state.reasons),
            ('manual_account_observation_required', 'manual_test_required', 'manual_unprotected_position', 'outcome_unknown'),
        )
        self.assertFalse(recovered_state.can_submit)
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)

    def test_delayed_lock_past_original_deadline_refuses_market_only_quote_update(self):
        self.case.ready()
        self.order()
        trade = self.native.trades[0]
        self.native.fill(trade, trade.order.quantity, Decimal(str(trade.order.price)))
        self.rounds(0.5)
        specimen = self.case.spec.instrument_id
        self.assertTrue(any(lot.instrument_id == specimen and lot.quantity for lot in self.bundle.engine.state.positions))
        self.rounds(1)
        position_time = self.manual.adapter.positions_read[self.case.alias][1]
        wait = (position_time + timedelta(seconds=14.5) - self.clock.now()).total_seconds()
        if wait > 0:
            self.rounds(wait)
        for _ in range(25):
            self.manual.queries.reserve(futures=False)

        positions_before = self.asked('list_positions')
        snapshots_before = self.asked('snapshots')
        placed_before = self.asked('place_order')
        observed_before = self.observation().as_of
        quote_before = self.bundle.engine.quotes[specimen]

        self.clock.value += timedelta(seconds=0.5)
        stamp = {'value': 100.0, 'after_fail_closed': False, 'late_on_lock': False}
        original_lock = self.bundle.lock
        original_failed = self.manual._failed

        def fail_closed(*args, **kwargs):
            result = original_failed(*args, **kwargs)
            stamp['after_fail_closed'] = True
            return result

        class DelayOnceAfterFailClosed:
            def __enter__(self):
                original_lock.__enter__()
                if stamp['after_fail_closed'] and not stamp['late_on_lock']:
                    stamp['value'] = 109.0
                    stamp['late_on_lock'] = True
                return self

            def __exit__(self, *exc):
                return original_lock.__exit__(*exc)

            def acquire(self, *args, **kwargs):
                return original_lock.acquire(*args, **kwargs)

            def release(self):
                return original_lock.release()

        self.bundle.lock = DelayOnceAfterFailClosed()
        self.manual._failed = fail_closed
        try:
            with patch.object(manual_runtime_module, 'monotonic', lambda: stamp['value']):
                self.manual.refresh()
        finally:
            self.bundle.lock = original_lock
            self.manual._failed = original_failed

        self.assertTrue(stamp['late_on_lock'])
        self.assertEqual(stamp['value'], 109.0)
        self.assertEqual(self.bundle.engine.quotes[specimen], quote_before)
        self.assertEqual(self.bundle.engine.quotes[specimen].source_at, quote_before.source_at)
        self.assertEqual(self.manual.error, 'rate_limited')
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertFalse(self.bundle.engine.state.reconciled)
        self.assertEqual(self.bundle.engine.manual_observations, {})
        self.assertEqual(self.manual.adapter.positions_read[self.case.alias][1], observed_before)
        self.assertFalse(self.case.state().manual.can_submit)
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.asked('snapshots'), snapshots_before + 1)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)

        # Normal pre-deadline market-only refresh still updates the quote while fail-closed.
        self.clock.value += timedelta(seconds=0.5)
        with patch.object(manual_runtime_module, 'monotonic', lambda: 100.0):
            self.manual.refresh()
        self.assertGreater(self.bundle.engine.quotes[specimen].source_at, quote_before.source_at)
        self.assertEqual(self.manual.error, 'rate_limited')
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertEqual(self.bundle.engine.manual_observations, {})
        self.assertFalse(self.case.state().manual.can_submit)
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.asked('snapshots'), snapshots_before + 2)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)

    def test_selection_above_four_futures_accounts_refuses_before_queries_or_preference_changes(self):
        owner = self.bundle.sinopac_connection
        environment = Environment.BROKER_SIMULATION
        futures_native = [SimpleNamespace(account_type='F', broker_id='SIM', account_id=f'FAKE{index}') for index in range(5)]
        stock_native = [SimpleNamespace(account_type='S', broker_id='SIM', account_id='FAKES0')]
        futures_accounts = discover_accounts(futures_native, environment, alias_key=owner.preferences.alias_key)
        stock_accounts = discover_accounts(stock_native, environment, alias_key=owner.preferences.alias_key)
        owner.accounts = discover_accounts([*futures_native, *stock_native], environment, alias_key=owner.preferences.alias_key)
        owner.preferences.save_accounts(owner.accounts, environment)

        futures_aliases = tuple(row.alias for row in futures_accounts)
        stock_aliases = tuple(row.alias for row in stock_accounts)
        self.assertEqual(len(futures_aliases), 5)
        self.assertEqual(len(stock_aliases), 1)
        self.assertEqual({row.alias for row in owner.accounts}, set(futures_aliases) | set(stock_aliases))

        oversized = futures_aliases
        within_cap = (*futures_aliases[:4], *stock_aliases)
        selected_before = owner.selected
        files_before = self._preference_files(owner.preferences)
        positions_before = self.asked('list_positions')
        owner.deadline = monotonic() + 10

        pref_writes = []
        patched = []
        if hasattr(owner.preferences, '__dict__'):
            had_in_dict = dict(owner.preferences.__dict__)
            for name in dir(owner.preferences):
                if name.startswith(('save', 'set_', 'write', 'update', 'clear', 'delete')):
                    original = getattr(owner.preferences, name, None)
                    if callable(original):

                        def make_spy(method_name, target):
                            def spy(*args, **kwargs):
                                pref_writes.append(method_name)
                                return target(*args, **kwargs)

                            return spy

                        setattr(owner.preferences, name, make_spy(name, original))
                        patched.append((name, name in had_in_dict, had_in_dict.get(name)))
        try:
            with self.assertRaises(DomainError) as refused:
                select_accounts(owner, oversized, owner.ticket)
        finally:
            for name, existed, prior in patched:
                if existed:
                    setattr(owner.preferences, name, prior)
                else:
                    delattr(owner.preferences, name)

        self.assertEqual(refused.exception.code, 'account_query_capacity')
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(owner.selected, selected_before)
        self.assertEqual(pref_writes, [])
        self.assertEqual(self._preference_files(owner.preferences), files_before)

        owner.deadline = monotonic() + 10
        select_accounts(owner, within_cap, owner.ticket)
        self.assertEqual(owner.selected, within_cap)
        queried = self.asked('list_positions') - positions_before
        self.assertGreaterEqual(queried, 4)
        self.assertLessEqual(queried, len(within_cap))


if __name__ == '__main__':
    unittest.main()
