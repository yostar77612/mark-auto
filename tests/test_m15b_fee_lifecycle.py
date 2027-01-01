"""M15-B integrated fee lifecycle tests (B4, B6, B7, Rulings 3-5, 9-12) on real services + fake SDK."""

from dataclasses import fields, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.storage.ledger import SCHEMA_VERSION
from quantlab.trading.application.automatic_baseline import confirm_automatic_baseline
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import (
    PendingFeeView,
    SinopacConnectionSettings,
    SinopacConnectionView,
    StrategyForm,
    UiAction,
    UiCommand,
)
from quantlab.trading.application.daily_closes import (
    SOURCE_ID,
    DailyAccountClose,
    daily_close_evidence,
    observe_daily_closes,
)
from quantlab.trading.application.daily_retention import (
    DAILY_RETENTION_TRADE_DAYS,
    DailyCloseArchive,
    compact_daily_state,
)
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.manual_book import manual_day_ready
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import DailyBaselineEvidence, fee_fingerprint, synchronize_session
from quantlab.trading.application.state import AppState
from quantlab.trading.domain.automatic_calendar import TAIPEI, automatic_day_calendar, calendar_for_instrument
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import CapabilitySnapshot, Environment, HoldingKind, Market, Side
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_resources import ContractPriceLimits, SinopacResources
from quantlab.trading.runtime.stock_maintenance import StockMaintenanceSettings, StockMaintenanceStore
import test_manual_trading as manual_fixtures
from test_market_session import FakeSecrets
from test_trading_adapters import instrument
from test_trading_sdk_facade import Unit
from tests.market_time_fixtures import wall_clock, wall_ns

SIM = Environment.BROKER_SIMULATION
UTC = timezone.utc


def taipei(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute, second), tzinfo=TAIPEI).astimezone(UTC)


class FakeClock:
    def __init__(self, value: datetime):
        self.value = value

    def now(self) -> datetime:
        return self.value


class FeeTestBroker(manual_fixtures.ManualSDK):
    """Fake SDK carrying broker orders and positions across restarts with explicit quote timestamps."""

    def __init__(self, spec, clock: FakeClock):
        super().__init__(spec)
        self.clock = clock
        self.price = 20000
        self._base_contracts = {
            'TMFL6': self.item,
            '2330': SimpleNamespace(code='2330', security_type='STK', exchange='TSE', region='TW', target_code=None),
            'IX0001': SimpleNamespace(code='IX0001', security_type='IND', exchange='TSE', region='TW', target_code=None),
            'IX0043': SimpleNamespace(code='IX0043', security_type='IND', exchange='OTC', region='TW', target_code=None),
        }
        self._contracts = SimpleNamespace(
            get=lambda code: self._base_contracts.get(code),
            info=lambda item: self.info if item.code == 'TMFL6' else SimpleNamespace(**vars(item), name='Name ' + item.code),
            list=lambda kind: [row for row in self._base_contracts.values() if row.security_type == kind],
        )

        self.callbacks = {}
        self.topics = set()

    def list_accounts(self):
        return list(self._accounts)

    def usage(self):
        return SimpleNamespace(bytes=100, limit_bytes=1000)

    def kbars(self, **kwargs):
        return SimpleNamespace(ts=[wall_ns(self.clock.now())], Open=[100], High=[102], Low=[99], Close=[101], Volume=[4])

    def set_event_callback(self, callback):
        pass

    def subscribe(self, contract, **kwargs):
        self._record('subscribe', contract.code, kwargs)
        self.topics.add((contract.code, kwargs.get('quote_type')))

    def unsubscribe(self, contract, **kwargs):
        self._record('unsubscribe', contract.code, kwargs)
        self.topics.discard((contract.code, kwargs.get('quote_type')))

    def emit_quote(self, price=None):
        price = self.price if price is None else int(price)
        self.price = price
        stamp = wall_clock(self.clock.now())
        bidask_cb = self.callbacks.get('bidask_fop')
        if bidask_cb is not None:
            bidask_cb(
                'TAIFEX',
                SimpleNamespace(
                    code=self.item.code,
                    datetime=stamp,
                    simtrade=False,
                    bid_price=[D(price - 1)],
                    ask_price=[D(price + 1)],
                    bid_volume=[1],
                    ask_volume=[1],
                ),
            )
        tick_cb = self.callbacks.get('fop')
        if tick_cb is not None:
            tick_cb(
                'TAIFEX',
                SimpleNamespace(
                    code=self.item.code,
                    datetime=stamp,
                    simtrade=False,
                    close=D(price),
                    volume=1,
                ),
            )

    def snapshots(self, contracts, timeout=30000, cb=None):
        stamp = wall_ns(self.clock.now())
        return [SimpleNamespace(code=item.code, ts=stamp, buy_price=self.price - 1, sell_price=self.price + 1, close=self.price) for item in contracts]

    def list_positions(self, account=None, unit=None, timeout=30000, cb=None):
        net, avg = 0, 0.0
        for trade in self.trades:
            qty = trade.status.deal_quantity * (1 if trade.order.action == 'Buy' else -1)
            if qty and (net == 0 or (net > 0) == (qty > 0)):
                avg = (avg * abs(net) + trade.order.price * abs(qty)) / (abs(net) + abs(qty))
            net += qty
        if not net:
            return []
        return [SimpleNamespace(code=self.item.code, direction='Buy' if net > 0 else 'Sell', quantity=abs(net), price=avg)]

    def fill_all(self, price=None):
        for trade in self.trades:
            if trade.status.status == 'Submitted':
                self.fill(trade, trade.order.quantity, D(str(price if price is not None else trade.order.price)))

    def set_session_down_callback(self, callback):
        self._down = callback

    def set_on_tick_fop_v1_callback(self, callback, bind=False):
        self.callbacks['fop'] = callback

    def set_on_tick_stk_v1_callback(self, callback, bind=False):
        self.callbacks['stk'] = callback

    def set_on_bidask_fop_v1_callback(self, callback, bind=False):
        self.callbacks['bidask_fop'] = callback

    def set_on_bidask_stk_v1_callback(self, callback, bind=False):
        self.callbacks['bidask_stk'] = callback

    def set_on_quote_idx_v1_callback(self, callback):
        pass

    def set_order_callback(self, callback):
        pass

    def set_on_scanner_callback(self, callback):
        pass

    def subscribe_scanner(self, scanner, **kwargs):
        pass

    def unsubscribe_scanner(self, scanner, **kwargs):
        pass


