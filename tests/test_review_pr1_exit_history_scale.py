"""PR 1 supplementary scale and writer-lease acceptance tests (rows X-3 and X-4)."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import shutil
import time
import unittest

from test_review_pr1_exit_history import open_engine_on_path, seed_synthetic_orders
from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.adapters.shioaji.gateway import ShioajiAdapter
from quantlab.trading.application import automatic
from quantlab.trading.application.manual_trading import ManualTradingService
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment, OrderStatus
from quantlab.trading.ports.contracts import BrokerOrder
from quantlab.trading.runtime.manual_trading import ManualExecutionGateway, _OrderCacheFence

SIM = Environment.BROKER_SIMULATION


class ExitHistoryScaleAcceptanceTests(ReviewSimHarness):
    """Acceptance rows X-3 (1,500 orders + real 30 s lease) and X-4 (1,000 vs 2,000 scaling)."""

    def _session_time(self, hour: int, minute: int, second: int = 0):
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        return session.opens_at.replace(hour=hour, minute=minute, second=second)

    def _seed_closed_forced_exit(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1)
        t0 = self._session_time(13, 35)
        self.step_time(t0, bid=D('24999'), ask=D('25000'), last=D('25000'))
        self.pump()
        self.case.native.fill(self.case.native.trades[-1], 1, D('24999'))
        self.step_time(t0 + timedelta(seconds=2), bid=D('24999'), ask=D('25000'), last=D('25000'))
        self.pump()
        return t0

    def test_x3_1500_orders_real_30s_lease_opens_and_recovers_stop_loss(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, open_lot = self.open_and_fill(intraday=False, contracts=1, stop_fraction=D('.001'), minute=1)
        self.assertEqual(open_lot.quantity, 1)

        base_state = self.engine.state
        ledger_path = self.root / 'x3-1500.sqlite'
        self._ledger.backup(ledger_path)
        needed = max(1, 1500 - len(base_state.orders))
        final_state = seed_synthetic_orders(ledger_path, base_state, needed, include_forced_exit=True)
        self.assertGreaterEqual(len(final_state.orders), 1500)

        # Open fresh TradingEngine with a REAL 30-second writer lease and real wall-clock ownership_clock.
        self.clock.value = self._session_time(9, 5)
        started = time.perf_counter()
        ledger, reopened = open_engine_on_path(
            ledger_path,
            self.engine,
            clock=self.clock,
            ownership_clock=lambda: datetime.now(timezone.utc),
            lease_seconds=30,
            baseline=False,
        )
        elapsed = time.perf_counter() - started
        self._ledger = ledger
        self.addCleanup(ledger.close)
        self.assertLess(elapsed, 30.0, f'startup took {elapsed:.2f}s')

        # Rewire adapter/runtime and confirm stop-loss protection resumes cleanly on open_lot.
        case = self.case
        adapter = ShioajiAdapter(
            case.execution,
            case.clock,
            SIM,
            dict(case.adapter.accounts),
            tuple(case.adapter.bindings.values()),
            tuple(case.adapter.capabilities.values()),
            dict(case.adapter.allocations),
            sdk_version='1.7.9',
            read_only=False,
            execution_enabled=True,
            share_unit='Share',
        )
        adapter.attach_authenticated()
        case.adapter = adapter
        self.fence = _OrderCacheFence()
        self.gateway = ManualExecutionGateway(adapter, self.fence)
        reopened.gateways = {ref: self.gateway for ref in reopened.gateways}
        adapter.account_sequences.update({row.account_ref: row.sequence for row in reopened.state.cursors if row.account_ref in adapter.accounts})
        for order in reopened.state.orders:
            if order.broker_ref and not order.key.startswith(('synth:', 'forced-exit:prior-lot:')):
                adapter.orders[order.order_id] = BrokerOrder(
                    order.order_id, order.plan, order.filled, order.average_price, order.status, order.broker_ref, case.clock.now()
                )
        for quote in self.engine.quotes.values():
            reopened.quote(replace(quote, source_at=case.clock.now(), received_at=case.clock.now(), trade_date=case.clock.now().date()))
        case.engine = self.engine = reopened
        case.service = ManualTradingService(
            reopened,
            validate_scope=case.validate_scope,
            limits=tuple(case.service.limits.values()),
            cost_source=case.service.cost_source,
            margin_source=case.service.margin_source,
        )
        self._wire_runtime()
        self.refresh()
        automatic.reconcile_automatic(self.engine)

        # Trigger stop-loss (bid=24970 <= 24975) -> protective exit must fire immediately!
        self.step_time(self._session_time(9, 5, 5), bid=D('24970'), ask=D('24971'), last=D('24970'))
        self.pump()
        exits = self.exit_orders(open_lot.lot_id)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].status, OrderStatus.ACCEPTED)
        self.assertEqual(exits[0].plan.limit_price, D('24970'))
        self.assertLessEqual(self.max_working_exits, 1)

    def _measure_startup(self, src_path, label: str):
        base_path = self.root / f'x4-{label}-base.sqlite'
        cand_path = self.root / f'x4-{label}-cand.sqlite'
        shutil.copy2(src_path, base_path)
        shutil.copy2(src_path, cand_path)
        # Warm OS page cache for both identical files.
        base_path.read_bytes()
        cand_path.read_bytes()

        t0 = time.perf_counter()
        base_ledger, _ = open_engine_on_path(base_path, self.engine, clock=self.clock, lease_seconds=300, baseline=True)
        base_elapsed = time.perf_counter() - t0
        base_ledger.close()

        t1 = time.perf_counter()
        cand_ledger, _ = open_engine_on_path(cand_path, self.engine, clock=self.clock, lease_seconds=300, baseline=False)
        cand_elapsed = time.perf_counter() - t1
        cand_ledger.close()
        return base_elapsed, cand_elapsed

    def test_x4_1000_and_2000_orders_indexing_overhead_and_scaling(self):
        self._seed_closed_forced_exit()
        base_state = self.engine.state
        ledger_path = self.root / 'x4-scale.sqlite'
        self._ledger.backup(ledger_path)

        # 1,000 orders ledger.
        need_1000 = max(1, 1000 - len(base_state.orders))
        state_1000 = seed_synthetic_orders(ledger_path, base_state, need_1000, start_index=1)
        self.assertGreaterEqual(len(state_1000.orders), 1000)
        base_1000, cand_1000 = self._measure_startup(ledger_path, '1000')
        extra_1000 = max(0.0, cand_1000 - base_1000)
        self.assertLessEqual(
            extra_1000,
            base_1000 * 0.50,
            f'1000-order extra indexing time {extra_1000:.3f}s exceeds 50% of baseline {base_1000:.3f}s (cand={cand_1000:.3f}s)',
        )

        # Extend to 2,000 orders ledger.
        need_2000 = max(1, 2000 - len(state_1000.orders))
        state_2000 = seed_synthetic_orders(ledger_path, state_1000, need_2000, start_index=need_1000 + 1)
        self.assertGreaterEqual(len(state_2000.orders), 2000)
        base_2000, cand_2000 = self._measure_startup(ledger_path, '2000')
        extra_2000 = max(0.0, cand_2000 - base_2000)
        self.assertLessEqual(
            extra_2000,
            base_2000 * 0.50,
            f'2000-order extra indexing time {extra_2000:.3f}s exceeds 50% of baseline {base_2000:.3f}s (cand={cand_2000:.3f}s)',
        )
        # Subtract baseline growth: extra indexing time at 2,000 orders must not exceed 2.5x of 1,000 orders (with small jitter floor when near zero).
        self.assertLessEqual(
            extra_2000,
            max(extra_1000 * 2.5, base_2000 * 0.10),
            f'2000-order extra {extra_2000:.3f}s grew >2.5x over 1000-order extra {extra_1000:.3f}s (base 1k={base_1000:.3f}s, 2k={base_2000:.3f}s)',
        )


if __name__ == '__main__':
    unittest.main()
