"""M11-B tests: DS18-MXF fixed 1-lot intraday model, T3 risk caps, MXF fee plumbing, evidence invalidation, LIVE/LOCAL guards, and UI."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
import shiboken6

from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.research_model_dialog import ResearchModelDialog, _near_future_instrument
from desktop_app.features.trading.research_model_view import (
    research_model_activate_summary,
    research_model_decision_text,
    research_model_instrument_label,
    research_model_policy_label,
)
from desktop_app.features.trading.strategy_controls import strategy_block_reason
from quantlab.trading.application import automatic
from quantlab.trading.application.automatic_state import IntradayModelDecision
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import MarketView, StrategyForm, StrategyProductView
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.manual_contracts import ManualOrderForm
from quantlab.trading.application.performance import liquidation_value, unrealized_liquidation
from quantlab.trading.application.research import ResearchResult, research_fingerprint
from quantlab.trading.application.research_model_execution import (
    evaluate_intraday_research_model,
    observe_research_model_limits,
    research_model_evidence_materials,
    research_model_intraday_entry_plan,
    research_model_risk_policy,
    resolve_research_model_spec,
)
from quantlab.trading.application.reservations import current_reservations
from quantlab.trading.application.sessions import fee_fingerprint
from quantlab.trading.application.views import snapshot as build_snapshot
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.intraday_models import (
    MTX_POINT_VALUE,
    IntradayBar,
    IntradaySession,
    run_ds18,
)
from quantlab.trading.domain.models import (
    Environment,
    HoldingKind,
    HoldingPolicy,
    InstrumentSpec,
    Market,
    OrderPlan,
    QuantityUnit,
    Quote,
    Side,
)
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.risk import RiskPolicy
from quantlab.trading.domain.strategy import (
    RESEARCH_MODEL_SPECS,
    StrategyParameters,
    validate_strategy_parameters,
)
from quantlab.trading.domain.validation import DomainError
import test_ds18_engine as ds18_support
import test_m11a_mxf_platform as m11a
import test_research_model_strategies as m8a
import test_research_model_strategy_ui as m8b_ui
import test_trading_ui as ui_support

D = Decimal
UTC = timezone.utc
SIM = Environment.BROKER_SIMULATION


def _mxf_spec(
    instrument_id: str,
    *,
    month: str,
    expiry: date,
    effective_at: datetime,
    margin: Decimal | None = D('175250'),
) -> InstrumentSpec:
    return InstrumentSpec(
        instrument_id,
        Market.INDEX_FUTURE,
        'TWD',
        QuantityUnit.CONTRACT,
        1,
        D('50'),
        D('1'),
        'MXF',
        'shioaji-1.7.9-generated-v1',
        'shioaji-ContractV2-MXF',
        effective_at,
        expiry=expiry,
        margin=margin,
        exchange='TAIFEX',
        delivery_month=month,
        tick_rule_id='fixed-MXF-v1',
    )


class _MxfModelFixture:
    """Wraps m8a._ModelFixture and adds MXF near + next contracts to catalog, adapter bindings, and quotes."""

    def __init__(self, cleanup, *, mxf_fee: Decimal = DEFAULT_MXF_FEE_PER_CONTRACT, mxf_margin: Decimal | None = D('175250')):
        self.base = m8a._ModelFixture(cleanup)
        self.engine: TradingEngine = self.base.engine
        self.engine.mxf_fee_per_contract = mxf_fee
        self.tmf_near = self.base.front_spec
        self.tmf_next = self.base.next_spec
        self.mxf_near = _mxf_spec(
            f'MXF:{self.tmf_near.delivery_month}',
            month=self.tmf_near.delivery_month,
            expiry=self.tmf_near.expiry,
            effective_at=self.tmf_near.effective_at,
            margin=mxf_margin,
        )
        self.mxf_next = _mxf_spec(
            f'MXF:{self.tmf_next.delivery_month}',
            month=self.tmf_next.delivery_month,
            expiry=self.tmf_next.expiry,
            effective_at=self.tmf_next.effective_at,
            margin=mxf_margin,
        )
        self.engine.catalog = Catalog((*self.engine.catalog.instruments, self.mxf_near, self.mxf_next))
        # Register MXF bindings in the fake Shioaji adapter + ManualSDK double so SIM submissions & fills work end-to-end.
        from types import SimpleNamespace
        from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
        from test_trading_sdk_facade import contract as make_sdk_contract

        adapter = self.base.case.adapter
        near_code = f'MXF{self.mxf_near.delivery_month}'
        next_code = f'MXF{self.mxf_next.delivery_month}'
        adapter.bindings[self.mxf_near.instrument_id] = InstrumentBinding(self.mxf_near, near_code)
        adapter.bindings[self.mxf_next.instrument_id] = InstrumentBinding(self.mxf_next, next_code)
        native = self.base.case.native
        mxf_items = {
            near_code: make_sdk_contract(near_code, futures=True),
            next_code: make_sdk_contract(next_code, futures=True),
        }
        mxf_infos = {
            near_code: SimpleNamespace(
                **vars(mxf_items[near_code]),
                delivery_month=self.mxf_near.delivery_month,
                delivery_date=self.mxf_near.expiry,
                multiplier=float(self.mxf_near.multiplier),
                tick=float(self.mxf_near.tick_size),
                tick_basis='fixed',
                tick_rule=None,
            ),
            next_code: SimpleNamespace(
                **vars(mxf_items[next_code]),
                delivery_month=self.mxf_next.delivery_month,
                delivery_date=self.mxf_next.expiry,
                multiplier=float(self.mxf_next.multiplier),
                tick=float(self.mxf_next.tick_size),
                tick_basis='fixed',
                tick_rule=None,
            ),
        }
        old_get, old_info = native._contracts.get, native._contracts.info
        native._contracts = SimpleNamespace(
            get=lambda code: mxf_items[code] if code in mxf_items else old_get(code),
            info=lambda item: mxf_infos[item.code] if getattr(item, 'code', None) in mxf_infos else old_info(item),
        )

        def _list_positions_by_contract(account=None, unit=None, timeout=30000, cb=None):
            native._record('list_positions', account=account, unit=unit, timeout=timeout)
            by_code: dict[str, tuple[int, float]] = {}
            for trade in native.trades:
                code = getattr(trade.contract, 'code', 'TMFL6')
                delta = trade.status.deal_quantity * (1 if trade.order.action == 'Buy' else -1)
                prev_qty, prev_price = by_code.get(code, (0, float(trade.order.price)))
                by_code[code] = (prev_qty + delta, prev_price)
            return [
                SimpleNamespace(code=code, direction='Buy' if qty > 0 else 'Sell', quantity=abs(qty), price=price)
                for code, (qty, price) in by_code.items()
                if qty
            ]

        native.list_positions = _list_positions_by_contract
        self.quote_mxf(D('20120'))

    def quote_mxf(self, price: Decimal, *, instrument_id: str | None = None, bid: Decimal | None = None, ask: Decimal | None = None) -> None:
        inst = instrument_id or self.mxf_near.instrument_id
        now = self.engine.clock.now()
        self.engine.quote(
            Quote(
                inst,
                bid if bid is not None else price,
                ask if ask is not None else price,
                price,
                now,
                now,
                self.engine.state.trading_day,
                sequence=self.engine.quote_count + 1,
                source='SHIOAJI',
            )
        )

    def set_time(self, moment: datetime, *, price: Decimal = D('20120'), spread: Decimal = D('0'), adopt: bool = True) -> None:
        self.base.set_time(moment, price=price, spread=spread, adopt=False)
        for key in (self.mxf_near.instrument_id, self.mxf_next.instrument_id):
            self.quote_mxf(price, instrument_id=key, bid=price, ask=price + spread)
        if adopt:
            from quantlab.trading.application.events import cursor as event_cursor

            observations = tuple(self.base.case.adapter.observe_manual(ref, event_cursor(self.engine, ref)) for ref in self.engine.gateways)
            self.base.case.service.adopt(observations)

    def make_form(
        self,
        *,
        name: str = 'DS18 小台當沖',
        allocation: Decimal = D('300000'),
        risk_fraction: Decimal = D('0.03'),
        instrument_id: str | None = None,
        environment: Environment = SIM,
        account_ref: str = 'future-alias',
        holding_kind: HoldingKind = HoldingKind.INTRADAY,
        min_days: int = 0,
        max_days: int = 0,
    ) -> StrategyForm:
        return StrategyForm(
            name,
            Market.INDEX_FUTURE,
            holding_kind,
            min_days,
            max_days,
            Side.BUY,
            instrument_id or self.mxf_near.instrument_id,
            account_ref,
            environment,
            allocation,
            risk_fraction,
            'RESEARCH_MODEL',
            expiry_action='EXIT',
        )

    def make_params(
        self,
        *,
        contracts: int = 1,
        bar_interval: str = '1m',
        instrument_rule: str = 'MXF_NEAR',
        model: str = 'DS18_MXF',
        allocation: Decimal = D('300000'),
    ) -> StrategyParameters:
        return StrategyParameters(bar_interval, D('0.01'), allocation, contracts=contracts, instrument_rule=instrument_rule, research_model=model)

    def deploy_ds18_mxf(self, *, allocation: Decimal = D('300000')):
        today = self.engine.state.trading_day
        self.base.install_board(ds18_support._synthetic_ds18_history(today, total_days=125))
        ref = self.engine.create_strategy(self.make_form(allocation=allocation), self.make_params(allocation=allocation))
        with self.engine.lock:
            self.engine.validate_strategy(ref)
            run_research(self.engine, ref, ())
            self.engine.deploy(ref)
        return self.engine.strategy(ref)


class Ds18MxfDomainTests(unittest.TestCase):
    def test_spec_table_parameters_validation_and_t3_risk_policy(self):
        spec = RESEARCH_MODEL_SPECS['DS18_MXF']
        self.assertEqual(spec.holding_kind, HoldingKind.INTRADAY)
        self.assertEqual((spec.min_days, spec.max_days), (0, 0))
        self.assertEqual(spec.bar_interval, '1m')
        self.assertEqual(spec.instrument_rule, 'MXF_NEAR')
        self.assertEqual(spec.product_root, 'MXF')
        self.assertEqual(spec.risk_fraction, D('0.03'))
        self.assertEqual(spec.min_allocation, D('300000'))
        self.assertEqual(spec.max_allocation, D('10000000'))
        self.assertEqual(spec.fixed_contracts, 1)
        self.assertEqual(spec.risk_budget_multiplier, D('6'))
        self.assertEqual(spec.daily_loss_fraction, D('0.25'))
        self.assertEqual(spec.effective_trade_risk_fraction, D('0.18'))

        # RiskPolicy validation & defaults are untouched.
        default_policy = RiskPolicy()
        self.assertEqual(default_policy.total_budget, D('100000'))
        self.assertEqual(default_policy.trade_fraction, D('0.02'))
        self.assertEqual(default_policy.daily_fraction, D('0.10'))
        with self.assertRaises(DomainError):
            RiskPolicy(trade_fraction=D('0.18'))
        with self.assertRaises(DomainError):
            RiskPolicy(daily_fraction=D('0.25'))

        # MXF_NEAR only allowed for DS18_MXF.
        valid_params = StrategyParameters('1m', D('0.01'), D('300000'), contracts=1, instrument_rule='MXF_NEAR', research_model='DS18_MXF')
        for bad_model in ('', 'ES10', 'ES18', 'DS18'):
            with self.assertRaises(DomainError) as ctx:
                StrategyParameters('1m', D('0.01'), D('300000'), contracts=1, instrument_rule='MXF_NEAR', research_model=bad_model)
            self.assertEqual(ctx.exception.code, 'strategy_parameters_invalid')

        mxf = m11a.mxf_spec('MXF:202611')
        tmf = replace(mxf, instrument_id='TMF:202611', multiplier=D('10'), underlying='TMF', margin=D('50000'))
        # Valid DS18_MXF passes.
        validate_strategy_parameters(HoldingKind.INTRADAY, mxf, valid_params, policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0))
        # contracts != 1 rejected.
        bad_qty = StrategyParameters('1m', D('0.01'), D('300000'), contracts=2, instrument_rule='MXF_NEAR', research_model='DS18_MXF')
        with self.assertRaises(DomainError) as ctx:
            validate_strategy_parameters(HoldingKind.INTRADAY, mxf, bad_qty, policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0))
        self.assertEqual(ctx.exception.code, 'strategy_parameters_invalid')
        # TMF spec rejected for DS18_MXF.
        with self.assertRaises(DomainError) as ctx:
            validate_strategy_parameters(HoldingKind.INTRADAY, tmf, valid_params, policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0))
        self.assertEqual(ctx.exception.code, 'strategy_instrument_restricted')
        # MXF spec rejected for regular strategies & TMF research models.
        for other_params in (
            StrategyParameters('5m', D('0.01'), D('100000'), contracts=1, instrument_rule='EXACT'),
            StrategyParameters('1m', D('0.01'), D('1000000'), contracts=1, instrument_rule='TMF_NEAR', research_model='DS18'),
        ):
            with self.assertRaises(DomainError) as ctx:
                validate_strategy_parameters(HoldingKind.INTRADAY, mxf, other_params, policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0))
            self.assertEqual(ctx.exception.code, 'strategy_instrument_restricted')


class Ds18MxfEngineE2ETests(unittest.TestCase):
    def test_ac4_create_research_deploy_entry_and_stop_exit_fixed_1_lot(self):
        fx = _MxfModelFixture(self.addCleanup)
        # Allocation bounds: < 300k and > 10M rejected; 300k accepted.
        with self.assertRaises(DomainError) as ctx:
            fx.engine.create_strategy(fx.make_form(allocation=D('299999')), fx.make_params(allocation=D('299999')))
        self.assertEqual(ctx.exception.code, 'risk_rejected')
        with self.assertRaises(DomainError) as ctx:
            fx.engine.create_strategy(fx.make_form(allocation=D('10000001')), fx.make_params(allocation=D('10000001')))
        self.assertEqual(ctx.exception.code, 'risk_rejected')

        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        self.assertEqual(rec.state, 'ACTIVE')
        self.assertEqual(rec.parameters.research_model, 'DS18_MXF')
        self.assertEqual(rec.parameters.instrument_rule, 'MXF_NEAR')
        self.assertEqual(rec.parameters.contracts, 1)

        # Verify T3 RiskPolicy computed for DS18_MXF.
        policy = research_model_risk_policy(rec)
        self.assertEqual(policy.total_budget, D('1800000'))
        self.assertEqual(policy.trade_fraction, D('0.03'))
        self.assertEqual(policy.total_budget * policy.trade_fraction, D('54000'))  # 18% of 300k
        self.assertAlmostEqual(float(policy.total_budget * policy.daily_fraction), 75000.0, places=6)  # 25% of 300k

        # Verify research evidence matches direct run_ds18(..., fixed_quantity=1, point_value=50, fee_per_side=40).
        result = loads(rec.research_blob)
        self.assertIsInstance(result, ResearchResult)
        snap = fx.engine.research_model_source.load_sessions(now=fx.engine.clock.now())
        expected_sessions = tuple(
            IntradaySession(
                trade_date=s.trade_date,
                settlement=s.settlement,
                session_minutes=s.expected,
                bars=tuple(IntradayBar(m.index, m.open, m.high, m.low, m.close) for m in s.minutes),
            )
            for s in snap.sessions.sessions
        )
        direct = run_ds18(expected_sessions, capital=D('300000'), fixed_quantity=1, point_value=MTX_POINT_VALUE, fee_per_side=D('40'))
        self.assertEqual(len(result.trades), len(direct.trades))
        self.assertEqual(result.net_pnl, sum((t.net_pnl for t in direct.trades), D('0')))
        self.assertTrue(all(t.quantity == 1 for t in result.trades))

        # Intraday fixed 1-lot morning entry (resume before bar 45 completes, then deliver bars at 09:31).
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        bars = ds18_support._ds18_day_bars(mxf_id, today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx.engine)
        fx.set_time(bars[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars))

        entries = ds18_support._ds18_orders(fx.base, rec, reduce_only=False)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].plan.instrument_id, mxf_id)
        self.assertEqual(entries[0].plan.quantity, 1)
        self.assertEqual(entries[0].plan.side, Side.BUY)
        # Stop price is rounded to MXF tick (integer, <= entry).
        self.assertEqual(entries[0].plan.stop_price, entries[0].plan.stop_price.quantize(D('1')))
        self.assertLess(entries[0].plan.stop_price, entries[0].plan.limit_price)

        # Fill entry and verify protective stop exit triggers on stop breach.
        ds18_support._fill_order(fx.base, entries[0].order_id, 1, D('20120'))
        stop_price = entries[0].plan.stop_price
        bar46 = ds18_support._live_bar(mxf_id, today, 46, 20100, 20100, stop_price - D('10'), stop_price - D('5'))
        fx.set_time(bar46.end + timedelta(seconds=5), price=stop_price - D('5'))
        automatic.on_completed_bars(fx.engine, (bar46,))

        exits = ds18_support._ds18_orders(fx.base, rec, reduce_only=True)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].plan.instrument_id, mxf_id)
        self.assertEqual(exits[0].plan.quantity, 1)
        self.assertEqual(exits[0].plan.side, Side.SELL)

    def test_ac4_95_bar_exit_and_forced_close_exit(self):
        # 1) 95-bar time exit on morning leg.
        fx = _MxfModelFixture(self.addCleanup)
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        bars = ds18_support._ds18_day_bars(mxf_id, today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx.engine)
        fx.set_time(bars[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars))
        entry = ds18_support._ds18_orders(fx.base, rec, reduce_only=False)[0]
        ds18_support._fill_order(fx.base, entry.order_id, 1, D('20120'))

        # Feed 95 flat bars (minute 46..140) above stop.
        hold_bars = [ds18_support._live_bar(mxf_id, today, m, 20120, 20130, 20110, 20120) for m in range(46, 141)]
        fx.set_time(hold_bars[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(hold_bars))
        exits = ds18_support._ds18_orders(fx.base, rec, reduce_only=True)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].plan.quantity, 1)

        # 2) Forced close exit at 13:35 (before 95 bars elapse).
        fx2 = _MxfModelFixture(self.addCleanup)
        rec2 = fx2.deploy_ds18_mxf(allocation=D('300000'))
        today2 = fx2.engine.state.trading_day
        mxf_id2 = fx2.mxf_near.instrument_id
        bars2 = ds18_support._ds18_day_bars(mxf_id2, today2, up_to_min=45, morning_long=True)
        fx2.set_time(datetime(today2.year, today2.month, today2.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx2.engine)
        fx2.set_time(bars2[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx2.engine, tuple(bars2))
        entry2 = ds18_support._ds18_orders(fx2.base, rec2, reduce_only=False)[0]
        ds18_support._fill_order(fx2.base, entry2.order_id, 1, D('20120'))

        force_time = datetime(today2.year, today2.month, today2.day, 13, 36, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(force_time, price=D('20130'))
        automatic.pump_automatic(fx2.engine)
        exits2 = ds18_support._ds18_orders(fx2.base, rec2, reduce_only=True)
        self.assertEqual(len(exits2), 1)
        self.assertEqual(exits2[0].plan.quantity, 1)

    def test_t3_18_percent_risk_cap_and_fixed_1_lot_submit_enforcement(self):
        fx = _MxfModelFixture(self.addCleanup)
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        now = datetime(today.year, today.month, today.day, 9, 30, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(now, price=D('20000'))
        automatic.resume_automatic(fx.engine)
        now = fx.engine.clock.now()

        def _attach_decision(key: str, stop_price: Decimal) -> None:
            decision = IntradayModelDecision(
                key=key,
                strategy_id=rec.strategy_id,
                version=rec.version,
                instrument_id=mxf_id,
                trade_date=today,
                bar_end=now,
                side='BUY',
                leg='ds18_morn_L',
                stop_price=stop_price,
                max_hold_bars=95,
            )
            with fx.engine.lock:
                fx.engine._persist(
                    'test_intraday_decision',
                    replace(
                        fx.engine.state,
                        automatic=replace(fx.engine.state.automatic, intraday_decisions=(*fx.engine.state.automatic.intraday_decisions, decision)),
                    ),
                )

        # (a) Quantity != 1 is rejected at submit with strategy_size_insufficient.
        key_qty2 = f'auto:{rec.strategy_id}:{rec.version}:{mxf_id}:1m:qty2'
        _attach_decision(key_qty2, D('19700'))
        plan_qty2 = OrderPlan(
            'plan-qty2',
            rec.form.account_ref,
            SIM,
            mxf_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            2,
            QuantityUnit.CONTRACT,
            D('20000'),
            D('19700'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        with self.assertRaises(DomainError) as ctx:
            fx.engine.submit(plan_qty2, rec.policy, key_qty2)
        self.assertEqual(ctx.exception.code, 'strategy_size_insufficient')

        # (b) Stop risk > 18% of 300,000 (> 54,000, e.g. 1,100 pts * 50 = 55,000) is rejected with risk_rejected.
        key_over18 = f'auto:{rec.strategy_id}:{rec.version}:{mxf_id}:1m:over18'
        _attach_decision(key_over18, D('18900'))
        plan_over18 = OrderPlan(
            'plan-over18',
            rec.form.account_ref,
            SIM,
            mxf_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('20000'),
            D('18900'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        with self.assertRaises(DomainError) as ctx:
            fx.engine.submit(plan_over18, rec.policy, key_over18)
        self.assertEqual(ctx.exception.code, 'risk_rejected')

        # (c) Stop risk ~12% of 300,000 (720 pts * 50 = 36,000 + costs < 54,000) is ACCEPTED!
        key_ok = f'auto:{rec.strategy_id}:{rec.version}:{mxf_id}:1m:ok12pct'
        _attach_decision(key_ok, D('19280'))
        plan_ok = OrderPlan(
            'plan-ok12pct',
            rec.form.account_ref,
            SIM,
            mxf_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('20000'),
            D('19280'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        order_id = fx.engine.submit(plan_ok, rec.policy, key_ok)
        self.assertTrue(order_id)

    def test_t3_25_percent_daily_loss_lock_and_platform_isolation(self):
        fx = _MxfModelFixture(self.addCleanup)
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        bars = ds18_support._ds18_day_bars(mxf_id, today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx.engine)
        fx.set_time(bars[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars))
        entry = ds18_support._ds18_orders(fx.base, rec, reduce_only=False)[0]
        ds18_support._fill_order(fx.base, entry.order_id, 1, D('20120'))

        # 12% loss (-36,000 -> -720 pts): must NOT lock DS18_MXF (daily limit is 25% = 75,000).
        fx.set_time(bars[-1].end + timedelta(seconds=10), price=D('19400'))
        observe_research_model_limits(fx.engine)
        self.assertNotIn(today, fx.engine.state.automatic.research_model_daily_locks)
        self.assertFalse(fx.engine.state.automatic.auto_paused)

        # 25% loss (-75,000 -> -1,500 pts): latches research_model_daily_locks, NOT platform daily_locks.
        fx.set_time(bars[-1].end + timedelta(seconds=15), price=D('18620'))
        observe_research_model_limits(fx.engine)
        self.assertIn(today, fx.engine.state.automatic.research_model_daily_locks)
        self.assertTrue(fx.engine.state.automatic.auto_paused)
        self.assertIn('research_model_daily_loss_limit', fx.engine.state.issues)
        self.assertNotIn(today, fx.engine.state.daily_locks)

    def test_margin_insufficient_refuses_without_pausing_and_does_not_block_activation(self):
        # Margin 350,000 > allocation 300,000: cannot afford 1 MXF contract.
        fx = _MxfModelFixture(self.addCleanup, mxf_margin=D('350000'))
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        bars = ds18_support._ds18_day_bars(mxf_id, today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx.engine)
        fx.set_time(bars[-1].end + timedelta(seconds=5), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars))

        self.assertEqual(ds18_support._ds18_orders(fx.base, rec), [])
        self.assertFalse(fx.engine.state.automatic.auto_paused)
        refreshed = fx.engine.strategy(f'{rec.strategy_id}:{rec.version}')
        self.assertEqual(refreshed.recent_signal, 'research_model_margin_insufficient')

        snap = build_snapshot(fx.engine)
        sv = next(s for s in snap.strategies if s.strategy_id == rec.strategy_id)
        self.assertEqual(sv.model_notice_code, 'research_model_margin_insufficient')
        self.assertEqual(sv.entry_block_code, '')
        self.assertEqual(strategy_block_reason(sv, {k: (v.explanation, v.action) for k, v in ERROR_TABLE.items()}), '')

    def test_a_contract_with_another_official_expiry_is_not_opened_and_both_dates_are_shown(self):
        fx = _MxfModelFixture(self.addCleanup)
        rec = fx.deploy_ds18_mxf(allocation=D('1000000'))
        today, near = fx.engine.state.trading_day, fx.mxf_near
        official = near.expiry + timedelta(days=1)
        bars = ds18_support._ds18_day_bars(near.instrument_id, today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.resume_automatic(fx.engine)
        fx.set_time(bars[-1].end + timedelta(seconds=5), price=D('20120'))
        texts = {code: (row.explanation, row.action) for code, row in ERROR_TABLE.items()}
        view = lambda: next(row for row in build_snapshot(fx.engine).strategies if row.strategy_id == rec.strategy_id)
        self.assertNotIn('expiry_conflict', dumps(view()))
        fx.engine.official_expiries = {near.delivery_month: official}
        automatic.on_completed_bars(fx.engine, tuple(bars))
        self.assertEqual(ds18_support._ds18_orders(fx.base, rec), [])
        self.assertFalse(fx.engine.state.automatic.auto_paused or fx.engine.state.stopped)
        shown = view()
        self.assertEqual((shown.entry_block_code, shown.expiry_conflict), ('contract_expiry_mismatch', (near.expiry, official)))
        self.assertEqual(loads(dumps(shown)), shown)
        reason = strategy_block_reason(shown, texts)
        for part in (near.instrument_id, f'券商為 {near.expiry.isoformat()}', f'期交所公告為 {official.isoformat()}'):
            self.assertIn(part, reason)

    def test_roll_stability_and_mutual_exclusion(self):
        fx = _MxfModelFixture(self.addCleanup)
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))

        # Roll catalog to next + far MXF with a new effective_at; evidence stays valid.
        new_effective = fx.mxf_near.effective_at + timedelta(days=30)
        mxf_next_new = _mxf_spec(fx.mxf_next.instrument_id, month=fx.mxf_next.delivery_month, expiry=fx.mxf_next.expiry, effective_at=new_effective)
        mxf_far = _mxf_spec('MXF:202612', month='202612', expiry=date(2026, 12, 16), effective_at=new_effective)
        fx.engine.catalog = Catalog((fx.tmf_near, fx.tmf_next, mxf_next_new, mxf_far))
        fx.engine._assert_strategy_evidence(rec)
        self.assertEqual(resolve_research_model_spec(fx.engine, rec, allow_settlement_day=True).instrument_id, mxf_next_new.instrument_id)

        # Mutual exclusion: cannot deploy an ES10 on the same account while DS18_MXF is ACTIVE.
        es_ref = fx.engine.create_strategy(
            fx.base.make_form(name='ES10', allocation=D('2000000'), risk_fraction=D('0.03')),
            StrategyParameters('1d', D('0.02'), D('2000000'), contracts=2, instrument_rule='TMF_NEAR', research_model='ES10'),
        )
        with fx.engine.lock:
            fx.engine.validate_strategy(es_ref)
            run_research(fx.engine, es_ref, ())
            with self.assertRaises(DomainError) as ctx:
                fx.engine.deploy(es_ref)
            self.assertEqual(ctx.exception.code, 'state_conflict')


class MxfFeePlumbingTests(unittest.TestCase):
    def test_fee_schedule_identity_and_tmf_fingerprints_pinned_while_ds18_mxf_tracks_mxf_fee(self):
        fx = _MxfModelFixture(self.addCleanup, mxf_fee=D('40'))
        today = fx.engine.state.trading_day
        fx.base.install_board(ds18_support._synthetic_ds18_history(today, total_days=125))

        # FeeSchedule identity pinned to main regardless of engine.mxf_fee_per_contract.
        default_taiwan = FeeSchedule.taiwan()
        self.assertEqual(default_taiwan.version, m11a.MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(default_taiwan), m11a.MAIN_TAIWAN_FINGERPRINT)
        self.assertEqual(dumps(default_taiwan), m11a.MAIN_TAIWAN_WIRE)

        # Create & research both DS18 (TMF) and DS18_MXF at mxf_fee=40.
        tmf_ref = fx.engine.create_strategy(ds18_support._ds18_form(fx.base), ds18_support._ds18_params())
        mxf_ref = fx.engine.create_strategy(fx.make_form(), fx.make_params())
        with fx.engine.lock:
            fx.engine.validate_strategy(tmf_ref)
            run_research(fx.engine, tmf_ref, ())
            fx.engine.validate_strategy(mxf_ref)
            run_research(fx.engine, mxf_ref, ())

        tmf_rec = fx.engine.strategy(tmf_ref)
        mxf_rec = fx.engine.strategy(mxf_ref)
        mxf_res_40 = loads(mxf_rec.research_blob)
        tmf_spec, tmf_cal = research_model_evidence_materials(fx.engine, tmf_rec)
        tmf_fp_40 = research_fingerprint(tmf_rec, tmf_spec, tmf_cal, fx.engine.fees, loads(tmf_rec.research_blob).dataset_id, fx.engine.profile)
        stock_fp_40 = research_fingerprint(tmf_rec, fx.base.stock_spec, fx.engine.calendar, fx.engine.fees, 'stock-ds', fx.engine.profile)

        # Change engine.mxf_fee_per_contract to 65:
        fx.engine.mxf_fee_per_contract = D('65')
        # (1) TMF DS18 fingerprint, stock fingerprint, and daily close fee_fingerprint remain 100% identical to main.
        tmf_fp_65 = research_fingerprint(tmf_rec, tmf_spec, tmf_cal, fx.engine.fees, loads(tmf_rec.research_blob).dataset_id, fx.engine.profile)
        self.assertEqual(tmf_fp_40, tmf_fp_65)
        fx.engine._assert_strategy_evidence(tmf_rec)
        stock_fp_65 = research_fingerprint(tmf_rec, fx.base.stock_spec, fx.engine.calendar, fx.engine.fees, 'stock-ds', fx.engine.profile)
        self.assertEqual(stock_fp_40, stock_fp_65)
        self.assertEqual(default_taiwan.version, m11a.MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(default_taiwan), m11a.MAIN_TAIWAN_FINGERPRINT)

        # (2) DS18_MXF evidence becomes stale and deploy requires re-research!
        with self.assertRaises(DomainError) as ctx:
            fx.engine.deploy(mxf_ref)
        self.assertEqual(ctx.exception.code, 'strategy_evidence_stale')

        # (3) Re-researching DS18_MXF at 65 reflects exact +50/round-trip cost difference per trade and deploys cleanly.
        with fx.engine.lock:
            run_research(fx.engine, mxf_ref, ())
            fx.engine.deploy(mxf_ref)
        mxf_res_65 = loads(fx.engine.strategy(mxf_ref).research_blob)
        self.assertGreater(len(mxf_res_65.trades), 0)
        self.assertEqual(mxf_res_65.costs - mxf_res_40.costs, D('50') * len(mxf_res_65.trades))

    def test_mxf_fee_flows_through_risk_manual_preview_reservations_fills_and_liquidation(self):
        custom_fee = D('75')
        fx = _MxfModelFixture(self.addCleanup, mxf_fee=custom_fee)
        rec = fx.deploy_ds18_mxf(allocation=D('300000'))
        today = fx.engine.state.trading_day
        mxf_id = fx.mxf_near.instrument_id
        now = datetime(today.year, today.month, today.day, 9, 30, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(now, price=D('20000'))
        automatic.resume_automatic(fx.engine)
        now = fx.engine.clock.now()

        # 1) RiskService via engine.risk() uses custom_fee.
        expected_tx = fx.engine.fees.transaction(fx.mxf_near, Side.BUY, D('20000'), 1, mxf_fee_per_contract=custom_fee)
        default_tx = fx.engine.fees.transaction(fx.mxf_near, Side.BUY, D('20000'), 1, mxf_fee_per_contract=D('40'))
        self.assertEqual(expected_tx - default_tx, D('35'))
        self.assertEqual(fx.engine.risk().mxf_fee_per_contract, custom_fee)

        # 2) ManualTradingService.preview uses custom_fee for MXF.
        from quantlab.trading.application.manual_contracts import ManualPurpose
        from quantlab.trading.ports.manual import ManualPriceLimit

        manual_svc = fx.base.case.service
        manual_svc.limits[mxf_id] = ManualPriceLimit(mxf_id, D('18000'), D('22000'), now, 'TEST')
        scope = fx.base.case.scope
        mform = ManualOrderForm(
            scope,
            'req-mxf-preview-1',
            mxf_id,
            Side.BUY,
            1,
            D('20000'),
            D('19900'),
            ManualPurpose.MANUAL,
        )
        preview = manual_svc._prepare(mform)
        self.assertEqual(preview.fee_cash, expected_tx)

        # 3) Submit + current_reservations + apply_event + unrealized_liquidation all use custom_fee.
        key = f'auto:{rec.strategy_id}:{rec.version}:{mxf_id}:1m:fee-test'
        decision = IntradayModelDecision(
            key=key,
            strategy_id=rec.strategy_id,
            version=rec.version,
            instrument_id=mxf_id,
            trade_date=today,
            bar_end=now,
            side='BUY',
            leg='ds18_morn_L',
            stop_price=D('19800'),
            max_hold_bars=95,
        )
        with fx.engine.lock:
            fx.engine._persist(
                'test_decision',
                replace(fx.engine.state, automatic=replace(fx.engine.state.automatic, intraday_decisions=(decision,))),
            )
        plan = OrderPlan(
            'plan-fee-check',
            rec.form.account_ref,
            SIM,
            mxf_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('20000'),
            D('19800'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        order_id = fx.engine.submit(plan, rec.policy, key)
        res = next(r for r in current_reservations(fx.engine) if r.reservation_id == order_id)
        expected_entry_cash = fx.engine.fees.entry_cash(fx.mxf_near, D('20000'), 1, Side.BUY, mxf_fee_per_contract=custom_fee)
        expected_loss = fx.engine.fees.loss_at_stop(fx.mxf_near, D('20000'), D('19800'), 1, Side.BUY, mxf_fee_per_contract=custom_fee)
        self.assertEqual(res.cash, expected_entry_cash)
        self.assertEqual(res.risk, expected_loss)

        # Fill and verify apply_event order.costs + unrealized_liquidation use custom_fee.
        ds18_support._fill_order(fx.base, order_id, 1, D('20000'))
        fx.set_time(now + timedelta(seconds=2), price=D('20000'))
        order = next(o for o in fx.engine.state.orders if o.order_id == order_id)
        self.assertEqual(order.costs, expected_tx)

        lot = next(p for p in fx.engine.state.positions if p.lot_id == order_id)
        liq = unrealized_liquidation(fx.engine, lot)
        expected_liq = liquidation_value(fx.mxf_near, lot, fx.engine.quotes[mxf_id], fx.engine.fees, mxf_fee_per_contract=custom_fee)
        default_liq = liquidation_value(fx.mxf_near, lot, fx.engine.quotes[mxf_id], fx.engine.fees, mxf_fee_per_contract=D('40'))
        self.assertEqual(liq, expected_liq)
        self.assertEqual(default_liq - liq, D('35'))


class Ds18MxfEnvironmentGuardTests(unittest.TestCase):
    def test_live_and_local_reject_all_ds18_mxf_paths(self):
        for env, expected_code in ((Environment.LIVE, 'production_orders_disabled'), (Environment.LOCAL, 'research_model_simulation_only')):
            fx = _MxfModelFixture(self.addCleanup)
            fx.engine.configuration = replace(fx.engine.configuration, environment=env)
            form = fx.make_form(environment=env)
            params = fx.make_params()
            with self.assertRaises(DomainError) as ctx:
                fx.engine.create_strategy(form, params)
            self.assertEqual(ctx.exception.code, 'research_model_simulation_only')

            # Even if a record already existed, evaluate / entry_plan / submit refuse.
            fx_sim = _MxfModelFixture(self.addCleanup)
            rec = fx_sim.deploy_ds18_mxf()
            fx_sim.engine.configuration = replace(fx_sim.engine.configuration, environment=env)
            with self.assertRaises(DomainError) as ctx:
                evaluate_intraday_research_model(fx_sim.engine, rec, (), {}, (), False)
            self.assertEqual(ctx.exception.code, expected_code)
            dummy_decision = IntradayModelDecision(
                key='k',
                strategy_id=rec.strategy_id,
                version=rec.version,
                instrument_id=fx_sim.mxf_near.instrument_id,
                trade_date=fx_sim.engine.state.trading_day,
                bar_end=fx_sim.engine.clock.now(),
                side='BUY',
                leg='ds18_morn_L',
                stop_price=D('19800'),
                max_hold_bars=95,
            )
            with self.assertRaises(DomainError) as ctx:
                research_model_intraday_entry_plan(fx_sim.engine, rec, dummy_decision)
            self.assertEqual(ctx.exception.code, expected_code)
            plan = OrderPlan(
                'plan-env-block',
                rec.form.account_ref,
                env,
                fx_sim.mxf_near.instrument_id,
                rec.strategy_id,
                rec.version,
                Side.BUY,
                1,
                QuantityUnit.CONTRACT,
                D('20000'),
                D('19800'),
                False,
                fx_sim.engine.clock.now(),
                fx_sim.engine.clock.now() + timedelta(seconds=30),
                fx_sim.engine.state.version,
            )
            with self.assertRaises(DomainError) as ctx:
                fx_sim.engine.submit(plan, rec.policy, 'k')
            self.assertIn(ctx.exception.code, (expected_code, 'capability_missing', 'production_orders_disabled'))


class Ds18MxfUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _mxf_sim_state(self, *, strategies=(), trading_day: str = '2026-11-18'):
        base = m8b_ui._sim_state(strategies=strategies)
        mxf_markets = (
            MarketView(
                'TAIFEX:MXF:202612',
                Market.INDEX_FUTURE,
                QuantityUnit.CONTRACT,
                D('22500'),
                '2026-11-18T13:45:00+08:00',
                'FRESH',
                'BROKER',
                'MXF',
                '202612',
                '2026-12-16',
            ),
            MarketView(
                'TAIFEX:MXF:202701',
                Market.INDEX_FUTURE,
                QuantityUnit.CONTRACT,
                D('22520'),
                '2026-11-18T13:45:00+08:00',
                'FRESH',
                'BROKER',
                'MXF',
                '202701',
                '2027-01-20',
            ),
        )
        mxf_products = (StrategyProductView('TAIFEX:MXF:202612', Market.INDEX_FUTURE, QuantityUnit.CONTRACT, 'SIM-FUT-1'),)
        return replace(
            base,
            trading_day=trading_day,
            markets=(*base.markets, *mxf_markets),
            strategy_products=(*base.strategy_products, *mxf_products),
        )

    def test_dialog_product_selector_fixed_1_lot_allocation_bounds_and_revision(self):
        state = self._mxf_sim_state()
        dialog = ResearchModelDialog(state)
        self.addCleanup(lambda: shiboken6.isValid(dialog) and dialog.deleteLater())

        # ES10 default: product selector hidden.
        self.assertTrue(dialog.product.isHidden())
        self.assertTrue(dialog.product_label.isHidden())

        # Select DS18: product selector becomes visible, defaults to TMF.
        dialog.model.setCurrentIndex(dialog.model.findData('DS18'))
        self.assertFalse(dialog.product.isHidden())
        self.assertEqual(dialog.product.currentData(), 'TMF')
        self.assertTrue(dialog.contracts.isEnabled())
        self.assertEqual(dialog.contracts.value(), 5)
        self.assertEqual(dialog.allocation.text(), '1,000,000')

        # Switch product to MXF: default 300,000, contracts locked to 1, default name DS18 小台當沖.
        dialog.product.setCurrentIndex(dialog.product.findData('MXF'))
        self.assertEqual(dialog.allocation.text(), '300,000')
        self.assertEqual(dialog.contracts.value(), 1)
        self.assertFalse(dialog.contracts.isEnabled())
        self.assertEqual(dialog.name.text(), 'DS18 小台當沖')

        form, params = dialog.build_payload()
        self.assertEqual(form.instrument_id, 'TAIFEX:MXF:202612')
        self.assertEqual(form.holding_kind, HoldingKind.INTRADAY)
        self.assertEqual((form.min_days, form.max_days), (0, 0))
        self.assertEqual(form.allocation, D('300000'))
        self.assertEqual(form.risk_fraction, D('0.03'))
        self.assertEqual(params.research_model, 'DS18_MXF')
        self.assertEqual(params.instrument_rule, 'MXF_NEAR')
        self.assertEqual(params.bar_interval, '1m')
        self.assertEqual(params.contracts, 1)

        # Out-of-range allocation rejected (< 300k).
        dialog.allocation.setText('299,999')
        with self.assertRaises(ValueError):
            dialog.build_payload()
        dialog.allocation.setText('500,000')
        form_500k, _ = dialog.build_payload()
        self.assertEqual(form_500k.allocation, D('500000'))

        # Switch back to TMF: contracts unlocked again.
        dialog.product.setCurrentIndex(dialog.product.findData('TMF'))
        self.assertTrue(dialog.contracts.isEnabled())
        self.assertEqual(dialog.contracts.value(), 5)

        # Near-future helper rolls MXF on T-1 before expiry (2026-12-15 -> 202701).
        roll_state = self._mxf_sim_state(trading_day='2026-12-15')
        self.assertEqual(_near_future_instrument(roll_state, None, 'MXF'), 'TAIFEX:MXF:202701')

        # Revision mode for DS18_MXF: only allocation editable, contracts locked to 1.
        rev_view = m8b_ui._model_strategy(
            strategy_id='strat-ds18-mxf',
            model='DS18_MXF',
            allocation=D('300000'),
            contracts=1,
        )
        rev_view = replace(
            rev_view,
            name='DS18 小台當沖',
            instrument_id='TAIFEX:MXF:202612',
            resolved_instrument_id='TAIFEX:MXF:202612',
            parameters=StrategyParameters('1m', D('0.01'), D('300000'), contracts=1, instrument_rule='MXF_NEAR', research_model='DS18_MXF'),
        )
        rev_dialog = ResearchModelDialog(state, revision=rev_view)
        self.addCleanup(lambda: shiboken6.isValid(rev_dialog) and rev_dialog.deleteLater())
        self.assertFalse(rev_dialog.model.isEnabled())
        self.assertFalse(rev_dialog.product.isEnabled())
        self.assertFalse(rev_dialog.account.isEnabled())
        self.assertFalse(rev_dialog.name.isEnabled())
        self.assertFalse(rev_dialog.contracts.isEnabled())
        self.assertTrue(rev_dialog.allocation.isEnabled())
        rev_dialog.allocation.setText('450,000')
        rev_form, rev_params = rev_dialog.build_payload()
        self.assertEqual(rev_form.allocation, D('450000'))
        self.assertEqual(rev_form.parent_strategy_id, 'strat-ds18-mxf')
        self.assertEqual(rev_params.research_model, 'DS18_MXF')
        self.assertEqual(rev_params.instrument_rule, 'MXF_NEAR')
        self.assertEqual(rev_params.contracts, 1)

    def test_labels_confirm_copy_decision_and_table_rendering(self):
        mxf_view = replace(
            m8b_ui._model_strategy(strategy_id='strat-mxf', model='DS18_MXF', state='ACTIVE', allocation=D('300000'), contracts=1),
            name='DS18 小台當沖',
            instrument_id='TAIFEX:MXF:202612',
            resolved_instrument_id='TAIFEX:MXF:202612',
            parameters=StrategyParameters('1m', D('0.01'), D('300000'), contracts=1, instrument_rule='MXF_NEAR', research_model='DS18_MXF'),
            model_notice_code='research_model_margin_insufficient',
        )
        self.assertEqual(research_model_instrument_label(mxf_view), '小台近月')
        self.assertEqual(research_model_policy_label(mxf_view), '研究模型 DS18 小台（當沖，固定 1 口）')
        self.assertIn('保證金不足', research_model_decision_text(mxf_view))

        confirm = research_model_activate_summary(mxf_view)
        self.assertIn('每次固定 1 口小台', confirm)
        self.assertIn('9%～17%', confirm)
        self.assertIn('單日虧損上限 25%', confirm)
        self.assertIn('只在永豐模擬下單', confirm)

        # Render inside TradingWindow and verify table cells show 小台近月 and DS18 小台 policy.
        state = self._mxf_sim_state(strategies=(mxf_view,))
        facade = ui_support.RecordingFacade()
        facade.state = state
        window = TradingWindow(facade, state)
        window.poll.stop()
        window.setProperty('allow_close_for_tests', True)
        self.addCleanup(lambda: (window.close(), shiboken6.delete(window)) if shiboken6.isValid(window) else None)
        window.apply_state(state)
        self.assertEqual(window.strategies.item(0, 3).text(), '小台近月')
        self.assertEqual(window.strategies.item(0, 4).text(), '研究模型 DS18 小台（當沖，固定 1 口）')
        self.assertIn('保證金不足', window.strategies.item(0, 10).text())

    def test_manual_runtime_renew_facts_detects_mxf_fee_change(self):
        from quantlab.trading.runtime.manual_trading import ManualRuntime

        fx = _MxfModelFixture(self.addCleanup, mxf_fee=D('40'))
        bundle = type('B', (), {'engine': fx.engine})()
        runtime = ManualRuntime.__new__(ManualRuntime)
        runtime.bundle = bundle
        runtime.adapter = type('A', (), {'bindings': {}})()
        resource = type(
            'R',
            (),
            {'calendar': fx.engine.calendar, 'fees': fx.engine.fees, 'mxf_fee_per_contract': D('55'), 'bindings': ()},
        )()
        with patch.object(runtime, '_materialize') as mock_materialize:
            runtime._renew_facts('stamp', (resource,))
            mock_materialize.assert_called_once()


if __name__ == '__main__':
    unittest.main()
