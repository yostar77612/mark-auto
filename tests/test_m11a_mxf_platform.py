"""M11-A tests: platform MXF recognition, binding, calendar, per-product fees, settings UI, and LIVE/LOCAL guards."""

import ast
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication
import shiboken6

from desktop_app.features.trading.broker_panel import BrokerPanel
from desktop_app.strings.catalog import ui_text
from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.gateway import ShioajiAdapter
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding, SDK_VERSION
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog, ExecutionConfiguration
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.execution import ExecutionService
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm, ManualScope
from quantlab.trading.application.manual_trading import ManualTradingService
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import fee_fingerprint
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings, SinopacConnectionView
from quantlab.trading.application.state import AppState
from quantlab.trading.application.views import snapshot as engine_snapshot
from quantlab.trading.domain.automatic_calendar import TAIPEI, automatic_day_calendar, calendar_for_instrument
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.models import (
    CapabilitySnapshot,
    Environment,
    HoldingKind,
    HoldingPolicy,
    InstrumentSpec,
    Market,
    OrderPlan,
    OrderStatus,
    QuantityUnit,
    Quote,
    Reservation,
    Side,
)
from quantlab.trading.domain.strategy import (
    INDEX_FUTURE_PRODUCTS,
    MXF_CONSERVATIVE_MARGIN,
    TMF_CONSERVATIVE_MARGIN,
    StrategyParameters,
    effective_strategy_spec,
    index_future_product,
    is_index_future_contract,
    is_tmf,
    resolve_near,
    resolve_tmf_near,
    strategy_quantity,
    validate_strategy_parameters,
)
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.build import synthetic_calendar
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.manual_trading import _needs_next_future
from quantlab.trading.runtime.sinopac_resources import _future_binding, generated_resources
from quantlab.trading.runtime.stock_maintenance import StockMaintenanceSettings, StockMaintenanceStore
from test_live_order_guard import GuardJournal
from test_m2_automatic_calendar import DAY_DATES, verified_base
from test_m2_strategy_domain import expiry_calendar
import test_sinopac_connection as connection_tests
import test_trading_adapters as adapter_fixtures
from test_trading_sdk_facade import StrictSDK

D = Decimal
NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
# Exact FeeSchedule.taiwan() identity on main (verified in-workspace): must never drift.
MAIN_TAIWAN_VERSION = 'tw-cost-v2-f84493c23ae6a6dcaca046c1d2506ba05dcc2e3fc0af06016f3820fd108010dc'
MAIN_TAIWAN_FINGERPRINT = '5369a305ce5ae24d3db8b43d88d5ad098f064dd5178562f0677e5aa8013a4ec5'
MAIN_TAIWAN_WIRE = (
    '{"@":"quantlab.trading.domain.costs.FeeSchedule","fields":{'
    '"buy_rate":{"@":"decimal","value":"0.001425"},'
    '"futures_fee_per_contract":{"@":"decimal","value":"30"},'
    '"futures_tax_rate":{"@":"decimal","value":"0.00002"},'
    '"minimum_fee":{"@":"decimal","value":"20"},'
    '"sell_rate":{"@":"decimal","value":"0.001425"},'
    '"sell_tax_rate":{"@":"decimal","value":"0.003"},'
    '"slippage_ticks":1,'
    '"version":"' + MAIN_TAIWAN_VERSION + '"}}'
)


def mxf_spec(
    instrument_id: str = 'MXF:202611',
    *,
    month: str = '202611',
    expiry: date = date(2026, 11, 18),
    margin: Decimal | None = D('175250'),
    exchange: str = 'TAIFEX',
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
        NOW,
        expiry=expiry,
        margin=margin,
        exchange=exchange,
        delivery_month=month,
        tick_rule_id='fixed-MXF-v1',
    )


def tmf_spec(
    instrument_id: str = 'TMF:202611',
    *,
    month: str = '202611',
    expiry: date = date(2026, 11, 18),
    margin: Decimal | None = D('35050'),
) -> InstrumentSpec:
    return InstrumentSpec(
        instrument_id,
        Market.INDEX_FUTURE,
        'TWD',
        QuantityUnit.CONTRACT,
        1,
        D('10'),
        D('1'),
        'TMF',
        'shioaji-1.7.9-generated-v1',
        'shioaji-ContractV2-TMF',
        NOW,
        expiry=expiry,
        margin=margin,
        exchange='TAIFEX',
        delivery_month=month,
        tick_rule_id='fixed-TMF-v1',
    )


def sdk_future(code: str, root: str, month: str, expiry: date, multiplier: int, lower: int = 27000, upper: int = 33000, **changes):
    values = dict(
        code=code,
        security_type='FUT',
        exchange='TAIFEX',
        region='TW',
        target_code=None,
        root=root,
        delivery_month=month,
        delivery_date=expiry,
        multiplier=multiplier,
        tick_basis='fixed',
        tick_rule=None,
        tick=1,
        limit_up=upper,
        limit_down=lower,
    )
    values.update(changes)
    return SimpleNamespace(**values)