class FeeHarness:
    """Drives real RuntimeBundle + SinopacConnection + ManualRuntime + TradingEngine + SQLite Ledger."""

    def __init__(self, test: unittest.TestCase, start_moment: datetime):
        self.test = test
        self.temp = TemporaryDirectory()
        test.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock = FakeClock(start_moment)
        self.calendar = built_in_calendar()
        self.spec = replace(
            instrument(Market.INDEX_FUTURE),
            instrument_id='TMF:202612',
            underlying='TMF',
            delivery_month='202612',
            expiry=date(2026, 12, 16),
            margin=D('35050'),
            calendar_id=self.calendar.calendar_id,
        )
        self.sdk = FeeTestBroker(self.spec, self.clock)
        self.secrets = FakeSecrets()

        class _EnumCompat:
            Tick = 'tick'
            BidAsk = 'bidask'
            Quote = 'quote'
            v1 = 'v1'

            def __new__(cls, value):
                return value

        class _FakeShioajiError(Exception):
            pass

        class _FakeScanner:
            def __getattr__(self, name):
                return lambda *a, **kw: SimpleNamespace(id=name)

        scanner = _FakeScanner()
        self.module = SimpleNamespace(
            __version__='1.7.9',
            Unit=Unit,
            QuoteType=_EnumCompat,
            QuoteVersion=_EnumCompat,
            Order=lambda **kwargs: SimpleNamespace(**kwargs),
            LimitScanner=scanner,
            PriceMoveScanner=scanner,
            VolumeScanner=scanner,
            Region=SimpleNamespace(TW='TW'),
            SecurityType=SimpleNamespace(Stock='STK', Future='FUT', Index='IND'),
            Exchange=SimpleNamespace(TSE='TSE', OTC='OTC', TAIFEX='TAIFEX'),
            ShioajiError=_FakeShioajiError,
        )
        self.bundle = None
        self.alias = ''
        self.start()

    def _resource_factory(self, owner, account_ref):
        now = owner.clock.now()
        today = now.astimezone(TAIPEI).date()
        fee_state = owner.maintenance.schedule_state(today)
        fees = FeeSchedule.taiwan(
            discount=owner.configuration.fee_discount,
            minimum_fee=owner.configuration.minimum_fee,
            futures_fee_per_contract=owner.configuration.tmf_fee_per_contract,
        )
        mxf = owner.configuration.mxf_fee_per_contract
        account = next(row for row in owner.accounts if row.alias == account_ref)
        cap = CapabilitySnapshot(
            account.alias,
            SIM,
            frozenset((Market.INDEX_FUTURE,)),
            False,
            False,
            False,
            owner.query_ready,
            False,
            'authenticated-account-query-readonly',
            now,
            now + timedelta(minutes=5),
            'sinopac-generated-v1',
        )
        return SinopacResources(
            Catalog((self.spec,)),
            (InstrumentBinding(self.spec, self.sdk.item.code),),
            self.calendar,
            fees,
            (account,),
            (cap,),
            (ContractPriceLimits(self.spec.instrument_id, D('18000'), D('22000'), now),),
            mxf_fee_per_contract=mxf,
            fee_timeline=fee_state.timeline,
        )

    def start(self):
        if self.bundle is not None:
            self.bundle.close()
        self.bundle = build_runtime(
            RuntimeLaunch(self.root, SIM, account_ref='sinopac-pending', sinopac=True),
            sinopac_factory=lambda env: ShioajiSDKFacade(self.sdk, self.module, environment=env),
            secret_resolver=self.secrets,
            resource_factory=self._resource_factory,
            sinopac_clock=self.clock,
        )
        self.test.addCleanup(self._safe_close, self.bundle)
        owner = self.bundle.sinopac_connection
        try:
            self.connect_and_materialize()
        except BaseException:
            self._safe_close(self.bundle)
            raise
        return owner

    @staticmethod
    def _safe_close(bundle):
        if not bundle.closing:
            bundle.close()

    def connect_and_materialize(self):
        owner = self.bundle.sinopac_connection
        view = owner.snapshot()
        settings = replace(view.settings, api_key_expires_on=date(2027, 12, 31))
        self._exec_sinopac(settings)
        view = owner.snapshot()
        self.test.assertEqual(view.phase, 'CONNECTED', f'error_code={view.error_code}')
        self.alias = next(row.alias for row in view.accounts if row.market is Market.INDEX_FUTURE)
        if self.alias not in owner.selected:
            cmd = UiCommand(
                UiAction.SELECT_SINOPAC_ACCOUNTS,
                self.bundle.snapshot().version,
                sinopac_accounts=(self.alias,),
                connection_revision=view.revision,
                connection_generation=view.generation,
            )
            receipt = self.bundle.execute(cmd)
            self.test.assertTrue(receipt.accepted, receipt)
            owner.worker.join(3)
        self.refresh()

    def _exec_sinopac(self, settings, *, cancel=False):
        owner = self.bundle.sinopac_connection
        view = owner.snapshot()
        cmd = UiCommand(
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            self.bundle.snapshot().version,
            sinopac_settings=settings,
            connection_revision=view.revision,
            connection_generation=view.generation,
            cancel_pending_fees=cancel,
        )
        receipt = self.bundle.execute(cmd)
        if receipt.accepted and owner.worker is not None and owner.worker.is_alive():
            owner.worker.join(3)
        return receipt

    def save_fees(self, *, discount=None, minimum_fee=None, tmf=None, mxf=None):
        view = self.bundle.sinopac_connection.snapshot()
        cur = view.settings
        settings = replace(
            cur,
            fee_discount=cur.fee_discount if discount is None else D(str(discount)),
            minimum_fee=cur.minimum_fee if minimum_fee is None else D(str(minimum_fee)),
            tmf_fee_per_contract=cur.tmf_fee_per_contract if tmf is None else D(str(tmf)),
            mxf_fee_per_contract=cur.mxf_fee_per_contract if mxf is None else D(str(mxf)),
            api_key_expires_on=date(2027, 12, 31),
        )
        receipt = self._exec_sinopac(settings)
        if receipt.accepted:
            self.refresh()
        return receipt

    def cancel_pending(self):
        view = self.bundle.sinopac_connection.snapshot()
        return self._exec_sinopac(view.settings, cancel=True)

    @property
    def engine(self) -> TradingEngine:
        return self.bundle.engine

    def refresh(self, *, emit_quote: bool = True):
        adapter_before = self.bundle.manual_runtime.adapter
        if emit_quote and adapter_before is not None and self.sdk.callbacks.get('fop') is not None:
            self.sdk.emit_quote(self.sdk.price)
        self.bundle.manual_runtime.refresh()
        self.test.assertEqual(self.bundle.manual_runtime.error, '')
        if emit_quote and self.sdk.callbacks.get('fop') is not None:
            if adapter_before is not None and self.bundle.manual_runtime.adapter is not adapter_before:
                # Re-subscribed stream fences prior-emitter ticks by MAX_CLOCK_BEHIND (2s).
                self.clock.value += timedelta(seconds=3)
            self.sdk.emit_quote(self.sdk.price)
            self.bundle.manual_runtime.pump_quotes(self.engine)

    def scope(self):
        return self.bundle.snapshot(self.alias).manual.scope

    def enable_book_and_strategy(self):
        if not self.engine.state.manual_books:
            cmd = UiCommand(
                UiAction.ENABLE_MANUAL_BOOK,
                self.bundle.snapshot().version,
                environment=SIM,
                account_ref=self.alias,
                context_id='sinopac-simulation',
                context_epoch=0,
                connection_generation=self.scope().connection_generation,
                connection_revision=self.scope().connection_revision,
                manual_book=ManualBookForm(self.scope(), D('40000'), True),
            )
            r = self.bundle.execute(cmd)
            self.test.assertTrue(r.accepted, r)
        if not self.engine.state.strategies:
            form = StrategyForm(
                'TMF Day',
                Market.INDEX_FUTURE,
                HoldingKind.INTRADAY,
                0,
                0,
                Side.BUY,
                self.spec.instrument_id,
                self.alias,
                SIM,
                D('40000'),
                D('0.02'),
                'MA_CROSS',
            )
            params = StrategyParameters('5m', D('0.01'), D('40000'), contracts=1, instrument_rule='TMF_NEAR')
            sr = self.bundle.execute(UiCommand(UiAction.CREATE_TYPED_STRATEGY, self.bundle.snapshot().version, strategy=form, strategy_parameters=params))
            self.test.assertTrue(sr.accepted, sr)

    def _submit_manual_order(self, action, form):
        sc = form.scope
        if action is UiAction.SUBMIT_MANUAL and not form.preview_id:
            prev_cmd = UiCommand(
                UiAction.PREVIEW_MANUAL,
                self.bundle.snapshot().version,
                environment=SIM,
                account_ref=self.alias,
                context_id='sinopac-simulation',
                context_epoch=0,
                connection_generation=sc.connection_generation,
                connection_revision=sc.connection_revision,
                manual_order=replace(form, confirmed=False),
            )
            pr = self.bundle.execute(prev_cmd)
            self.test.assertTrue(pr.accepted, pr)
            preview = self.bundle.snapshot(self.alias).manual.preview
            form = replace(form, preview_id=preview.preview_id)
        cmd = UiCommand(
            action,
            self.bundle.snapshot().version,
            environment=SIM,
            account_ref=self.alias,
            context_id='sinopac-simulation',
            context_epoch=0,
            connection_generation=sc.connection_generation,
            connection_revision=sc.connection_revision,
            manual_order=form,
        )
        r = self.bundle.execute(cmd)
        self.test.assertTrue(r.accepted, r)
        return r

    def _ensure_manual_ready(self, price=D('20000'), stop=D('19950')):
        self.sdk.price = int(price)
        self.refresh()
        view = self.bundle.snapshot(self.alias).manual
        sc = view.scope
        if view.halted:
            res = self.bundle.execute(
                UiCommand(
                    UiAction.RESUME,
                    self.bundle.snapshot().version,
                    environment=SIM,
                    account_ref=self.alias,
                    context_id='sinopac-simulation',
                    context_epoch=0,
                    connection_generation=sc.connection_generation,
                    connection_revision=sc.connection_revision,
                    manual_book=ManualBookForm(sc, D('40000'), True),
                )
            )
            self.test.assertTrue(res.accepted, res)
            self.refresh()
            view = self.bundle.snapshot(self.alias).manual
            sc = view.scope
        if view.test_status != 'PASSED':
            prep = self.bundle.execute(
                UiCommand(
                    UiAction.TEST_SIM_ORDER,
                    self.bundle.snapshot().version,
                    environment=SIM,
                    account_ref=self.alias,
                    context_id='sinopac-simulation',
                    context_epoch=0,
                    connection_generation=sc.connection_generation,
                    connection_revision=sc.connection_revision,
                )
            )
            self.test.assertTrue(prep.accepted, prep)
            preview = self.bundle.snapshot(self.alias).manual.preview
            test_form = ManualOrderForm(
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
            self._submit_manual_order(UiAction.TEST_SIM_ORDER, test_form)
            self.clock.value += timedelta(seconds=2)
            self.refresh()
            for lot in list(self.engine.state.positions):
                if lot.quantity > 0:
                    self.close_lot(lot, price)

    def place_and_fill_manual_buy(self, price=D('20000'), stop=D('19950')):
        self._ensure_manual_ready(price, stop)
        self.sdk.price = int(price)
        self.refresh()
        sc = self.scope()
        order_form = ManualOrderForm(
            sc,
            f'buy-{len(self.engine.state.orders) + 1}-{int(self.clock.now().timestamp())}',
            self.spec.instrument_id,
            Side.BUY,
            1,
            price,
            stop,
            confirmed=True,
        )
        self._submit_manual_order(UiAction.SUBMIT_MANUAL, order_form)
        self.sdk.fill_all(price)
        self.clock.value += timedelta(seconds=2)
        self.refresh()
        return self.engine.state.orders[-1]

    def close_lot(self, lot, price=D('20010')):
        self.sdk.price = int(price)
        self.refresh()
        sc = self.scope()
        exit_form = ManualOrderForm(
            sc,
            f'exit-{lot.lot_id}-{int(self.clock.now().timestamp())}',
            lot.instrument_id,
            Side.SELL if lot.direction is Side.BUY else Side.BUY,
            lot.quantity,
            price,
            D('20200') if lot.direction is Side.BUY else D('19800'),
            confirmed=True,
            exit_lot_id=lot.lot_id,
        )
        self._submit_manual_order(UiAction.SUBMIT_MANUAL, exit_form)
        self.sdk.fill_all(price)
        self.clock.value += timedelta(seconds=2)
        self.refresh()
        return self.engine.state.orders[-1]

    def seal_day(self, day: date, price=D('20000')):
        session = calendar_for_instrument(self.calendar, self.spec).day_session(day)
        self.sdk.price = int(price)
        self.clock.value = session.closes_at
        self.refresh()
        bar = LiveBar(self.spec.instrument_id, session.opens_at, session.closes_at, day, 'DAY', price, price, price, price, 10, final=True)
        observe_daily_closes(self.engine, (bar,))
        self.clock.value = session.closes_at + timedelta(seconds=2)
        self.refresh()
        observe_daily_closes(self.engine, (bar,))
        return next(row for row in self.engine.state.daily_account_closes if row.trade_date == day and row.account_ref == self.alias)

    def confirm_next_day(self, day: date, price=D('20000')):
        session = calendar_for_instrument(self.calendar, self.spec).day_session(day)
        self.sdk.price = int(price)
        self.clock.value = session.opens_at + timedelta(minutes=30)
        self.refresh()
        synchronize_session(self.engine)
        evidence = daily_close_evidence(self.engine, day)
        confirm_automatic_baseline(self.engine, evidence, trusted_sources=frozenset((SOURCE_ID,)))
        with self.engine.lock:
            self.engine._persist(
                'daily_close_consumed',
                replace(
                    self.engine.state,
                    daily_account_closes=tuple(
                        replace(row, consumed_on=day) if row.trade_date == evidence.previous_trade_date else row
                        for row in self.engine.state.daily_account_closes
                    ),
                ),
            )
        return evidence


class M15bFeeLifecycleTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_b4_timing_before_open_during_day_after_close_and_weekend(self):
        # Mon 2026-11-02, Tue 2026-11-03, Wed 2026-11-04, Fri 2026-11-06, Sat 2026-11-07 -> Mon 2026-11-09
        mon = date(2026, 11, 2)
        tue = date(2026, 11, 3)
        wed = date(2026, 11, 4)
        fri = date(2026, 11, 6)
        sat = date(2026, 11, 7)
        next_mon = date(2026, 11, 9)

        h = FeeHarness(self, taipei(mon, 10, 0))
        h.enable_book_and_strategy()

        # 1. During trading day (Mon 10:30): effective Tue, stays old rate during Mon.
        h.clock.value = taipei(mon, 10, 30)
        self.assertTrue(h.save_fees(tmf=26).accepted)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.settings.tmf_fee_per_contract, D('30'))
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('30'))
        self.assertEqual(view.pending_fees.effective_day, tue)
        self.assertEqual(view.pending_fees.tmf_fee_per_contract, D('26'))
        self.assertTrue(h.cancel_pending().accepted)

        # 2. After close on Mon (14:00): seal Mon first, then save -> effective Tue, Mon seal stays valid.
        mon_close = h.seal_day(mon)
        self.assertFalse(mon_close.invalidated)
        h.clock.value = taipei(mon, 14, 0)
        self.assertTrue(h.save_fees(tmf=25).accepted)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.pending_fees.effective_day, tue)
        compact_daily_state(h.engine)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        self.assertTrue(h.cancel_pending().accepted)

        # 3. Before the open on a trading day (Tue 08:00): STILL waits for NEXT trading day (Wed), NOT Tue!
        h.clock.value = taipei(tue, 8, 0)
        self.assertTrue(h.save_fees(tmf=24).accepted)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.settings.tmf_fee_per_contract, D('30'))
        self.assertEqual(view.pending_fees.effective_day, wed)
        # During Tue (09:05): still active 30, confirms Mon baseline, does not switch mid-day.
        h.confirm_next_day(tue)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('30'))
        h.seal_day(tue)
        # On Wed: 24 takes effect!
        h.confirm_next_day(wed)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('24'))
        self.assertTrue(h.bundle.sinopac_connection.snapshot().fee_changed_today)
        h.seal_day(wed)
        h.confirm_next_day(date(2026, 11, 5))
        h.seal_day(date(2026, 11, 5))
        h.confirm_next_day(fri)
        h.seal_day(fri)

        # 4. On a weekend (Sat 11:00): effective next Monday 2026-11-09!
        h.clock.value = taipei(sat, 11, 0)
        self.assertTrue(h.save_fees(tmf=22).accepted)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.settings.tmf_fee_per_contract, D('24'))
        self.assertEqual(view.pending_fees.effective_day, next_mon)
        self.assertEqual(view.pending_fees.tmf_fee_per_contract, D('22'))
        h.confirm_next_day(next_mon)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_b4_b7_two_changes_cancel_revert_running_activation_restart_and_byte_identical_orders(self):
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)
        day3 = date(2026, 11, 4)
        day4 = date(2026, 11, 5)

        h = FeeHarness(self, taipei(day1, 9, 30))
        h.enable_book_and_strategy()
        # Trade and close on Day 1 under default TMF=30.
        buy1 = h.place_and_fill_manual_buy(D('20000'))
        lot1 = next(row for row in h.engine.state.positions if row.quantity > 0)
        _exit1 = h.close_lot(lot1, D('20020'))
        day1_order_bytes = {order.order_id: dumps(order) for order in h.engine.state.orders}
        day1_lot_pnl = {lot.lot_id: lot.realized_pnl for lot in h.engine.state.positions}
        self.assertEqual(buy1.costs, FeeSchedule.taiwan().transaction(h.spec, Side.BUY, D('20000'), 1))

        # Two changes in a row on Day 1 -> only latest (20) is pending for Day 2.
        self.assertTrue(h.save_fees(tmf=25).accepted)
        self.assertTrue(h.save_fees(tmf=20).accepted)
        self.assertEqual(h.bundle.sinopac_connection.snapshot().pending_fees.tmf_fee_per_contract, D('20'))

        # Restart on Day 1 -> pending 20 survives, active still 30.
        h.start()
        self.assertEqual(h.bundle.sinopac_connection.snapshot().settings.tmf_fee_per_contract, D('30'))
        self.assertEqual(h.bundle.sinopac_connection.snapshot().pending_fees.tmf_fee_per_contract, D('20'))

        # Cancel pending on Day 1 -> active stays 30, pending becomes None.
        self.assertTrue(h.cancel_pending().accepted)
        self.assertIsNone(h.bundle.sinopac_connection.snapshot().pending_fees)

        # Save 22 for Day 2, then seal Day 1 close with 30.
        self.assertTrue(h.save_fees(tmf=22).accepted)
        close1 = h.seal_day(day1)
        self.assertEqual(close1.fee_fingerprint, fee_fingerprint(FeeSchedule.taiwan(futures_fee_per_contract=D('30'))))

        # Day 2 activation WHILE RUNNING (Ruling 9): leave engine running/unpaused right before rollover!
        with h.engine.lock:
            h.engine._persist(
                'test_sim_running',
                replace(h.engine.state, stopped=False, automatic=replace(h.engine.state.automatic, auto_paused=False, reasons=())),
            )
        h.clock.value = taipei(day2, 9, 5)
        h.refresh()  # Picks up new rate on Day 2, rebuilds service, leaves engine stopped + automatic paused!
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        self.assertTrue(h.engine.state.stopped)
        self.assertTrue(h.engine.state.automatic.auto_paused)
        self.assertTrue(h.bundle.sinopac_connection.snapshot().fee_changed_today)

        # Day 1 close stays valid; Day 2 confirms Day 1 baseline (judged with old rate 30),
        # manual_day_ready is True, and PREPARE_AUTOMATIC reports baseline PASS!
        ev2 = h.confirm_next_day(day2)
        self.assertEqual(ev2.fee_fingerprint, close1.fee_fingerprint)
        self.assertTrue(manual_day_ready(h.engine, h.engine.state.manual_books[0]))
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        prep = h.bundle.execute(UiCommand(UiAction.PREPARE_AUTOMATIC, h.bundle.snapshot().version, environment=SIM))
        self.assertTrue(prep.accepted, prep)
        baseline_item = next(item for item in prep.preparation.items if item.key == 'baseline')
        self.assertEqual(baseline_item.state, 'PASS', baseline_item)

        # Trade on Day 2 uses NEW rate 22, while Day 1 orders & realized PnL stay BYTE-IDENTICAL (B7)!
        buy2 = h.place_and_fill_manual_buy(D('20000'))
        self.assertEqual(buy2.costs, FeeSchedule.taiwan(futures_fee_per_contract=D('22')).transaction(h.spec, Side.BUY, D('20000'), 1))
        self.assertNotEqual(buy2.costs, buy1.costs)
        lot2 = next(row for row in h.engine.state.positions if row.quantity > 0)
        h.close_lot(lot2, D('20020'))
        for oid, expected_bytes in day1_order_bytes.items():
            current_order = next(o for o in h.engine.state.orders if o.order_id == oid)
            self.assertEqual(dumps(current_order), expected_bytes)
        for lid, expected_pnl in day1_lot_pnl.items():
            current_lot = next(l for l in h.engine.state.positions if l.lot_id == lid)
            self.assertEqual(current_lot.realized_pnl, expected_pnl)

        # On Day 2, change BACK to old rate 30 (pending for Day 3), seal Day 2 with 22.
        self.assertTrue(h.save_fees(tmf=30).accepted)
        close2 = h.seal_day(day2)
        self.assertEqual(close2.fee_fingerprint, fee_fingerprint(FeeSchedule.taiwan(futures_fee_per_contract=D('22'))))

        # Day 3 AFTER RESTART: startup compaction verifies Day 1 (30) & Day 2 (22); Day 3 runs at 30!
        h.clock.value = taipei(day3, 9, 5)
        h.start()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('30'))
        self.assertTrue(h.bundle.sinopac_connection.snapshot().fee_changed_today)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        h.confirm_next_day(day3)
        self.assertTrue(manual_day_ready(h.engine, h.engine.state.manual_books[0]))
        close3 = h.seal_day(day3)
        self.assertEqual(close3.fee_fingerprint, fee_fingerprint(FeeSchedule.taiwan(futures_fee_per_contract=D('30'))))

        # Day 4 AFTER RESTART: rate_changed_today is False, all prior closes valid, Day 4 confirms & ready!
        h.clock.value = taipei(day4, 9, 5)
        h.start()
        self.assertFalse(h.bundle.sinopac_connection.snapshot().fee_changed_today)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        h.confirm_next_day(day4)
        self.assertTrue(manual_day_ready(h.engine, h.engine.state.manual_books[0]))
        for oid, expected_bytes in day1_order_bytes.items():
            current_order = next(o for o in h.engine.state.orders if o.order_id == oid)
            self.assertEqual(dumps(current_order), expected_bytes)

    def test_ruling4_sealing_day_x_after_midnight_and_after_restart_uses_day_x_fees(self):
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        h = FeeHarness(self, taipei(day1, 9, 30))
        h.enable_book_and_strategy()
        # Hold open position across Day 1 close so liquidation_value depends on fees!
        h.place_and_fill_manual_buy(D('20000'))
        session1 = calendar_for_instrument(h.calendar, h.spec).day_session(day1)
        h.sdk.price = 20010
        h.clock.value = session1.closes_at
        h.refresh()
        bar1 = LiveBar(h.spec.instrument_id, session1.opens_at, session1.closes_at, day1, 'DAY', D('20010'), D('20010'), D('20010'), D('20010'), 10, final=True)
        # Capture ClosingQuote at Day 1 close (observation.as_of == closes_at would seal immediately, so capture with quote then hold back observation?
        # Even cleaner: freeze quote on Day 1 before saving Fee B, then verify Day 1 close seals after midnight/restart when observation arrives at 00:30!)
        # Push observation slightly before closes_at so _freeze_quotes captures ClosingQuote without sealing yet.
        with h.engine.lock:
            obs = h.engine.manual_observations[h.alias]
            h.engine.manual_observations[h.alias] = replace(obs, as_of=session1.closes_at - timedelta(seconds=10))
        observe_daily_closes(h.engine, (bar1,))
        self.assertEqual(len(h.engine.state.daily_closing_quotes), 1)
        self.assertEqual(len(h.engine.state.daily_account_closes), 0)

        # Owner changes TMF fee from 30 -> 15 on Day 1 evening (effective Day 2).
        h.clock.value = taipei(day1, 15, 0)
        self.assertTrue(h.save_fees(tmf=15).accepted)

        # Restart past midnight on Day 2 00:30 BEFORE Day 2 opens -> engine loads with Day 2 fees (15)!
        h.clock.value = taipei(day2, 0, 30)
        h.start()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('15'))
        # Now observe_daily_closes seals Day 1 after midnight & after restart -> MUST use Day 1 fees (30)!
        observe_daily_closes(h.engine, ())
        self.assertEqual(len(h.engine.state.daily_account_closes), 1)
        close1 = h.engine.state.daily_account_closes[0]
        self.assertEqual(close1.trade_date, day1)
        self.assertEqual(close1.fee_fingerprint, fee_fingerprint(FeeSchedule.taiwan(futures_fee_per_contract=D('30'))))
        self.assertFalse(close1.invalidated)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

        # Day 2 morning confirms Day 1 baseline using Day 1's rate (30) while Day 2 uses 15!
        h.confirm_next_day(day2, price=D('20010'))
        self.assertTrue(manual_day_ready(h.engine, h.engine.state.manual_books[0]))

    def test_b6_over_20_days_archives_across_two_rate_changes_and_tamper_still_invalidates(self):
        from quantlab.trading.application.daily_retention import archive_changed, compact_daily_projection
        import test_m2_daily_retention as retention_helpers

        cal = built_in_calendar()
        days = tuple(d for d in cal.days if d >= date(2026, 11, 2))[:27]
        self.assertGreater(len(days), DAILY_RETENTION_TRADE_DAYS)

        h = FeeHarness(self, taipei(days[0], 9, 30))
        h.enable_book_and_strategy()

        # Run 27 trading days across TWO rate changes:
        #   days[0..2]: TMF=30 (Rate 1)
        #   days[3..6]: TMF=24 (Rate 2) -> becomes the archived summary at cutoff days[7]
        #   days[7..26]: TMF=18 (Rate 3, active at end)
        for idx, day in enumerate(days):
            if idx > 0:
                h.confirm_next_day(day)
            if idx == 1:
                h.place_and_fill_manual_buy(D('20000'))
                lot = next(row for row in h.engine.state.positions if row.quantity > 0)
                h.close_lot(lot, D('20010'))
            if idx == 2:
                self.assertTrue(h.save_fees(tmf=24).accepted)
            if idx == 4:
                h.place_and_fill_manual_buy(D('20000'))
                lot = next(row for row in h.engine.state.positions if row.quantity > 0)
                h.close_lot(lot, D('20015'))
            if idx == 6:
                self.assertTrue(h.save_fees(tmf=18).accepted)
            if idx < len(days) - 1:
                h.seal_day(day)
            compact_daily_state(h.engine)

        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('18'))
        self.assertEqual(len(h.engine.state.daily_close_archives), 1)
        archive = h.engine.state.daily_close_archives[0]
        self.assertEqual(archive.trade_date, days[6])
        self.assertEqual(archive.fee_fingerprint, fee_fingerprint(FeeSchedule.taiwan(futures_fee_per_contract=D('24'))))
        self.assertNotEqual(archive.fee_fingerprint, fee_fingerprint(h.engine.fees))
        self.assertFalse(archive.invalidated)
        self.assertFalse(any(c.invalidated for c in h.engine.state.daily_account_closes))
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

        # Restart on Day 27: startup compaction re-verifies the Rate-2 archive & Rate-3 retained closes.
        h.start()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('18'))
        self.assertEqual(len(h.engine.state.daily_close_archives), 1)
        self.assertFalse(h.engine.state.daily_close_archives[0].invalidated)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

        # Altered order cost in history MUST still invalidate the archive!
        clean_state = h.engine.state
        tampered_orders = tuple(replace(o, costs=o.costs + D('1')) if i == 0 else o for i, o in enumerate(clean_state.orders))
        tampered = compact_daily_projection(h.engine, replace(clean_state, orders=tampered_orders))
        self.assertTrue(any(a.invalidated for a in tampered.daily_close_archives))
        self.assertIn('daily_close_unverified', tampered.issues)

        # Late backdated order prior to an archived day MUST still invalidate across two rate changes,
        # built with the existing DailyRetentionTests helper instead of a hand-built OrderPlan.
        ret = retention_helpers.DailyRetentionTests()
        ret.setUp()
        ret_days = tuple(row.trade_date for row in ret.engine.calendar.sessions if row.kind == 'DAY')
        i0 = ret_days.index(ret.day)
        d0, d1, _d2 = ret_days[i0], ret_days[i0 + 2], ret_days[i0 + 5]
        store = StockMaintenanceStore(h.root / 'ret-b6')
        key_ref = 'MarkAuto/v2/broker/sinopac'
        from quantlab.trading.runtime.stock_maintenance import LedgerFeeProbe

        s1 = StockMaintenanceSettings(discount=D('1'), minimum_fee=D('20'), tmf_fee_per_contract=D('30'))
        s2 = StockMaintenanceSettings(discount=D('0.8'), minimum_fee=D('15'), tmf_fee_per_contract=D('25'))
        s3 = StockMaintenanceSettings(discount=D('0.6'), minimum_fee=D('10'), tmf_fee_per_contract=D('20'))
        ret.engine.fees = s1.fees()
        ret.order(day=d0, key='orig-d0')
        ret.add_close(d0)
        store.save_maintenance(
            key_ref=key_ref,
            expires_on=None,
            settings=s2,
            today=ret_days[i0 + 1],
            calendar=ret.engine.calendar,
            ledger_probe=LedgerFeeProbe(True, True, ret_days[i0 + 1], sealed_fingerprints=((d0, fee_fingerprint(s1.fees())),)),
        )
        ret.engine.fees = s2.fees()
        ret.order(day=d1, key='orig-d1')
        ret.add_close(d1)
        store.save_maintenance(
            key_ref=key_ref,
            expires_on=None,
            settings=s3,
            today=ret_days[i0 + 4],
            calendar=ret.engine.calendar,
            ledger_probe=LedgerFeeProbe(True, True, ret_days[i0 + 4]),
        )
        timeline = store.schedule_state(ret.current).timeline
        ret.engine.fees = s3.fees()
        ret.engine.fee_timeline = timeline
        compact_daily_state(ret.engine)
        self.assertEqual(len(ret.engine.state.daily_close_archives), 1)
        self.assertFalse(archive_changed(ret.engine, ret.engine.state.daily_close_archives[0]))
        # Inject a late backdated order on d1 using the helper -> MUST invalidate the archived summary!
        ret.order(day=d1, key='late-backdated-d1')
        self.assertTrue(archive_changed(ret.engine, ret.engine.state.daily_close_archives[0]))
        compact_daily_state(ret.engine)
        self.assertTrue(ret.engine.state.daily_close_archives[0].invalidated)
        self.assertIn('daily_close_unverified', ret.engine.state.issues)

    def test_b7_ledger_schema_unchanged_and_ruling10_locked_close_gets_no_release(self):
        # Ledger format & DTOs gain ZERO new fields.
        self.assertEqual(SCHEMA_VERSION, 3)
        self.assertEqual(
            tuple(f.name for f in fields(FeeSchedule)),
            ('version', 'buy_rate', 'sell_rate', 'sell_tax_rate', 'minimum_fee', 'futures_fee_per_contract', 'futures_tax_rate', 'slippage_ticks'),
        )
        self.assertNotIn('fee_timeline', {f.name for f in fields(AppState)})
        self.assertNotIn('fee_timeline', {f.name for f in fields(DailyAccountClose)})
        self.assertNotIn('fee_timeline', {f.name for f in fields(DailyCloseArchive)})
        self.assertNotIn('fee_timeline', {f.name for f in fields(DailyBaselineEvidence)})

        # Ruling 10: a ledger already locked by daily_close_unverified gets NO release here.
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)
        h = FeeHarness(self, taipei(day1, 9, 30))
        h.enable_book_and_strategy()
        h.seal_day(day1)
        # Lock it via an unproven in-memory fee tamper (no schedule).
        with h.engine.lock:
            h.engine.fees = FeeSchedule.taiwan(futures_fee_per_contract=D('99'))
            compact_daily_state(h.engine)
        self.assertIn('daily_close_unverified', h.engine.state.issues)
        self.assertTrue(h.engine.state.daily_account_closes[0].invalidated)
        # Even after saving a valid fee / restarting on next day, daily_close_unverified stays locked!
        h.clock.value = taipei(day2, 9, 5)
        h.start()
        self.assertIn('daily_close_unverified', h.engine.state.issues)
        self.assertTrue(h.engine.state.daily_account_closes[0].invalidated)
        with self.assertRaises(DomainError) as caught:
            daily_close_evidence(h.engine, day2)
        self.assertEqual(caught.exception.code, 'daily_close_unverified')

    def test_ledger_correction_prior_closes_and_baseline_across_rate_change(self):
        from quantlab.trading.application.ledger_correction_projection import _prior_closes
        from quantlab.trading.application.ledger_correction_state import _correction_calendar, _prepare

        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)
        h = FeeHarness(self, taipei(day1, 9, 30))
        h.enable_book_and_strategy()
        self.assertTrue(h.save_fees(tmf=24).accepted)
        h.seal_day(day1)
        # Advance to Day 2 (active rate = 24, Day 1 sealed with 30), before Day 2 baseline is consumed.
        h.clock.value = taipei(day2, 9, 5)
        h.refresh()
        synchronize_session(h.engine)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('24'))
        cal = automatic_day_calendar(h.engine.calendar, (h.spec,))
        calendars = {h.alias: _correction_calendar(h.engine, h.alias)}
        # With fee_timeline attached, ledger-correction side recognizes Day 1's close sealed under 30!
        prior = _prior_closes(
            h.engine.state,
            h.engine.catalog,
            h.engine.fees,
            cal,
            calendars,
            h.clock.now(),
            fee_timeline=h.engine.fee_timeline,
            mxf_fee_per_contract=h.engine.mxf_fee_per_contract,
        )
        self.assertEqual(len(prior), 1)
        self.assertEqual(prior[0].trade_date, day1)
        prepared, has_baseline = _prepare(h.engine, h.engine.state, cal, calendars, h.clock.now())
        self.assertTrue(has_baseline)
        self.assertIsNotNone(prepared.automatic_daily_evidence)
        self.assertEqual(prepared.automatic_daily_evidence.fee_fingerprint, prior[0].fee_fingerprint)
        # Without fee_timeline (absent/unproven), ledger-correction side falls back to current fees and rejects Day 1!
        no_timeline = _prior_closes(h.engine.state, h.engine.catalog, h.engine.fees, cal, calendars, h.clock.now())
        self.assertEqual(no_timeline, ())

    def test_ui_settings_fee_panel_dashboard_note_fit_1366x768_and_old_ipc_decode(self):
        # 1. Old recorded IPC payloads without new optional fields still decode cleanly.
        old_cmd = UiCommand(UiAction.SAVE_AND_CONNECT_SINOPAC, 5, sinopac_settings=SinopacConnectionSettings())
        raw_cmd = json.loads(dumps(old_cmd))
        raw_cmd['fields'].pop('cancel_pending_fees', None)
        self.assertEqual(loads(json.dumps(raw_cmd)), old_cmd)

        old_view = SinopacConnectionView(revision=2, phase='CONNECTED', environment=SIM)
        raw_view = json.loads(dumps(old_view))
        for key in ('pending_fees', 'fee_schedule_error', 'fee_changed_today'):
            raw_view['fields'].pop(key, None)
        self.assertEqual(loads(json.dumps(raw_view)), old_view)

        # 2. UI Settings panel + Overview Dashboard rate-change-day sentence at 1366x768.
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from desktop_app.strings.catalog import ui_text
        from tests import test_sinopac_window_ui as sinopac
        from tests.test_sinopac_panel_ui import connected_view

        app = QApplication.instance() or QApplication([])
        case = sinopac.SinopacWindowUiTests()
        case.app = app
        case.setUp()
        self.addCleanup(case.tearDown)
        window = case.window
        window.resize(1366, 768)
        window.show()

        pending = PendingFeeView(
            effective_day=date(2026, 11, 3),
            fee_discount=D('0.6'),
            minimum_fee=D('15'),
            tmf_fee_per_contract=D('25'),
            mxf_fee_per_contract=D('38'),
            fee_version='v-next',
        )
        view_with_pending = replace(connected_view(revision=5), pending_fees=pending, fee_changed_today=True)
        state = replace(window.state, version=window.state.version + 1, sinopac_connection=view_with_pending)
        case.facade.state = state
        window.apply_state(state)
        window.settings_tabs.open('fees')
        app.processEvents()

        panel = window.broker_panel
        self.assertIn('1', panel.fee_current.text())
        self.assertIn('2026-11-03', panel.fee_pending.text())
        self.assertIn('0.6', panel.fee_pending.text())
        self.assertIn('策略研究證據', panel.fee_research_note.text())
        self.assertTrue(panel.fee_research_note.isVisibleTo(window))
        self.assertTrue(panel.fee_change_note.isVisibleTo(window))
        self.assertIn('舊費率', panel.fee_change_note.text())
        self.assertTrue(panel.fee_cancel.isVisibleTo(window))
        self.assertTrue(panel.fee_cancel.isEnabled())

        # Verify Overview dashboard also shows the one-sentence rate-change-day note.
        window.navigation.setCurrentRow(0)
        app.processEvents()
        self.assertTrue(window.dashboard.fee_change_note.isVisibleTo(window))
        self.assertEqual(window.dashboard.fee_change_note.text(), ui_text('ux2.settings.fees_changed_today'))

        # Verify 1366x768 fit & no horizontal scrollbar on Fees tab with pending + cancel + rate-change note visible.
        window.settings_tabs.open('fees')
        app.processEvents()
        page = window.pages.widget(5)
        self.assertEqual(page.horizontalScrollBar().maximum(), 0)
        shown = window.settings_tabs.widget.currentWidget()
        self.assertLessEqual(panel.fee_cancel.mapTo(shown, QPoint(panel.fee_cancel.width(), 0)).x(), shown.width())
        self.assertLess(panel.fee_cancel.mapTo(shown, QPoint(0, 0)).y(), panel.fee_save.mapTo(shown, QPoint(0, 0)).y())
        bottom = panel.fee_cancel.mapTo(page.viewport(), QPoint(0, panel.fee_cancel.height())).y()
        self.assertLessEqual(bottom, page.viewport().height())  # on the first screen

        # Clicking Cancel emits SAVE_AND_CONNECT_SINOPAC with cancel_pending_fees=True.
        QTest.mouseClick(panel.fee_cancel, Qt.MouseButton.LeftButton)
        case.drain()
        last_cmd = case.facade.commands[-1]
        self.assertIs(last_cmd.action, UiAction.SAVE_AND_CONNECT_SINOPAC)
        self.assertTrue(last_cmd.cancel_pending_fees)

        # Point 2: saving values equal to the current active rate while another rate is pending
        # keeps the pending rate AND the screen still clearly shows the pending rate, cancel button, and reminder!
        from quantlab.trading.application.contracts import UiReceipt

        real_view = replace(connected_view(revision=20), pending_fees=pending, fee_changed_today=False)
        state = replace(window.state, version=window.state.version + 1, sinopac_connection=real_view)
        case.facade.state = state
        window.apply_state(state)
        window.settings_tabs.open('fees')
        app.processEvents()

        # Simulate backend keeping pending_fees when SAVE_AND_CONNECT_SINOPAC receives current active fees.
        def backend_keep_pending(command):
            case.facade.commands.append(command)
            cur = case.facade.state.sinopac_connection
            next_view = replace(
                cur,
                revision=cur.revision + 1,
                phase='CONNECTED',
                settings=cur.settings,
                pending_fees=cur.pending_fees,
            )
            case.facade.state = replace(case.facade.state, version=case.facade.state.version + 1, sinopac_connection=next_view)
            return UiReceipt(True, 'connection_pending', '')

        orig_execute = case.facade.execute
        case.facade.execute = backend_keep_pending
        try:
            # Case A: plain reconnect on Connection tab (sends current active rate) keeps pending visible + cancelable.
            window.settings_tabs.open('connection')
            app.processEvents()
            QTest.mouseClick(panel.save_connect, Qt.MouseButton.LeftButton)
            case.drain()
            window.settings_tabs.open('fees')
            app.processEvents()
            self.assertIn('2026-11-03', panel.fee_pending.text())
            self.assertIn('0.6', panel.fee_pending.text())
            self.assertTrue(panel.fee_cancel.isVisibleTo(window))
            self.assertTrue(panel.fee_cancel.isEnabled())

            # Case B: owner types the current active rate (1, 20, 30, 40) on Fees tab and clicks Save Fees.
            for widget, val in (
                (panel.fee_discount, str(real_view.settings.fee_discount)),
                (panel.minimum_fee, str(real_view.settings.minimum_fee)),
                (panel.tmf_fee, str(real_view.settings.tmf_fee_per_contract)),
                (panel.mxf_fee, str(real_view.settings.mxf_fee_per_contract)),
            ):
                widget.setFocus()
                widget.selectAll()
                QTest.keyClicks(widget, val)
            app.processEvents()
            QTest.mouseClick(panel.fee_save, Qt.MouseButton.LeftButton)
            case.drain()
            self.assertFalse(case.facade.commands[-1].cancel_pending_fees)
            self.assertIn('2026-11-03', panel.fee_pending.text())
            self.assertIn('0.6', panel.fee_pending.text())
            self.assertTrue(panel.fee_cancel.isVisibleTo(window))
            self.assertTrue(panel.fee_cancel.isEnabled())
            self.assertIn(ui_text('ux2.settings.fees_pending_kept'), panel.fee_status.text())
            self.assertEqual(panel.fee_discount.text(), '0.6')
        finally:
            case.facade.execute = orig_execute


if __name__ == '__main__':
    unittest.main()
