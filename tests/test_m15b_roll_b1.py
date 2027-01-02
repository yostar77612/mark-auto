"""M15-B part 1 integration tests: overnight rollover (B1) using the real rehearsal stack.

Reuses full_day_rehearsal.Rehearsal (real RuntimeBundle, ManualRuntime, AutomaticRuntime,
ManualResourceStore, TradingEngine, server worker loops) and real generated_resources /
load_classification (as in test_claude_roll_product). Offline fake SDK and synthetic HTML only.
"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from threading import RLock, local
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

import full_day_rehearsal as rehearsal
from desktop_app.features.trading.preparation_dialog import PreparationDialog, open_preparation
from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.application import automatic
from quantlab.trading.application.account_risk import seed_account_baseline
from quantlab.trading.application.contracts import SettingsForm, StrategyForm, UiAction, UiCommand, UiReceipt
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualScope
from quantlab.trading.application.preparation_contracts import PreparationConfirm, PreparationItem, PreparationView
from quantlab.trading.application.sinopac_contracts import SinopacAccountView
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.automatic_calendar import TAIPEI, calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderPlan, Side
from quantlab.trading.domain.strategy import CompletedBar, StrategyParameters
from quantlab.trading.runtime import rollover_runtime, server, sinopac_resources
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_classification import load_classification
from test_m11a_mxf_platform import sdk_future
from test_m12_preparation import failed
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit
from tests import test_trading_ui as ui_support
from tests.market_time_fixtures import wall_ns

D = Decimal
SIM = Environment.BROKER_SIMULATION
D0 = date(2027, 1, 20)  # Jan 2027 TMF/MXF settlement day (13:30); Feb present -> futures close 13:45
D1 = date(2027, 1, 21)  # Mar joins catalogue
D2 = date(2027, 1, 22)  # Normal follow-on day on exact path without witness

EXP = {
    '202701': date(2027, 1, 20),
    '202702': date(2027, 2, 17),
    '202703': date(2027, 3, 17),
    '202704': date(2027, 4, 21),
}
CODES = {
    ('TMF', '202701'): 'TMFA7',
    ('TMF', '202702'): 'TMFB7',
    ('TMF', '202703'): 'TMFC7',
    ('TMF', '202704'): 'TMFD7',
    ('MXF', '202701'): 'MXFA7',
    ('MXF', '202702'): 'MXFB7',
    ('MXF', '202703'): 'MXFC7',
    ('MXF', '202704'): 'MXFD7',
}


def stock_page(day: date, *, extra: bytes = b'', isin: bytes = b'TW0002330008', cfi: bytes = b'ESVUFR') -> bytes:
    row = b'<table><tr><td>2330 TSMC</td><td>' + isin + b'</td><td>' + cfi + b'</td></tr></table>'
    return b'Date Stock Updated:' + day.strftime('%Y/%m/%d').encode() + row + extra


class TrackedRLock:
    """Drop-in RLock reporting whether the current thread holds it."""

    def __init__(self):
        self._inner = RLock()
        self._local = local()

    def held_by_current_thread(self) -> bool:
        return getattr(self._local, 'depth', 0) > 0

    def acquire(self, blocking: bool = True, timeout: float = -1):
        ok = self._inner.acquire(blocking, timeout) if blocking else self._inner.acquire(False)
        if ok:
            self._local.depth = getattr(self._local, 'depth', 0) + 1
        return ok

    def release(self) -> None:
        self._local.depth = max(0, getattr(self._local, 'depth', 0) - 1)
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class MultiContractBroker(rehearsal.RehearsalBroker):
    """RehearsalBroker extended with multi-month TAIFEX TMF/MXF and optional TWSE 2330."""

    def __init__(self, clock: rehearsal.Clock, *, with_stock: bool = False, mxf: bool = True):
        super().__init__(rehearsal.rehearsal_spec(), clock)
        self.with_stock = with_stock
        self.mxf = mxf
        self.months = ('202701', '202702', '202703', '202704')
        self.stock_unit = 1000
        self.prices: dict[str, Decimal] = {'2330': D('100')}
        for code in CODES.values():
            self.prices[code] = D('29000')
        self.future_account = SimpleNamespace(account_type='F', broker_id='F002000', account_id='1234567', signed=True)
        self.stock_account = SimpleNamespace(account_type='S', broker_id='F002000', account_id='1234567', signed=True)
        self._accounts = [self.future_account] + ([self.stock_account] if with_stock else [])
        self._contracts = SimpleNamespace(get=self._get_contract, info=lambda item: item, list=self._list_contracts)
        self.external_positions: dict[str, dict[str, int]] = {}

    def subscribe(self, contract, *, quote_type, version):
        self._reachable()
        self._record('subscribe', contract.code, quote_type, version)
        key = (contract.code, quote_type.value)
        self.execution_topics.add(key)
        self.original_market.acquired[key] += 1

    def _future_rows(self):
        rows = []
        for root, mult in (('TMF', 10), ('MXF', 50)):
            if root == 'MXF' and not self.mxf:
                continue
            for month in self.months:
                rows.append(sdk_future(CODES[(root, month)], root, month, EXP[month], mult, lower=27000, upper=33000))
        return tuple(rows)

    def _stock_row(self):
        return SimpleNamespace(
            code='2330',
            security_type='STK',
            exchange='TSE',
            region='TW',
            currency='TWD',
            trading_suspended=False,
            unit=self.stock_unit,
            limit_down=90,
            limit_up=110,
        )

    def _list_contracts(self, kind: str):
        return list(self._future_rows()) if kind == 'FUT' else [self._stock_row()]

    def _get_contract(self, code: str):
        if code == '2330':
            return self._stock_row()
        for row in self._future_rows():
            if row.code == code:
                return row
        return None

    def snapshots(self, contracts, timeout=30000, cb=None):
        self._reachable()
        if self.quote_fault is not None:
            raise self.quote_fault
        if self.quotes_down:
            return []
        traded = self.last_trade or self.clock.now()
        stamp = wall_ns(traded)
        rows = []
        for item in contracts:
            px = float(self.prices.get(item.code, D('100') if item.code == '2330' else D('29000')))
            tick = 0.5 if item.code == '2330' else 1.0
            rows.append(SimpleNamespace(code=item.code, ts=stamp, buy_price=px - tick, sell_price=px, close=px))
        return rows

    def fill(self, trade, cumulative, price, occurred_at=None):
        delta = cumulative - trade.status.deal_quantity
        stamp = occurred_at or self.clock.now()
        trade.status.deals.append(SimpleNamespace(seq=f'fill-{len(trade.status.deals) + 1}', quantity=delta, price=float(price), datetime=stamp))
        trade.status.deal_quantity = cumulative
        trade.status.status = 'Filled' if cumulative == trade.order.quantity else 'PartFilled'

    def login_count(self) -> int:
        return sum(1 for row in self._seen if row[0] == 'login')

    def broker_positions(self) -> dict[str, int]:
        net: dict[str, int] = {}
        for trade in self.trades:
            qty = trade.status.deal_quantity
            if not qty:
                continue
            code = trade.contract.code
            sign = 1 if trade.order.action == 'Buy' else -1
            net[code] = net.get(code, 0) + sign * qty
        for override in self.external_positions.values():
            net.update(override)
        return {code: qty for code, qty in net.items() if qty}

    def list_positions(self, account=None, unit=None, timeout=30000, cb=None):
        self._reachable()
        self._record('list_positions', account=account, unit=unit, timeout=timeout)
        kind = getattr(account, 'account_type', 'F')
        if kind in self.external_positions:
            rows = []
            for code, qty in self.external_positions[kind].items():
                if not qty or (kind == 'S') != (code == '2330'):
                    continue
                rows.append(
                    SimpleNamespace(
                        code=code,
                        direction='Buy' if qty > 0 else 'Sell',
                        quantity=abs(qty),
                        price=float(self.prices.get(code, D('29000'))),
                        cond='Cash' if code == '2330' else None,
                    )
                )
            return rows
        net: dict[str, tuple[int, float]] = {}
        for trade in self.trades:
            qty = trade.status.deal_quantity
            if not qty:
                continue
            code = trade.contract.code
            if (kind == 'S') != (code == '2330'):
                continue
            sign = 1 if trade.order.action == 'Buy' else -1
            prev_qty, _ = net.get(code, (0, float(trade.order.price)))
            net[code] = (prev_qty + sign * qty, float(trade.order.price))
        rows = []
        for code, (qty, price) in net.items():
            if not qty:
                continue
            rows.append(
                SimpleNamespace(
                    code=code,
                    direction='Buy' if qty > 0 else 'Sell',
                    quantity=abs(qty),
                    price=price,
                    cond='Cash' if code == '2330' else None,
                )
            )
        return rows


def _make_minute_bars(instrument_id: str, session, price: Decimal) -> tuple[LiveBar, ...]:
    bars = []
    cur = session.opens_at
    while cur < session.closes_at:
        nxt = cur + timedelta(minutes=1)
        bars.append(LiveBar(instrument_id, cur, nxt, session.trade_date, 'DAY', price, price, price, price, 10, final=True, incomplete=False))
        cur = nxt
    return tuple(bars)


def _research_bars(spec, price: Decimal = D('29000')) -> tuple[CompletedBar, ...]:
    rows = []
    base = spec.effective_at
    for i in range(18):
        opened = base + timedelta(minutes=5 * i)
        ended = opened + timedelta(minutes=4)
        px = price + D(i % 3)
        rows.append(CompletedBar(opened, ended, ended, px, px, 50, high=px, low=px))
    return tuple(rows)


class RolloverRehearsal(rehearsal.Rehearsal):
    """Real rehearsal stack configured for 2027-01-20/21/22 rollover scenarios with real generated_resources."""

    def __init__(
        self,
        case: unittest.TestCase,
        *,
        with_stock: bool = False,
        include_next: bool = True,
        mxf: bool = True,
        start_day: date = D0,
    ):
        super().__init__(case, root=rehearsal.temporary_root(case), now=rehearsal.taipei(start_day, 9, 0))
        self.with_stock = with_stock
        self.include_next = include_next
        self.page_bytes = stock_page(start_day)
        self.base_calendar_override = None
        self.resource_transform = None
        self.broker = MultiContractBroker(self.clock, with_stock=with_stock, mxf=mxf)
        self.fut_alias = ''
        self.stock_alias = ''
        self.lock_checks: list[tuple[str, bool, bool]] = []
        self._orig_prev = rollover_runtime.roll.rollover_additions
        self._orig_same = rollover_runtime.same_day_additions
        self._install_lock_audit()

    def _install_lock_audit(self) -> None:
        host = self

        def audited_prev(*args, **kwargs):
            bundle = host.bundle
            b_held = bundle is not None and isinstance(bundle.lock, TrackedRLock) and bundle.lock.held_by_current_thread()
            engine = bundle.engine if bundle is not None else None
            e_held = engine is not None and getattr(engine.lock._local, 'depth', 0) > 0
            host.lock_checks.append(('PREVIOUS_DAY', b_held, e_held))
            return host._orig_prev(*args, **kwargs)

        def audited_same(*args, **kwargs):
            bundle = host.bundle
            b_held = bundle is not None and isinstance(bundle.lock, TrackedRLock) and bundle.lock.held_by_current_thread()
            engine = bundle.engine if bundle is not None else None
            e_held = engine is not None and getattr(engine.lock._local, 'depth', 0) > 0
            host.lock_checks.append(('SAME_DAY', b_held, e_held))
            return host._orig_same(*args, **kwargs)

        p1 = patch.object(rollover_runtime.roll, 'rollover_additions', side_effect=audited_prev)
        p2 = (
            patch.object(rollover_runtime.same_day_additions, '__call__', side_effect=audited_same)
            if False
            else patch.object(rollover_runtime, 'same_day_additions', side_effect=audited_same)
        )
        p1.start()
        p2.start()
        self.case.addCleanup(p1.stop)
        self.case.addCleanup(p2.stop)

    def _make_resources(self, owner, account_ref: str):
        real_loader = lambda code, ex, now: load_classification(code, ex, now, opener=lambda *a, **k: BytesIO(self.page_bytes))
        cal_fn = (lambda: self.base_calendar_override) if self.base_calendar_override is not None else built_in_calendar
        with (
            patch.object(sinopac_resources, 'load_classification', real_loader),
            patch.object(sinopac_resources, 'built_in_calendar', cal_fn),
        ):
            res = sinopac_resources.generated_resources(
                owner,
                account_ref,
                include_next=self.include_next and account_ref == self.fut_alias,
            )
        if self.resource_transform is not None:
            res = self.resource_transform(account_ref, res)
        return res

    def start(self, *, wait_rollover: bool = True):
        self.files.forget()
        self.original_market = self.broker.original_market
        module = SimpleNamespace(
            __version__='1.7.9', Unit=Unit, Order=lambda **fields: SimpleNamespace(**fields), QuoteType=QuoteType, QuoteVersion=QuoteVersion
        )
        launch = RuntimeLaunch(self.root, SIM, account_ref='sinopac-pending', sinopac=True)
        self.bundle = bundle = build_runtime(launch, sinopac_clock=self.clock)
        bundle.lock = TrackedRLock()
        self.case.addCleanup(self.close)
        bundle.market_terminal.now = bundle.market_history.now = self.clock.now
        owner = bundle.sinopac_connection
        owner.shared = SharedSDKSession(ShioajiSDKFacade(self.broker, module, environment=SIM))
        owner.shared.login(api_key='offline-fixture', secret_key='offline-fixture')
        owner.accounts = discover_accounts(self.broker._accounts, SIM, alias_key=owner.preferences.alias_key)
        self.fut_alias = next(row.alias for row in owner.accounts if row.market is Market.INDEX_FUTURE)
        self.stock_alias = next((row.alias for row in owner.accounts if row.market is Market.STOCK), '')
        self.alias = self.fut_alias
        owner.selected = tuple(sorted(row.alias for row in owner.accounts))
        owner.preferences.save_accounts(owner.accounts, SIM)
        self.feed = owner.session = rehearsal.DisplayFeed()
        owner.maintenance.set_key_expiry(owner.configuration.key_ref, date(2028, 12, 31))
        owner.query_ready = True
        generation = 'roll-' + uuid4().hex[:12]
        owner.publish(environment=SIM, generation=generation, phase='CONNECTED')
        owner.publish(accounts=tuple(SinopacAccountView(row.alias, '***fixture', row.market, True, True) for row in owner.accounts))
        owner.resource_factory = self._make_resources
        bundle.market_terminal.connected()
        self.gates = {
            'query': rehearsal.Gate('broker query', server._poll_broker, bundle),
            'trade': rehearsal.Gate('coordinator', server._coordinate, bundle),
            'beat': rehearsal.Gate('heartbeat', server._heartbeat, bundle),
        }
        self.query()
        self._follow_the_fake_clock()
        self.emit_all_quotes()
        self.trade_and_fill()
        self.query()
        if wait_rollover:
            self.wait_rollover()

    def request(self, operation, command=None, *, account=None):
        value = rehearsal.Request(uuid4().hex, SIM, account or self.alias, datetime.now(rehearsal.UTC) + timedelta(seconds=20), operation, command)
        return rehearsal.loads(rehearsal.dumps(server._dispatch(self.bundle, rehearsal.loads(rehearsal.dumps(value)))))

    def resume_manual_all(self) -> None:
        self.query()
        for book in tuple(self.engine.state.manual_books):
            if not book.halted:
                continue
            ref = book.account_ref
            view = self.bundle.sinopac_connection.snapshot()
            scope = ManualScope('sinopac-simulation', 0, SIM, ref, view.generation, view.revision)
            cmd = UiCommand(
                UiAction.RESUME,
                self.state().version,
                environment=SIM,
                account_ref=ref,
                context_id=scope.context_id,
                context_epoch=scope.context_epoch,
                connection_generation=scope.connection_generation,
                connection_revision=scope.connection_revision,
                manual_book=ManualBookForm(scope, book.capital, True),
            )
            receipt = self.request(rehearsal.Operation.COMMAND, cmd, account=ref).receipt
            self.case.assertTrue(receipt.accepted, receipt)

    def restart(self, at: datetime, *, wait_rollover: bool = True, run_diagnostic: bool = False):
        self.close()
        self.clock.value = at
        self.start(wait_rollover=wait_rollover)
        if wait_rollover and run_diagnostic:
            self.complete_post_restart_login()
        elif wait_rollover:
            self.wait_rollover()

    def complete_post_restart_login(self) -> None:
        """Real owner flow after restart: prepare applies rolled-over close, release book halt, run diagnostic test."""
        self.clock.value += timedelta(seconds=3)
        self.emit_all_quotes()
        self.cycle()
        view = self.prepare()
        self.case.assertEqual((self.baseline_item(view).state, self.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        self.resume_manual_all()
        self.clock.value += timedelta(seconds=3)
        self.emit_all_quotes()
        self.diagnostic()
        self.clock.value += timedelta(seconds=3)
        self.emit_all_quotes()
        self.cycle()

    def emit_all_quotes(self) -> None:
        now = self.clock.now()
        market = self.original_market
        for code in sorted({c for c, _ in market.active}):
            stock = code == '2330'
            px = self.broker.prices.get(code, D('100') if stock else D('29000'))
            tick = D('0.5') if stock else D('1')
            if (code, 'bid_ask') in market.active:
                market.emit(code, 'bid_ask', now, stock=stock, bid=px - tick, ask=px, expected=False)
            if (code, 'tick') in market.active:
                market.emit(code, 'tick', now, stock=stock, price=px, expected=False)

    def wait_rollover(self, timeout: float = 10.0) -> None:
        self.case.assertTrue(self.bundle.manual_runtime.rollover.wait(timeout=timeout), 'rollover worker timed out')

    def setup_day0(self, *, deploy: bool = True) -> None:
        self.start()
        # Set 10k stock / 90k futures split within 100k platform budget so 1 open TMF + diagnostic fit.
        self.accepted(UiAction.SAVE_SETTINGS, settings=SettingsForm(D('10000'), D('90000'), D('0.02')))
        for ref in sorted(self.engine.gateways):
            cap = D('90000') if ref == self.fut_alias else D('10000')
            self.query()
            view = self.bundle.sinopac_connection.snapshot()
            scope = ManualScope('sinopac-simulation', 0, SIM, ref, view.generation, view.revision)
            cmd = UiCommand(
                UiAction.ENABLE_MANUAL_BOOK,
                self.state().version,
                environment=SIM,
                account_ref=ref,
                context_id=scope.context_id,
                context_epoch=scope.context_epoch,
                connection_generation=scope.connection_generation,
                connection_revision=scope.connection_revision,
                manual_book=ManualBookForm(scope, cap, True),
            )
            receipt = self.request(rehearsal.Operation.COMMAND, cmd, account=ref).receipt
            self.case.assertTrue(receipt.accepted, receipt)
        self.emit_all_quotes()
        self.diagnostic()
        if deploy:
            self.deploy_minute_strategy()

    def deploy_minute_strategy(self) -> None:
        specs = sorted(
            (s for s in self.engine.catalog.instruments if s.market is Market.INDEX_FUTURE and s.underlying == 'TMF'),
            key=lambda s: s.expiry,
        )
        target = specs[-1]
        bars = _research_bars(target)
        # Advance clock past training bars so run_research accepts all 18 bars.
        self.clock.value = bars[-1].available_at + timedelta(minutes=1)
        self.emit_all_quotes()
        self.cycle()
        form = StrategyForm(
            'm15b-fut-5m',
            Market.INDEX_FUTURE,
            HoldingKind.CUSTOM,
            0,
            10,
            Side.BUY,
            target.instrument_id,
            self.fut_alias,
            SIM,
            D('90000'),
            D('.02'),
            'BUY_AND_HOLD',
        )
        params = StrategyParameters('5m', D('.001'), D('90000'), instrument_rule='EXACT' if self.include_next else 'TMF_NEAR')
        self.engine.history = {target.instrument_id: bars}
        reference = self.engine.create_strategy(form, params)
        runner, self.engine.research_runner = self.engine.research_runner, None
        try:
            with self.engine.lock:
                self.engine.validate_strategy(reference)
                run_research(self.engine, reference, bars)
                self.engine.deploy(reference)
                for account in self.engine.gateways:
                    self.engine._persist(
                        'm15b_initial_zero_genesis',
                        replace(self.engine.state, account_daily_baselines=seed_account_baseline(self.engine, account)),
                    )
        finally:
            self.engine.research_runner = runner
        self.emit_all_quotes()
        self.cycle()

    def open_feb_position(self, moment: datetime, *, price: Decimal = D('29000'), stop_price: Decimal = D('28900')) -> str:
        self.clock.value = moment
        self.broker.prices['TMFB7'] = price
        self.emit_all_quotes()
        self.cycle()
        view = self.prepare()
        self.case.assertTrue(view.ready, failed(view))
        self.case.assertTrue(self.confirm(view).accepted)
        record = next(row for row in self.engine.state.strategies if row.parameters is not None)
        spec = self.engine.catalog.resolve('TMF:202702')
        plan = OrderPlan(
            'm15b-feb-open',
            self.fut_alias,
            SIM,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            Side.BUY,
            1,
            spec.unit,
            price,
            stop_price,
            False,
            moment,
            moment + timedelta(minutes=5),
            self.engine.state.version,
        )
        order_id = self.engine.submit(plan, record.policy, key='m15b-feb-open-key')
        self.broker.fill(self.broker.trades[-1], 1, price, occurred_at=moment + timedelta(seconds=1))
        self.clock.value = moment + timedelta(seconds=2)
        self.emit_all_quotes()
        self.cycle()
        automatic.pause_automatic(self.engine, 'reconciled_waiting_resume')
        return order_id

    def seal_day(self, day: date, *, stock_price: Decimal = D('100'), fut_price: Decimal = D('29000')) -> None:
        self.broker.prices['2330'] = stock_price
        for code in CODES.values():
            self.broker.prices[code] = fut_price
        held_ids = sorted({lot.instrument_id for lot in self.engine.state.positions if lot.quantity})
        sessions_by_inst = {
            inst_id: calendar_for_instrument(self.engine.calendar, self.engine.catalog.resolve(inst_id)).day_session(day) for inst_id in held_ids
        }
        for close_at in sorted({sess.closes_at for sess in sessions_by_inst.values()}):
            self.clock.value = close_at - timedelta(seconds=1)
            self.emit_all_quotes()
            self.cycle()
            self.clock.value = close_at
            for inst_id, sess in sessions_by_inst.items():
                if sess.closes_at == close_at:
                    px = stock_price if inst_id.endswith('2330') else fut_price
                    existing_starts = {b.start for b in getattr(self.engine, 'automatic_minute_bars', {}).get(inst_id, ()) if b.trade_date == day}
                    missing = tuple(b for b in _make_minute_bars(inst_id, sess, px) if b.start not in existing_starts)
                    automatic.remember_bars(self.engine, missing)
            self.trade()
            self.clock.value = close_at + timedelta(seconds=20)
            self.cycle()
        last_close = max(calendar_for_instrument(self.engine.calendar, spec).day_session(day).closes_at for spec in self.engine.catalog.instruments)
        self.clock.value = last_close + timedelta(seconds=20)
        self.cycle()
        sealed = {row.account_ref for row in self.engine.state.daily_account_closes if row.trade_date == day and not row.invalidated}
        self.case.assertEqual(sealed, set(self.engine.gateways), f'unsealed accounts on {day}: {sealed}')

    def advance_and_renew(self, moment: datetime, *, wait_rollover: bool = True) -> None:
        self.clock.value = moment
        # Expire capabilities so ManualRuntime.refresh() runs _renew_facts -> _materialize cleanly.
        past = moment - timedelta(minutes=1)
        for ref, cap in tuple(self.bundle.manual_runtime.adapter.capabilities.items()):
            self.bundle.manual_runtime.adapter.capabilities[ref] = replace(cap, checked_at=past - timedelta(minutes=5), expires_at=past)
        self.query()
        self._follow_the_fake_clock()
        self.clock.value += timedelta(seconds=3)
        self.emit_all_quotes()
        self.cycle()
        if wait_rollover:
            self.wait_rollover()
            self.clock.value += timedelta(seconds=3)
            self.emit_all_quotes()
            self.cycle()

    def prepare(self) -> PreparationView:
        receipt = self.accepted(UiAction.PREPARE_AUTOMATIC)
        return receipt.preparation

    def confirm(self, view: PreparationView) -> UiReceipt:
        return self.do(UiAction.CONFIRM_AUTOMATIC, preparation=PreparationConfirm(view.token, True))

    @staticmethod
    def baseline_item(view: PreparationView) -> PreparationItem:
        return next(row for row in view.items if row.key == 'baseline')

    def ledger_positions(self) -> dict[tuple[str, str], int]:
        net: dict[tuple[str, str], int] = {}
        for lot in self.engine.state.positions:
            if not lot.quantity:
                continue
            key = (lot.account_ref, lot.instrument_id)
            sign = 1 if lot.direction is Side.BUY else -1
            net[key] = net.get(key, 0) + sign * lot.quantity
        return {k: v for k, v in net.items() if v}

    def assert_lock_free(self, min_calls: int = 0) -> None:
        self.case.assertGreaterEqual(len(self.lock_checks), min_calls)
        for kind, bundle_held, engine_held in self.lock_checks:
            self.case.assertFalse(bundle_held, f'{kind} ran while holding bundle.lock')
            self.case.assertFalse(engine_held, f'{kind} ran while holding engine.lock')

    def assert_invariants(
        self,
        *,
        orders_since: int,
        expected_new_orders: int,
        expected_broker_pos: dict[str, int],
        expected_ledger_pos: dict[tuple[str, str], int],
        expected_logins: int,
        expected_paused: bool,
        expected_stopped: bool,
        min_comparator_calls: int = 0,
    ) -> None:
        self.case.assertEqual(self.broker.requests - orders_since, expected_new_orders)
        self.case.assertEqual(self.broker.broker_positions(), expected_broker_pos)
        self.case.assertEqual(self.ledger_positions(), expected_ledger_pos)
        self.case.assertEqual(self.broker.login_count(), expected_logins)
        self.case.assertEqual(self.engine.state.automatic.auto_paused, expected_paused)
        self.case.assertEqual(self.engine.state.stopped, expected_stopped)
        self.assert_lock_free(min_calls=min_comparator_calls)


class M15bRolloverB1Tests(unittest.TestCase):
    def _run_three_day_rollover(self, *, with_stock: bool, with_restart: bool, with_position: bool, update_stock_page: bool):
        app = RolloverRehearsal(self, with_stock=with_stock, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        if with_position:
            app.open_feb_position(rehearsal.taipei(D0, 11, 0), price=D('29000'), stop_price=D('28900'))
        app.seal_day(D0, stock_price=D('100'), fut_price=D('29050'))
        close_d0 = {row.account_ref: row for row in app.engine.state.daily_account_closes if row.trade_date == D0}
        self.assertEqual(close_d0[app.fut_alias].as_of, datetime.combine(D0, time(13, 45), TAIPEI))

        # Day 1 (2027-01-21): Jan settled, Feb is front, Mar (TMFC7/MXFC7) joins catalogue.
        if update_stock_page:
            app.page_bytes = stock_page(D1, extra=b'<p>other-listing-changed</p>')
        orders_before_roll = app.broker.requests
        if with_restart:
            app.restart(rehearsal.taipei(D1, 9, 5), wait_rollover=True, run_diagnostic=False)
            # Nothing resumes by itself after restart.
            self.assertTrue(app.engine.state.automatic.auto_paused)
            self.assertTrue(app.engine.state.stopped)
            app.complete_post_restart_login()
            orders_before_roll = app.broker.requests
        else:
            app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
            self.assertTrue(app.engine.state.automatic.auto_paused)
            self.assertTrue(app.engine.state.stopped)

        self.assertIn('TMF:202703', {s.instrument_id for s in app.engine.catalog.instruments})
        self.assertIn('MXF:202703', {s.instrument_id for s in app.engine.catalog.instruments})
        # Automatic trading stays paused until the owner confirms.
        self.assertTrue(app.engine.state.automatic.auto_paused)

        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        baseline = app.baseline_item(view)
        self.assertEqual((baseline.state, baseline.code), ('PASS', 'close_rollover_accepted'))

        expected_broker = {'TMFB7': 1} if with_position else {}
        expected_ledger = {(app.fut_alias, 'TMF:202702'): 1} if with_position else {}
        expected_logins = 2 if with_restart else 1
        app.assert_invariants(
            orders_since=orders_before_roll,
            expected_new_orders=0,
            expected_broker_pos=expected_broker,
            expected_ledger_pos=expected_ledger,
            expected_logins=expected_logins,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=2,
        )

        # Owner explicitly confirms -> resumes.
        receipt = app.confirm(view)
        self.assertTrue(receipt.accepted, receipt)
        app.assert_invariants(
            orders_since=orders_before_roll,
            expected_new_orders=0,
            expected_broker_pos=expected_broker,
            expected_ledger_pos=expected_ledger,
            expected_logins=expected_logins,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=2,
        )

        # Day 1 seals normally, and Day 2 (2027-01-22) prepares on the exact path without any witness.
        app.seal_day(D1, stock_price=D('101'), fut_price=D('29080'))
        orders_before_d2 = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D2, 9, 5), wait_rollover=True)
        self.assertEqual(getattr(app.engine, 'rollover_witnesses', ()), ())
        view2 = app.prepare()
        self.assertTrue(view2.ready, failed(view2))
        self.assertEqual((app.baseline_item(view2).state, app.baseline_item(view2).code), ('PASS', ''))
        receipt2 = app.confirm(view2)
        self.assertTrue(receipt2.accepted, receipt2)
        app.assert_invariants(
            orders_since=orders_before_d2,
            expected_new_orders=0,
            expected_broker_pos=expected_broker,
            expected_ledger_pos=expected_ledger,
            expected_logins=expected_logins,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=2,
        )
        return app

    def test_b1_futures_only_flat_no_restart(self):
        self._run_three_day_rollover(with_stock=False, with_restart=False, with_position=False, update_stock_page=False)

    def test_b1_futures_only_flat_with_restart(self):
        self._run_three_day_rollover(with_stock=False, with_restart=True, with_position=False, update_stock_page=False)

    def test_b1_stock_and_futures_with_feb_position_restart_and_public_stock_page_update(self):
        app = self._run_three_day_rollover(with_stock=True, with_restart=True, with_position=True, update_stock_page=True)
        # Old Feb position keeps its stop-loss protection and is NEVER automatically rolled to Mar.
        orders_before_stop = app.broker.requests
        app.broker.prices['TMFB7'] = D('28850')  # below stop_price 28900
        app.clock.value = rehearsal.taipei(D2, 9, 10)
        app.emit_all_quotes()
        app.cycle()
        self.assertEqual(app.broker.requests - orders_before_stop, 1)
        exit_order = app.engine.state.orders[-1]
        self.assertEqual(exit_order.plan.instrument_id, 'TMF:202702')
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.plan.side, Side.SELL)
        self.assertFalse(any(o.plan.instrument_id == 'TMF:202703' for o in app.engine.state.orders))

    def test_b1_stock_and_futures_with_feb_position_no_restart_and_public_stock_page_update(self):
        self._run_three_day_rollover(with_stock=True, with_restart=False, with_position=True, update_stock_page=True)

    def test_b1_front_only_settlement_day_1330_close_uses_reduced_envelope(self):
        """include_next=False: Jan settles at 13:30 on 01-20; Feb joins on 01-21 (new envelope says 13:45)."""
        app = RolloverRehearsal(self, with_stock=False, include_next=False, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        close_d0 = next(row for row in app.engine.state.daily_account_closes if row.trade_date == D0)
        self.assertEqual(close_d0.as_of, datetime.combine(D0, time(13, 30), TAIPEI))

        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        self.assertIn('TMF:202702', {s.instrument_id for s in app.engine.catalog.instruments})
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        receipt = app.confirm(view)
        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual(app.engine.state.automatic_daily_evidence.as_of, datetime.combine(D0, time(13, 30), TAIPEI))
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=2,
        )


class M15bPreparationDialogRolloverUiTests(unittest.TestCase):
    setUpClass = classmethod(ui_support.TradingUiTests.setUpClass.__func__)
    drain = ui_support.TradingUiTests.drain

    def setUp(self):
        ui_support.TradingUiTests.setUp(self)
        self.window.strategy_error_texts = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
        self.facade.state = replace(self.window.state, version=self.window.state.version + 1, environment=SIM)
        self.window.apply_state(self.facade.state)
        self.answers = {}
        self.facade.execute = self._execute

    def tearDown(self):
        dialog = self.window.findChild(PreparationDialog)
        if dialog is not None:
            for _ in range(50):
                if dialog.request is None:
                    break
                self.app.processEvents()
                QTest.qWait(5)
        ui_support.TradingUiTests.tearDown(self)

    def _execute(self, command):
        self.facade.commands.append(command)
        return self.answers[command.action]

    def _open(self, view: PreparationView) -> PreparationDialog:
        self.answers[UiAction.PREPARE_AUTOMATIC] = UiReceipt(True, 'completed', '', preparation=view)
        open_preparation(self.window)
        dialog = self.window.findChild(PreparationDialog)
        for _ in range(100):
            if dialog.request is None:
                break
            self.app.processEvents()
            QTest.qWait(5)
        self.app.processEvents()
        return dialog

    def _visible_text(self, dialog: PreparationDialog) -> str:
        return '\n'.join(label.text() for label in dialog.findChildren(QLabel) if label.isVisibleTo(dialog))

    def test_dialog_displays_rollover_checking_and_accepted_reasons(self):
        checking = PreparationView(
            'sim',
            D1,
            rehearsal.taipei(D1, 9, 0),
            False,
            (PreparationItem('baseline', 'UNKNOWN', 'close_rollover_checking'),),
            token='chk.1',
        )
        dialog = self._open(checking)
        self.assertFalse(dialog.confirm_button.isEnabled())
        self.assertIn(ERROR_TABLE['close_rollover_checking'].explanation, self._visible_text(dialog))

        accepted = PreparationView(
            'sim',
            D1,
            rehearsal.taipei(D1, 9, 1),
            True,
            (PreparationItem('baseline', 'PASS', 'close_rollover_accepted'),),
            token='acc.1',
        )
        dialog = self._open(accepted)
        self.assertTrue(dialog.confirm_button.isEnabled())
        self.assertIn(ERROR_TABLE['close_rollover_accepted'].explanation, self._visible_text(dialog))


class ProductionOrderRolloverRehearsal(RolloverRehearsal):
    """Match ManualRuntime._resources: include next month only once the engine holds a typed strategy."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.resource_reads: list[tuple[bool, tuple[str, ...]]] = []

    def _make_resources(self, owner, account_ref: str):
        engine = self.bundle.engine if self.bundle is not None else None
        has_typed = engine is not None and any(
            row.parameters is not None and row.form.market is Market.INDEX_FUTURE and row.form.account_ref == account_ref for row in engine.state.strategies
        )
        previous = self.include_next
        self.include_next = previous and has_typed
        try:
            res = super()._make_resources(owner, account_ref)
        finally:
            self.include_next = previous
        if account_ref == self.fut_alias:
            self.resource_reads.append((previous and has_typed, tuple(binding.spec.instrument_id for binding in res.bindings)))
        return res