class M11aDomainProductAndCalendarTests(unittest.TestCase):
    def test_product_table_constants_and_predicates(self):
        self.assertEqual(set(INDEX_FUTURE_PRODUCTS), {'TMF', 'MXF'})
        self.assertEqual((INDEX_FUTURE_PRODUCTS['TMF'].multiplier, INDEX_FUTURE_PRODUCTS['TMF'].conservative_margin), (D('10'), D('50000')))
        self.assertEqual((INDEX_FUTURE_PRODUCTS['MXF'].multiplier, INDEX_FUTURE_PRODUCTS['MXF'].conservative_margin), (D('50'), D('175250')))
        self.assertEqual(TMF_CONSERVATIVE_MARGIN, D('50000'))
        self.assertEqual(MXF_CONSERVATIVE_MARGIN, D('175250'))
        for name in ('MXF:202611', 'TAIFEX:MXF:202611', 'MXF202611'):
            spec = mxf_spec(name)
            self.assertTrue(is_index_future_contract(spec))
            self.assertFalse(is_tmf(spec))
            self.assertEqual(index_future_product(spec), INDEX_FUTURE_PRODUCTS['MXF'])
        for name in ('TMF:202611', 'TAIFEX:TMF:202611', 'TMF202611'):
            spec = tmf_spec(name)
            self.assertTrue(is_index_future_contract(spec))
            self.assertTrue(is_tmf(spec))
            self.assertEqual(index_future_product(spec), INDEX_FUTURE_PRODUCTS['TMF'])
        for rejected in (
            mxf_spec('TAIFEX:MTX:202611'),
            mxf_spec('MXFR1'),
            mxf_spec('MXFfake202611'),
            mxf_spec('MXF:202611', exchange='OTHER'),
            adapter_fixtures.instrument(Market.STOCK),
            adapter_fixtures.instrument(Market.STOCK_FUTURE),
        ):
            self.assertFalse(is_index_future_contract(rejected))
            self.assertFalse(is_tmf(rejected))
            self.assertIsNone(index_future_product(rejected))

    def test_effective_strategy_spec_fills_conservative_margin_per_product(self):
        mxf_missing = mxf_spec(margin=None)
        self.assertEqual(effective_strategy_spec(mxf_missing).margin, D('175250'))
        mxf_explicit = mxf_spec(margin=D('180000'))
        self.assertIs(effective_strategy_spec(mxf_explicit), mxf_explicit)
        tmf_missing = tmf_spec(margin=None)
        self.assertEqual(effective_strategy_spec(tmf_missing).margin, D('50000'))

    def test_a_broker_expiry_on_a_holiday_rolls_with_the_next_trading_day(self):
        calendar, october = built_in_calendar(), tmf_spec('TMF:202710', month='202710', expiry=date(2027, 10, 20))
        for expiry in (date(2027, 9, 15), date(2027, 9, 16)):  # the third Wednesday is a holiday; the exchange settles on the 16th
            contracts = (tmf_spec('TMF:202709', month='202709', expiry=expiry), october)
            near = [resolve_tmf_near(contracts, calendar, day).instrument_id for day in (date(2027, 9, 1), date(2027, 9, 13), date(2027, 9, 14))]
            self.assertEqual(near, ['TMF:202709', 'TMF:202709', 'TMF:202710'])
        with self.assertRaises(DomainError) as unknown:
            resolve_tmf_near((tmf_spec('TMF:202801', month='202801', expiry=date(2028, 1, 19)),), calendar, date(2027, 12, 20))
        self.assertEqual(unknown.exception.code, 'calendar_missing', 'a date after the verified calendar is still unknown')

    def test_resolve_near_mxf_rolls_on_prior_trading_day_and_blocks_settlement_day(self):
        cal = expiry_calendar()
        mxf_front = mxf_spec('MXF:202611', month='202611', expiry=date(2026, 11, 18))
        mxf_next = mxf_spec('MXF:202612', month='202612', expiry=date(2026, 12, 16))
        mxf_expired = mxf_spec('MXF:202610', month='202610', expiry=date(2026, 10, 21))
        tmf_front = tmf_spec('TMF:202611', month='202611', expiry=date(2026, 11, 18))
        tmf_next = tmf_spec('TMF:202612', month='202612', expiry=date(2026, 12, 16))
        catalog = (tmf_next, mxf_next, mxf_expired, tmf_front, mxf_front)
        self.assertEqual(resolve_near(catalog, cal, date(2026, 11, 13), 'MXF'), mxf_front)
        self.assertEqual(resolve_near(catalog, cal, date(2026, 11, 16), 'MXF'), mxf_next)
        self.assertEqual(resolve_tmf_near(catalog, cal, date(2026, 11, 13)), tmf_front)
        self.assertEqual(resolve_tmf_near(catalog, cal, date(2026, 11, 16)), tmf_next)
        with self.assertRaises(DomainError) as settled:
            resolve_near(catalog, cal, date(2026, 11, 18), 'MXF')
        self.assertEqual(settled.exception.code, 'strategy_settlement_day')
        with self.assertRaises(DomainError) as missing_next:
            resolve_near((mxf_front, tmf_front, tmf_next), cal, date(2026, 11, 16), 'MXF')
        self.assertEqual(missing_next.exception.code, 'instrument_unresolved')
        with self.assertRaises(DomainError) as unsupported:
            resolve_near(catalog, cal, date(2026, 11, 13), 'MTX')
        self.assertEqual(unsupported.exception.code, 'instrument_unresolved')

    def test_m11a_strategies_still_reject_mxf(self):
        params = StrategyParameters('5m', D('0.01'), D('50000'))
        with self.assertRaises(DomainError) as caught:
            validate_strategy_parameters(HoldingKind.INTRADAY, mxf_spec(), params)
        self.assertEqual(caught.exception.code, 'strategy_instrument_restricted')
        with self.assertRaises(DomainError) as sizing:
            strategy_quantity(mxf_spec(), params, D('22000'), D('500000'), FeeSchedule())
        self.assertEqual(sizing.exception.code, 'strategy_instrument_restricted')

    def test_calendar_for_instrument_supports_mxf_hours_and_expiry_early_close(self):
        base = verified_base()
        mxf_front = mxf_spec('MXF:202611', month='202611', expiry=date(2026, 11, 18))
        mxf_next = mxf_spec('MXF:202612', month='202612', expiry=date(2026, 12, 16))
        cal_front = calendar_for_instrument(base, mxf_front)
        regular = cal_front.day_session(DAY_DATES[0])
        self.assertEqual((regular.opens_at.time(), regular.closes_at.time()), (time(8, 45), time(13, 45)))
        expiry = cal_front.day_session(date(2026, 11, 18))
        self.assertEqual((expiry.opens_at.time(), expiry.closes_at.time()), (time(8, 45), time(13, 30)))
        cal_next = calendar_for_instrument(base, mxf_next)
        self.assertEqual(cal_next.day_session(date(2026, 11, 18)).closes_at.time(), time(13, 45))
        with self.assertRaises(DomainError) as night:
            cal_front.session_at(datetime(2026, 11, 13, 16, tzinfo=TAIPEI), allow_night=True)
        self.assertEqual(night.exception.code, 'session_closed')
        envelope = automatic_day_calendar(base, (adapter_fixtures.instrument(Market.STOCK), tmf_spec(), mxf_front))
        self.assertEqual(envelope.day_session(DAY_DATES[0]).opens_at.time(), time(8, 45))
        self.assertEqual(envelope.day_session(DAY_DATES[0]).closes_at.time(), time(13, 45))
        self.assertEqual(envelope.day_session(date(2026, 11, 18)).closes_at.time(), time(13, 30))

    def test_daily_closes_supported_includes_mxf_and_matches_automatic_calendar(self):
        from quantlab.trading.application.daily_closes import _supported

        stock = adapter_fixtures.instrument(Market.STOCK)
        tmf, mxf = tmf_spec(), mxf_spec()
        fake_engine = SimpleNamespace(catalog=Catalog((stock, tmf, mxf)))
        self.assertEqual(_supported(fake_engine), (stock, tmf, mxf))
        self.assertEqual(_supported(fake_engine, Market.INDEX_FUTURE), (tmf, mxf))
        self.assertEqual(_supported(fake_engine, Market.STOCK), (stock,))

    def test_runtime_pump_futures_drains_subscribed_mxf_ticks(self):
        from threading import Lock
        from quantlab.trading.domain.ticks import Tick
        from quantlab.trading.runtime.automatic import AutomaticRuntime

        mxf = mxf_spec()
        t0 = datetime(2026, 11, 2, 0, 45, 5, tzinfo=timezone.utc)
        t1 = datetime(2026, 11, 2, 0, 46, 5, tzinfo=timezone.utc)
        ticks = [
            Tick(mxf.instrument_id, D('22000'), 1, t0, t0, date(2026, 11, 2), 'DAY', 1, 'SHIOAJI'),
            Tick(mxf.instrument_id, D('22010'), 2, t1, t1, date(2026, 11, 2), 'DAY', 2, 'SHIOAJI'),
        ]
        stream = SimpleNamespace(limit=100, lag=lambda key: timedelta(0), drain_tick_losses=lambda: (), drain_ticks=lambda n: tuple(ticks))
        adapter = SimpleNamespace(
            tick_stream=stream,
            connected=True,
            environment=Environment.BROKER_SIMULATION,
            subscriptions={'sub-1': (mxf.instrument_id,)},
            subscribed_at={mxf.instrument_id: t0.replace(second=0)},
            bindings={mxf.instrument_id: InstrumentBinding(mxf, 'MXFK6')},
        )
        engine = SimpleNamespace(
            lock=Lock(),
            clock=SimpleNamespace(now=lambda: t1),
            state=SimpleNamespace(strategies=(SimpleNamespace(parameters=object()),)),
        )
        manual = SimpleNamespace(adapter=adapter, stamp=('gen', 1, ('fut',), object()))
        bundle = SimpleNamespace(
            launch=SimpleNamespace(environment=Environment.BROKER_SIMULATION),
            lock=Lock(),
            engine=engine,
            sinopac_connection=object(),
            manual_runtime=manual,
            closing=False,
            resources_closed=False,
            control_failed=False,
        )
        runtime = AutomaticRuntime(bundle)
        runtime.pump_futures(adapter)
        self.assertEqual(len(runtime.queue), 1)
        _, _, _, finalized = runtime.queue[0]
        self.assertEqual(finalized[0].instrument_id, mxf.instrument_id)
        self.assertTrue(finalized[0].final)


class M11aPerProductFeesAndSettingsTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_mxf_fee_schedule_keeps_main_identity_and_applies_independent_mxf_fee(self):
        fees = FeeSchedule.taiwan()
        self.assertIs(type(fees), FeeSchedule)
        self.assertEqual(fees.version, MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(fees), MAIN_TAIWAN_FINGERPRINT)
        self.assertEqual(dumps(fees), MAIN_TAIWAN_WIRE)

        tmf, mxf = tmf_spec(), mxf_spec()
        # TMF: fee 30 + tax 22000*10*0.00002 (4.4) = ceil(34.4) = 35
        self.assertEqual(fees.futures_fee_for(tmf), D('30'))
        self.assertEqual(fees.transaction(tmf, Side.BUY, D('22000'), 1), D('35'))
        self.assertEqual(fees.transaction(tmf, Side.SELL, D('22000'), 1), D('35'))
        # Default MXF fee = 40: 40 + tax 22000*50*0.00002 (22) = 62
        self.assertEqual(fees.futures_fee_for(mxf), D('40'))
        self.assertEqual(fees.transaction(mxf, Side.BUY, D('22000'), 1), D('62'))
        self.assertEqual(fees.transaction(mxf, Side.SELL, D('22000'), 1), D('62'))
        # MXF fractional tax: 23456*50*0.00002 = 23.456 -> ceil(40 + 23.456) = 64
        self.assertEqual(fees.transaction(mxf, Side.BUY, D('23456'), 1), D('64'))
        # Independent MXF fee injection updates MXF costs without touching TMF or FeeSchedule identity
        self.assertEqual(fees.futures_fee_for(mxf, mxf_fee_per_contract=D('35')), D('35'))
        self.assertEqual(fees.futures_fee_for(tmf, mxf_fee_per_contract=D('35')), D('30'))
        self.assertEqual(fees.transaction(mxf, Side.BUY, D('22000'), 2, mxf_fee_per_contract=D('35')), D('114'))
        self.assertEqual(fees.round_trip(mxf, D('22000'), D('22000'), 1, mxf_fee_per_contract=D('35')), D('114'))
        self.assertEqual(fees.loss_at_stop(mxf, D('22000'), D('21900'), 1, mxf_fee_per_contract=D('35')), D('5214'))
        self.assertEqual(fees.entry_cash(mxf, D('22000'), 1, mxf_fee_per_contract=D('35')), D('175407'))
        self.assertEqual(fees.version, MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(fees), MAIN_TAIWAN_FINGERPRINT)
        for bad in (D('-1'), D('NaN')):
            with self.subTest(bad=bad), self.assertRaises(DomainError):
                fees.futures_fee_for(mxf, mxf_fee_per_contract=bad)

    def test_stock_maintenance_store_preserves_main_fees_identity_and_omits_default_mxf_fee(self):
        with tempfile.TemporaryDirectory() as root:
            store = StockMaintenanceStore(Path(root))
            default_settings = store.load()
            self.assertEqual(default_settings.mxf_fee_per_contract, DEFAULT_MXF_FEE_PER_CONTRACT)
            default_fees = default_settings.fees()
            self.assertIs(type(default_fees), FeeSchedule)
            self.assertEqual(default_fees.version, MAIN_TAIWAN_VERSION)
            self.assertEqual(fee_fingerprint(default_fees), MAIN_TAIWAN_FINGERPRINT)
            self.assertEqual(dumps(default_fees), MAIN_TAIWAN_WIRE)

            # N1: saving default mxf_fee_per_contract=40 omits it from cost_inputs_v1 so older versions can read it
            saved_default = store.save(StockMaintenanceSettings())
            self.assertEqual(saved_default.version, MAIN_TAIWAN_VERSION)
            raw_default = store.store.load()['cost_inputs_v1']
            self.assertEqual(set(raw_default), {'discount', 'minimum_fee', 'tmf_fee_per_contract', 'slippage_ticks'})
            self.assertNotIn('mxf_fee_per_contract', raw_default)

            # Saving custom MXF fee writes mxf_fee_per_contract without colliding with cost_versions_v1 or changing FeeSchedule identity
            saved_custom = store.save(StockMaintenanceSettings(mxf_fee_per_contract=D('35')))
            self.assertEqual(saved_custom.version, MAIN_TAIWAN_VERSION)
            self.assertEqual(fee_fingerprint(saved_custom), MAIN_TAIWAN_FINGERPRINT)
            self.assertEqual(store.store.load()['cost_inputs_v1']['mxf_fee_per_contract'], '35')
            reloaded = store.load()
            self.assertEqual(reloaded.mxf_fee_per_contract, D('35'))
            self.assertEqual(reloaded.fees().futures_fee_for(mxf_spec(), mxf_fee_per_contract=reloaded.mxf_fee_per_contract), D('35'))
            self.assertEqual(reloaded.fees().futures_fee_for(tmf_spec(), mxf_fee_per_contract=reloaded.mxf_fee_per_contract), D('30'))

            # Reverting to default 40 omits the key again
            store.save(StockMaintenanceSettings(mxf_fee_per_contract=D('40')))
            self.assertNotIn('mxf_fee_per_contract', store.store.load()['cost_inputs_v1'])

            # Legacy 4-key JSON file without mxf_fee_per_contract loads with default 40
            store.store.save(
                {
                    'cost_inputs_v1': {
                        'discount': '0.5',
                        'minimum_fee': '20',
                        'tmf_fee_per_contract': '25',
                        'slippage_ticks': 1,
                    }
                }
            )
            legacy = store.load()
            self.assertEqual((legacy.tmf_fee_per_contract, legacy.mxf_fee_per_contract), (D('25'), D('40')))
            with self.assertRaises(DomainError):
                StockMaintenanceSettings(mxf_fee_per_contract=D('-1'))

    def test_sinopac_connection_settings_omits_default_mxf_fee_on_wire_and_validates(self):
        default_settings = SinopacConnectionSettings()
        self.assertEqual(default_settings.mxf_fee_per_contract, D('40'))
        wire = dumps(default_settings)
        self.assertNotIn('mxf_fee_per_contract', json.loads(wire)['fields'])
        self.assertEqual(loads(wire), default_settings)
        custom = SinopacConnectionSettings(mxf_fee_per_contract=D('38'))
        custom_wire = dumps(custom)
        self.assertIn('mxf_fee_per_contract', json.loads(custom_wire)['fields'])
        self.assertEqual(loads(custom_wire), custom)
        for bad in (D('-1'), D('NaN')):
            with self.subTest(bad=bad), self.assertRaises(DomainError):
                SinopacConnectionSettings(mxf_fee_per_contract=bad)


