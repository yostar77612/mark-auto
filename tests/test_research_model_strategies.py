"""M8-A tests: ES10/ES18 research-model strategies (creation, research, close decisions, dispatch, risk isolation, exits, safety, codec)."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_m2_automatic_engine as auto_base
from quantlab.trading.application import automatic
from quantlab.trading.application.account_risk import account_net_mark, observe_account_limits
from quantlab.trading.application.automatic_capacity import automatic_capacity, automatic_daily_pnl
from quantlab.trading.application.automatic_state import AutomaticState
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog, ExecutionConfiguration
from quantlab.trading.application.coordinator import _entry_decision
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.daily_closes import observe_daily_closes
from quantlab.trading.application.daily_execution import dispatch_daily, observe_daily, prepare_daily_baseline, records
from quantlab.trading.application.daily_state import DailyIntent, claim_dispatch
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.events import cursor as event_cursor
from quantlab.trading.application.manual_book import manual_daily_pnl
from quantlab.trading.application.reconciliation_views import differences
from quantlab.trading.application.research import ResearchResult
from quantlab.trading.application.research_model_execution import (
    RESEARCH_MODEL_EVIDENCE,
    RESEARCH_MODEL_PRODUCER,
    observe_models,
    observe_research_model_limits,
    research_model_daily_pnl,
)
from quantlab.trading.application.research_strategy_board import ModelSessionSnapshot, ResearchStrategyBoard
from quantlab.trading.application.views import snapshot as build_snapshot
from quantlab.trading.application.watchlist import strategy_instruments
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, InstrumentSpec, Market, OrderPlan, OrderStatus, PositionLot, QuantityUnit, Quote, Side
from quantlab.trading.domain.research_strategies import (
    NORMAL_MINUTES,
    POINT_VALUE,
    SETTLEMENT_MINUTES,
    SLIPPAGE_POINTS,
    TAIPEI,
    Minute,
    ModelPosition,
    ModelResult,
    NextAction,
    Session,
    SessionSet,
    build_sessions,
    contracts_for,
    fee_tax,
    run_model,
)
from quantlab.trading.domain.strategy import StrategyParameters, resolve_tmf_near
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import RemoteSnapshot
from quantlab.trading.runtime.daily_automatic import _open as daily_markets_open, route_daily
from quantlab.trading.runtime.research_strategies import attach_research_strategies

D = Decimal
UTC = timezone.utc
SIM = Environment.BROKER_SIMULATION


def _weekdays_ending(end_day: date, count: int) -> list[date]:
    days: list[date] = []
    day = end_day
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    return days


def _make_day_bars(day: date, o: int, h: int, lo: int, c: int, *, volume: int = 10, count: int = NORMAL_MINUTES) -> list[LiveBar]:
    o_d, h_d, l_d, c_d = D(o), D(h), D(lo), D(c)
    bars: list[LiveBar] = []
    for i in range(count):
        start = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC) + timedelta(minutes=i)
        price = (o_d + (c_d - o_d) * i / max(1, count - 1)).to_integral_value()
        bo = o_d if i == 0 else price
        bc = c_d if i == count - 1 else price
        hi = h_d if i == count // 3 else min(h_d, max(bo, bc) + 1)
        low = l_d if i == 2 * count // 3 else max(l_d, min(bo, bc) - 1)
        bars.append(LiveBar('TAIFEX:TMFR1', start, start + timedelta(minutes=1), day, 'DAY', bo, max(hi, bo, bc), min(low, bo, bc), bc, volume, True))
    return bars


def _synthetic_entry_bars(end_day: date, *, total_days: int = 135, short_signal: bool = False) -> tuple[list[date], list[LiveBar]]:
    days = _weekdays_ending(end_day, total_days)
    bars: list[LiveBar] = []
    base = 25000
    if not short_signal:
        for idx in range(total_days - 1):
            o = base + idx * 5
            bars.extend(_make_day_bars(days[idx], o, o + 80, o - 40, o + 40, volume=10))
        prev = base + (total_days - 2) * 5 + 40
        bars.extend(_make_day_bars(days[-1], prev + 140, prev + 150, prev - 20, prev - 10, volume=30))
    else:
        for idx in range(total_days - 1):
            o = base - idx * 5
            bars.extend(_make_day_bars(days[idx], o, o + 40, o - 80, o - 40, volume=10))
        prev = base - (total_days - 2) * 5 - 40
        bars.extend(_make_day_bars(days[-1], prev - 140, prev + 20, prev - 150, prev + 10, volume=30))
    return days, bars


class _FakeKlineStore:
    def __init__(self, bars: list[LiveBar] | None = None, *, on_read=None) -> None:
        self._bars = list(bars or [])
        self.on_read = on_read

    def last_bar(self, instrument_id: str) -> LiveBar | None:
        matching = [bar for bar in self._bars if bar.instrument_id == instrument_id]
        return max(matching, key=lambda b: b.end) if matching else None

    def read(self, instrument_id: str, start: datetime, end: datetime) -> list[LiveBar]:
        if self.on_read is not None:
            self.on_read()
        return [bar for bar in self._bars if bar.instrument_id == instrument_id and start <= bar.start < end]


class _ScriptedModelSource:
    """Deterministic stub returning an exact ModelResult/ModelSessionSnapshot for unit tests."""

    def __init__(self, result: ModelResult, *, settlement_days: frozenset[date] = frozenset(), kept_count: int = 130, on_eval=None) -> None:
        self.result = result
        self.settlement_days = settlement_days
        self.kept_count = kept_count
        self.on_eval = on_eval
        self.calls = 0

    def evaluate_model(self, model_id: str, capital: Decimal, *, instrument_id: str = 'TAIFEX:TMFR1', risk_fraction: Decimal = D('0.03'), now=None):
        self.calls += 1
        if self.on_eval is not None:
            self.on_eval()
        last = self.result.last_date or date(2026, 10, 23)
        dummy_sessions = []
        for i in range(self.kept_count):
            day = last - timedelta(days=self.kept_count - 1 - i)
            is_settle = day in self.settlement_days
            count = SETTLEMENT_MINUTES if is_settle else NORMAL_MINUTES
            minutes = tuple(Minute(index, D('25000'), D('25010'), D('24990'), D('25000'), 10) for index in range(count if day == last else 1))
            dummy_sessions.append(Session(day, is_settle, minutes))
        snap = ModelSessionSnapshot(
            SessionSet(tuple(dummy_sessions), (), self.settlement_days), self.settlement_days, last, True, ('scripted', last, self.calls)
        )
        return self.result, snap

    def history_whole(self, snapshot, today):
        return True  # one minute stands for each earlier day of the script; ResearchStrategyBoard judges real ones


class _ModelFixture:
    """Reusable broker-simulation fixture wrapping AutomaticEngineTests with TMF front + next month contracts."""

    def __init__(self, cleanup) -> None:
        self.base = auto_base.AutomaticEngineTests()
        self.base.setUp()
        cleanup(self.base.case.owner.close)
        self.engine = self.base.engine
        self.clock = self.base.clock
        self.case = self.base.case
        self.runtime = self.base.runtime
        self.bundle = self.base.bundle

        # Ensure TMF front + next-month contracts exist in catalog and adapter so resolve_tmf_near works across roll.
        front = self.case.spec
        next_expiry = date(front.expiry.year + (1 if front.expiry.month == 12 else 0), 1 if front.expiry.month == 12 else front.expiry.month + 1, 18)
        next_month = f'{next_expiry.year:04d}{next_expiry.month:02d}'
        self.next_spec = replace(front, instrument_id=f'TAIFEX:TMF:{next_month}', expiry=next_expiry, delivery_month=next_month)
        self.stock_spec = InstrumentSpec(
            'TWSE:2330',
            Market.STOCK,
            'TWD',
            QuantityUnit.SHARE,
            1000,
            D('1'),
            D('1'),
            '2330',
            'v1',
            'test',
            front.effective_at,
            exchange='TWSE',
        )
        self.engine.catalog = Catalog((*self.engine.catalog.instruments, self.next_spec, self.stock_spec))
        self.front_spec = front
        self.case.adapter.bindings[self.next_spec.instrument_id] = replace(
            self.case.adapter.bindings[front.instrument_id], spec=self.next_spec, sdk_code='TMFA7'
        )
        self.engine.quotes[self.next_spec.instrument_id] = replace(self.engine.quotes[front.instrument_id], instrument_id=self.next_spec.instrument_id)
        # Ensure trading calendar covers at least 5 future weekdays so next_session and expiry checks work cleanly.
        existing_days = set(self.engine.calendar.days)
        extra_sessions = list(self.engine.calendar.sessions)
        probe = max(existing_days) + timedelta(days=1)
        added = 0
        while added < 10:
            if probe.weekday() < 5 and probe not in existing_days:
                extra_sessions.append(
                    TradingSession(
                        probe,
                        datetime(probe.year, probe.month, probe.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC),
                        datetime(probe.year, probe.month, probe.day, 13, 45, tzinfo=TAIPEI).astimezone(UTC),
                        'DAY',
                    )
                )
                added += 1
            probe += timedelta(days=1)
        self.engine.calendar = replace(
            self.engine.calendar,
            sessions=tuple(sorted(extra_sessions, key=lambda s: (s.trade_date, s.opens_at))),
        )
        # Seed preflight + zero genesis baseline for the futures account.
        with self.engine.lock:
            from quantlab.trading.application.account_risk import seed_account_baseline
            from quantlab.trading.application.preflight import PreflightFacts, record_preflight

            for ref in self.engine.gateways:
                self.engine._persist('m8_zero_genesis', replace(self.engine.state, account_daily_baselines=seed_account_baseline(self.engine, ref)))
                record_preflight(self.engine, ref, PreflightFacts(True, True, True, None, True, True, True))

    def make_form(
        self,
        *,
        name: str = 'ES10 微台日線均值回歸',
        market: Market = Market.INDEX_FUTURE,
        holding_kind: HoldingKind = HoldingKind.CUSTOM,
        min_days: int = 0,
        max_days: int = 5,
        direction: Side = Side.BUY,
        instrument_id: str | None = None,
        account_ref: str = 'future-alias',
        environment: Environment = SIM,
        allocation: Decimal = D('2000000'),
        risk_fraction: Decimal = D('0.03'),
        rule_kind: str = 'RESEARCH_MODEL',
        expiry_action: str = 'EXIT',
    ) -> StrategyForm:
        return StrategyForm(
            name,
            market,
            holding_kind,
            min_days,
            max_days,
            direction,
            instrument_id or self.front_spec.instrument_id,
            account_ref,
            environment,
            allocation,
            risk_fraction,
            rule_kind,
            expiry_action=expiry_action,
        )

    def make_params(
        self,
        *,
        model: str = 'ES10',
        bar_interval: str = '1d',
        contracts: int = 2,
        instrument_rule: str = 'TMF_NEAR',
    ) -> StrategyParameters:
        return StrategyParameters(bar_interval, D('0.02'), D('2000000'), contracts=contracts, instrument_rule=instrument_rule, research_model=model)

    def install_board(self, bars: list[LiveBar], settlement_days: frozenset[date] = frozenset(), *, on_read=None) -> ResearchStrategyBoard:
        board = ResearchStrategyBoard(_FakeKlineStore(bars, on_read=on_read), lambda: settlement_days, self.clock.now)
        self.engine.research_model_source = board
        return board

    def deploy_model(self, *, model: str = 'ES10', allocation: Decimal = D('2000000'), contracts: int = 2, instrument_id: str | None = None):
        ref = self.engine.create_strategy(
            self.make_form(allocation=allocation, instrument_id=instrument_id), self.make_params(model=model, contracts=contracts)
        )
        with self.engine.lock:
            self.engine.validate_strategy(ref)
            run_research(self.engine, ref, ())
            self.engine.deploy(ref)
        return self.engine.strategy(ref)

    def set_time(self, moment: datetime, *, price: Decimal = D('25000'), spread: Decimal = D('1'), adopt: bool = True) -> None:
        moment = max(moment, self.clock.now() + timedelta(seconds=1))
        self.clock.value = moment
        day = moment.astimezone(TAIPEI).date()
        for ref, capability in tuple(self.case.adapter.capabilities.items()):
            self.case.adapter.capabilities[ref] = replace(capability, checked_at=moment - timedelta(minutes=1), expires_at=moment + timedelta(hours=8))
        for key in (self.front_spec.instrument_id, self.next_spec.instrument_id):
            self.engine.quote(
                Quote(
                    key,
                    price,
                    price + spread,
                    price,
                    moment,
                    moment,
                    day,
                    session='DAY',
                    source='SHIOAJI',
                    sequence=self.engine.quote_count + 1,
                )
            )
        if adopt:
            observations = tuple(self.case.adapter.observe_manual(ref, event_cursor(self.engine, ref)) for ref in self.engine.gateways)
            self.case.service.adopt(observations)


class ResearchModelCreationAndResearchTests(unittest.TestCase):
    """Test plan items 1 & 2: creation validation, regression, and in-app research evidence."""

    def setUp(self):
        self.fx = _ModelFixture(self.addCleanup)

    def test_plan1_creation_rules_and_normal_strategy_cap_regression(self):
        # Valid ES10 and ES18 in BROKER_SIMULATION succeed.
        ref10 = self.fx.engine.create_strategy(self.fx.make_form(name='ES10 微台日線均值回歸'), self.fx.make_params(model='ES10', contracts=2))
        ref18 = self.fx.engine.create_strategy(self.fx.make_form(name='ES18 微台日線均值回歸＋爆量腿'), self.fx.make_params(model='ES18', contracts=5))
        self.assertEqual(self.fx.engine.strategy(ref10).parameters.research_model, 'ES10')
        self.assertEqual(self.fx.engine.strategy(ref18).parameters.research_model, 'ES18')

        # Invalid field combinations must all be rejected.
        bad_cases = [
            (
                'non_tmf',
                self.fx.make_form(market=Market.STOCK, instrument_id=self.fx.stock_spec.instrument_id),
                self.fx.make_params(),
                'strategy_instrument_restricted',
            ),
            ('non_1d', self.fx.make_form(), self.fx.make_params(bar_interval='5m'), 'strategy_parameters_invalid'),
            ('non_tmf_near', self.fx.make_form(), self.fx.make_params(instrument_rule='EXACT'), 'strategy_parameters_invalid'),
            ('alloc_low', self.fx.make_form(allocation=D('499999')), self.fx.make_params(), 'risk_rejected'),
            ('alloc_high', self.fx.make_form(allocation=D('10000001')), self.fx.make_params(), 'risk_rejected'),
            ('risk_002', self.fx.make_form(risk_fraction=D('0.02')), self.fx.make_params(), 'risk_rejected'),
            ('bad_max_days', self.fx.make_form(max_days=4), self.fx.make_params(), 'strategy_parameters_invalid'),
            ('bad_min_days', self.fx.make_form(min_days=1), self.fx.make_params(), 'strategy_parameters_invalid'),
            (
                'bad_holding_kind',
                self.fx.make_form(holding_kind=HoldingKind.INTRADAY, min_days=0, max_days=0),
                self.fx.make_params(),
                'strategy_parameters_invalid',
            ),
            ('bad_direction', self.fx.make_form(direction=Side.SELL), self.fx.make_params(), 'strategy_parameters_invalid'),
            ('mismatched_rule_kind', self.fx.make_form(rule_kind='BUY_AND_HOLD'), self.fx.make_params(), 'strategy_parameters_invalid'),
            (
                'missing_model_param',
                self.fx.make_form(rule_kind='RESEARCH_MODEL'),
                StrategyParameters('1d', D('0.02'), D('40000'), contracts=1, instrument_rule='TMF_NEAR'),
                'strategy_parameters_invalid',
            ),
        ]
        for label, form, params, expected_code in bad_cases:
            with self.subTest(label=label), self.assertRaises(DomainError) as caught:
                self.fx.engine.create_strategy(form, params)
            self.assertEqual(caught.exception.code, expected_code, label)

        # Contracts 0 or 6 and unknown model name rejected by StrategyParameters itself.
        for bad_kwargs, expected in (
            ({'contracts': 0}, 'validation_failed'),
            ({'contracts': 6}, 'strategy_parameters_invalid'),
            ({'research_model': 'ES99'}, 'strategy_parameters_invalid'),
        ):
            with self.subTest(bad_kwargs=bad_kwargs), self.assertRaises(DomainError) as caught:
                StrategyParameters('1d', D('0.02'), D('2000000'), instrument_rule='TMF_NEAR', **bad_kwargs)
            self.assertEqual(caught.exception.code, expected)

        # Regression: normal (non-research-model) strategy 100,000 cap still enforced.
        normal_form = StrategyForm(
            'normal-over-cap',
            Market.INDEX_FUTURE,
            HoldingKind.CUSTOM,
            0,
            5,
            Side.BUY,
            self.fx.front_spec.instrument_id,
            'future-alias',
            SIM,
            D('100001'),
            D('0.02'),
            'BUY_AND_HOLD',
        )
        with self.assertRaises(DomainError) as caught:
            self.fx.engine.create_strategy(normal_form, StrategyParameters('1d', D('0.02'), D('40000'), contracts=1))
        self.assertEqual(caught.exception.code, 'risk_rejected')

    def test_plan2_research_matches_run_model_releases_lock_and_rejects_short_or_missing_source(self):
        today = self.fx.engine.state.trading_day
        close = calendar_for_instrument(self.fx.engine.calendar, self.fx.front_spec).day_session(today).closes_at
        self.fx.set_time(close + timedelta(minutes=5))
        _days, bars = _synthetic_entry_bars(today, total_days=135)

        lock_held_during_read: list[bool] = []

        def check_lock():
            lock_held_during_read.append(getattr(self.fx.engine.lock._local, 'depth', 0) > 0)

        self.fx.install_board(bars, on_read=check_lock)
        ref = self.fx.engine.create_strategy(self.fx.make_form(allocation=D('2000000')), self.fx.make_params(model='ES10', contracts=2))
        with self.fx.engine.lock:
            self.fx.engine.validate_strategy(ref)
            run_research(self.fx.engine, ref, ())
        self.assertTrue(lock_held_during_read)
        self.assertFalse(any(lock_held_during_read), 'K-line store read must run outside engine.lock')

        record = self.fx.engine.strategy(ref)
        self.assertEqual(record.state, 'RESEARCHED')
        self.assertEqual(record.evidence, RESEARCH_MODEL_EVIDENCE)
        result = loads(record.research_blob)
        self.assertIsInstance(result, ResearchResult)
        self.assertEqual(result.producer, RESEARCH_MODEL_PRODUCER)
        self.assertEqual(result.partition, 'TRAINING')
        self.assertEqual(result.observations, 135)

        direct = run_model(build_sessions(bars, frozenset()), 'ES10', capital=D('2000000'), risk_fraction=D('0.03'))
        self.assertEqual(len(result.trades), len(direct.trades))
        self.assertEqual(result.net_pnl, sum((t.net_pnl for t in direct.trades), D('0')))

        # Deploy passes _assert_strategy_evidence.
        with self.fx.engine.lock:
            self.fx.engine.deploy(ref)
        self.assertEqual(self.fx.engine.strategy(ref).state, 'ACTIVE')

        # Insufficient data (< 120 sessions) rejected.
        _short_days, short_bars = _synthetic_entry_bars(today, total_days=119)
        self.fx.install_board(short_bars)
        ref_short = self.fx.engine.create_strategy(self.fx.make_form(name='ES10 short'), self.fx.make_params(model='ES10'))
        with self.fx.engine.lock:
            self.fx.engine.validate_strategy(ref_short)
            with self.assertRaises(DomainError) as caught:
                run_research(self.fx.engine, ref_short, ())
        self.assertEqual(caught.exception.code, 'research_model_data_insufficient')

        # Missing research_model_source rejected.
        self.fx.engine.research_model_source = None
        with self.fx.engine.lock, self.assertRaises(DomainError) as caught:
            run_research(self.fx.engine, ref_short, ())
        self.assertEqual(caught.exception.code, 'research_model_source_unavailable')


class ResearchModelDecisionDispatchTests(unittest.TestCase):
    """Test plan items 3, 4, 5, 6: close decisions, open dispatch, risk isolation, exits & AC2."""

    def setUp(self):
        self.fx = _ModelFixture(self.addCleanup)
        self.today = self.fx.engine.state.trading_day
        self.cal = calendar_for_instrument(self.fx.engine.calendar, self.fx.front_spec)
        self.session = self.cal.day_session(self.today)
        self.next_session = next(s for s in self.cal.sessions if s.kind == 'DAY' and s.trade_date > self.today)

    def _deploy_and_resume(self, *, model: str = 'ES10', allocation: Decimal = D('2000000'), contracts: int = 2):
        _days, bars = _synthetic_entry_bars(self.today, total_days=135)
        self.fx.set_time(self.session.opens_at + timedelta(minutes=10))
        self.fx.install_board(bars)
        record = self.fx.deploy_model(model=model, allocation=allocation, contracts=contracts)
        automatic.resume_automatic(self.fx.engine)
        return record

    def _seed_open_es_lot(self, record, *, side: Side = Side.BUY, quantity: int = 1, entry_price: Decimal = D('25000'), stop_price: Decimal = D('24500')):
        now = self.fx.clock.now()
        lot_id = 'es-lot-1'
        spec = self.fx.front_spec
        plan = OrderPlan(
            'plan-es-1',
            record.form.account_ref,
            SIM,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            side,
            quantity,
            spec.unit,
            entry_price,
            stop_price,
            False,
            now,
            now + timedelta(seconds=30),
            self.fx.engine.state.version,
        )
        from quantlab.trading.application.state import LocalOrder
        from quantlab.trading.domain.models import Reservation

        order = LocalOrder(
            lot_id,
            'seed:es:1',
            'hash-seed-1',
            plan,
            record.policy,
            Reservation(lot_id, record.form.account_ref, spec.instrument_id, spec.underlying, D('0'), D('5000'), quantity, OrderStatus.FILLED),
            OrderStatus.FILLED,
            filled=quantity,
            average_price=entry_price,
            costs=D('35'),
            fill_count_day=self.today,
            daily_fill_count=1,
        )
        lot = PositionLot(
            lot_id,
            record.form.account_ref,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            record.policy,
            quantity,
            entry_price,
            self.today,
            quantity,
            direction=side,
        )
        with self.fx.engine.lock:
            self.fx.engine._persist(
                'seed_es_lot',
                replace(self.fx.engine.state, orders=(*self.fx.engine.state.orders, order), positions=(*self.fx.engine.state.positions, lot)),
            )
        return lot

    def test_plan3_all_decision_table_rows_missing_data_settlement_idempotency_and_skip_in_observe_daily(self):
        record = self._deploy_and_resume()
        after_close = self.session.closes_at + timedelta(minutes=11)
        self.fx.set_time(after_close)

        # 1. observe_daily must skip research model strategies (never call entry_signal), while records() includes them.
        self.assertIn(record, records(self.fx.engine))
        with patch('quantlab.trading.application.daily_execution.entry_signal', side_effect=AssertionError('entry_signal called for ES')):
            observe_daily(self.fx.engine, ())

        # 2. Data not yet containing today -> no intent, recent_signal='research_model_data_missing', not paused.
        stale_result = ModelResult('ES10', self.today - timedelta(days=1), (), None, NextAction('ENTER', 1, 'leg1', D('300'), D('3100')), D('2000000'))
        self.fx.engine.research_model_source = _ScriptedModelSource(stale_result)
        observe_models(self.fx.engine)
        self.assertEqual(self.fx.engine.state.automatic.daily.intents, ())
        self.assertEqual(self.fx.engine.strategy(record.strategy_id).recent_signal, 'research_model_data_missing')
        self.assertFalse(self.fx.engine.state.automatic.auto_paused)

        # 3. Target day is settlement -> no ENTRY intent, recent_signal='strategy_settlement_day', not paused.
        enter_long = ModelResult('ES10', self.today, (), None, NextAction('ENTER', 1, 'leg1', D('300.5'), D('3100')), D('2000000'))
        self.fx.engine.research_model_source = _ScriptedModelSource(enter_long, settlement_days=frozenset({self.next_session.trade_date}))
        observe_models(self.fx.engine)
        self.assertEqual(self.fx.engine.state.automatic.daily.intents, ())
        self.assertEqual(self.fx.engine.strategy(record.strategy_id).recent_signal, 'strategy_settlement_day')
        self.assertFalse(self.fx.engine.state.automatic.auto_paused)

        # 4. Flat + HOLD / EXIT / NONE -> no intent (T3: never chase!).
        for kind in ('HOLD', 'EXIT', 'NONE'):
            with self.subTest(flat_action=kind):
                fx = _ModelFixture(self.addCleanup)
                cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
                sess = cal.day_session(fx.engine.state.trading_day)
                _d, bars = _synthetic_entry_bars(fx.engine.state.trading_day, total_days=135)
                fx.set_time(sess.opens_at + timedelta(minutes=10))
                fx.install_board(bars)
                rec = fx.deploy_model()
                automatic.resume_automatic(fx.engine)
                fx.set_time(sess.closes_at + timedelta(minutes=11))
                pos = ModelPosition('leg1', 1, 1, fx.engine.state.trading_day, D('25000'), D('24500'), 1, 4) if kind != 'NONE' else None
                fx.engine.research_model_source = _ScriptedModelSource(
                    ModelResult(
                        'ES10', fx.engine.state.trading_day, (), pos, NextAction(kind, 1, 'leg1', reason='rule_exit' if kind == 'EXIT' else ''), D('2000000')
                    )
                )
                observe_models(fx.engine)
                self.assertEqual(fx.engine.state.automatic.daily.intents, ())

        # 5. Flat + ENTER + non-settlement -> ENTRY intent created, lock released during compute, idempotent on repeat pump.
        fx_enter = _ModelFixture(self.addCleanup)
        cal = calendar_for_instrument(fx_enter.engine.calendar, fx_enter.front_spec)
        sess = cal.day_session(fx_enter.engine.state.trading_day)
        next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
        _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
        fx_enter.set_time(sess.opens_at + timedelta(minutes=10))
        fx_enter.install_board(bars)
        fx_enter.deploy_model()
        automatic.resume_automatic(fx_enter.engine)
        fx_enter.set_time(sess.closes_at + timedelta(minutes=11))
        lock_states: list[bool] = []
        enter_short = ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', -1, 'leg3', D('350.5'), D('3600')), D('2000000'))
        fx_enter.engine.research_model_source = _ScriptedModelSource(
            enter_short,
            on_eval=lambda: lock_states.append(getattr(fx_enter.engine.lock._local, 'depth', 0) > 0),
        )
        observe_models(fx_enter.engine)
        self.assertEqual(lock_states, [False])
        intents = fx_enter.engine.state.automatic.daily.intents
        self.assertEqual(len(intents), 1)
        expected_inst = resolve_tmf_near(fx_enter.engine.catalog.instruments, fx_enter.engine.calendar, next_s.trade_date).instrument_id
        self.assertEqual(
            (intents[0].action, intents[0].side, intents[0].stop_points, intents[0].model_reason, intents[0].instrument_id),
            ('ENTRY', 'SELL', D('350.5'), 'leg3', expected_inst),
        )
        # Repeat pump on same day is idempotent.
        observe_models(fx_enter.engine)
        self.assertEqual(len(fx_enter.engine.state.automatic.daily.intents), 1)

        # 6. Open position rows: EXIT(rule_exit), EXIT(max_hold), model flat -> model_flat, opposite side -> model_flat, HOLD same side -> no intent.
        open_cases = [
            (
                'rule_exit',
                ModelPosition('leg1', 1, 1, self.today, D('25000'), D('24500'), 1, 4),
                NextAction('EXIT', 1, 'leg1', reason='rule_exit'),
                'EXIT',
                'rule_exit',
            ),
            (
                'max_hold',
                ModelPosition('leg1', 1, 1, self.today, D('25000'), D('24500'), 4, 4),
                NextAction('EXIT', 1, 'leg1', reason='max_hold'),
                'EXIT',
                'max_hold',
            ),
            ('model_flat', None, NextAction('NONE'), 'EXIT', 'model_flat'),
            ('opposite_side', ModelPosition('leg1', -1, 1, self.today, D('25000'), D('25500'), 1, 4), NextAction('HOLD', -1, 'leg1'), 'EXIT', 'model_flat'),
            ('hold_same_side', ModelPosition('leg1', 1, 1, self.today, D('25000'), D('24500'), 1, 4), NextAction('HOLD', 1, 'leg1'), None, ''),
        ]
        for label, pos, act, expected_action, expected_reason in open_cases:
            with self.subTest(open_case=label):
                fx = _ModelFixture(self.addCleanup)
                cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
                sess = cal.day_session(fx.engine.state.trading_day)
                _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
                fx.set_time(sess.opens_at + timedelta(minutes=10))
                fx.install_board(bars)
                rec = fx.deploy_model()
                automatic.resume_automatic(fx.engine)
                self._seed_lot_on(fx, rec, sess.trade_date, Side.BUY)
                fx.set_time(sess.closes_at + timedelta(minutes=11), adopt=False)
                fx.engine.research_model_source = _ScriptedModelSource(ModelResult('ES10', sess.trade_date, (), pos, act, D('2000000')))
                observe_models(fx.engine)
                intents = fx.engine.state.automatic.daily.intents
                if expected_action is None:
                    self.assertEqual(intents, ())
                else:
                    self.assertEqual(len(intents), 1)
                    self.assertEqual((intents[0].action, intents[0].model_reason), (expected_action, expected_reason))

    def _seed_lot_on(
        self, fx: _ModelFixture, record, trade_date: date, side: Side, quantity: int = 1, entry_price: Decimal = D('25000'), stop_price: Decimal = D('24500')
    ):
        now = fx.clock.now()
        lot_id = f'es-lot-{trade_date.isoformat()}'
        spec = fx.front_spec
        plan = OrderPlan(
            'plan-seed',
            record.form.account_ref,
            SIM,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            side,
            quantity,
            spec.unit,
            entry_price,
            stop_price,
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        from quantlab.trading.application.state import LocalOrder
        from quantlab.trading.domain.models import Reservation

        order = LocalOrder(
            lot_id,
            f'seed:{lot_id}',
            f'hash:{lot_id}',
            plan,
            record.policy,
            Reservation(lot_id, record.form.account_ref, spec.instrument_id, spec.underlying, D('0'), D('5000'), quantity, OrderStatus.FILLED),
            OrderStatus.FILLED,
            filled=quantity,
            average_price=entry_price,
            costs=D('35'),
            fill_count_day=trade_date,
            daily_fill_count=1,
        )
        lot = PositionLot(
            lot_id,
            record.form.account_ref,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            record.policy,
            quantity,
            entry_price,
            trade_date,
            quantity,
            direction=side,
        )
        with fx.engine.lock:
            fx.engine._persist(
                'seed_es_lot',
                replace(fx.engine.state, orders=(*fx.engine.state.orders, order), positions=(*fx.engine.state.positions, lot)),
            )
        return lot

    def _advance_to_next_open(self, fx: _ModelFixture, next_session: TradingSession, *, price: Decimal = D('25000')):
        from quantlab.trading.application.preflight import PreflightFacts, record_preflight
        from quantlab.trading.domain.risk import AccountDailyBaseline

        open_at = next_session.opens_at + timedelta(minutes=1)
        fx.set_time(open_at, price=price, spread=D('1'))
        with fx.engine.lock:
            baselines = tuple(AccountDailyBaseline(ref, next_session.trade_date, D('0'), 'TEST_NEXT_DAY_CLOSE') for ref in fx.engine.gateways)
            books = tuple(replace(book, halted=False, reasons=()) for book in fx.engine.state.manual_books)
            fx.engine._persist(
                'test_next_day',
                replace(
                    fx.engine.state,
                    trading_day=next_session.trade_date,
                    stopped=False,
                    issues=(),
                    manual_books=books,
                    account_daily_baselines=baselines,
                    automatic=replace(fx.engine.state.automatic, daily=replace(fx.engine.state.automatic.daily, waiting_session=False)),
                ),
            )
            for ref in fx.engine.gateways:
                record_preflight(fx.engine, ref, PreflightFacts(True, True, True, None, True, True, True))

    def test_plan4_long_short_dispatch_rounding_cap_zero_size_no_pause_and_submit_guards(self):
        # Test BUY and SELL dispatch, stop rounding away from entry, and contract cap min(model, max_contracts).
        for side_int, side_str, stop_pts, ask_or_bid, expected_stop in (
            (1, 'BUY', D('350.4'), D('25001'), D('24650')),  # ask 25001 - 350.4 = 24650.6 -> floor -> 24650
            (-1, 'SELL', D('350.4'), D('25000'), D('25351')),  # bid 25000 + 350.4 = 25350.4 -> ceil -> 25351
        ):
            with self.subTest(side=side_str):
                fx = _ModelFixture(self.addCleanup)
                cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
                sess = cal.day_session(fx.engine.state.trading_day)
                next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
                _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
                fx.set_time(sess.opens_at + timedelta(minutes=10))
                fx.install_board(bars)
                fx.deploy_model(allocation=D('2000000'), contracts=2)
                automatic.resume_automatic(fx.engine)
                fx.set_time(sess.closes_at + timedelta(minutes=11))
                fx.engine.research_model_source = _ScriptedModelSource(
                    ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', side_int, 'leg1', stop_pts, D('3600')), D('2000000'))
                )
                observe_models(fx.engine)
                self._advance_to_next_open(fx, next_s, price=D('25000'))
                dispatch_daily(fx.engine)
                self.assertFalse(fx.engine.state.automatic.auto_paused, fx.engine.state.automatic)
                order = fx.engine.state.orders[-1]
                expected_risk = (
                    abs(ask_or_bid - expected_stop) * POINT_VALUE + fee_tax(ask_or_bid, 1) + fee_tax(expected_stop, 1) + 2 * SLIPPAGE_POINTS * POINT_VALUE
                )
                expected_qty = min(contracts_for(D('2000000'), expected_risk, ask_or_bid, D('0.03')), 2)
                self.assertEqual(order.plan.side.value, side_str)
                self.assertEqual(order.plan.limit_price, ask_or_bid)
                self.assertEqual(order.plan.stop_price, expected_stop)
                self.assertEqual(order.plan.quantity, expected_qty)
                self.assertEqual(fx.engine.state.automatic.daily.intents[-1].phase, 'DISPATCHED')

        # Model quantity == 0 -> no order, KNOWN_NO_ORDER + research_model_size_zero, automatic NOT paused!
        fx_zero = _ModelFixture(self.addCleanup)
        cal = calendar_for_instrument(fx_zero.engine.calendar, fx_zero.front_spec)
        sess = cal.day_session(fx_zero.engine.state.trading_day)
        next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
        _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
        fx_zero.set_time(sess.opens_at + timedelta(minutes=10))
        fx_zero.install_board(bars)
        rec_z = fx_zero.deploy_model(allocation=D('500000'), contracts=2)
        automatic.resume_automatic(fx_zero.engine)
        fx_zero.set_time(sess.closes_at + timedelta(minutes=11))
        # Risk = 2000 * 10 + costs > 3% of 500,000 (15,000) -> contracts_for == 0.
        fx_zero.engine.research_model_source = _ScriptedModelSource(
            ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', 1, 'leg1', D('2000'), D('20100')), D('500000'))
        )
        observe_models(fx_zero.engine)
        self._advance_to_next_open(fx_zero, next_s, price=D('25000'))
        before_orders = len(fx_zero.engine.state.orders)
        dispatch_daily(fx_zero.engine)
        self.assertEqual(len(fx_zero.engine.state.orders), before_orders)
        self.assertFalse(fx_zero.engine.state.automatic.auto_paused)
        intent_z = fx_zero.engine.state.automatic.daily.intents[-1]
        self.assertEqual((intent_z.phase, intent_z.code), ('KNOWN_NO_ORDER', 'research_model_size_zero'))
        self.assertEqual(fx_zero.engine.strategy(rec_z.strategy_id).recent_signal, 'research_model_size_zero')

        # submit guards: rejects quantity > parameters.contracts and rejects wrong side vs CLAIMED intent.
        fx_g = _ModelFixture(self.addCleanup)
        cal = calendar_for_instrument(fx_g.engine.calendar, fx_g.front_spec)
        sess = cal.day_session(fx_g.engine.state.trading_day)
        next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
        _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
        fx_g.set_time(sess.opens_at + timedelta(minutes=10))
        fx_g.install_board(bars)
        rec_g = fx_g.deploy_model(allocation=D('2000000'), contracts=2)
        automatic.resume_automatic(fx_g.engine)
        fx_g.set_time(sess.closes_at + timedelta(minutes=11))
        fx_g.engine.research_model_source = _ScriptedModelSource(
            ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', 1, 'leg1', D('300'), D('3100')), D('2000000'))
        )
        observe_models(fx_g.engine)
        self._advance_to_next_open(fx_g, next_s, price=D('25000'))
        intent_g = fx_g.engine.state.automatic.daily.intents[-1]
        with fx_g.engine.lock:
            claimed = claim_dispatch(
                fx_g.engine.state.automatic.daily,
                intent_g.key,
                fx_g.clock.now(),
                cal,
                run_id=fx_g.engine.state.automatic.daily.authorized_run,
                owner_stamp=fx_g.runtime.owner_stamp(),
                environment=SIM,
            )
            fx_g.engine._persist('claim_for_guard_test', replace(fx_g.engine.state, automatic=replace(fx_g.engine.state.automatic, daily=claimed)))
        spec = fx_g.engine.catalog.resolve(intent_g.instrument_id)
        now = fx_g.clock.now()
        over_qty_plan = OrderPlan(
            'over',
            'future-alias',
            SIM,
            spec.instrument_id,
            rec_g.strategy_id,
            rec_g.version,
            Side.BUY,
            3,
            spec.unit,
            D('25001'),
            D('24701'),
            False,
            now,
            now + timedelta(seconds=30),
            fx_g.engine.state.version,
        )
        with self.assertRaises(DomainError) as caught:
            fx_g.engine.submit(over_qty_plan, rec_g.policy, intent_g.key)
        self.assertEqual(caught.exception.code, 'strategy_size_insufficient')

        wrong_side_plan = replace(over_qty_plan, plan_id='wrong-side', side=Side.SELL, quantity=1, limit_price=D('25000'), stop_price=D('25300'))
        with self.assertRaises(DomainError) as caught:
            fx_g.engine.submit(wrong_side_plan, rec_g.policy, intent_g.key)
        self.assertEqual(caught.exception.code, 'risk_rejected')

        # Regression: normal (non-model) futures strategy still requires exact contracts and form.direction.
        fx_norm = _ModelFixture(self.addCleanup)
        norm_rec = fx_norm.base.deploy()  # BUY, contracts=1
        fx_norm.base.start()
        fx_norm.base.at(9, 1)
        wrong_qty = replace(fx_norm.base.direct_plan(norm_rec), quantity=2)
        with self.assertRaises(DomainError) as caught:
            fx_norm.engine.submit(wrong_qty, norm_rec.policy, 'norm-wrong-qty')
        self.assertEqual(caught.exception.code, 'strategy_size_insufficient')
        wrong_dir = replace(fx_norm.base.direct_plan(norm_rec), side=Side.SELL, stop_price=D('25025'))
        with self.assertRaises(DomainError) as caught:
            fx_norm.engine.submit(wrong_dir, norm_rec.policy, 'norm-wrong-dir')
        self.assertEqual(caught.exception.code, 'risk_rejected')

    def test_plan5_risk_isolation_es_daily_loss_lock_and_reconciliation_includes_es(self):
        record = self._deploy_and_resume(allocation=D('2000000'), contracts=2)
        self.fx.set_time(self.session.opens_at + timedelta(minutes=30), price=D('25000'))
        # Seed a 1-contract ES long at 25,000, then drop price by 4,200 pts -> -42,000 unrealized loss!
        lot = self._seed_open_es_lot(record, side=Side.BUY, quantity=1, entry_price=D('25000'), stop_price=D('20000'))
        self.fx.set_time(self.fx.clock.now() + timedelta(seconds=5), price=D('20800'), adopt=False)

        # Platform account limits & capacity must NOT see the -42,000 ES loss!
        observe_account_limits(self.fx.engine)
        self.assertEqual(self.fx.engine.state.account_daily_locks, ())
        self.assertEqual(automatic_daily_pnl(self.fx.engine), D('0'))
        self.assertEqual(account_net_mark(self.fx.engine, 'future-alias', exclude_research_models=True), D('0'))
        # Default account_net_mark (total account PnL for UI/non-isolated callers) STILL includes ES!
        self.assertLess(account_net_mark(self.fx.engine, 'future-alias'), D('-40000'))
        cap = automatic_capacity(self.fx.engine, 'future-alias')
        self.assertEqual(cap.margin_used, D('0'))

        # ES daily loss is -42,035 (> -200,000 limit) -> ES not locked yet.
        observe_research_model_limits(self.fx.engine)
        self.assertFalse(self.fx.engine.state.automatic.auto_paused)
        self.assertEqual(self.fx.engine.state.automatic.research_model_daily_locks, ())

        # Now drop price to 4,900 -> -20,100 pts * 10 = -201,000 <= -10% of 2,000,000 -> ES daily loss limit triggers!
        self.fx.set_time(self.fx.clock.now() + timedelta(seconds=5), price=D('4900'), adopt=False)
        self.assertLessEqual(research_model_daily_pnl(self.fx.engine), D('-200000'))
        observe_research_model_limits(self.fx.engine)
        self.assertTrue(self.fx.engine.state.automatic.auto_paused)
        self.assertIn('research_model_daily_loss_limit', self.fx.engine.state.automatic.reasons)
        self.assertIn(self.today, self.fx.engine.state.automatic.research_model_daily_locks)
        # Same-day resume is blocked for ES while platform account itself stays unlocked.
        self.assertEqual(self.fx.engine.state.account_daily_locks, ())
        with self.assertRaises(DomainError) as caught:
            automatic.resume_automatic(self.fx.engine)
        self.assertEqual(caught.exception.code, 'research_model_daily_loss_limit')

        # Reconciliation STILL includes ES positions: broker reporting 0 contracts while local holds ES lot triggers mismatch!
        observations = tuple(self.fx.case.adapter.observe_manual(ref, event_cursor(self.fx.engine, ref)) for ref in self.fx.engine.gateways)
        with self.assertRaises(DomainError) as caught:
            self.fx.case.service.adopt(observations)
        self.assertEqual(caught.exception.code, 'reconciliation_required')
        self.assertFalse(self.fx.engine.state.reconciled)
        diffs = differences(self.fx.engine.state, RemoteSnapshot(self.fx.engine.account('future-alias'), (), (), 0, self.fx.clock.now()))
        self.assertTrue(any(row.instrument_id == lot.instrument_id and row.local_quantity == 1 and row.broker_quantity == 0 for row in diffs))

    def test_plan6_and_ac2_end_to_end_entry_fill_protective_stop_exit_intent_and_expiry_exit(self):
        # Full AC2 flow: create -> research -> deploy -> resume -> close decision -> next open dispatch -> fill -> intraday protective stop hit!
        _days, bars = _synthetic_entry_bars(self.today, total_days=135)
        self.fx.set_time(self.session.opens_at + timedelta(minutes=10), price=D('25000'))
        self.fx.install_board(bars)
        self.fx.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        automatic.resume_automatic(self.fx.engine)

        # Close of day: run route_daily (closed branch) -> observe_models creates ENTRY matching run_model!
        self.fx.set_time(self.session.closes_at + timedelta(minutes=11), price=D('25000'))
        direct = run_model(build_sessions(bars, frozenset()), 'ES10', capital=D('2000000'), risk_fraction=D('0.03'))
        self.assertEqual(direct.action.kind, 'ENTER')
        route_daily(self.fx.runtime, self.fx.engine, ())
        intents = self.fx.engine.state.automatic.daily.intents
        self.assertEqual(len(intents), 1)
        self.assertEqual(
            (intents[0].action, intents[0].side, intents[0].model_reason), ('ENTRY', 'BUY' if direct.action.side > 0 else 'SELL', direct.action.leg)
        )

        # Next morning open: dispatch_daily submits entry order to fake gateway, gateway fills it.
        self._advance_to_next_open(self.fx, self.next_session, price=D('25000'))
        before_placed = self.fx.base.placed()
        dispatch_daily(self.fx.engine)
        self.assertEqual(self.fx.base.placed(), before_placed + 1)
        entry_order = self.fx.engine.state.orders[-1]
        self.fx.case.native.fill(self.fx.case.native.trades[-1], entry_order.plan.quantity, entry_order.plan.limit_price)
        self.fx.set_time(self.next_session.opens_at + timedelta(minutes=2), price=entry_order.plan.limit_price)
        open_lot = next(p for p in self.fx.engine.state.positions if p.lot_id == entry_order.order_id and p.quantity)
        self.assertEqual(open_lot.direction, entry_order.plan.side)

        # Intraday quote hits model stop_price -> pump_automatic sends protective exit (even when paused!).
        automatic.pause_automatic(self.fx.engine, 'manual_pause_test')
        stop_hit = entry_order.plan.stop_price - D('1') if open_lot.direction is Side.BUY else entry_order.plan.stop_price + D('1')
        self.fx.set_time(self.next_session.opens_at + timedelta(minutes=5), price=stop_hit)
        before_exit = self.fx.base.placed()
        automatic.pump_automatic(self.fx.engine)
        self.assertEqual(self.fx.base.placed(), before_exit + 1)
        exit_order = self.fx.engine.state.orders[-1]
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.plan.exit_lot_id, open_lot.lot_id)

        # EXIT intents (rule_exit, max_hold, model_flat) dispatch at next open via dispatch_daily.
        for reason in ('rule_exit', 'max_hold', 'model_flat'):
            with self.subTest(exit_reason=reason):
                fx = _ModelFixture(self.addCleanup)
                cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
                sess = cal.day_session(fx.engine.state.trading_day)
                next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
                _d, sbars = _synthetic_entry_bars(sess.trade_date, total_days=135)
                fx.set_time(sess.opens_at + timedelta(minutes=10))
                fx.install_board(sbars)
                fx.deploy_model()
                automatic.resume_automatic(fx.engine)
                # Open & fill a real broker lot via native gateway so _assert_exit_scope matches broker qty!
                fx.set_time(sess.closes_at + timedelta(minutes=11))
                fx.engine.research_model_source = _ScriptedModelSource(
                    ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', 1, 'leg1', D('300'), D('3100')), D('2000000'))
                )
                observe_models(fx.engine)
                self._advance_to_next_open(fx, next_s, price=D('25000'))
                dispatch_daily(fx.engine)
                ord_in = fx.engine.state.orders[-1]
                fx.case.native.fill(fx.case.native.trades[-1], ord_in.plan.quantity, ord_in.plan.limit_price)
                fx.set_time(next_s.closes_at + timedelta(minutes=11), price=D('25050'))
                pos = None if reason == 'model_flat' else ModelPosition('leg1', 1, 1, next_s.trade_date, D('25001'), D('24701'), 1, 4)
                act = NextAction('NONE') if reason == 'model_flat' else NextAction('EXIT', 1, 'leg1', reason=reason)
                fx.engine.research_model_source = _ScriptedModelSource(ModelResult('ES10', next_s.trade_date, (), pos, act, D('2000000')))
                observe_models(fx.engine)
                exit_intent = fx.engine.state.automatic.daily.intents[-1]
                self.assertEqual((exit_intent.action, exit_intent.model_reason), ('EXIT', reason))
                day3 = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > next_s.trade_date)
                self._advance_to_next_open(fx, day3, price=D('25050'))
                placed_before = fx.base.placed()
                dispatch_daily(fx.engine)
                self.assertEqual(fx.base.placed(), placed_before + 1)
                self.assertTrue(fx.engine.state.orders[-1].plan.reduce_only)
                self.assertEqual(fx.engine.state.automatic.daily.intents[-1].phase, 'DISPATCHED')

        # Contract expiry day triggers protective exit via pump_automatic (unchanged expiry rule).
        fx_exp = _ModelFixture(self.addCleanup)
        cal = calendar_for_instrument(fx_exp.engine.calendar, fx_exp.front_spec)
        sess = cal.day_session(fx_exp.engine.state.trading_day)
        next_s = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > sess.trade_date)
        _d, sbars = _synthetic_entry_bars(sess.trade_date, total_days=135)
        fx_exp.set_time(sess.opens_at + timedelta(minutes=10))
        fx_exp.install_board(sbars)
        fx_exp.deploy_model()
        automatic.resume_automatic(fx_exp.engine)
        fx_exp.set_time(sess.closes_at + timedelta(minutes=11))
        fx_exp.engine.research_model_source = _ScriptedModelSource(
            ModelResult('ES10', sess.trade_date, (), None, NextAction('ENTER', 1, 'leg1', D('300'), D('3100')), D('2000000'))
        )
        observe_models(fx_exp.engine)
        self._advance_to_next_open(fx_exp, next_s, price=D('25000'))
        dispatch_daily(fx_exp.engine)
        ord_exp = fx_exp.engine.state.orders[-1]
        fx_exp.case.native.fill(fx_exp.case.native.trades[-1], ord_exp.plan.quantity, ord_exp.plan.limit_price)
        fx_exp.set_time(next_s.opens_at + timedelta(minutes=2), price=D('25050'))
        # Make contract expiry == current trading_day (next_s.trade_date) -> pump_automatic sends protective exit!
        expiring = replace(fx_exp.front_spec, expiry=next_s.trade_date, delivery_month=f'{next_s.trade_date.year:04d}{next_s.trade_date.month:02d}')
        fx_exp.engine.catalog = Catalog(tuple(expiring if s.instrument_id == expiring.instrument_id else s for s in fx_exp.engine.catalog.instruments))
        before_exp_exit = fx_exp.base.placed()
        automatic.pump_automatic(fx_exp.engine)
        self.assertEqual(fx_exp.base.placed(), before_exp_exit + 1)
        self.assertTrue(fx_exp.engine.state.orders[-1].plan.reduce_only)

    def test_expiry_exit_without_any_quote_pauses_with_a_reason_instead_of_crashing_the_pump(self):
        lot = self._seed_open_es_lot(self._deploy_and_resume())
        engine = self.fx.engine
        expiring = replace(self.fx.front_spec, expiry=self.today, delivery_month=f'{self.today.year:04d}{self.today.month:02d}')
        engine.catalog = Catalog(tuple(expiring if spec.instrument_id == expiring.instrument_id else spec for spec in engine.catalog.instruments))
        del engine.quotes[lot.instrument_id]
        orders = engine.state.orders

        automatic.pump_automatic(engine)

        self.assertIn('stale_quote', engine.state.automatic.reasons)
        self.assertFalse(engine.storage_failed)
        self.assertEqual(engine.state.orders, orders)


class ResearchModelSafetyAndCodecTests(unittest.TestCase):
    """Test plan items 7 & 8: LIVE/LOCAL refusal, T1 mutual exclusion, runtime injection, and codec compatibility."""

    def test_plan7_live_and_local_refuse_every_path_and_t1_blocks_es10_plus_es18(self):
        fx = _ModelFixture(self.addCleanup)
        cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
        sess = cal.day_session(fx.engine.state.trading_day)
        _d, bars = _synthetic_entry_bars(sess.trade_date, total_days=135)
        fx.set_time(sess.opens_at + timedelta(minutes=10))
        fx.install_board(bars)

        # T1: ES10 and ES18 cannot both be ACTIVE on the same account, even with different TMF contract months!
        es10 = fx.deploy_model(model='ES10', instrument_id=fx.front_spec.instrument_id)
        ref18 = fx.engine.create_strategy(fx.make_form(name='ES18', instrument_id=fx.next_spec.instrument_id), fx.make_params(model='ES18'))
        with fx.engine.lock:
            fx.engine.validate_strategy(ref18)
            run_research(fx.engine, ref18, ())
            with self.assertRaises(DomainError) as caught:
                fx.engine.deploy(ref18)
        self.assertEqual(caught.exception.code, 'state_conflict')
        self.assertEqual(es10.state, 'ACTIVE')

        # Runtime attach_research_strategies injects engine.research_model_source ONLY in BROKER_SIMULATION.
        for env, should_inject in ((Environment.BROKER_SIMULATION, True), (Environment.LOCAL, False), (Environment.LIVE, False)):
            dummy_engine = SimpleNamespace(configuration=ExecutionConfiguration(env), research_model_source=None)
            dummy_bundle = SimpleNamespace(kline_store=_FakeKlineStore(), engine=dummy_engine, resources=None, research_strategies=None)
            board = attach_research_strategies(dummy_bundle)
            if should_inject:
                self.assertIs(dummy_engine.research_model_source, board)
            else:
                self.assertIsNone(dummy_engine.research_model_source)

        # LIVE and LOCAL reject create, research, observe_models, _entry_decision, and submit.
        for env, expected_exec_code in ((Environment.LIVE, 'production_orders_disabled'), (Environment.LOCAL, 'research_model_simulation_only')):
            with self.subTest(env=env):
                fx_env = _ModelFixture(self.addCleanup)
                _d2, bars2 = _synthetic_entry_bars(fx_env.engine.state.trading_day, total_days=135)
                fx_env.install_board(bars2)
                # Create a valid SIM record first so we can also test research/observe_models/submit under LIVE/LOCAL.
                ref = fx_env.engine.create_strategy(fx_env.make_form(), fx_env.make_params(model='ES10'))
                with fx_env.engine.lock:
                    fx_env.engine.validate_strategy(ref)
                fx_env.engine.configuration = replace(fx_env.engine.configuration, environment=env)

                with self.assertRaises(DomainError) as caught:
                    fx_env.engine.create_strategy(fx_env.make_form(environment=env), fx_env.make_params(model='ES10'))
                self.assertEqual(caught.exception.code, 'research_model_simulation_only')

                with fx_env.engine.lock, self.assertRaises(DomainError) as caught:
                    run_research(fx_env.engine, ref, ())
                self.assertEqual(caught.exception.code, expected_exec_code)

                with self.assertRaises(DomainError) as caught:
                    observe_models(fx_env.engine)
                self.assertEqual(caught.exception.code, expected_exec_code)

                rec = fx_env.engine.strategy(ref)
                now = fx_env.clock.now()
                fake_intent = DailyIntent(
                    EvaluationCursor(rec.strategy_id, rec.version, fx_env.front_spec.instrument_id, '1d', now),
                    'future-alias',
                    'ENTRY',
                    fx_env.front_spec.instrument_id,
                    '',
                    'a' * 64,
                    'cal',
                    '1',
                    fx_env.engine.state.trading_day,
                    now,
                    now + timedelta(hours=5),
                    now,
                    side='BUY',
                    stop_points=D('300'),
                    model_reason='leg1',
                )
                active_rec = replace(rec, state='ACTIVE')
                with self.assertRaises(DomainError) as caught:
                    _entry_decision(fx_env.engine, active_rec, {}, decision_key=fake_intent.key, daily_signal=fake_intent)
                self.assertEqual(caught.exception.code, expected_exec_code)

                plan = OrderPlan(
                    'live-test',
                    'future-alias',
                    env,
                    fx_env.front_spec.instrument_id,
                    rec.strategy_id,
                    rec.version,
                    Side.BUY,
                    1,
                    fx_env.front_spec.unit,
                    D('25000'),
                    D('24700'),
                    False,
                    now,
                    now + timedelta(seconds=30),
                    fx_env.engine.state.version,
                )
                with self.assertRaises(DomainError) as caught:
                    fx_env.engine.submit(plan, rec.policy, 'live-test-key')
                self.assertEqual(caught.exception.code, expected_exec_code)

    def test_plan8_legacy_journal_codec_compatibility_and_new_fields_roundtrip(self):
        # Legacy StrategyParameters without research_model decodes with default ''.
        legacy_params_json = json.dumps(
            {
                '@': 'quantlab.trading.domain.strategy.StrategyParameters',
                'fields': {
                    'bar_interval': '1d',
                    'contracts': 1,
                    'entry_amount': {'@': 'decimal', 'value': '40000'},
                    'instrument_rule': 'TMF_NEAR',
                    'stock_intraday_confirmed': False,
                    'stock_intraday_enabled': False,
                    'stop_fraction': {'@': 'decimal', 'value': '0.02'},
                },
            }
        )
        decoded_params = loads(legacy_params_json)
        self.assertIsInstance(decoded_params, StrategyParameters)
        self.assertEqual(decoded_params.research_model, '')
        # Encoding default StrategyParameters omits research_model to preserve legacy bytes/fingerprints.
        self.assertNotIn('research_model', dumps(decoded_params))

        # Research-model StrategyParameters round-trips research_model accurately.
        model_params = StrategyParameters('1d', D('0.02'), D('2000000'), contracts=3, instrument_rule='TMF_NEAR', research_model='ES18')
        self.assertEqual(loads(dumps(model_params)), model_params)
        self.assertIn('ES18', dumps(model_params))

        # Legacy DailyIntent without side/stop_points/model_reason decodes with defaults.
        now = datetime(2026, 10, 23, 6, 0, tzinfo=UTC)
        cursor = EvaluationCursor('strategy-1', 1, 'TAIFEX:TMF:202611', '1d', now)
        base_intent = DailyIntent(
            cursor,
            'future-alias',
            'ENTRY',
            'TAIFEX:TMF:202611',
            '',
            'a' * 64,
            'cal-v1',
            '1',
            date(2026, 10, 26),
            now + timedelta(hours=18),
            now + timedelta(hours=23),
            now,
        )
        raw_default = dumps(base_intent)
        for field_name in ('side', 'stop_points', 'model_reason'):
            self.assertNotIn(field_name, raw_default)
        decoded_intent = loads(raw_default)
        self.assertEqual((decoded_intent.side, decoded_intent.stop_points, decoded_intent.model_reason), ('', None, ''))

        # New DailyIntent fields round-trip accurately and preserve intent.key.
        enriched = replace(base_intent, side='SELL', stop_points=D('412.5'), model_reason='leg5')
        self.assertEqual(loads(dumps(enriched)), enriched)
        self.assertEqual(enriched.key, base_intent.key)

        # Legacy AutomaticState without research_model_daily_locks decodes with default () and new locks round-trip.
        default_auto = AutomaticState()
        self.assertNotIn('research_model_daily_locks', dumps(default_auto))
        self.assertEqual(loads(dumps(default_auto)).research_model_daily_locks, ())
        locked_auto = replace(default_auto, research_model_daily_locks=(date(2026, 10, 23),))
        self.assertEqual(loads(dumps(locked_auto)).research_model_daily_locks, (date(2026, 10, 23),))

    def test_a1_contract_roll_and_restart_keep_evidence_valid_and_runtime_operational(self):
        from quantlab.trading.application.preflight import PreflightFacts, record_preflight
        from quantlab.trading.domain.risk import AccountDailyBaseline

        fx = _ModelFixture(self.addCleanup)
        # Build calendar covering Dec 2026 through Feb 2027 with real TMF:YYYYMM contracts like _future_binding.
        sessions = list(fx.engine.calendar.sessions)
        existing_days = set(fx.engine.calendar.days)
        probe = date(2026, 12, 1)
        while probe <= date(2027, 2, 26):
            if probe.weekday() < 5 and probe not in existing_days:
                sessions.append(
                    TradingSession(
                        probe,
                        datetime(probe.year, probe.month, probe.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC),
                        datetime(probe.year, probe.month, probe.day, 13, 45, tzinfo=TAIPEI).astimezone(UTC),
                        'DAY',
                    )
                )
            probe += timedelta(days=1)
        fx.engine.calendar = replace(fx.engine.calendar, sessions=tuple(sorted(sessions, key=lambda s: (s.trade_date, s.opens_at))))

        login1 = datetime(2026, 12, 14, 0, 30, tzinfo=UTC)
        tmf_202612 = replace(
            fx.front_spec,
            instrument_id='TMF:202612',
            delivery_month='202612',
            expiry=date(2026, 12, 16),
            effective_at=login1,
            margin=D('35050'),
        )
        tmf_202701_a = replace(
            fx.front_spec,
            instrument_id='TMF:202701',
            delivery_month='202701',
            expiry=date(2027, 1, 20),
            effective_at=login1,
            margin=D('35050'),
        )
        fx.engine.catalog = Catalog((tmf_202612, tmf_202701_a, fx.stock_spec))
        fx.case.adapter.bindings['TMF:202612'] = replace(fx.case.adapter.bindings[fx.front_spec.instrument_id], spec=tmf_202612, sdk_code='TMFL6')
        fx.case.adapter.bindings['TMF:202701'] = replace(fx.case.adapter.bindings[fx.front_spec.instrument_id], spec=tmf_202701_a, sdk_code='TMFA7')
        fx.front_spec = tmf_202612
        fx.next_spec = tmf_202701_a

        # Rebind the fixture's pre-existing diagnostic order to TMF:202701 (unexpired) so diagnostic_passed stays True after TMF:202612 rolls off.
        rebound_orders = tuple(replace(o, plan=replace(o.plan, instrument_id='TMF:202701')) for o in fx.engine.state.orders)
        for oid, broker_order in list(fx.case.adapter.orders.items()):
            fx.case.adapter.orders[oid] = replace(broker_order, plan=replace(broker_order.plan, instrument_id='TMF:202701'))
        for trade in fx.case.adapter.client._client.trades:
            if hasattr(trade, 'contract') and getattr(trade.contract, 'code', '').startswith('TMF'):
                trade.contract.code = 'TMFA7'
        fx.set_time(datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI), price=D('25000'), adopt=False)
        with fx.engine.lock:
            baselines = tuple(AccountDailyBaseline(ref, date(2026, 12, 14), D('0'), 'TEST_DAY') for ref in fx.engine.gateways)
            fx.engine._persist('seed_dec14', replace(fx.engine.state, trading_day=date(2026, 12, 14), orders=rebound_orders, account_daily_baselines=baselines))
            for ref in fx.engine.gateways:
                record_preflight(fx.engine, ref, PreflightFacts(True, True, True, None, True, True, True))
        fx.set_time(datetime(2026, 12, 14, 9, 1, tzinfo=TAIPEI), price=D('25000'))

        # Create -> validate -> research -> deploy ES10 (ACTIVE) and ES18 (RESEARCHED) while form.instrument_id = TMF:202612.
        stub_res = ModelResult('ES10', date(2026, 12, 14), (), None, NextAction('NONE'), D('2000000'))
        fx.engine.research_model_source = _ScriptedModelSource(stub_res, settlement_days=frozenset((date(2026, 12, 16),)))

        ref_active = fx.engine.create_strategy(fx.make_form(name='ES10 Roll', instrument_id='TMF:202612'), fx.make_params(model='ES10', contracts=2))
        fx.engine.validate_strategy(ref_active)
        run_research(fx.engine, ref_active, ())
        fx.engine.deploy(ref_active)

        # Seed a historical closed ES10 order on TMF:202612 to verify expired ES orders never break roll/restart.
        from quantlab.trading.application.state import LocalOrder
        from quantlab.trading.domain.models import Reservation

        active_rec = fx.engine.strategy(ref_active)
        dec14_now = fx.clock.now()
        old_plan = OrderPlan(
            'es-dec14-hist',
            'future-alias',
            SIM,
            'TMF:202612',
            active_rec.strategy_id,
            active_rec.version,
            Side.BUY,
            1,
            tmf_202612.unit,
            D('25000'),
            D('24700'),
            False,
            dec14_now,
            dec14_now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        old_order = LocalOrder(
            'es-dec14-hist',
            'key-es-dec14-hist',
            'h-es-dec14-hist',
            old_plan,
            active_rec.policy,
            Reservation('es-dec14-hist', 'future-alias', 'TMF:202612', 'TMF', D('0'), D('3000'), 1, OrderStatus.FILLED),
            OrderStatus.FILLED,
            filled=1,
            average_price=D('25000'),
            costs=D('30'),
            fill_count_day=date(2026, 12, 14),
            daily_fill_count=1,
        )
        with fx.engine.lock:
            fx.engine._persist('seed_dec14_closed_es_order', replace(fx.engine.state, orders=(*fx.engine.state.orders, old_order)))

        ref_researched = fx.engine.create_strategy(fx.make_form(name='ES18 Restart', instrument_id='TMF:202612'), fx.make_params(model='ES18', contracts=2))
        fx.engine.validate_strategy(ref_researched)
        run_research(fx.engine, ref_researched, ())

        # (i) Roll past 2026-12-16: replace catalog with {TMF:202701, TMF:202702} and a brand-new login effective_at/margin.
        login2 = datetime(2026, 12, 17, 0, 15, tzinfo=UTC)
        tmf_202701_b = replace(tmf_202701_a, effective_at=login2, margin=D('36000'))
        tmf_202702 = replace(
            tmf_202701_b,
            instrument_id='TMF:202702',
            delivery_month='202702',
            expiry=date(2027, 2, 17),
        )
        rolled_catalog = Catalog((tmf_202701_b, tmf_202702, fx.stock_spec))
        fx.engine.catalog = rolled_catalog
        fx.case.adapter.bindings['TMF:202701'] = replace(fx.case.adapter.bindings['TMF:202701'], spec=tmf_202701_b)
        fx.case.adapter.bindings['TMF:202702'] = replace(fx.case.adapter.bindings['TMF:202701'], spec=tmf_202702, sdk_code='TMFB7')
        fx.front_spec = tmf_202701_b
        fx.next_spec = tmf_202702
        fx.engine.quotes.pop('TMF:202612', None)

        fx.set_time(datetime(2026, 12, 17, 10, 0, tzinfo=TAIPEI), price=D('25100'))
        with fx.engine.lock:
            baselines = tuple(AccountDailyBaseline(ref, date(2026, 12, 17), D('0'), 'TEST_DAY') for ref in fx.engine.gateways)
            books = tuple(replace(book, halted=False, reasons=()) for book in fx.engine.state.manual_books)
            fx.engine._persist(
                'seed_dec17',
                replace(fx.engine.state, trading_day=date(2026, 12, 17), stopped=False, issues=(), manual_books=books, account_daily_baselines=baselines),
            )
            for ref in fx.engine.gateways:
                record_preflight(fx.engine, ref, PreflightFacts(True, True, True, None, True, True, True))

        # Evidence remains valid across contract roll and new effective_at; disable -> re-deploy and clone succeed.
        fx.engine._assert_strategy_evidence(fx.engine.strategy(ref_active))
        fx.engine.disable_strategy(ref_active)
        fx.engine.deploy(ref_active)
        self.assertEqual(fx.engine.strategy(ref_active).state, 'ACTIVE')
        self.assertEqual(strategy_instruments(fx.engine), ('TMF:202701',))
        snap = build_snapshot(fx.engine)
        active_view = next(s for s in snap.strategies if f'{s.strategy_id}:{s.version}' == ref_active)
        self.assertEqual(active_view.resolved_instrument_id, 'TMF:202701')
        cloned_ref = fx.engine.clone_strategy(ref_active)
        self.assertEqual(fx.engine.strategy(cloned_ref).form.instrument_id, 'TMF:202701')

        # Resume automatic during DAY session, then advance to close (13:55) and verify route_daily / _open / observe_models.
        automatic.resume_automatic(fx.engine)
        fx.set_time(datetime(2026, 12, 17, 13, 55, tzinfo=TAIPEI), price=D('25100'))
        enter_res = ModelResult('ES10', date(2026, 12, 17), (), None, NextAction('ENTER', 1, 'leg1', D('300'), D('3200')), D('2000000'))
        fx.engine.research_model_source = _ScriptedModelSource(enter_res, settlement_days=frozenset((date(2027, 1, 20),)))
        self.assertFalse(daily_markets_open(fx.engine))
        runtime_stub = SimpleNamespace(owner_stamp=lambda: fx.engine.automatic_owner_stamp(), bundle=fx.bundle, _health_reason=lambda _e: '')
        route_daily(runtime_stub, fx.engine, ())
        self.assertFalse(fx.engine.state.automatic.auto_paused, fx.engine.state.automatic.reasons)
        intents = [row for row in fx.engine.state.automatic.daily.intents if row.action == 'ENTRY' and row.phase == 'READY']
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].instrument_id, 'TMF:202701')
        self.assertEqual(intents[0].target_trade_date, date(2026, 12, 18))

        # Next morning _open returns True without error on expired form.instrument_id.
        fx.set_time(datetime(2026, 12, 18, 8, 50, tzinfo=TAIPEI), price=D('25120'))
        self.assertTrue(daily_markets_open(fx.engine))

        # (ii) Simulated restart: rebuild a fresh TradingEngine against the same journal with a new login effective_at.
        login3 = datetime(2026, 12, 18, 0, 55, tzinfo=UTC)
        restarted_catalog = Catalog(
            (
                replace(tmf_202701_b, effective_at=login3, margin=D('37000')),
                replace(tmf_202702, effective_at=login3, margin=D('37000')),
                replace(fx.stock_spec, effective_at=login3),
            )
        )
        restarted = TradingEngine(
            fx.engine.journal,
            fx.clock,
            fx.engine.calendar,
            restarted_catalog,
            fx.engine.gateways,
            configuration=fx.engine.configuration,
            fees=fx.engine.fees,
            source_profile=fx.engine.profile,
        )
        self.assertEqual(restarted.strategy(ref_active).state, 'ACTIVE')
        self.assertEqual(restarted.strategy(ref_researched).state, 'RESEARCHED')
        restarted._assert_strategy_evidence(restarted.strategy(ref_active))
        restarted._assert_strategy_evidence(restarted.strategy(ref_researched))
        # Disable active ES10, then deploy researched ES18 on the restarted engine -> evidence remains valid.
        restarted.disable_strategy(ref_active)
        restarted.deploy(ref_researched)
        self.assertEqual(restarted.strategy(ref_researched).state, 'ACTIVE')

    def test_a2_observe_research_model_limits_and_submit_fail_closed_on_valuation_errors(self):
        from quantlab.trading.application.preflight import PreflightFacts, record_preflight
        from quantlab.trading.domain.risk import AccountDailyBaseline

        fx = _ModelFixture(self.addCleanup)
        day = fx.engine.state.trading_day
        fx.set_time(datetime(day.year, day.month, day.day, 10, 0, tzinfo=TAIPEI), price=D('25000'))

        stub = ModelResult('ES10', day, (), None, NextAction('NONE'), D('2000000'))
        fx.engine.research_model_source = _ScriptedModelSource(stub)
        ref = fx.engine.create_strategy(fx.make_form(allocation=D('2000000')), fx.make_params(model='ES10', contracts=2))
        fx.engine.validate_strategy(ref)
        run_research(fx.engine, ref, ())
        fx.engine.deploy(ref)
        rec = fx.engine.strategy(ref)

        # Open an ES10 lot (with its matching filled entry order) on front contract.
        from quantlab.trading.application.state import LocalOrder
        from quantlab.trading.domain.models import Reservation

        now_seed = fx.clock.now()
        entry_plan = OrderPlan(
            'es-open-lot',
            'future-alias',
            SIM,
            fx.front_spec.instrument_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            fx.front_spec.unit,
            D('25000'),
            D('24500'),
            False,
            now_seed,
            now_seed + timedelta(seconds=30),
            fx.engine.state.version,
        )
        entry_order = LocalOrder(
            'es-open-lot',
            'key-es-open-lot',
            'h-es-open-lot',
            entry_plan,
            rec.policy,
            Reservation('es-open-lot', 'future-alias', fx.front_spec.instrument_id, 'TMF', D('0'), D('5000'), 1, OrderStatus.FILLED),
            OrderStatus.FILLED,
            filled=1,
            average_price=D('25000'),
            costs=D('30'),
            fill_count_day=day,
            daily_fill_count=1,
        )
        lot = PositionLot(
            'es-open-lot',
            'future-alias',
            fx.front_spec.instrument_id,
            rec.strategy_id,
            rec.version,
            rec.policy,
            1,
            D('25000'),
            day,
            1,
            direction=Side.BUY,
        )
        with fx.engine.lock:
            fx.engine._persist(
                'seed_es_open_lot',
                replace(fx.engine.state, orders=(*fx.engine.state.orders, entry_order), positions=(lot,), stopped=False, issues=()),
            )

        # Make the front-contract quote stale during open market hours.
        stale_at = fx.clock.now() - timedelta(seconds=60)
        fx.engine.quotes[fx.front_spec.instrument_id] = replace(fx.engine.quotes[fx.front_spec.instrument_id], source_at=stale_at, received_at=stale_at)

        # 1. Open market stale quote -> observe_research_model_limits MUST stop engine and record stale_quote.
        observe_research_model_limits(fx.engine)
        self.assertTrue(fx.engine.state.stopped)
        self.assertIn('stale_quote', fx.engine.state.issues)

        # 2. Closed market during scheduled_waiting -> stale_quote is deferred cleanly (no stop/issue).
        fx.set_time(datetime(day.year, day.month, day.day, 10, 5, tzinfo=TAIPEI), price=D('25000'), adopt=False)
        fx.engine.manual_observations = {ref: replace(obs, as_of=fx.clock.now()) for ref, obs in fx.engine.manual_observations.items()}
        with fx.engine.lock:
            fx.engine._persist('clear_for_resume', replace(fx.engine.state, stopped=False, issues=(), reconciled=True))
        automatic.resume_automatic(fx.engine)
        fx.clock.value = datetime(day.year, day.month, day.day, 14, 0, tzinfo=TAIPEI).astimezone(UTC)
        with fx.engine.lock:
            daily_wait = replace(fx.engine.state.automatic.daily, waiting_session=True)
            fx.engine._persist(
                'enter_scheduled_wait',
                replace(fx.engine.state, stopped=False, issues=(), automatic=replace(fx.engine.state.automatic, daily=daily_wait)),
            )
        observe_research_model_limits(fx.engine)
        self.assertFalse(fx.engine.state.stopped)
        self.assertNotIn('stale_quote', fx.engine.state.issues)

        # 3. Non-stale_quote valuation DomainError is NEVER deferred, even in closed-market scheduled_waiting.
        with patch('quantlab.trading.application.research_model_execution.research_model_daily_pnl', side_effect=DomainError('risk_rejected')):
            observe_research_model_limits(fx.engine)
        self.assertTrue(fx.engine.state.stopped)
        self.assertIn('risk_rejected', fx.engine.state.issues)

        # 4. submit() for a research-model entry MUST reject when ES valuation fails (even if entry contract quote is fresh).
        next_day = fx.engine.calendar.advance(day, 1)
        fx.set_time(datetime(next_day.year, next_day.month, next_day.day, 9, 0, tzinfo=TAIPEI), price=D('25100'), adopt=False)
        fx.engine.manual_observations = {ref: replace(obs, as_of=fx.clock.now()) for ref, obs in fx.engine.manual_observations.items()}
        with fx.engine.lock:
            baselines = tuple(AccountDailyBaseline(ref, next_day, D('0'), 'TEST_NEXT') for ref in fx.engine.gateways)
            books = tuple(replace(book, halted=False, reasons=()) for book in fx.engine.state.manual_books)
            fx.engine._persist(
                'clear_issues_for_submit',
                replace(
                    fx.engine.state,
                    trading_day=next_day,
                    stopped=False,
                    issues=(),
                    reconciled=True,
                    manual_books=books,
                    account_daily_baselines=baselines,
                ),
            )
            for ref_name in fx.engine.gateways:
                record_preflight(fx.engine, ref_name, PreflightFacts(True, True, True, None, True, True, True))
        automatic.resume_automatic(fx.engine)
        # Now make the open lot's front_spec quote stale while next_spec quote stays fresh.
        stale_now = fx.clock.now() - timedelta(seconds=60)
        fx.engine.quotes[fx.front_spec.instrument_id] = replace(fx.engine.quotes[fx.front_spec.instrument_id], source_at=stale_now, received_at=stale_now)
        # Inject a CLAIMED ENTRY intent on next_spec so submit reaches risk checks.
        target_cal = calendar_for_instrument(fx.engine.calendar, fx.next_spec)
        origin_session = target_cal.day_session(day)
        target_session = target_cal.day_session(next_day)
        cursor = EvaluationCursor(rec.strategy_id, rec.version, fx.next_spec.instrument_id, '1d', origin_session.closes_at)
        intent = DailyIntent(
            cursor,
            'future-alias',
            'ENTRY',
            fx.next_spec.instrument_id,
            '',
            rec.evidence_hash,
            target_cal.calendar_id,
            target_cal.version,
            next_day,
            target_session.opens_at,
            target_session.closes_at,
            origin_session.closes_at,
            phase='CLAIMED',
            side='BUY',
            stop_points=D('300'),
            model_reason='leg1',
        )
        with fx.engine.lock:
            daily_with_intent = replace(fx.engine.state.automatic.daily, intents=(intent,), waiting_session=False)
            fx.engine._persist('seed_claimed_entry', replace(fx.engine.state, automatic=replace(fx.engine.state.automatic, daily=daily_with_intent)))
        now = fx.clock.now()
        plan = OrderPlan(
            'es-stale-submit',
            'future-alias',
            SIM,
            fx.next_spec.instrument_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            fx.next_spec.unit,
            D('25100'),
            D('24800'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        # 4a. With stale open-lot quote, submit() rejects before any order can be placed.
        with patch('quantlab.trading.domain.strategy.resolve_tmf_near', return_value=fx.next_spec):
            with self.assertRaises(DomainError) as caught:
                fx.engine.submit(plan, rec.policy, intent.key)
        self.assertIn(caught.exception.code, ('stale_quote', 'preflight_market'))
        self.assertEqual(len([o for o in fx.engine.state.orders if o.plan.plan_id == 'es-stale-submit']), 0)

        # 4b. Even when quotes pass preflight, a valuation failure in research_model_daily_pnl inside submit() MUST reject with stale_quote.
        fx.set_time(datetime(next_day.year, next_day.month, next_day.day, 9, 1, tzinfo=TAIPEI), price=D('25100'), adopt=False)
        fx.engine.manual_observations = {ref: replace(obs, as_of=fx.clock.now()) for ref, obs in fx.engine.manual_observations.items()}
        now2 = fx.clock.now()
        plan2 = replace(plan, decision_at=now2, deadline=now2 + timedelta(seconds=30), state_version=fx.engine.state.version)
        with (
            patch('quantlab.trading.domain.strategy.resolve_tmf_near', return_value=fx.next_spec),
            patch('quantlab.trading.application.research_model_execution.research_model_daily_pnl', side_effect=DomainError('stale_quote')),
            patch('quantlab.trading.application.automatic_capacity.research_model_daily_pnl', side_effect=DomainError('stale_quote')),
        ):
            with self.assertRaises(DomainError) as caught:
                fx.engine.submit(plan2, rec.policy, intent.key)
        self.assertEqual(caught.exception.code, 'stale_quote')
        self.assertEqual(len([o for o in fx.engine.state.orders if o.plan.plan_id == 'es-stale-submit']), 0)

    def test_a3_tmf_near_mutual_exclusion_scoped_to_research_models_only(self):
        fx = _ModelFixture(self.addCleanup)
        day = fx.engine.state.trading_day
        fx.set_time(datetime(day.year, day.month, day.day, 10, 0, tzinfo=TAIPEI), price=D('25000'))

        # Reuse existing verified training bars from the fixture engine.
        bars = fx.engine.history[fx.front_spec.instrument_id]
        reg_params = StrategyParameters('5m', D('0.02'), D('20000'), contracts=1, instrument_rule='TMF_NEAR')
        reg_form_1 = StrategyForm(
            'Regular Near 1',
            Market.INDEX_FUTURE,
            HoldingKind.CUSTOM,
            0,
            5,
            Side.BUY,
            fx.front_spec.instrument_id,
            'future-alias',
            SIM,
            D('20000'),
            D('0.02'),
            'BUY_AND_HOLD',
        )
        reg_form_2 = replace(reg_form_1, name='Regular Near 2', instrument_id=fx.next_spec.instrument_id)

        # 1. Two non-research-model TMF_NEAR strategies with different form.instrument_id: BOTH deploy ACTIVE (main behavior preserved).
        r1 = fx.engine.create_strategy(reg_form_1, reg_params)
        fx.engine.validate_strategy(r1)
        run_research(fx.engine, r1, bars)
        fx.engine.deploy(r1)

        r2 = fx.engine.create_strategy(reg_form_2, reg_params)
        fx.engine.validate_strategy(r2)
        run_research(fx.engine, r2, bars)
        fx.engine.deploy(r2)
        self.assertEqual(fx.engine.strategy(r1).state, 'ACTIVE')
        self.assertEqual(fx.engine.strategy(r2).state, 'ACTIVE')

        # 2. Deploying a research model TMF_NEAR while a regular TMF_NEAR is ACTIVE on a different contract month -> rejected (state_conflict).
        stub = ModelResult('ES10', day, (), None, NextAction('NONE'), D('2000000'))
        fx.engine.research_model_source = _ScriptedModelSource(stub)
        m1 = fx.engine.create_strategy(fx.make_form(name='ES10 Conflict', instrument_id=fx.front_spec.instrument_id), fx.make_params(model='ES10'))
        fx.engine.validate_strategy(m1)
        run_research(fx.engine, m1, ())
        fx.engine.disable_strategy(r1)  # r2 remains ACTIVE on next_spec (different form.instrument_id from m1's front_spec).
        with self.assertRaises(DomainError) as caught:
            fx.engine.deploy(m1)
        self.assertEqual(caught.exception.code, 'state_conflict')

        # 3. Reverse direction: research model ACTIVE on front_spec -> deploying regular TMF_NEAR on next_spec -> rejected (state_conflict).
        fx.engine.disable_strategy(r2)
        run_research(fx.engine, m1, ())
        fx.engine.deploy(m1)
        self.assertEqual(fx.engine.strategy(m1).state, 'ACTIVE')
        with self.assertRaises(DomainError) as caught:
            fx.engine.deploy(r2)
        self.assertEqual(caught.exception.code, 'state_conflict')

    def test_b1_manual_adopt_cross_day_baseline_and_seal_account_exclude_es(self):
        from quantlab.trading.application.preflight import PreflightFacts, record_preflight

        fx = _ModelFixture(self.addCleanup)
        day = fx.engine.state.trading_day
        cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
        sess = cal.day_session(day)
        next_sess = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > day)
        day3_sess = next(s for s in cal.sessions if s.kind == 'DAY' and s.trade_date > next_sess.trade_date)

        # Deploy ES10 (2M TWD, 2 contracts) and resume automatic.
        fx.set_time(sess.opens_at + timedelta(minutes=10), price=D('25000'))
        enter_res = ModelResult('ES10', day, (), None, NextAction('ENTER', 1, 'leg1', D('2500'), D('25100')), D('2000000'))
        fx.engine.research_model_source = _ScriptedModelSource(enter_res)
        rec = fx.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        automatic.resume_automatic(fx.engine)

        # Generate ENTRY intent AND seal day1 close via observe_daily_closes so day2 has real automatic_daily_evidence.
        fx.set_time(sess.closes_at + timedelta(minutes=11), price=D('25000'), adopt=True)
        observe_models(fx.engine)
        observe_daily_closes(fx.engine, ())
        fx.set_time(next_sess.opens_at + timedelta(minutes=2), price=D('25000'), adopt=True)
        prepare_daily_baseline(fx.engine)
        with fx.engine.lock:
            books = tuple(replace(book, halted=False, reasons=()) for book in fx.engine.state.manual_books)
            fx.engine._persist(
                'b1_advance_day2',
                replace(
                    fx.engine.state,
                    stopped=False,
                    issues=(),
                    manual_books=books,
                    automatic=replace(fx.engine.state.automatic, daily=replace(fx.engine.state.automatic.daily, waiting_session=False)),
                ),
            )
            for ref in fx.engine.gateways:
                record_preflight(fx.engine, ref, PreflightFacts(True, True, True, None, True, True, True))
        dispatch_daily(fx.engine)
        entry_order = fx.engine.state.orders[-1]
        fx.case.native.fill(fx.case.native.trades[-1], entry_order.plan.quantity, entry_order.plan.limit_price)
        fx.set_time(next_sess.opens_at + timedelta(minutes=3), price=entry_order.plan.limit_price, adopt=True)
        es_lots = [lot for lot in fx.engine.state.positions if lot.quantity and lot.strategy_id == rec.strategy_id]
        self.assertEqual(len(es_lots), 1)
        self.assertEqual(es_lots[0].quantity, 2)

        # (i) Drop TMF by 2,000 points (entry ~25,001, stop ~22,001, now 23,000 -> ~-40,000 ES unrealized loss, well above 10,000 platform cap).
        # Run REAL ManualTradingService.adopt observation path!
        fx.set_time(next_sess.opens_at + timedelta(minutes=15), price=D('23000'), adopt=True)
        futures_book = next(book for book in fx.engine.state.manual_books if book.account_ref == 'future-alias')
        self.assertEqual(manual_daily_pnl(fx.engine, futures_book), D('0'))
        self.assertEqual(fx.engine.state.daily_locks, ())
        self.assertEqual(fx.engine.state.account_daily_locks, ())
        self.assertFalse(fx.engine.state.stopped)
        self.assertNotIn('risk_rejected', fx.engine.state.issues)

        # AccountRiskView daily_pnl excludes ES (= 0), while Trading Page positions & default account_net_mark STILL show the ES lot & -40k mark!
        snap_day2 = build_snapshot(fx.engine)
        fut_risk_day2 = next(r for r in snap_day2.account_risks if r.account_ref == 'future-alias')
        self.assertEqual(fut_risk_day2.daily_pnl, D('0'))
        self.assertEqual(len(snap_day2.positions), 1)
        self.assertEqual(snap_day2.positions[0].quantity, 2)
        self.assertLess(account_net_mark(fx.engine, 'future-alias'), D('-39000'))

        # Non-ES entry path is unaffected by the ES loss (platform daily_locks stays clear and non-ES account entry is NOT rejected).
        from quantlab.trading.application.account_risk import account_entry_rejection

        observe_account_limits(fx.engine)
        self.assertEqual(fx.engine.state.daily_locks, ())
        self.assertFalse(fx.engine.state.stopped)
        non_es_now = fx.clock.now()
        non_es_plan = OrderPlan(
            'non-es-check',
            'future-alias',
            SIM,
            fx.next_spec.instrument_id,
            'regular-strategy',
            1,
            Side.BUY,
            1,
            fx.next_spec.unit,
            D('23000'),
            D('22500'),
            False,
            non_es_now,
            non_es_now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        self.assertEqual(account_entry_rejection(fx.engine, non_es_plan, allocated_cash=D('100000')), '')

        # (ii) & (iii) Seal day2 close via observe_daily_closes (directly exercising _seal_account with overnight ES position at -40,000).
        fx.set_time(next_sess.closes_at + timedelta(seconds=5), price=D('23000'), adopt=True)
        closing_quote = replace(
            fx.engine.quotes[fx.front_spec.instrument_id],
            source_at=next_sess.closes_at,
            received_at=next_sess.closes_at,
        )
        fx.engine.quotes[fx.front_spec.instrument_id] = closing_quote
        closing_bar = LiveBar(
            fx.front_spec.instrument_id,
            next_sess.opens_at,
            next_sess.closes_at,
            next_sess.trade_date,
            'DAY',
            D('25000'),
            D('25010'),
            D('23000'),
            D('23000'),
            1000,
            True,
        )
        observe_daily_closes(fx.engine, (closing_bar,))
        sealed = [row for row in fx.engine.state.daily_account_closes if row.account_ref == 'future-alias' and row.trade_date == next_sess.trade_date]
        self.assertEqual(len(sealed), 1)
        # Direct assertion against _seal_account ES exclusion: sealed close net_pnl MUST be 0 (not ~-40,061).
        self.assertEqual(sealed[0].net_pnl, D('0'))

        # Cross-day: advance to day3, apply sealed close baseline via prepare_daily_baseline, move TMF to 22,500 (-50,000 total ES unrealized).
        fx.set_time(day3_sess.opens_at + timedelta(minutes=2), price=D('22500'), adopt=True)
        prepare_daily_baseline(fx.engine)
        day3_baseline = next(b for b in fx.engine.state.account_daily_baselines if b.account_ref == 'future-alias' and b.trade_date == day3_sess.trade_date)
        self.assertEqual(day3_baseline.previous_close_pnl, D('0'))
        # Re-run real ManualTradingService.adopt on day3: manual_daily_pnl and AccountRiskView.daily_pnl stay 0 (only non-ES), daily_locks clear!
        fx.set_time(day3_sess.opens_at + timedelta(minutes=5), price=D('22500'), adopt=True)
        futures_book_day3 = next(book for book in fx.engine.state.manual_books if book.account_ref == 'future-alias')
        self.assertEqual(manual_daily_pnl(fx.engine, futures_book_day3), D('0'))
        self.assertEqual(fx.engine.state.daily_locks, ())
        snap_day3 = build_snapshot(fx.engine)
        fut_risk_day3 = next(r for r in snap_day3.account_risks if r.account_ref == 'future-alias')
        self.assertEqual(fut_risk_day3.daily_pnl, D('0'))
        # Trading Page total positions & default account_net_mark STILL include the overnight ES lot!
        self.assertEqual(len(snap_day3.positions), 1)
        self.assertEqual(snap_day3.positions[0].quantity, 2)
        self.assertLess(account_net_mark(fx.engine, 'future-alias'), D('-49000'))

    def test_b2_incomplete_session_waits_for_full_backfill_normal_settlement_and_data_missing(self):
        # (a) Normal day: 13:46 partial (200/300) -> no intent / no claim / no pause; 13:56 complete (300/300) -> matches full-data run_model!
        fx = _ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        cal = calendar_for_instrument(fx.engine.calendar, fx.front_spec)
        sess = cal.day_session(today)
        _days, full_bars = _synthetic_entry_bars(today, total_days=135)
        prior_bars = [b for b in full_bars if b.trade_date < today]
        today_full = [b for b in full_bars if b.trade_date == today]
        self.assertEqual(len(today_full), NORMAL_MINUTES)
        today_partial = today_full[:200]  # 200/300 = 66.7% >= 60%, kept by build_sessions but missing minutes 200..299!

        store = _FakeKlineStore(prior_bars + today_partial)
        fx.engine.research_model_source = ResearchStrategyBoard(store, lambda: frozenset(), fx.clock.now)
        fx.set_time(sess.opens_at + timedelta(minutes=10), price=D('25000'))
        fx.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        automatic.resume_automatic(fx.engine)

        # Expected full-data model result from direct run_model call.
        full_model = run_model(build_sessions(full_bars, frozenset()), 'ES10', capital=D('2000000'), risk_fraction=D('0.03'))
        self.assertEqual(full_model.action.kind, 'ENTER')

        # 13:46 Taipei with partial 200/300 bars -> MUST NOT create intent, claim cursor, or pause!
        fx.set_time(datetime(today.year, today.month, today.day, 13, 46, tzinfo=TAIPEI), price=D('25000'))
        observe_models(fx.engine)
        self.assertEqual(fx.engine.state.automatic.daily.intents, ())
        self.assertEqual(fx.engine.state.automatic.evaluations, ())
        self.assertFalse(fx.engine.state.automatic.auto_paused)

        # Even if full 300/300 bars arrive at 13:54 (before 13:55 = 13:45 + 10 min) -> still waits without claiming!
        store._bars = prior_bars + today_full
        fx.set_time(datetime(today.year, today.month, today.day, 13, 54, tzinfo=TAIPEI), price=D('25000'))
        observe_models(fx.engine)
        self.assertEqual(fx.engine.state.automatic.daily.intents, ())
        self.assertEqual(fx.engine.state.automatic.evaluations, ())
        self.assertFalse(fx.engine.state.automatic.auto_paused)

        # 13:56 Taipei with complete 300/300 bars (index 299 present) -> decides with exact full-data stop_points!
        fx.set_time(datetime(today.year, today.month, today.day, 13, 56, tzinfo=TAIPEI), price=D('25000'))
        observe_models(fx.engine)
        intents = [row for row in fx.engine.state.automatic.daily.intents if row.action == 'ENTRY' and row.phase == 'READY']
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].stop_points, full_model.action.stop_points)
        self.assertEqual(intents[0].side, 'BUY' if full_model.action.side > 0 else 'SELL')
        self.assertTrue(any(ev.phase == 'COMPLETED' for ev in fx.engine.state.automatic.evaluations))

        # (b) Settlement day version (close 13:30, expected 285 minutes, index 284, ready at 13:40):
        fx_s = _ModelFixture(self.addCleanup)
        settle_day = fx_s.engine.state.trading_day
        settle_front = replace(fx_s.front_spec, expiry=settle_day, delivery_month=f'{settle_day.year:04d}{settle_day.month:02d}')
        fx_s.engine.catalog = Catalog((settle_front, fx_s.next_spec, fx_s.stock_spec))
        fx_s.front_spec = settle_front
        fx_s.case.adapter.bindings[settle_front.instrument_id] = replace(fx_s.case.adapter.bindings[settle_front.instrument_id], spec=settle_front)

        _days_s, full_bars_s = _synthetic_entry_bars(settle_day, total_days=135)
        prior_s = [b for b in full_bars_s if b.trade_date < settle_day]
        prev_close_s = int(prior_s[-1].close)
        settle_full = _make_day_bars(
            settle_day,
            prev_close_s + 140,
            prev_close_s + 150,
            prev_close_s - 20,
            prev_close_s - 10,
            volume=30,
            count=SETTLEMENT_MINUTES,
        )
        settle_days = frozenset((settle_day,))
        full_settle_model = run_model(build_sessions(prior_s + settle_full, settle_days), 'ES10', capital=D('2000000'), risk_fraction=D('0.03'))
        self.assertEqual(full_settle_model.action.kind, 'ENTER')

        store_s = _FakeKlineStore(prior_s + settle_full[:200])
        fx_s.engine.research_model_source = ResearchStrategyBoard(store_s, lambda: settle_days, fx_s.clock.now)
        fx_s.set_time(datetime(settle_day.year, settle_day.month, settle_day.day, 9, 0, tzinfo=TAIPEI), price=D('25000'))
        rec_s = fx_s.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        with fx_s.engine.lock:
            from quantlab.trading.application.automatic_state import resume as resume_auto_state
            from quantlab.trading.application.daily_execution import authorize_run

            auto_resumed = authorize_run(
                fx_s.engine,
                resume_auto_state(fx_s.engine.state.automatic, fx_s.clock.now(), user_confirmed=True, reconciled=True, preflight_passed=True),
            )
            fx_s.engine._persist('b2_settle_resume', replace(fx_s.engine.state, stopped=False, automatic=auto_resumed))

        # 13:31 (partial) & 13:39 (complete but < 13:40) -> no intent, no claim, no pause.
        fx_s.set_time(datetime(settle_day.year, settle_day.month, settle_day.day, 13, 31, tzinfo=TAIPEI), price=D('25000'), adopt=False)
        observe_models(fx_s.engine)
        self.assertEqual(fx_s.engine.state.automatic.daily.intents, ())
        self.assertEqual(fx_s.engine.state.automatic.evaluations, ())

        store_s._bars = prior_s + settle_full[:-1]  # Missing ONLY final minute index 284!
        fx_s.set_time(datetime(settle_day.year, settle_day.month, settle_day.day, 13, 41, tzinfo=TAIPEI), price=D('25000'), adopt=False)
        observe_models(fx_s.engine)
        self.assertEqual(fx_s.engine.state.automatic.daily.intents, ())
        self.assertEqual(fx_s.engine.state.automatic.evaluations, ())
        self.assertEqual(fx_s.engine.strategy(f'{rec_s.strategy_id}:{rec_s.version}').recent_signal, 'research_model_data_missing')

        # Now minute 284 arrives at 13:42 -> decides immediately on next-month contract with exact full-data stop_points!
        store_s._bars = prior_s + settle_full
        fx_s.set_time(datetime(settle_day.year, settle_day.month, settle_day.day, 13, 42, tzinfo=TAIPEI), price=D('25000'), adopt=False)
        observe_models(fx_s.engine)
        settle_intents = [row for row in fx_s.engine.state.automatic.daily.intents if row.action == 'ENTRY' and row.phase == 'READY']
        self.assertEqual(len(settle_intents), 1)
        self.assertEqual(settle_intents[0].instrument_id, fx_s.next_spec.instrument_id)
        self.assertEqual(settle_intents[0].stop_points, full_settle_model.action.stop_points)

        # (c) Normal day with final minute (index 299) missing all the way until next morning before open -> research_model_data_missing!
        fx_m = _ModelFixture(self.addCleanup)
        m_day = fx_m.engine.state.trading_day
        m_cal = calendar_for_instrument(fx_m.engine.calendar, fx_m.front_spec)
        m_sess = m_cal.day_session(m_day)
        m_next = next(s for s in m_cal.sessions if s.kind == 'DAY' and s.trade_date > m_day)
        _days_m, full_bars_m = _synthetic_entry_bars(m_day, total_days=135)
        prior_m = [b for b in full_bars_m if b.trade_date < m_day]
        today_missing_last = [b for b in full_bars_m if b.trade_date == m_day][:-1]  # 299/300, missing index 299!
        store_m = _FakeKlineStore(prior_m + today_missing_last)
        fx_m.engine.research_model_source = ResearchStrategyBoard(store_m, lambda: frozenset(), fx_m.clock.now)
        fx_m.set_time(m_sess.opens_at + timedelta(minutes=10), price=D('25000'))
        rec_m = fx_m.deploy_model(model='ES10', allocation=D('2000000'), contracts=2)
        automatic.resume_automatic(fx_m.engine)

        # At 13:56 and again next morning at 08:40 (before 08:45 open) -> no intent, no claim, no pause, data_missing!
        for moment in (
            datetime(m_day.year, m_day.month, m_day.day, 13, 56, tzinfo=TAIPEI),
            m_next.opens_at - timedelta(minutes=5),
        ):
            fx_m.set_time(moment, price=D('25000'), adopt=False)
            observe_models(fx_m.engine)
            self.assertEqual(fx_m.engine.state.automatic.daily.intents, ())
            self.assertEqual(fx_m.engine.state.automatic.evaluations, ())
            self.assertFalse(fx_m.engine.state.automatic.auto_paused)
            ref_m = f'{rec_m.strategy_id}:{rec_m.version}'
            self.assertEqual(fx_m.engine.strategy(ref_m).recent_signal, 'research_model_data_missing')
            snap_m = build_snapshot(fx_m.engine)
            view_m = next(s for s in snap_m.strategies if f'{s.strategy_id}:{s.version}' == ref_m)
            self.assertEqual(view_m.model_notice_code, 'research_model_data_missing')
            self.assertEqual(view_m.entry_block_code, '')


if __name__ == '__main__':
    unittest.main()