class M15bResearchEvidenceAfterRestartTests(unittest.TestCase):
    """Minute research stays current when only the time the broker contract was read moves."""

    @staticmethod
    def _restart_and_login(app: RolloverRehearsal, at: datetime) -> None:
        app.restart(at)
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        app.prepare()
        app.resume_manual_all()
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.diagnostic()

    def _confirm_and_enter_first_bar(self, app: RolloverRehearsal, reload_day: date, entry_spec, *, moment: datetime | None = None) -> None:
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertTrue(app.confirm(view).accepted)

        sent = app.broker.requests
        moment = moment or rehearsal.taipei(reload_day, 9, 20)
        for at in (moment - timedelta(seconds=3), moment):
            app.clock.value = at
            app.emit_all_quotes()
            app.cycle()
        session = calendar_for_instrument(app.engine.calendar, entry_spec).day_session(reload_day)
        existing_starts = {
            bar.start for bar in getattr(app.engine, 'automatic_minute_bars', {}).get(entry_spec.instrument_id, ()) if bar.trade_date == reload_day
        }
        bars = tuple(bar for bar in _make_minute_bars(entry_spec.instrument_id, session, D('29000')) if bar.end <= moment and bar.start not in existing_starts)
        automatic.on_completed_bars(app.engine, bars)

        self.assertFalse(app.engine.state.automatic.auto_paused, app.engine.state.automatic.reasons)
        self.assertEqual(app.broker.requests, sent + 1)

    def _first_entry_after_reload(self, researched_day: date, reload_day: date, reload) -> None:
        app = RolloverRehearsal(self, start_day=researched_day)
        app.setup_day0()
        record = next(row for row in app.engine.state.strategies if row.parameters is not None)
        researched = app.engine.catalog.resolve(record.form.instrument_id)
        app.seal_day(researched_day)
        reload(app, rehearsal.taipei(reload_day, 9, 5))
        current = app.engine.catalog.resolve(record.form.instrument_id)
        self.assertGreater(current.effective_at, researched.effective_at)
        self.assertEqual(replace(current, effective_at=researched.effective_at), researched)
        self._confirm_and_enter_first_bar(app, reload_day, current)

    def test_first_entry_after_a_restart_is_not_stale(self):
        self._first_entry_after_reload(D1, D2, self._restart_and_login)

    def test_first_entry_after_a_month_rollover_is_not_stale(self):
        self._first_entry_after_reload(D0, D1, lambda app, at: app.advance_and_renew(at))

    def test_tmf_near_first_entry_after_expiry_restart_is_not_stale(self):
        app = RolloverRehearsal(self, start_day=D0, include_next=False, mxf=False)
        app.setup_day0()
        record = next(row for row in app.engine.state.strategies if row.parameters is not None)
        self.assertEqual((record.form.instrument_id, record.parameters.instrument_rule), ('TMF:202701', 'TMF_NEAR'))
        researched = app.engine.catalog.resolve('TMF:202701')
        app.seal_day(D0)

        self._restart_and_login(app, rehearsal.taipei(D1, 9, 5))
        self.assertEqual(app.engine.catalog.resolve('TMF:202701'), researched)
        entry_spec = app.engine.catalog.resolve('TMF:202702')
        self._confirm_and_enter_first_bar(app, D1, entry_spec)
        self.assertEqual(app.engine.state.orders[-1].plan.instrument_id, 'TMF:202702')

    def test_next_month_strategy_evidence_is_current_after_restart_before_renewal(self):
        app = ProductionOrderRolloverRehearsal(self, start_day=D1, include_next=True, mxf=False)
        app.setup_day0(deploy=False)
        self.assertEqual(tuple(spec.instrument_id for spec in app.engine.catalog.instruments), ('TMF:202702',))
        seed_form = StrategyForm(
            'm15b-seed-draft',
            Market.INDEX_FUTURE,
            HoldingKind.CUSTOM,
            0,
            10,
            Side.BUY,
            'TMF:202702',
            app.fut_alias,
            SIM,
            D('90000'),
            D('.02'),
            'BUY_AND_HOLD',
        )
        app.engine.create_strategy(seed_form, StrategyParameters('5m', D('.001'), D('90000'), instrument_rule='EXACT'))
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5))
        self.assertIn('TMF:202703', {spec.instrument_id for spec in app.engine.catalog.instruments})
        app.deploy_minute_strategy()
        record = next(row for row in app.engine.state.strategies if row.state == 'ACTIVE' and row.parameters is not None)
        self.assertEqual(record.form.instrument_id, 'TMF:202703')
        researched_next = app.engine.catalog.resolve('TMF:202703')
        app.seal_day(D1)

        app.resource_reads.clear()
        app.restart(rehearsal.taipei(D2, 9, 6))
        self.assertEqual(app.resource_reads, [(False, ('TMF:202702',))])
        self.assertEqual(app.engine.catalog.resolve('TMF:202703'), researched_next)
        restarted_record = next(row for row in app.engine.state.strategies if row.state == 'ACTIVE' and row.parameters is not None)
        app.engine._assert_strategy_evidence(restarted_record)

        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        app.prepare()
        app.resume_manual_all()
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.diagnostic()
        entry_spec = app.engine.catalog.resolve('TMF:202703')
        self._confirm_and_enter_first_bar(app, D2, entry_spec, moment=rehearsal.taipei(D2, 9, 10))
        self.assertEqual(app.resource_reads, [(False, ('TMF:202702',))])
        self.assertEqual(app.engine.state.orders[-1].plan.instrument_id, 'TMF:202703')


if __name__ == '__main__':
    unittest.main()
