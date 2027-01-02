from dataclasses import replace
from decimal import Decimal as D
import unittest

import test_official_daily_research as fixtures
from quantlab.trading.application.research import research
from quantlab.trading.domain.models import Environment, Side
from quantlab.trading.domain.validation import DomainError


class DailyStops(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.OfficialDailyResearchTests()
        self.case.setUp()

    def compute(self, **changes):
        c = self.case
        bars = list(c.history.bars)
        for index, values in changes.items():
            i = int(index[1:])
            bars[i] = replace(bars[i], **{k: D(v) for k, v in values.items()})
        return c.compute(replace(c.history, bars=tuple(bars)))

    def test_worker_transports_count_separately_from_evidence(self):
        from unittest.mock import Mock, patch
        from quantlab.trading.application.codec import dumps, loads
        from quantlab.trading.runtime import research_worker as worker

        c = self.case
        bars = list(c.history.bars)
        bars[4] = replace(bars[4], low=D('90'))
        job = c.job(replace(c.history, bars=tuple(bars)))
        channel = Mock()
        channel.recv_bytes.return_value = dumps(job).encode()
        with patch.object(worker, '_owner_guard', return_value=None):
            worker._research_child(channel, worker.WorkerFault.NONE.value, c.engine.clock.now().isoformat())
        reply = loads(channel.send_bytes.call_args.args[0].decode())
        self.assertEqual(reply.stop_count, 1)
        self.assertNotIn('stop_count', dumps(reply.result))

    def test_evidence_cannot_supply_session_count(self):
        import json
        from quantlab.trading.application.codec import dumps, loads

        payload = json.loads(dumps(self.compute()))
        for key in ('stop_count', 'run_stops'):
            with self.subTest(key=key), self.assertRaises(DomainError):
                loads(json.dumps({**payload, 'fields': {**payload['fields'], key: 1}}))

    def test_touch_recovery_and_stop_setting(self):
        c = self.case
        c.record = replace(c.record, parameters=replace(c.record.parameters, stop_fraction=D('.02')))
        result = self.compute(d4={'low': '98'})
        self.assertEqual((result.trades[0].exit_index, result.trades[0].exit), (4, D(98)))
        self.assertEqual(result.stop_count, 1)
        c.record = replace(c.record, parameters=replace(c.record.parameters, stop_fraction=D('.05')))
        unchanged = self.compute(d4={'low': '98'})
        self.assertEqual(unchanged.trades, c.compute().trades)
        self.assertEqual((unchanged.net_pnl, unchanged.stop_count), (0, 0))

    def test_stock_waits_through_tomorrow_then_gaps(self):
        r = self.compute(d1={'low': '90'}, d2={'low': '90'}, d3={'open': '94', 'low': '92'})
        self.assertEqual((r.trades[0].exit_index, r.trades[0].exit), (3, D(94)))

    def test_three_round_trips(self):
        c = self.case
        c.engine.fees = replace(c.engine.fees, buy_rate=D('.001'), sell_rate=D('.001'), sell_tax_rate=D('.003'), slippage_ticks=1)
        r = self.compute(d11={'low': '97'}, d21={'open': '90', 'low': '90'})
        # 100.01 costs 101. Sales cost ceil(4 * price). Last trade closes normally.
        self.assertEqual(
            [(t.entry, t.exit, t.gross, t.costs) for t in r.trades],
            [(D('100.01'), D('96.99'), -3020, 489), (D('100.01'), D('89.99'), -10020, 461), (D('100.01'), D('99.99'), -20, 501)],
        )
        self.assertEqual((r.stop_count, r.costs, r.net_pnl), (2, 1451, -14511))

    def test_drawdown_marks_unrealized_and_costs(self):
        c = self.case
        c.engine.fees = replace(c.engine.fees, minimum_fee=D('20'))
        r = self.compute(d2={'low': '90', 'close': '90'})
        self.assertEqual((r.drawdown, r.net_pnl), (10040, -120))

    def test_short_entry_day_and_gap(self):
        c = self.case
        spec = c.engine.catalog.instruments[1]
        record = replace(c.record, form=replace(c.record.form, market=spec.market, instrument_id=spec.instrument_id, direction=Side.SELL))
        for index, opened, expected in ((1, 100, 103), (2, 110, 111)):
            bars = list(c.raw)
            bars[index] = replace(bars[index], open=D(opened), high=D(111))
            r = research(record, spec, c.calendar, tuple(bars), c.engine.fees)
            self.assertEqual((r.trades[0].exit_index, r.trades[0].exit), (index, D(expected)))

    def test_short_drawdown_includes_unrealized_loss(self):
        c = self.case
        spec = c.engine.catalog.instruments[1]
        record = replace(c.record, form=replace(c.record.form, market=spec.market, instrument_id=spec.instrument_id, direction=Side.SELL))
        bars = list(c.raw)
        bars[1] = replace(bars[1], low=D(90), close=D(90))
        r = research(record, spec, c.calendar, tuple(bars), c.engine.fees)
        # Short from 99, first mark at 90 gives a peak of 90.
        # Three 99 -> 101 round trips lose 20 each.
        self.assertEqual((r.drawdown, r.net_pnl, r.stop_count), (150, -60, 0))

    def test_missing_range_rejected(self):
        c = self.case
        record = replace(c.record, form=replace(c.record.form, environment=Environment.LOCAL))
        for field in ('high', 'low'):
            with self.assertRaisesRegex(DomainError, 'high.*low'):
                research(record, c.spec, c.calendar, (replace(c.raw[0], **{field: None}), *c.raw[1:]), c.engine.fees)

    def test_legacy_producer_cannot_activate(self):
        import test_m2_strategy_management as management
        from quantlab.trading.application.codec import dumps, loads
        from quantlab.trading.application.contracts import UiAction

        case = management.StrategyManagementTests()
        case.setUp()
        ref = case.create()
        case.research(ref)
        record = case.engine.strategy(ref)
        old = replace(loads(record.research_blob), producer='markauto-trading-v2-training-1')
        case.engine.update_strategy(replace(record, research_blob=dumps(old)), 'old_fixture')
        self.assertEqual(case.command(UiAction.DEPLOY, target_id=ref, accepted=False).code, 'strategy_evidence_stale')

    def test_missing_range_reaches_worker_feedback(self):
        from quantlab.trading.application.errors import ERROR_TABLE
        from quantlab.trading.runtime.research_worker import ResearchReply

        reply = ResearchReply('a' * 32, 1, error_code='daily_range_missing')
        self.assertIn('最高價', str(ERROR_TABLE[reply.error_code]))

    def test_one_day_stock_waits_and_confirmed_intraday_uses_worse_close(self):
        from quantlab.trading.domain.models import HoldingKind, HoldingPolicy

        c = self.case
        c.record = replace(c.record, policy=HoldingPolicy(HoldingKind.CUSTOM, 0, 1), form=replace(c.record.form, max_days=1))
        self.assertEqual(self.compute().trades[0].exit_index, 3)
        c.record = replace(
            c.record,
            policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0),
            form=replace(c.record.form, holding_kind=HoldingKind.INTRADAY, max_days=0),
            parameters=replace(c.record.parameters, stock_intraday_enabled=True, stock_intraday_confirmed=True),
        )
        result = self.compute(d1={'close': '95', 'low': '94'})
        self.assertEqual((result.trades[0].exit_index, result.trades[0].exit, result.stop_count), (1, D('95'), 1))

    def test_version_changed(self):
        self.assertNotEqual(self.compute().producer, 'markauto-trading-v2-training-1')
