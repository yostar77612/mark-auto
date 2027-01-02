"""M15-B G1/G2/G3 tests going through real runtime.sinopac_resources.generated_resources (fake SDK only)."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.application import automatic
from quantlab.trading.application.automatic_baseline import confirm_automatic_baseline
from quantlab.trading.application.contracts import SettingsForm, StrategyForm, UiAction, UiCommand
from quantlab.trading.application.daily_closes import SOURCE_ID, daily_close_evidence, observe_daily_closes
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import synchronize_session
from quantlab.trading.application.workflows import observed_since, run_research
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderPlan, Side
from quantlab.trading.domain.strategy import CompletedBar, StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import sinopac_resources
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_classification import load_classification
from quantlab.trading.runtime.stock_maintenance import StockMaintenanceStore
from test_m11a_mxf_platform import sdk_future
from test_m15b_fee_lifecycle import FakeClock, FeeTestBroker, taipei
from test_m15b_fee_protection import _minute_bars_for_exit
from test_market_session import FakeSecrets
from test_trading_adapters import instrument
from test_trading_sdk_facade import Unit
from tests.market_time_fixtures import wall_clock, wall_ns

SIM = Environment.BROKER_SIMULATION
UTC = timezone.utc
MON, TUE, WED, THU = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)
STOCK_HTML = b'Date Stock Updated:2026/11/02<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'


class GeneratedResourcesBroker(FeeTestBroker):
    """Fake SDK providing full TMF/MXF/2330 contract metadata so real generated_resources runs unmodified."""

    def __init__(self, spec, clock: FakeClock, *, with_stock: bool = False):
        super().__init__(spec, clock)
        self.tmf_near = sdk_future('TMFL6', 'TMF', '202612', date(2026, 12, 16), 10, lower=18000, upper=22000)
        self.tmf_next = sdk_future('TMFA7', 'TMF', '202701', date(2027, 1, 20), 10, lower=18000, upper=22000)
        self.mxf_near = sdk_future('MXFL6', 'MXF', '202612', date(2026, 12, 16), 50, lower=18000, upper=22000)
        self.mxf_next = sdk_future('MXFA7', 'MXF', '202701', date(2027, 1, 20), 50, lower=18000, upper=22000)
        self.stock_item = SimpleNamespace(
            code='2330',
            security_type='STK',
            exchange='TSE',
            region='TW',
            currency='TWD',
            trading_suspended=False,
            unit=1000,
            limit_down=90,
            limit_up=110,
            name='TSMC',
        )
        self.item = self.tmf_near
        self.info = self.tmf_near
        self._fut_rows = (self.tmf_near, self.tmf_next, self.mxf_near, self.mxf_next)
        self._by_code = {row.code: row for row in self._fut_rows}
        self._by_code['2330'] = self.stock_item
        self._by_code['IX0001'] = SimpleNamespace(code='IX0001', security_type='IND', exchange='TSE', region='TW', target_code=None, name='TAIEX')
        self._by_code['IX0043'] = SimpleNamespace(code='IX0043', security_type='IND', exchange='OTC', region='TW', target_code=None, name='OTC')
        self._contracts = SimpleNamespace(
            get=lambda code: self._by_code.get(code),
            info=lambda item: self._by_code.get(item.code, item),
            list=lambda kind: list(self._fut_rows) if kind == 'FUT' else [row for row in self._by_code.values() if row.security_type == kind],
        )
        if with_stock:
            self.stock_account = SimpleNamespace(account_type='S', broker_id='FAKE', account_id='stock-offline', signed=True)
            self._accounts = [self.account, self.stock_account]
        else:
            self._accounts = [row for row in self._accounts if row.account_type == 'F']

    def emit_quote(self, price=None):
        price = self.price if price is None else int(price)
        self.price = price
        stamp = wall_clock(self.clock.now())
        subscribed = {code for code, _ in self.topics}
        bidask_cb = self.callbacks.get('bidask_fop')
        tick_cb = self.callbacks.get('fop')
        for row in self._fut_rows:
            if subscribed and row.code not in subscribed:
                continue
            if bidask_cb is not None:
                bidask_cb(
                    'TAIFEX',
                    SimpleNamespace(
                        code=row.code,
                        datetime=stamp,
                        simtrade=False,
                        bid_price=[D(price - 1)],
                        ask_price=[D(price + 1)],
                        bid_volume=[1],
                        ask_volume=[1],
                    ),
                )
            if tick_cb is not None:
                tick_cb(
                    'TAIFEX',
                    SimpleNamespace(
                        code=row.code,
                        datetime=stamp,
                        simtrade=False,
                        close=D(price),
                        volume=1,
                    ),
                )
        stk_ba = self.callbacks.get('bidask_stk')
        stk_tick = self.callbacks.get('stk')
        if stk_ba is not None and (not subscribed or '2330' in subscribed):
            stk_ba(
                'TSE',
                SimpleNamespace(
                    code='2330',
                    datetime=stamp,
                    simtrade=False,
                    bid_price=[D('100')],
                    ask_price=[D('100.5')],
                    bid_volume=[10],
                    ask_volume=[10],
                ),
            )
        if stk_tick is not None and (not subscribed or '2330' in subscribed):
            stk_tick(
                'TSE',
                SimpleNamespace(
                    code='2330',
                    datetime=stamp,
                    simtrade=False,
                    close=D('100'),
                    volume=10,
                ),
            )

    def snapshots(self, contracts, timeout=30000, cb=None):
        stamp = wall_ns(self.clock.now())
        rows = []
        for item in contracts:
            if item.code == '2330':
                rows.append(SimpleNamespace(code='2330', ts=stamp, buy_price=100.0, sell_price=100.5, close=100.0))
            else:
                rows.append(SimpleNamespace(code=item.code, ts=stamp, buy_price=self.price - 1, sell_price=self.price + 1, close=self.price))
        return rows

    def list_positions(self, account=None, unit=None, timeout=30000, cb=None):
        if account is not None and getattr(account, 'account_type', 'F') == 'S':
            return []
        return super().list_positions(account=account, unit=unit, timeout=timeout, cb=cb)


class ProductionFeeHarness:
    """Real RuntimeBundle + SinopacConnection + ManualRuntime + generated_resources (resource_factory=None)."""

    def __init__(self, test: unittest.TestCase, start_moment: datetime, *, with_stock: bool = False):
        self.test = test
        self.temp = TemporaryDirectory()
        test.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock = FakeClock(start_moment)
        self.calendar = built_in_calendar()
        self.with_stock = with_stock
        self.spec = replace(
            instrument(Market.INDEX_FUTURE),
            instrument_id='TMF:202612',
            underlying='TMF',
            delivery_month='202612',
            expiry=date(2026, 12, 16),
            margin=D('35050'),
            calendar_id=self.calendar.calendar_id,
        )
        self.sdk = GeneratedResourcesBroker(self.spec, self.clock, with_stock=with_stock)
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
        self.generated_calls = 0
        orig_gen = sinopac_resources.generated_resources

        def tracked_generated(owner, account_ref, *, include_next=False):
            self.generated_calls += 1
            return orig_gen(owner, account_ref, include_next=include_next)

        p_gen = patch.object(sinopac_resources, 'generated_resources', side_effect=tracked_generated)
        p_cls = patch.object(
            sinopac_resources,
            'load_classification',
            side_effect=lambda code, ex, now: load_classification(code, ex, now, opener=lambda *a, **k: BytesIO(STOCK_HTML)),
        )
        p_gen.start()
        p_cls.start()
        test.addCleanup(p_gen.stop)
        test.addCleanup(p_cls.stop)

        self.bundle = None
        self.alias = ''
        self.stock_alias = ''
        self.start()

    @staticmethod
    def _safe_close(bundle):
        if not bundle.closing:
            bundle.close()

    def start_unconnected(self):
        if self.bundle is not None:
            self.bundle.close()
        self.bundle = build_runtime(
            RuntimeLaunch(self.root, SIM, account_ref='sinopac-pending', sinopac=True),
            sinopac_factory=lambda env: ShioajiSDKFacade(self.sdk, self.module, environment=env),
            secret_resolver=self.secrets,
            resource_factory=None,
            sinopac_clock=self.clock,
        )
        self.test.addCleanup(self._safe_close, self.bundle)
        return self.bundle.sinopac_connection

    def start(self, *, set_expiry: bool = True):
        owner = self.start_unconnected()
        view = owner.snapshot()
        settings = replace(view.settings, api_key_expires_on=date(2027, 12, 31)) if set_expiry else view.settings
        receipt = self._exec_sinopac(settings)
        self.test.assertTrue(receipt.accepted, receipt)
        view = owner.snapshot()
        self.test.assertEqual(view.phase, 'CONNECTED', f'error_code={view.error_code}')
        self.alias = next(row.alias for row in view.accounts if row.market is Market.INDEX_FUTURE)
        self.stock_alias = next((row.alias for row in view.accounts if row.market is Market.STOCK), '')
        wanted = tuple(sorted((self.alias, self.stock_alias))) if self.with_stock else (self.alias,)
        if tuple(sorted(owner.selected)) != wanted:
            cmd = UiCommand(
                UiAction.SELECT_SINOPAC_ACCOUNTS,
                self.bundle.snapshot().version,
                sinopac_accounts=wanted,
                connection_revision=view.revision,
                connection_generation=view.generation,
            )
            sel = self.bundle.execute(cmd)
            self.test.assertTrue(sel.accepted, sel)
            owner.worker.join(3)
        self.refresh()
        return owner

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

    @property
    def engine(self):
        return self.bundle.engine

    def refresh(self, *, emit_quote: bool = True):
        adapter_before = self.bundle.manual_runtime.adapter
        if emit_quote and adapter_before is not None and self.sdk.callbacks.get('fop') is not None:
            self.sdk.emit_quote(self.sdk.price)
        self.bundle.manual_runtime.refresh()
        self.test.assertEqual(self.bundle.manual_runtime.error, '')
        if emit_quote and self.sdk.callbacks.get('fop') is not None:
            if adapter_before is not None and self.bundle.manual_runtime.adapter is not adapter_before:
                self.clock.value += timedelta(seconds=3)
            self.sdk.emit_quote(self.sdk.price)
            self.bundle.manual_runtime.pump_quotes(self.engine)

    def setup_futures_book(self, capital: D = D('95000')):
        r_set = self.bundle.execute(UiCommand(UiAction.SAVE_SETTINGS, self.bundle.snapshot().version, settings=SettingsForm(D('5000'), capital, D('0.02'))))
        self.test.assertTrue(r_set.accepted, r_set)
        sc = self.bundle.snapshot(self.alias).manual.scope
        r_book = self.bundle.execute(
            UiCommand(
                UiAction.ENABLE_MANUAL_BOOK,
                self.bundle.snapshot().version,
                environment=SIM,
                account_ref=self.alias,
                context_id='sinopac-simulation',
                context_epoch=0,
                connection_generation=sc.connection_generation,
                connection_revision=sc.connection_revision,
                manual_book=ManualBookForm(sc, capital, True),
            )
        )
        self.test.assertTrue(r_book.accepted, r_book)
        if self.with_stock and self.stock_alias:
            sc_stk = self.bundle.snapshot(self.stock_alias).manual.scope
            r_stk = self.bundle.execute(
                UiCommand(
                    UiAction.ENABLE_MANUAL_BOOK,
                    self.bundle.snapshot().version,
                    environment=SIM,
                    account_ref=self.stock_alias,
                    context_id='sinopac-simulation',
                    context_epoch=0,
                    connection_generation=sc_stk.connection_generation,
                    connection_revision=sc_stk.connection_revision,
                    manual_book=ManualBookForm(sc_stk, D('5000'), True),
                )
            )
            self.test.assertTrue(r_stk.accepted, r_stk)

    def deploy_tmf_strategy(
        self,
        *,
        name: str = 'TMF Prod',
        kind: HoldingKind = HoldingKind.CUSTOM,
        min_days: int = 0,
        max_days: int = 5,
        structured: bool = False,
    ) -> str:
        draft_json = ''
        rule_kind = 'MA_CROSS'
        if structured:
            rule_kind = 'STRUCTURED_JSON'
            draft_json = json.dumps(
                {
                    'schema_version': 2,
                    'strategy_id': 'draft-tmf',
                    'version': 1,
                    'market': 'INDEX_FUTURE',
                    'holding_policy': {
                        'kind': kind.value,
                        'min_days': min_days,
                        'max_days': max_days,
                        'night_enabled': False,
                        'expiry_action': 'EXIT',
                    },
                    'bar_interval': '5m',
                    'direction': 'LONG_ONLY',
                    'entry': [{'field': 'close', 'operator': 'GT', 'value': '20050'}],
                    'exit': [{'field': 'close', 'operator': 'LT', 'value': '20000'}],
                    'cost_version': self.engine.fees.version,
                    'risk_ref': self.engine.risk().policy.version,
                }
            )
        form = StrategyForm(
            name,
            Market.INDEX_FUTURE,
            kind,
            min_days,
            max_days,
            Side.BUY,
            self.spec.instrument_id,
            self.alias,
            SIM,
            D('60000'),
            D('0.02'),
            rule_kind,
            draft_json=draft_json,
        )
        params = StrategyParameters('5m', D('0.004'), D('60000'), contracts=1, instrument_rule='TMF_NEAR')
        sr = self.bundle.execute(UiCommand(UiAction.CREATE_TYPED_STRATEGY, self.bundle.snapshot().version, strategy=form, strategy_parameters=params))
        self.test.assertTrue(sr.accepted, sr)
        ref = sr.reference
        spec = self.engine.catalog.resolve(self.spec.instrument_id)
        since = observed_since(self.engine, spec)
        needed = max(max_days + 6, 16)
        span = timedelta(minutes=6 * needed + 5)
        if self.clock.now() < since + span:
            self.clock.value = since + span
            self.refresh()
        bars = tuple(
            CompletedBar(
                since + timedelta(minutes=6 * i),
                since + timedelta(minutes=6 * i + 5),
                since + timedelta(minutes=6 * i + 5),
                D('19980') + D((i % 12) * 10),
                D('19985') + D((i % 12) * 10),
                10,
                high=D('19985') + D((i % 12) * 10),
                low=D('19980') + D((i % 12) * 10),
            )
            for i in range(needed)
        )
        with self.engine.lock:
            self.engine.history[self.spec.instrument_id] = bars
            self.engine.validate_strategy(ref)
            self.engine.research_runner = None
            run_research(self.engine, ref, bars)
            self.engine.deploy(ref)
        return ref

    def resume_automatic(self, *, price: D = D('20000'), capital: D = D('95000')):
        self.sdk.price = int(price)
        self.refresh()
        synchronize_session(self.engine)
        view = self.bundle.snapshot(self.alias).manual
        if view.halted:
            sc = view.scope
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
                    manual_book=ManualBookForm(sc, capital, True),
                )
            )
            self.test.assertTrue(res.accepted, res)
            self.refresh()
            view = self.bundle.snapshot(self.alias).manual
        if view.test_status != 'PASSED':
            sc = view.scope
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
            form = ManualOrderForm(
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
            send = self.bundle.execute(
                UiCommand(
                    UiAction.TEST_SIM_ORDER,
                    self.bundle.snapshot().version,
                    environment=SIM,
                    account_ref=self.alias,
                    context_id='sinopac-simulation',
                    context_epoch=0,
                    connection_generation=preview.scope.connection_generation,
                    connection_revision=preview.scope.connection_revision,
                    manual_order=form,
                )
            )
            self.test.assertTrue(send.accepted, send)
            self.clock.value += timedelta(seconds=2)
            self.refresh()
        from quantlab.trading.application.preflight import record_preflight
        from quantlab.trading.runtime.preflight import sinopac_preflight_facts

        facts = sinopac_preflight_facts(self.bundle, self.alias)
        with self.engine.lock:
            record_preflight(self.engine, self.alias, facts)
        r = self.bundle.execute(UiCommand(UiAction.AUTO_RECONCILE, self.bundle.snapshot().version, environment=SIM, account_ref=self.alias))
        self.test.assertTrue(r.accepted, r)
        r2 = self.bundle.execute(UiCommand(UiAction.AUTO_RESUME, self.bundle.snapshot().version, environment=SIM, account_ref=self.alias))
        self.test.assertTrue(r2.accepted, r2)

    def open_managed_lot(self, strategy_ref: str, *, entry_price: D = D('20000'), stop_price: D = D('19950')):
        sid, ver_text = strategy_ref.split(':')
        ver = int(ver_text)
        self.sdk.price = int(entry_price)
        self.refresh()
        record = self.engine.strategy(strategy_ref)
        now = self.clock.now()
        plan = OrderPlan(
            f'entry-{sid}-{len(self.engine.state.orders) + 1}',
            self.alias,
            SIM,
            self.spec.instrument_id,
            sid,
            ver,
            Side.BUY,
            1,
            self.spec.unit,
            entry_price,
            stop_price,
            False,
            now,
            now + timedelta(seconds=30),
            self.engine.state.version,
        )
        with self.engine.lock:
            self.engine.submit(plan, record.policy, f'auto:{sid}:{ver}:{self.spec.instrument_id}:5m:{now.isoformat()}')
        self.sdk.fill_all(entry_price)
        self.clock.value += timedelta(seconds=2)
        self.refresh()
        return next(row for row in self.engine.state.positions if row.quantity > 0 and row.strategy_id == sid)

    def seal_day(self, day: date, price: D = D('20000')):
        self.sdk.price = int(price)
        if self.with_stock and self.stock_alias:
            stock_spec = self.engine.catalog.resolve('TWSE:2330')
            stk_session = calendar_for_instrument(self.calendar, stock_spec).day_session(day)
            self.clock.value = stk_session.closes_at
            self.refresh()
            stk_bar = LiveBar('TWSE:2330', stk_session.opens_at, stk_session.closes_at, day, 'DAY', D('100'), D('100'), D('100'), D('100'), 10, final=True)
            observe_daily_closes(self.engine, (stk_bar,))
            self.clock.value = stk_session.closes_at + timedelta(seconds=2)
            self.refresh()
            observe_daily_closes(self.engine, (stk_bar,))
        session = calendar_for_instrument(self.calendar, self.spec).day_session(day)
        self.clock.value = session.closes_at
        self.refresh()
        bar = LiveBar(self.spec.instrument_id, session.opens_at, session.closes_at, day, 'DAY', price, price, price, price, 10, final=True)
        observe_daily_closes(self.engine, (bar,))
        self.clock.value = session.closes_at + timedelta(seconds=2)
        self.refresh()
        observe_daily_closes(self.engine, (bar,))
        return next(row for row in self.engine.state.daily_account_closes if row.trade_date == day and row.account_ref == self.alias)

    def confirm_next_day(self, day: date, price: D = D('20000')):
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


class M15bGeneratedResourcesG1G2G3Tests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_g1_unreadable_or_invalid_maintenance_never_stops_generated_resources_refresh_or_stop_exit(self):
        def damage_truncated(root: Path):
            (root / 'stock_maintenance.json').write_text('{', encoding='utf-8')

        def damage_cost_inputs(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['cost_inputs_v1'] = {'bad': 'schema'}
            store.save(body)

        def damage_hash(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['cost_schedule_v1'][0]['row_hash'] = '0' * 64
            store.save(body)

        def damage_versions(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['cost_versions_v1'] = []
            store.save(body)

        def damage_key_expiry(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['key_expiry_dates_v1'] = {'MarkAuto/v2/broker/sinopac': 'not-a-date'}
            store.save(body)

        cases = (
            ('truncated', damage_truncated, 'settings_unavailable'),
            ('bad_cost_inputs', damage_cost_inputs, 'fee_schedule_invalid'),
            ('bad_hash', damage_hash, 'fee_schedule_invalid'),
            ('bad_cost_versions', damage_versions, 'fee_schedule_invalid'),
            ('bad_key_expiry', damage_key_expiry, 'validation_failed'),
        )
        for label, corrupt, expected_entry_code in cases:
            with self.subTest(case=label):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                self.assertGreater(h.generated_calls, 0)
                h.setup_futures_book()
                self.assertTrue(h.save_fees(tmf=24).accepted)
                ref = h.deploy_tmf_strategy(name='G1 Stop', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                h.resume_automatic()
                lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
                self.assertEqual(h.sdk.list_positions()[0].quantity, 1)

                corrupt(h.root)
                calls_before = h.generated_calls
                # Advance 6 minutes past the 5-minute capability TTL so ManualRuntime renews via generated_resources.
                h.clock.value += timedelta(minutes=6)
                h.sdk.price = 19900
                h.refresh()
                self.assertGreater(h.generated_calls, calls_before, 'must exercise real generated_resources renewal')
                self.assertEqual(h.bundle.manual_runtime.error, '')
                if label == 'bad_key_expiry':
                    self.assertFalse(h.engine.fee_schedule_unreadable)
                    self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
                else:
                    self.assertTrue(h.engine.fee_schedule_unreadable)
                    self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, 'fee_schedule_invalid')

                with self.assertRaises(DomainError) as refused:
                    h.engine.assert_automatic_maintenance()
                self.assertEqual(refused.exception.code, expected_entry_code)

                before_orders = len(h.sdk.trades)
                h.bundle.pump()
                self.assertEqual(len(h.sdk.trades), before_orders + 1)
                exit_order = h.engine.state.orders[-1]
                self.assertTrue(exit_order.plan.reduce_only)
                self.assertEqual(exit_order.plan.exit_lot_id, lot.lot_id)
                self.assertIn(expected_entry_code, h.bundle.snapshot(h.alias).automatic.reasons)
                self.assertFalse(h.engine.storage_failed)

                # Fill the stop exit and confirm broker and ledger positions are both flat.
                h.sdk.fill_all(D('19900'))
                h.clock.value += timedelta(seconds=2)
                h.refresh()
                self.assertEqual(h.sdk.list_positions(), [])
                self.assertEqual(sum(row.quantity for row in h.engine.state.positions), 0)

    def test_g1_old_installation_without_schedule_still_sends_stop_exit_when_maintenance_corrupt(self):
        for label, corrupt in (
            ('truncated', lambda root: (root / 'stock_maintenance.json').write_text('{', encoding='utf-8')),
            (
                'bad_cost_inputs',
                lambda root: StockMaintenanceStore(root).store.save({'cost_inputs_v1': {'discount': 'bad'}}),
            ),
        ):
            with self.subTest(case=label):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                h.setup_futures_book()
                # Confirm old installation: no fee schedule and no fee mirror key in settings.json.
                pref_body = json.loads((h.root / 'settings.json').read_text(encoding='utf-8'))['settings']
                self.assertNotIn('sinopac_fee_mirror_v1', pref_body)
                self.assertNotIn('cost_schedule_v1', StockMaintenanceStore(h.root).store.load())

                ref = h.deploy_tmf_strategy(name='Old User Stop', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                h.resume_automatic()
                lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))

                corrupt(h.root)
                calls_before = h.generated_calls
                h.clock.value += timedelta(minutes=6)
                h.sdk.price = 19900
                h.refresh()
                self.assertGreater(h.generated_calls, calls_before)
                self.assertEqual(h.bundle.manual_runtime.error, '')
                self.assertTrue(h.engine.fee_schedule_unreadable)

                before_orders = len(h.sdk.trades)
                h.bundle.pump()
                self.assertEqual(len(h.sdk.trades), before_orders + 1)
                self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
                self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

    def test_g1_forced_expiry_and_strategy_exits_plus_restart_connect_with_truncated_file(self):
        # 1. Forced intraday exit at 13:35 after truncating stock_maintenance.json and renewing via generated_resources.
        h = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h.setup_futures_book()
        self.assertTrue(h.save_fees(tmf=22).accepted)
        ref = h.deploy_tmf_strategy(name='G1 Forced', kind=HoldingKind.INTRADAY, min_days=0, max_days=0)
        h.resume_automatic()
        lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
        (h.root / 'stock_maintenance.json').write_text('{', encoding='utf-8')
        calls_before = h.generated_calls
        h.clock.value = taipei(MON, 13, 35)
        h.sdk.price = 20000
        h.refresh()
        self.assertGreater(h.generated_calls, calls_before)
        before = len(h.sdk.trades)
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before + 1)
        self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

        # 2. Bad cost_inputs_v1: strategy signal exit runs, new entry waits without pausing, AUTO_RESUME still works.
        h2 = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h2.setup_futures_book()
        self.assertTrue(h2.save_fees(tmf=22).accepted)
        ref2 = h2.deploy_tmf_strategy(name='G1 Signal', kind=HoldingKind.CUSTOM, min_days=0, max_days=5, structured=True)
        h2.resume_automatic()
        lot2 = h2.open_managed_lot(ref2, entry_price=D('20000'), stop_price=D('19950'))
        base_now = taipei(MON, 11, 20)
        high_bars = tuple(
            CompletedBar(
                base_now - timedelta(minutes=5 * (10 - i)),
                base_now - timedelta(minutes=5 * (9 - i)),
                base_now - timedelta(minutes=5 * (9 - i)),
                D('20100'),
                D('20100'),
                10,
            )
            for i in range(10)
        )
        with h2.engine.lock:
            h2.engine.history[h2.spec.instrument_id] = high_bars
        store2 = StockMaintenanceStore(h2.root).store
        body2 = store2.load()
        body2['cost_inputs_v1'] = {'discount': 'invalid'}
        store2.save(body2)
        h2.clock.value = base_now + timedelta(minutes=10)
        h2.sdk.price = 19980
        h2.refresh()
        self.assertEqual(h2.bundle.sinopac_connection.settings_error, '')
        self.assertEqual(h2.bundle.sinopac_connection.fee_schedule_error, 'fee_schedule_invalid')
        before2 = len(h2.sdk.trades)
        automatic.on_completed_bars(h2.engine, _minute_bars_for_exit(h2, h2.clock.now(), low_close=D('19980')))
        self.assertEqual(len(h2.sdk.trades), before2 + 1)
        self.assertEqual(h2.engine.state.orders[-1].plan.exit_lot_id, lot2.lot_id)
        self.assertFalse(h2.engine.state.automatic.auto_paused)

        h2.sdk.fill_all(D('19980'))
        h2.clock.value = base_now + timedelta(minutes=15)
        h2.sdk.price = 20500
        h2.refresh()
        before_entry = len(h2.sdk.trades)
        automatic.on_completed_bars(h2.engine, _minute_bars_for_exit(h2, h2.clock.now(), low_close=D('20500')))
        self.assertEqual(len(h2.sdk.trades), before_entry)
        self.assertFalse(h2.engine.state.automatic.auto_paused)
        resume_res = h2.bundle.execute(UiCommand(UiAction.AUTO_RESUME, h2.bundle.snapshot().version, environment=SIM, account_ref=h2.alias))
        self.assertTrue(resume_res.accepted, resume_res)

        # 3. Truncated stock_maintenance.json + RESTART: connects, keeps G3 mirrored rates, preserves closes, runs stop exit!
        h3 = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h3.setup_futures_book()
        self.assertTrue(h3.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
        h3.seal_day(MON)
        h3.confirm_next_day(TUE)
        ref3 = h3.deploy_tmf_strategy(name='G1 Restart Trunc', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        h3.resume_automatic()
        lot3 = h3.open_managed_lot(ref3, entry_price=D('20000'), stop_price=D('19950'))
        h3.seal_day(TUE)
        h3.bundle.close()
        (h3.root / 'stock_maintenance.json').write_text('{', encoding='utf-8')
        raw_truncated = (h3.root / 'stock_maintenance.json').read_bytes()

        h3.clock.value = taipei(WED, 9, 30)
        h3.start(set_expiry=False)
        self.assertEqual((h3.root / 'stock_maintenance.json').read_bytes(), raw_truncated, 'truncated file preserved')
        self.assertEqual(h3.engine.fees.futures_fee_per_contract, D('20'))
        self.assertEqual(h3.engine.mxf_fee_per_contract, D('32'))
        self.assertTrue(h3.engine.fee_schedule_unreadable)
        self.assertNotIn('daily_close_unverified', h3.engine.state.issues)
        self.assertEqual([(c.trade_date, c.invalidated) for c in h3.engine.state.daily_account_closes], [(MON, False), (TUE, False)])

        h3.sdk.price = 19900
        h3.clock.value += timedelta(seconds=5)
        h3.refresh()
        before3 = len(h3.sdk.trades)
        h3.bundle.pump()
        self.assertEqual(len(h3.sdk.trades), before3 + 1)
        self.assertTrue(h3.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h3.engine.state.orders[-1].plan.exit_lot_id, lot3.lot_id)

    def test_g2_missing_or_schedule_stripped_maintenance_after_schedule_existed_is_damage_not_old_install(self):
        for mode in ('whole_file_deleted', 'schedule_keys_stripped'):
            with self.subTest(mode=mode):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                h.setup_futures_book()
                self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
                h.seal_day(MON)
                h.confirm_next_day(TUE)
                self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
                h.seal_day(TUE)

                maint_path = h.root / 'stock_maintenance.json'
                good_bytes = maint_path.read_bytes()
                h.bundle.close()

                if mode == 'whole_file_deleted':
                    maint_path.unlink()
                else:
                    # Replace with an old-style schedule-less file holding stale cost_inputs_v1 (TMF=30) and NO marker.
                    StockMaintenanceStore(h.root).store.save(
                        {
                            'cost_inputs_v1': {
                                'discount': '1',
                                'minimum_fee': '20',
                                'tmf_fee_per_contract': '30',
                                'slippage_ticks': 1,
                            },
                            'key_expiry_dates_v1': {'MarkAuto/v2/broker/sinopac': '2027-12-31'},
                        }
                    )

                h.clock.value = taipei(WED, 9, 30)
                h.start(set_expiry=False)
                view = h.bundle.sinopac_connection.snapshot()
                self.assertEqual(view.fee_schedule_error, 'fee_schedule_invalid')
                self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
                self.assertTrue(h.engine.fee_schedule_unreadable)
                self.assertIsNone(h.engine.fee_timeline)
                # G3 mirrored rates used, never stale 30 / defaults!
                self.assertEqual(h.engine.fees, FeeSchedule.taiwan(discount=D('0.6'), minimum_fee=D('12'), futures_fee_per_contract=D('20')))
                self.assertEqual(h.engine.mxf_fee_per_contract, D('32'))
                # Neither Mon (30) nor Tue (20) close is invalidated; no daily_close_unverified!
                self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False), (TUE, False)])
                self.assertNotIn('daily_close_unverified', h.engine.state.issues)
                if mode == 'whole_file_deleted':
                    self.assertFalse(maint_path.exists(), 'connecting must not fabricate a schedule-less maintenance file')

                # New automatic entry waits with fee_schedule_invalid (not api_key_expiry_unknown).
                with self.assertRaises(DomainError) as entry_err:
                    h.engine.assert_automatic_maintenance()
                self.assertEqual(entry_err.exception.code, 'fee_schedule_invalid')

                # Saving a new fee change is refused while missing/stripped.
                refused_save = h.save_fees(tmf=25)
                self.assertFalse(refused_save.accepted)
                self.assertEqual(refused_save.code, 'fee_schedule_invalid')

                # Close capture/sealing on Wed is frozen while damaged.
                session_wed = calendar_for_instrument(h.calendar, h.spec).day_session(WED)
                h.clock.value = session_wed.closes_at
                h.refresh()
                bar_wed = LiveBar(
                    h.spec.instrument_id,
                    session_wed.opens_at,
                    session_wed.closes_at,
                    WED,
                    'DAY',
                    D('20000'),
                    D('20000'),
                    D('20000'),
                    D('20000'),
                    10,
                    final=True,
                )
                observe_daily_closes(h.engine, (bar_wed,))
                self.assertEqual([c.trade_date for c in h.engine.state.daily_account_closes], [MON, TUE])

                # Restore original maintenance file and restart -> cleanly recovered, no permanent lock!
                h.bundle.close()
                maint_path.write_bytes(good_bytes)
                h.clock.value = taipei(WED, 9, 30)
                h.start(set_expiry=False)
                restored_view = h.bundle.sinopac_connection.snapshot()
                self.assertEqual(restored_view.fee_schedule_error, '')
                self.assertFalse(h.engine.fee_schedule_unreadable)
                self.assertIsNotNone(h.engine.fee_timeline)
                self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
                self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False), (TUE, False)])
                self.assertNotIn('daily_close_unverified', h.engine.state.issues)
                h.confirm_next_day(WED)
                self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_g3_all_four_mirrored_rates_survive_damage_and_restart_without_writing_maintenance_on_clock(self):
        h = ProductionFeeHarness(self, taipei(MON, 9, 30), with_stock=True)
        h.setup_futures_book()
        # Schedule ALL FOUR fee values to change on Tuesday.
        self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
        maint_path = h.root / 'stock_maintenance.json'
        maint_bytes_monday = maint_path.read_bytes()

        # Verify Monday mirrors Monday's active rates (1, 20, 30, 40) + schedule_existed=True.
        pref_mon = json.loads((h.root / 'settings.json').read_text(encoding='utf-8'))['settings']
        self.assertEqual(
            pref_mon['sinopac_fee_mirror_v1'],
            {
                'discount': '1',
                'minimum_fee': '20',
                'tmf_fee_per_contract': '30',
                'mxf_fee_per_contract': '40',
                'schedule_existed': True,
            },
        )
        # Seal Monday on both accounts before advancing to Tuesday.
        h.seal_day(MON)
        # Advance clock to Tuesday -> all four rates activate via generated_resources!
        h.clock.value = taipei(TUE, 9, 5)
        h.refresh()
        self.assertEqual(h.engine.fees, FeeSchedule.taiwan(discount=D('0.6'), minimum_fee=D('12'), futures_fee_per_contract=D('20')))
        self.assertEqual(h.engine.mxf_fee_per_contract, D('32'))
        # G3: NOTHING is written into stock_maintenance.json because of the clock!
        self.assertEqual(maint_path.read_bytes(), maint_bytes_monday)
        # G3: ALL FOUR active rates are mirrored into settings.json!
        pref_tue = json.loads((h.root / 'settings.json').read_text(encoding='utf-8'))['settings']
        self.assertEqual(
            pref_tue['sinopac_fee_mirror_v1'],
            {
                'discount': '0.6',
                'minimum_fee': '12',
                'tmf_fee_per_contract': '20',
                'mxf_fee_per_contract': '32',
                'schedule_existed': True,
            },
        )
        self.assertEqual(pref_tue['sinopac_connection_v1']['fee_discount'], '0.6')

        # Confirm Tuesday baseline and open a TMF position on Tuesday under TMF=20 -> entry cost is 24.
        h.confirm_next_day(TUE)
        ref = h.deploy_tmf_strategy(name='G3 Cost Check', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        h.resume_automatic()
        lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
        entry_order = next(o for o in h.engine.state.orders if o.order_id == lot.lot_id)
        self.assertEqual(entry_order.costs, D('24'))

        # Corrupt hash chain in stock_maintenance.json (cost_inputs_v1 STILL holds stale 1 / 20 / 30 / 40!) and RESTART!
        h.bundle.close()
        store = StockMaintenanceStore(h.root).store
        body = store.load()
        self.assertEqual(body['cost_inputs_v1']['tmf_fee_per_contract'], '30', 'confirm cost_inputs_v1 is stale')
        body['cost_schedule_v1'][0]['row_hash'] = '0' * 64
        store.save(body)

        h.clock.value = taipei(WED, 9, 30)
        h.start(set_expiry=False)
        self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, 'fee_schedule_invalid')
        self.assertTrue(h.engine.fee_schedule_unreadable)
        # Engine MUST use ALL FOUR mirrored values from settings.json, NEVER stale cost_inputs_v1!
        self.assertEqual(h.engine.fees, FeeSchedule.taiwan(discount=D('0.6'), minimum_fee=D('12'), futures_fee_per_contract=D('20')))
        self.assertEqual(h.engine.mxf_fee_per_contract, D('32'))
        stock_spec = h.engine.catalog.resolve('TWSE:2330')
        mxf_spec = h.engine.catalog.resolve('MXF:202612')
        self.assertEqual(h.engine.fees.transaction(stock_spec, Side.BUY, D('10'), 1), D('12'))  # mirrored minimum_fee=12
        self.assertEqual(h.engine.fees.transaction(stock_spec, Side.BUY, D('100'), 1000), D('86'))  # ceil(100000*0.001425*0.6)=86
        self.assertEqual(h.engine.fees.futures_fee_for(mxf_spec, mxf_fee_per_contract=h.engine.mxf_fee_per_contract), D('32'))

        # Trigger protective stop exit after restart -> exit order cost MUST be 24 (mirrored TMF=20), NEVER 35 (stale 30)!
        h.sdk.price = 19900
        h.clock.value += timedelta(seconds=5)
        h.refresh()
        before_orders = len(h.sdk.trades)
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before_orders + 1)
        h.sdk.fill_all(D('19900'))
        h.clock.value += timedelta(seconds=2)
        h.refresh()
        exit_order = h.engine.state.orders[-1]
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.costs, FeeSchedule.taiwan(futures_fee_per_contract=D('20')).transaction(h.spec, Side.SELL, D('19900'), 1))
        self.assertNotEqual(exit_order.costs, FeeSchedule.taiwan(futures_fee_per_contract=D('30')).transaction(h.spec, Side.SELL, D('19900'), 1))

    def test_g3_tampered_inputs_equal_to_pending_never_activates_pending_rate_early(self):
        h = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h.setup_futures_book()
        self.assertTrue(h.save_fees(tmf=20).accepted)
        h.seal_day(MON)
        h.bundle.close()

        # Tamper cost_inputs_v1 to the pending value 20 before effective day Tuesday.
        store = StockMaintenanceStore(h.root).store
        body = store.load()
        body['cost_inputs_v1'] = dict(body['cost_inputs_v1'], tmf_fee_per_contract='20')
        store.save(body)

        h.clock.value = taipei(MON, 15, 0)
        h.start(set_expiry=False)
        self.assertEqual(h.bundle.sinopac_connection.fee_schedule_error, 'fee_schedule_invalid')
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('30'), 'must use mirrored Monday rate 30, not tampered 20')
        self.assertEqual([c.invalidated for c in h.engine.state.daily_account_closes], [False])
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_clock_before_recorded_day_does_not_undo_saved_schedule(self):
        """Regression guard for M3 mutant (stock_maintenance.py recorded_day floor)."""
        h = ProductionFeeHarness(self, taipei(TUE, 9, 30))
        self.assertTrue(h.save_fees(tmf=22).accepted)  # empty ledger -> immediate on Tue (effective_day=Tue, recorded_day=Tue)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        # Clock set back to Mon (before recorded_day Tue): schedule_state must clamp to recorded_day and keep 22.
        snap = h.bundle.sinopac_connection.maintenance.schedule_state(MON, schedule_expected=True)
        self.assertEqual(snap.error_code, '')
        self.assertEqual(snap.active.tmf_fee_per_contract, D('22'))

    def test_g1_expiry_exit_runs_when_maintenance_truncated_on_expiry_day(self):
        open_day = date(2026, 12, 14)
        roll_day = date(2026, 12, 15)
        expiry_day = date(2026, 12, 16)
        h = ProductionFeeHarness(self, taipei(open_day, 9, 0))
        h.setup_futures_book()
        self.assertTrue(h.save_fees(tmf=20).accepted)
        ref = h.deploy_tmf_strategy(name='G1 Expiry', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        h.resume_automatic()
        lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
        h.seal_day(open_day)
        h.confirm_next_day(roll_day)
        h.seal_day(roll_day)
        h.confirm_next_day(expiry_day)

        # Truncate stock_maintenance.json on expiry day and trigger generated_resources renewal (+6 min).
        (h.root / 'stock_maintenance.json').write_text('{', encoding='utf-8')
        calls_before = h.generated_calls
        h.clock.value = taipei(expiry_day, 12, 50)
        h.sdk.price = 20000
        h.refresh()
        self.assertGreater(h.generated_calls, calls_before)
        self.assertEqual(h.bundle.manual_runtime.error, '')
        self.assertTrue(h.engine.fee_schedule_unreadable)

        before_orders = len(h.sdk.trades)
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before_orders + 1)
        exit_order = h.engine.state.orders[-1]
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.plan.exit_lot_id, lot.lot_id)

    def test_g2_deleted_maintenance_while_running_freezes_closes_and_keeps_mirrored_exits(self):
        h = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h.setup_futures_book()
        self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
        h.seal_day(MON)
        h.confirm_next_day(TUE)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
        ref = h.deploy_tmf_strategy(name='G2 Live Delete', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        h.resume_automatic()
        lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))

        # Delete stock_maintenance.json while running (no restart).
        maint_path = h.root / 'stock_maintenance.json'
        good_bytes = maint_path.read_bytes()
        maint_path.unlink()

        calls_before = h.generated_calls
        h.clock.value += timedelta(minutes=6)
        h.sdk.price = 19900
        h.refresh()
        self.assertGreater(h.generated_calls, calls_before)
        self.assertEqual(h.bundle.manual_runtime.error, '')
        self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, 'fee_schedule_invalid')
        self.assertTrue(h.engine.fee_schedule_unreadable)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
        self.assertEqual(h.engine.mxf_fee_per_contract, D('32'))
        self.assertFalse(maint_path.exists())

        # Stop exit still runs using mirrored TMF=20.
        before_orders = len(h.sdk.trades)
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before_orders + 1)
        h.sdk.fill_all(D('19900'))
        h.clock.value += timedelta(seconds=2)
        h.refresh()
        exit_order = h.engine.state.orders[-1]
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.plan.exit_lot_id, lot.lot_id)
        self.assertEqual(exit_order.costs, FeeSchedule.taiwan(futures_fee_per_contract=D('20')).transaction(h.spec, Side.SELL, D('19900'), 1))

        # Close capture on Tuesday is frozen while deleted.
        session_tue = calendar_for_instrument(h.calendar, h.spec).day_session(TUE)
        h.clock.value = session_tue.closes_at
        h.refresh()
        bar_tue = LiveBar(
            h.spec.instrument_id, session_tue.opens_at, session_tue.closes_at, TUE, 'DAY', D('19900'), D('19900'), D('19900'), D('19900'), 10, final=True
        )
        observe_daily_closes(h.engine, (bar_tue,))
        self.assertEqual([c.trade_date for c in h.engine.state.daily_account_closes], [MON])

        # Restore file in place and renew -> recovers cleanly without restart.
        maint_path.write_bytes(good_bytes)
        h.clock.value += timedelta(minutes=6)
        h.refresh()
        self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
        self.assertFalse(h.engine.fee_schedule_unreadable)
        self.assertIsNotNone(h.engine.fee_timeline)


if __name__ == '__main__':
    unittest.main()
