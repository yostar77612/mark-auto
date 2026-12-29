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
from m14_allowance_market import AllowanceMarket, configure_allowance_sdk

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
        configure_allowance_sdk(self)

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
        market = AllowanceMarket(self)
        market.round(('TMFL6',))
        market.assert_mark('TMFL6')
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
        moments = set()
        for _ in range(20):
            market.round(('TMFL6',))
            moments.add(market.assert_mark('TMFL6').source_at)
        self.assertEqual(len(moments), 20)
        self.assertEqual(self.asked('snapshots'), 0)
        self.assertEqual(self.asked('place_order'), 0)
        self.assertEqual(len(self.native.trades), 1)
        market.assert_no_poll()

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
        market = AllowanceMarket(self)
        codes = tuple(market.ids)
        self.assertEqual(len(codes), 5)
        for _ in range(1200):  # same 600 seconds and 0.5s rounds that formerly spent 300 five-contract polls
            market.round(codes)
            for code in codes:
                market.assert_mark(code)
        self.assertEqual(dict(market.deliveries), {(code, topic): 1200 for code in codes for topic in ('tick', 'bid_ask')})
        market.assert_no_poll()
        # No callbacks are sent after this point. Re-reading yesterday's valid marks outside
        # their session is not a new malformed native callback and must not produce repeated warnings.
        with self.assertNoLogs('quantlab.trading.adapters.shioaji.execution_stream', 'WARNING'):
            self.clock.value = OPEN.replace(hour=20)
            self.rounds(600)
            self.assertEqual(self.bundle.engine.quotes, {})
            market.assert_no_poll()
            self.clock.value = OPEN.replace(hour=8, minute=50) + timedelta(days=3)
            self.rounds(400)
            self.rounds(120)  # same final two pre-open minutes, formerly 60 snapshot calls
            self.assertEqual(self.bundle.engine.quotes, {})
            market.assert_no_poll()
        self.assertEqual(self.asked('place_order'), 0)

    def test_an_empty_answer_is_written_down_once_and_the_quote_ages_as_before(self):
        self.contracts(5)
        replies = []

        def empty(rows):
            replies.append(len(rows))
            return []

        # Silence on a healthy subscription is not an empty native query. Exercise the genuine
        # five-contract empty bootstrap first, and then age real, successful callbacks separately.
        with self.assertLogs('quantlab.trading', 'WARNING') as logs:
            market = AllowanceMarket(self, bootstrap=empty)
            self.assertEqual(replies, [5])
            self.assertEqual(self.bundle.engine.quotes, {})
            market.round(tuple(market.ids))
            for code in market.ids:
                market.assert_mark(code)
            before = dict(self.bundle.engine.quotes)
            self.assertEqual(len(before), 5)
            self.rounds(35)
            self.assertEqual((self.bundle.engine.quotes, self.manual.error), (before, ''))
            self.assertIn('stale_quote', self.case.state().manual.reasons)
            market.assert_no_poll()
            self.assertEqual(self.asked('place_order'), 0)
        self.assertEqual([line for line in logs.output if 'empty answer' in line], logs.output)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('5 contracts; the daily market-data allowance may be used up', logs.output[0])
        self.assertNotIn(self.case.alias, logs.output[0])
        self.assertNotIn(self.native.account.account_id, logs.output[0])

    def test_a_contract_the_joint_answer_leaves_out_gets_its_quote_alone_without_another_query_in_the_round(self):
        self.contracts(5)
        code = 'TMFL6'
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            market = AllowanceMarket(self, bootstrap=lambda rows: [row for row in rows if row.code != code])
        self.assertTrue(any(market.ids[code] in line and 'quote missing' in line for line in logs.output))
        other = tuple(key for key in market.ids if key != code)
        self.assertEqual(len(other), 4)
        unique = []
        for _ in range(23):
            market.round(other, after=lambda: market.send(code, 'bid_ask'))
            self.assertNotIn(market.ids[code], self.bundle.engine.quotes)
            for key in other:
                market.assert_mark(key)
            unique.append(self.clock.now())

        # The recovery trade was struck half a second before receipt; the newer book must not re-date it.
        def recover():
            market.send(code, 'bid_ask')
            market.send(code, 'tick', source=self.clock.now() - timedelta(seconds=0.5))

        market.round(after=recover)
        unique.append(self.clock.now())
        self.assertEqual(len(set(unique)), 24)
        quote = market.assert_mark(code, source=self.clock.now() - timedelta(seconds=0.5), received=self.clock.now())
        self.assertLess(quote.source_at, quote.received_at)
        self.assertLessEqual((self.clock.now() - quote.source_at).total_seconds(), 10)
        self.assertEqual(quote.source_at.microsecond % 500000, 0)
        market.assert_no_poll()
        self.assertEqual(self.asked('place_order'), 0)

    def test_a_missing_neighbour_does_not_take_a_round_from_a_held_contract(self):
        self.contracts(5)
        held, missing = 'TMFL6', 'TMFA7'
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            market = AllowanceMarket(self, bootstrap=lambda rows: [row for row in rows if row.code != missing])
        self.assertTrue(any(market.ids[missing] in line and 'quote missing' in line for line in logs.output))
        market.round((held,))
        self.order()
        trade = self.native.trades[0]
        self.native.fill(trade, trade.order.quantity, Decimal(str(trade.order.price)))
        market.round((held,))
        self.assertTrue(any(lot.instrument_id == market.ids[held] and lot.quantity == 1 for lot in self.bundle.engine.state.positions))
        moments = set()
        for _ in range(30):
            market.round((held,), after=lambda: market.send(missing, 'bid_ask'))
            moments.add(market.assert_mark(held).source_at)
            self.assertNotIn(market.ids[missing], self.bundle.engine.quotes)
        self.assertEqual(len(moments), 30)
        self.assertEqual(self.asked('place_order'), 1)
        self.assertEqual(len(self.native.trades), 1)
        market.assert_no_poll()

    def test_two_held_contracts_keep_both_fresh_when_the_joint_answer_drops_one(self):
        self.contracts(2)
        first, second = 'TMFL6', 'TMFA7'
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            market = AllowanceMarket(self, bootstrap=lambda rows: [row for row in rows if row.code != second])
        self.assertTrue(any(market.ids[second] in line and 'quote missing' in line for line in logs.output))
        # The original method supplied two protected IDs directly to the actual quote scheduler.
        # Keep that boundary, now the native lease manager + ordinary coordinator pump. The separate
        # fill case above exercises discovery of a real held lot by the account-query worker.
        bindings = tuple(self.manual.adapter.bindings)
        held = frozenset(bindings)
        self.assertEqual(held, frozenset(market.ids.values()))
        start, updates, secondary = self.clock.now(), [], []
        for n in range(1, 63):
            self.clock.value += timedelta(seconds=0.5)
            self.assertEqual(self.manual.adapter.sync_quote_streams(bindings, protected=held), {})
            market.pair(first)
            if n % 10 == 0:
                market.pair(second)
                secondary.append(self.clock.now())
            elif n < 10:
                market.send(second, 'bid_ask')
            else:
                # Do not allow this late, already superseded pair to overwrite a healthy held price.
                market.pair(second, source=start, price=24123)
            self.manual.pump_quotes(self.bundle.engine)
            updates.append(market.assert_mark(first).source_at)
            if n < 10:
                self.assertNotIn(market.ids[second], self.bundle.engine.quotes)
            else:
                market.assert_mark(second, source=secondary[-1])
            if self.clock.now() - start >= timedelta(seconds=10):
                for key in held:
                    self.assertIn(key, self.bundle.engine.quotes)
                    q = self.bundle.engine.quotes[key]
                    self.assertGreater(q.source_at, start)
                    self.assertLessEqual((self.clock.now() - q.source_at).total_seconds(), 10)
        self.assertEqual(set(self.bundle.engine.quotes), set(held))
        self.assertEqual(len(updates), 62)
        self.assertEqual(len(set(updates)), 62)
        self.assertEqual(len(set(secondary)), 6)
        self.assertEqual(self.asked('place_order'), 0)
        market.assert_no_poll()

    def test_single_retry_requires_the_requested_contract_code_and_recovers(self):
        self.contracts(5)
        market = AllowanceMarket(self)
        code, neighbor = 'TMFL6', 'TMFA7'
        market.round(tuple(market.ids))
        before = market.assert_mark(code)
        attempts_before = tuple(market.deliveries[code, topic] for topic in ('tick', 'bid_ask'))
        self.assertEqual(attempts_before, (1, 1))
        self.rounds(6)
        # A row for another subscribed contract can update only its own binding.
        market.round(after=lambda: market.pair(code, payload_code=neighbor, price=25777))
        self.assertEqual(tuple(market.deliveries[code, topic] for topic in ('tick', 'bid_ask')), (2, 2))
        market.assert_mark(neighbor, price=25777)
        self.assertEqual(self.bundle.engine.quotes[market.ids[code]], before)
        self.rounds(4.5)
        with self.assertLogs('quantlab.trading', 'WARNING') as logs:
            market.round(after=lambda: market.pair(code, payload_code=None))
        self.assertTrue(any('unknown_code' in line or 'invalid_callback' in line for line in logs.output))
        self.assertEqual(tuple(market.deliveries[code, topic] for topic in ('tick', 'bid_ask')), (3, 3))
        self.assertEqual(self.bundle.engine.quotes[market.ids[code]], before)
        self.rounds(4.5)
        market.round((code,))
        q = market.assert_mark(code)
        self.assertEqual(q.source_at, self.clock.now())
        self.assertEqual(market.deliveries[code, 'tick'], 4)
        self.assertEqual(market.deliveries[code, 'bid_ask'], 4)
        market.assert_no_poll()
        self.assertEqual(self.asked('place_order'), 0)

    def test_a_joint_query_that_always_fails_leaves_each_contract_a_quote_of_its_own(self):
        self.contracts(5)
        failed = []

        def timeout(rows):
            failed.append(len(rows))
            raise TimeoutError('private')

        with self.assertLogs(LOGGER, 'WARNING') as logs:
            market = AllowanceMarket(self, bootstrap=timeout)
        self.assertEqual(failed, [5])
        for key in market.ids.values():
            self.assertTrue(any(key in line for line in logs.output), key)
        self.assertFalse(any('private' in line for line in logs.output))
        start = self.clock.now()
        self.assertEqual(self.bundle.engine.quotes, {})
        for n in range(40):
            code = tuple(market.ids)[n % 5]
            market.round((code,))
            market.assert_mark(code)
        self.assertEqual(set(self.bundle.engine.quotes), set(market.ids.values()))
        for i, code in enumerate(market.ids):
            timestamp = start + timedelta(seconds=(36 + i) * 0.5)
            self.assertGreater(market.assert_mark(code, source=timestamp).source_at, start)
        self.assertEqual(self.asked('place_order'), 0)
        market.assert_no_poll()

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
        market = AllowanceMarket(self)
        market.round(('TMFL6',))
        market.assert_mark('TMFL6')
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

        market.round(('TMFL6',))
        market.assert_mark('TMFL6')
        quote_after_fault = self.bundle.engine.quotes[specimen]
        fault_state = self.case.state().manual
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.asked('snapshots'), snapshots_before)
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
        market.round(('TMFL6',))
        market.assert_mark('TMFL6')
        recovered_state = self.case.state().manual
        self.assertEqual(self.asked('list_positions'), positions_before + 1)
        self.assertEqual(self.asked('snapshots'), snapshots_before)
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
        market.assert_no_poll()

    def test_delayed_lock_past_original_deadline_refuses_market_only_quote_update(self):
        market = AllowanceMarket(self)
        market.round(('TMFL6',))
        market.assert_mark('TMFL6')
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
        market.pair('TMFL6')
        late_event_time = self.clock.now()
        self.assertGreater(late_event_time, quote_before.source_at)
        self.assertEqual(self.manual.adapter.stream_quotes((specimen,))[specimen].source_at, late_event_time)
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
        self.assertEqual(self.asked('snapshots'), snapshots_before)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)

        # Normal pre-deadline market-only refresh still updates the quote while fail-closed.
        self.clock.value += timedelta(seconds=0.5)
        market.pair('TMFL6')
        with patch.object(manual_runtime_module, 'monotonic', lambda: 100.0):
            self.manual.refresh()
        market.assert_mark('TMFL6')
        self.assertGreater(self.bundle.engine.quotes[specimen].source_at, quote_before.source_at)
        self.assertEqual(self.manual.error, 'rate_limited')
        self.assertTrue(self.bundle.engine.state.stopped)
        self.assertEqual(self.bundle.engine.manual_observations, {})
        self.assertFalse(self.case.state().manual.can_submit)
        self.assertEqual(self.asked('list_positions'), positions_before)
        self.assertEqual(self.asked('snapshots'), snapshots_before)
        self.assertEqual(self.asked('place_order'), placed_before)
        self.assertEqual(len(self.native.trades), 1)
        market.assert_no_poll()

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