class M11aSinopacConnectionFeePersistenceTests(unittest.TestCase):
    setUp = connection_tests.UnifiedConnectionTests.setUp
    command = connection_tests.UnifiedConnectionTests.command

    def test_save_and_connect_persists_mxf_fee_across_restart(self):
        settings = SinopacConnectionSettings(tmf_fee_per_contract=D('28'), mxf_fee_per_contract=D('42'))
        receipt = self.owner.execute(self.command(UiAction.SAVE_AND_CONNECT_SINOPAC, sinopac_settings=settings))
        self.assertTrue(receipt.accepted)
        self.owner.worker.join(2)
        self.assertEqual(self.owner.snapshot().settings.mxf_fee_per_contract, D('42'))
        restarted = connection_tests.SinopacConnection(self.owner.root, factory=self.owner.factory, secrets=self.secrets, clock=self.clock)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.snapshot().settings.mxf_fee_per_contract, D('42'))
        self.assertEqual(restarted.snapshot().settings.tmf_fee_per_contract, D('28'))


class M11aSinopacResourcesMxfBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmf_near = sdk_future('TMFK6', 'TMF', '202611', date(2026, 11, 18), 10, 27000, 33000)
        self.tmf_next = sdk_future('TMFL6', 'TMF', '202612', date(2026, 12, 16), 10, 28000, 34000)
        self.mxf_near = sdk_future('MXFK6', 'MXF', '202611', date(2026, 11, 18), 50, 27000, 33000)
        self.mxf_next = sdk_future('MXFL6', 'MXF', '202612', date(2026, 12, 16), 50, 28000, 34000)
        self.rows = [self.mxf_next, self.tmf_next, self.mxf_near, self.tmf_near]
        self.metadata = {row.code: row for row in self.rows}
        self.facade = SimpleNamespace(
            execution_contracts=Mock(side_effect=lambda kind: tuple(self.rows)),
            contracts=SimpleNamespace(
                get=Mock(side_effect=lambda code: self.metadata[code]),
                info=Mock(side_effect=lambda row: self.metadata[row.code]),
            ),
        )
        raw = SimpleNamespace(account_type='F', broker_id='F002000', account_id='1234567', signed=True)
        accounts = discover_accounts([raw], Environment.BROKER_SIMULATION, alias_key=b'fake-account-alias-key-for-tests!')
        self.owner = SimpleNamespace(
            accounts=accounts,
            configuration=SinopacConnectionSettings(tmf_fee_per_contract=D('30'), mxf_fee_per_contract=D('45')),
            shared=SimpleNamespace(facade=self.facade),
            clock=SimpleNamespace(now=lambda: NOW),
            query_ready=True,
        )
        self.reference = accounts[0].alias

    def test_binds_tmf_and_mxf_near_and_next_with_per_product_specs_and_fees(self):
        near_only = generated_resources(self.owner, self.reference, include_next=False)
        self.assertEqual(tuple(spec.instrument_id for spec in near_only.catalog.instruments), ('TMF:202611', 'MXF:202611'))
        self.assertEqual(tuple(row.sdk_code for row in near_only.bindings), ('TMFK6', 'MXFK6'))
        self.assertTrue(_needs_next_future(near_only.catalog.instruments))

        both = generated_resources(self.owner, self.reference, include_next=True)
        self.assertEqual(
            tuple(spec.instrument_id for spec in both.catalog.instruments),
            ('TMF:202611', 'TMF:202612', 'MXF:202611', 'MXF:202612'),
        )
        self.assertEqual(tuple(row.sdk_code for row in both.bindings), ('TMFK6', 'TMFL6', 'MXFK6', 'MXFL6'))
        self.assertFalse(_needs_next_future(both.catalog.instruments))
        mxf = both.catalog.resolve('MXF:202611')
        self.assertEqual((mxf.underlying, mxf.multiplier, mxf.margin, mxf.exchange, mxf.tick_size), ('MXF', D('50'), D('175250'), 'TAIFEX', D('1')))
        self.assertEqual(mxf.source, 'shioaji-ContractV2-MXF')
        self.assertEqual(mxf.tick_rule_id, 'fixed-MXF-v1')
        self.assertEqual(both.fees.version, MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(both.fees), MAIN_TAIWAN_FINGERPRINT)
        self.assertEqual(both.mxf_fee_per_contract, D('45'))
        self.assertEqual(both.fees.futures_fee_for(both.catalog.resolve('TMF:202611')), D('30'))
        self.assertEqual(both.fees.futures_fee_for(mxf), D('40'))
        self.assertEqual(both.fees.futures_fee_for(mxf, mxf_fee_per_contract=both.mxf_fee_per_contract), D('45'))
        self.assertEqual(len(both.limits), 4)

    def test_generated_resources_fees_identity_matches_main_for_stock_and_futures_accounts(self):
        initialize()
        self.owner.configuration = SinopacConnectionSettings()
        futures_res = generated_resources(self.owner, self.reference, include_next=True)
        self.assertIs(type(futures_res.fees), FeeSchedule)
        self.assertEqual(futures_res.fees.version, MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(futures_res.fees), MAIN_TAIWAN_FINGERPRINT)
        self.assertEqual(dumps(futures_res.fees), MAIN_TAIWAN_WIRE)
        self.assertEqual(futures_res.mxf_fee_per_contract, D('40'))

        stock = SimpleNamespace(code='2330', exchange='TSE', currency='TWD', trading_suspended=False, unit=1000, limit_down=90, limit_up=110)
        self.metadata['2330'] = stock
        raw_stock = SimpleNamespace(account_type='S', broker_id='F002000', account_id='1234567', signed=True)
        stock_accounts = discover_accounts([raw_stock], Environment.BROKER_SIMULATION, alias_key=b'fake-account-alias-key-for-tests!')
        stock_owner = SimpleNamespace(
            accounts=stock_accounts,
            configuration=SinopacConnectionSettings(),
            shared=SimpleNamespace(facade=self.facade),
            clock=SimpleNamespace(now=lambda: NOW),
            query_ready=True,
            classifications={},
        )
        evidence = StockGridEvidence(
            '2330',
            'TSE',
            'COMMON_STOCK',
            'TW0002330008',
            'ESVUFR',
            'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2',
            '2026-11-01',
            'a' * 64,
            NOW,
        )
        with patch('quantlab.trading.runtime.sinopac_resources.load_classification', return_value=evidence):
            stock_res = generated_resources(stock_owner, stock_accounts[0].alias)
        self.assertIs(type(stock_res.fees), FeeSchedule)
        self.assertEqual(stock_res.fees.version, MAIN_TAIWAN_VERSION)
        self.assertEqual(fee_fingerprint(stock_res.fees), MAIN_TAIWAN_FINGERPRINT)
        self.assertEqual(dumps(stock_res.fees), MAIN_TAIWAN_WIRE)
        self.assertEqual(stock_res.mxf_fee_per_contract, D('40'))

    def test_mxf_failures_fail_closed_without_affecting_tmf(self):
        # Missing MXF next when include_next=True -> MXF omitted, TMF near+next intact
        self.rows = [self.tmf_near, self.tmf_next, self.mxf_near]
        res = generated_resources(self.owner, self.reference, include_next=True)
        self.assertEqual(tuple(spec.instrument_id for spec in res.catalog.instruments), ('TMF:202611', 'TMF:202612'))
        self.assertFalse(_needs_next_future(res.catalog.instruments))

        # Wrong MXF multiplier -> MXF omitted, TMF intact
        bad_mult = sdk_future('MXFK6', 'MXF', '202611', date(2026, 11, 18), 10)
        self.metadata['MXFK6'] = bad_mult
        self.rows = [self.tmf_near, bad_mult]
        res = generated_resources(self.owner, self.reference, include_next=False)
        self.assertEqual(tuple(spec.instrument_id for spec in res.catalog.instruments), ('TMF:202611',))

        # Continuous MXFR1/MXFR2 ignored without calling info()
        cont = sdk_future('MXFR1', 'MXF', '202611', date(2026, 11, 18), 50)
        self.metadata['MXFR1'] = cont
        self.rows = [self.tmf_near, cont]
        self.facade.contracts.info.reset_mock()
        res = generated_resources(self.owner, self.reference, include_next=False)
        self.assertEqual(tuple(spec.instrument_id for spec in res.catalog.instruments), ('TMF:202611',))
        self.assertFalse(any(call.args[0].code == 'MXFR1' for call in self.facade.contracts.info.call_args_list))

        # SDK error on MXF info does not break TMF
        boom = sdk_future('MXFK6', 'MXF', '202611', date(2026, 11, 18), 50)
        self.rows = [self.tmf_near, boom]
        self.facade.contracts.info.side_effect = lambda row: (
            (_ for _ in ()).throw(RuntimeError('mxf broke')) if row.code == 'MXFK6' else self.metadata[row.code]
        )
        res = generated_resources(self.owner, self.reference, include_next=False)
        self.assertEqual(tuple(spec.instrument_id for spec in res.catalog.instruments), ('TMF:202611',))

    def test_future_binding_direct_mxf_rejects_wrong_multiplier(self):
        self.mxf_near.multiplier = 10
        with self.assertRaises(DomainError) as caught:
            _future_binding(self.facade, NOW, 0, root='MXF')
        self.assertEqual(caught.exception.code, 'instrument_unresolved')

    def test_strategy_products_view_excludes_mxf_in_m11a(self):
        stock = adapter_fixtures.instrument(Market.STOCK)
        tmf, mxf = tmf_spec(), mxf_spec()
        case = adapter_fixtures.ShioajiContractTests()
        case.setUp()
        engine = TradingEngine(
            GuardJournal(),
            case.clock,
            synthetic_calendar(),
            Catalog((stock, tmf, mxf)),
            {'local-stock': case.adapter()},
            configuration=ExecutionConfiguration(Environment.LOCAL, 'local-stock', 'local-future', False, True),
            ownership_clock=case.clock.now,
            fees=FeeSchedule(),
        )
        state = engine_snapshot(engine)
        ids = tuple(item.instrument_id for item in state.strategy_products)
        self.assertIn(tmf.instrument_id, ids)
        self.assertNotIn(mxf.instrument_id, ids)


class M11aLiveAndLocalMxfOrderGuardTests(unittest.TestCase):
    def _mxf_adapter(self, environment: Environment):
        mxf = mxf_spec()
        sdk_row = sdk_future('MXFK6', 'MXF', '202611', date(2026, 11, 18), 50)
        account = SimpleNamespace(account_type='F', broker_id='F002000', account_id='1234567', signed=True)
        client = SimpleNamespace(
            contracts=SimpleNamespace(get=lambda code: sdk_row, info=lambda item: sdk_row),
            list_accounts=lambda: [account],
            place_order=Mock(side_effect=AssertionError('MXF order reached SDK')),
            update_order=Mock(side_effect=AssertionError('MXF amend reached SDK')),
            cancel_order=Mock(side_effect=AssertionError('MXF cancel reached SDK')),
            Order=Mock(side_effect=AssertionError('MXF Order constructed')),
        )
        clock = SimpleNamespace(now=lambda: NOW)
        cap = CapabilitySnapshot(
            'test-future',
            environment,
            frozenset((Market.INDEX_FUTURE,)),
            False,
            True,
            False,
            True,
            True,
            'test-cap',
            NOW,
            datetime(2026, 12, 31, tzinfo=timezone.utc),
            'v1',
            ca_ready=True,
        )
        adapter = ShioajiAdapter(
            client,
            clock,
            environment,
            {'test-future': account},
            (InstrumentBinding(mxf, 'MXFK6'),),
            (cap,),
            {'test-future': D('300000')},
            sdk_version=SDK_VERSION,
            read_only=False,
            execution_enabled=True,
        )
        adapter.attach_authenticated()
        return mxf, sdk_row, client, clock, adapter

    def test_shioaji_adapter_resolves_mxf_contract_and_detects_drift(self):
        mxf, sdk_row, _, _, adapter = self._mxf_adapter(Environment.BROKER_SIMULATION)
        self.assertEqual(adapter.resolve(mxf.instrument_id), mxf)
        sdk_row.multiplier = 10
        with self.assertRaises(DomainError) as drift:
            adapter.resolve(mxf.instrument_id)
        self.assertEqual(drift.exception.code, 'instrument_unresolved')

    def test_live_rejects_mxf_on_facade_adapter_execution_engine_and_manual_paths(self):
        mxf, sdk_row, client, clock, adapter = self._mxf_adapter(Environment.LIVE)
        vendor = StrictSDK()
        facade = ShioajiSDKFacade(vendor, SimpleNamespace(__version__=SDK_VERSION), environment=Environment.LIVE)
        with self.assertRaises(DomainError) as caught:
            facade.place_order(sdk_row, object())
        self.assertEqual(caught.exception.code, 'production_orders_disabled')
        self.assertEqual(vendor._seen, [])

        plan = OrderPlan(
            'mxf-live-1',
            'test-future',
            Environment.LIVE,
            mxf.instrument_id,
            'manual-test',
            1,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('22000'),
            D('21800'),
            False,
            NOW,
            datetime(2026, 11, 1, 0, 5, tzinfo=timezone.utc),
            0,
        )
        with self.assertRaises(DomainError) as adapter_err:
            adapter.submit(plan, 'mxf-live-local')
        self.assertEqual(adapter_err.exception.code, 'production_orders_disabled')

        service = ExecutionService(adapter, Mock(), Mock(), clock.now)
        reservation = Reservation('res-1', 'test-future', mxf.instrument_id, 'MXF', D('175250'), D('10000'), 1, OrderStatus.RESERVED)
        with self.assertRaises(DomainError) as exec_err:
            service.commit(AppState(environment=Environment.LIVE, stopped=False, reconciled=True), plan, HoldingPolicy(), reservation, 'k1', lambda: None)
        self.assertEqual(exec_err.exception.code, 'production_orders_disabled')

        engine = TradingEngine(
            GuardJournal(),
            clock,
            synthetic_calendar(),
            Catalog((mxf,)),
            {'test-future': adapter},
            configuration=ExecutionConfiguration(Environment.LIVE, '', 'test-future', False, False, True),
            ownership_clock=clock.now,
            fees=FeeSchedule.taiwan(),
        )
        engine.quote(Quote(mxf.instrument_id, D('22000'), D('22000'), D('22000'), NOW, NOW, NOW.date()))
        with self.assertRaises(DomainError) as eng_err:
            engine.submit(replace(plan, state_version=engine.state.version), HoldingPolicy(), 'mxf-live-key')
        self.assertEqual(eng_err.exception.code, 'production_orders_disabled')

        manual = ManualTradingService(engine, validate_scope=lambda scope: None, limits=(), cost_source='test', margin_source='test')
        scope = ManualScope('live-ctx', 1, Environment.LIVE, 'test-future', 'live-gen', 1)
        form = ManualOrderForm(scope, 'mxf-manual', mxf.instrument_id, Side.BUY, 1, D('22000'), D('21800'), confirmed=True)
        receipt = manual.execute(
            UiCommand(
                UiAction.SUBMIT_MANUAL,
                engine.state.version,
                environment=Environment.LIVE,
                account_ref='test-future',
                context_id=scope.context_id,
                context_epoch=scope.context_epoch,
                connection_generation=scope.connection_generation,
                connection_revision=scope.connection_revision,
                manual_book=ManualBookForm(scope, D('300000'), True),
                manual_order=form,
            )
        )
        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.code, 'production_orders_disabled')
        client.place_order.assert_not_called()
        client.Order.assert_not_called()

    def test_local_cannot_create_or_auto_execute_mxf_strategy(self):
        from quantlab.trading.application import automatic

        mxf, _, _, clock, adapter = self._mxf_adapter(Environment.BROKER_SIMULATION)
        engine = TradingEngine(
            GuardJournal(),
            clock,
            synthetic_calendar(),
            Catalog((mxf,)),
            {'local-future': adapter},
            configuration=ExecutionConfiguration(Environment.LOCAL, '', 'local-future', False, True),
            ownership_clock=clock.now,
            fees=FeeSchedule(),
        )
        with self.assertRaises(DomainError) as auto_err:
            automatic.on_completed_bars(engine, ())
        self.assertEqual(auto_err.exception.code, 'capability_missing')


class M11aBrokerPanelMxfFeeUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.panel = BrokerPanel(confirm=lambda text: False)
        self.panel.resize(760, 740)
        self.panel.show()
        self.app.processEvents()

    def tearDown(self):
        shiboken6.delete(self.panel)

    def test_mxf_fee_field_defaults_to_40_edits_persist_and_invalid_blocked(self):
        self.assertEqual(self.panel.mxf_fee.objectName(), 'sinopac_mxf_fee')
        self.assertEqual(self.panel.mxf_fee.accessibleName(), ui_text('m2.maintenance.mxf_fee'))
        self.assertEqual(self.panel.mxf_fee.text(), '40')
        self.assertEqual(self.panel.settings().mxf_fee_per_contract, D('40'))

        self.panel.fee_group.setChecked(True)
        self.panel.mxf_fee.setFocus()
        self.panel.mxf_fee.selectAll()
        QTest.keyClicks(self.panel.mxf_fee, '35')
        self.assertTrue(self.panel.dirty)
        self.panel.apply(SinopacConnectionView(revision=2))
        self.assertEqual(self.panel.mxf_fee.text(), '35')
        emitted = QSignalSpy(self.panel.save_connect_requested)
        self.panel.save_connect.click()
        self.assertEqual(emitted.count(), 1)
        self.assertEqual(emitted.at(0)[0].mxf_fee_per_contract, D('35'))

        self.panel.mxf_fee.setText('-5')
        bad = QSignalSpy(self.panel.save_connect_requested)
        self.panel.save_connect.click()
        self.assertEqual(bad.count(), 0)
        self.assertEqual(self.panel.status.text(), ui_text('m2.connection.invalid'))


class RequiredMxfFeeTests(unittest.TestCase):
    def test_a_missing_fee_is_an_error_and_never_silently_becomes_the_default(self):
        """The engine always carries the owner's MXF fee; a misspelt or missing one must not price trades at 40."""
        import test_m2_automatic as memory
        from quantlab.trading.application.coordinator import fit_risk_budget

        engine = memory.MemoryEngine()
        engine.reservations = lambda: ()
        engine.mxf_fee_per_contract = Decimal('55')
        spec = engine.catalog.instruments[1]
        args = engine, engine.record, spec, Decimal('20000'), Decimal('19990'), 1
        fit_risk_budget(*args)
        del engine.mxf_fee_per_contract
        with self.assertRaises(AttributeError):
            fit_risk_budget(*args)

    def test_every_calculation_with_the_fees_of_the_engine_names_the_mini_fee_too(self):
        """A forgotten argument silently means the default of 40, whatever the owner has set."""
        found, missing = 0, []
        for path in sorted((Path(__file__).resolve().parents[1] / 'quantlab/trading/application').rglob('*.py')):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(node, ast.Call):
                    continue
                direct = isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) in ('engine.fees', 'self.fees')
                handed_on = isinstance(node.func, ast.Name) and node.func.id in ('liquidation_value', 'RiskService')
                if not (direct and node.func.attr not in ('slippage', 'futures_fee_for')) and not handed_on:
                    continue
                found += 1
                if not any(word.arg == 'mxf_fee_per_contract' for word in node.keywords):
                    missing.append(f'{path.name}:{node.lineno} {ast.unparse(node.func)}')
        self.assertGreater(found, 10)
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
