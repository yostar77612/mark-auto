"""Offscreen UI and contract projection tests for M8-B research-model strategies (ES10/ES18)."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
import re
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QDialog, QPushButton
import shiboken6

from desktop_app.components.async_status import AsyncStatus
from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.minute_research_feedback import minute_capable
from desktop_app.features.trading.research_model_dialog import ResearchModelDialog, _near_tmf_instrument
from desktop_app.features.trading.research_model_view import (
    research_model_activate_summary,
    research_model_decision_text,
    research_model_record_text,
)
from desktop_app.features.trading.strategy_controls import strategy_block_reason
from desktop_app.strings.catalog import ui_text
from desktop_app.strings.research_model_strategies import ENTRIES as RESEARCH_MODEL_ENTRIES
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.contracts import (
    AccountView,
    AutomaticView,
    DailyIntentView,
    MarketView,
    StrategyParameters,
    StrategyProductView,
    StrategyView,
    UiAction,
    UiReceipt,
)
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.views import snapshot
from quantlab.trading.domain.models import Environment, HoldingKind, Market, QuantityUnit, Side
from tests import test_research_model_strategies as m8a_support
from tests import test_trading_ui as support


def _sim_state(
    *,
    environment: Environment = Environment.BROKER_SIMULATION,
    strategies: tuple[StrategyView, ...] = (),
    daily_intents: tuple[DailyIntentView, ...] = (),
    tmf_price: Decimal | None = Decimal('22500'),
):
    base = support.state_fixture()
    accounts = (
        AccountView('SIM-FUT-1', environment, Market.INDEX_FUTURE, Decimal('2000000'), 'READY'),
        AccountView('SIM-FUT-2', environment, Market.INDEX_FUTURE, Decimal('3000000'), 'READY'),
        AccountView('SIM-STK-1', environment, Market.STOCK, Decimal('1000000'), 'READY'),
        AccountView(
            'OTHER-FUT', Environment.LOCAL if environment is not Environment.LOCAL else Environment.LIVE, Market.INDEX_FUTURE, Decimal('2000000'), 'READY'
        ),
    )
    markets = (
        MarketView(
            'TAIFEX:TMF:202612',
            Market.INDEX_FUTURE,
            QuantityUnit.CONTRACT,
            tmf_price,
            '2026-11-18T13:45:00+08:00',
            'FRESH',
            'BROKER',
            'TMF',
            '202612',
            '2026-12-16',
        ),
        MarketView(
            'TAIFEX:TMF:202701',
            Market.INDEX_FUTURE,
            QuantityUnit.CONTRACT,
            tmf_price,
            '2026-11-18T13:45:00+08:00',
            'FRESH',
            'BROKER',
            'TMF',
            '202701',
            '2027-01-20',
        ),
        MarketView('TWSE:2330', Market.STOCK, QuantityUnit.SHARE, Decimal('1000'), '2026-11-18T13:30:00+08:00', 'FRESH', 'BROKER', '2330', '', ''),
    )
    products = (
        StrategyProductView('TAIFEX:TMF:202612', Market.INDEX_FUTURE, QuantityUnit.CONTRACT, 'SIM-FUT-1'),
        StrategyProductView('TWSE:2330', Market.STOCK, QuantityUnit.SHARE, 'SIM-STK-1'),
    )
    return replace(
        base,
        environment=environment,
        account_ref='SIM-FUT-1',
        accounts=accounts,
        markets=markets,
        strategy_products=products,
        strategies=strategies,
        positions=(),
        automatic=AutomaticView(daily_intents=daily_intents),
    )


def _model_strategy(
    *,
    strategy_id: str = 'strat-es10',
    model: str = 'ES10',
    version: int = 1,
    state: str = 'RESEARCHED',
    evidence: str = 'RESEARCH_MODEL_TRAINING',
    allocation: Decimal | None = None,
    contracts: int | None = None,
    environment: Environment = Environment.BROKER_SIMULATION,
    recent_signal: str = '',
    entry_block_code: str = '',
    research_summary: str = '42|600000|120000|2025-01-02 ~ 2026-08-31',
    model_notice_code: str = '',
) -> StrategyView:
    is_ds18 = model == 'DS18'
    default_names = {
        'ES10': 'ES10 微台日線均值回歸',
        'ES18': 'ES18 微台日線均值回歸＋爆量腿',
        'DS18': 'DS18 微台當沖',
    }
    name = default_names.get(model, default_names['ES18'])
    alloc = allocation if allocation is not None else (Decimal('1000000') if is_ds18 else Decimal('2000000'))
    qty = contracts if contracts is not None else (5 if is_ds18 else 2)
    return StrategyView(
        strategy_id,
        name,
        version,
        Market.INDEX_FUTURE,
        'TAIFEX:TMF:202612',
        HoldingKind.INTRADAY if is_ds18 else HoldingKind.CUSTOM,
        'INTRADAY' if is_ds18 else 'CUSTOM:0-5',
        state,
        'SIM-FUT-1',
        environment,
        evidence,
        alloc,
        Decimal('0.02') if is_ds18 else Decimal('0.03'),
        'EXIT',
        '',
        today_order_count=0,
        today_pnl=Decimal('0'),
        activity_state='RUNNING' if state == 'ACTIVE' else state,
        recent_signal=recent_signal,
        parameters=StrategyParameters(
            '1m' if is_ds18 else '1d',
            Decimal('0.01') if is_ds18 else Decimal('0.02'),
            alloc,
            contracts=qty,
            instrument_rule='TMF_NEAR',
            research_model=model,
        ),
        resolved_instrument_id='TAIFEX:TMF:202612',
        entry_block_code=entry_block_code,
        research_summary=research_summary,
        model_notice_code=model_notice_code,
    )


class ResearchModelDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self, state=None, *, revision=None):
        dialog = ResearchModelDialog(state or _sim_state(), revision=revision)
        self.addCleanup(lambda d=dialog: shiboken6.delete(d) if shiboken6.isValid(d) else None)
        return dialog

    def test_defaults_model_switching_and_futures_only_accounts(self):
        dialog = self._dialog()
        self.assertEqual(dialog.model.currentData(), 'ES10')
        self.assertIn('2022-06～2026-08 扣成本 +60%', dialog.description.text())
        self.assertIn('2026-09～11 只跑一次 +2.48%', dialog.description.text())
        self.assertEqual(dialog.allocation.text(), '2,000,000')
        self.assertEqual(dialog.contracts.value(), 2)
        self.assertEqual((dialog.contracts.minimum(), dialog.contracts.maximum()), (1, 5))
        self.assertEqual(dialog.name.text(), 'ES10 微台日線均值回歸')

        accounts = [dialog.account.itemData(i) for i in range(dialog.account.count())]
        self.assertEqual(accounts, ['SIM-FUT-1', 'SIM-FUT-2'])
        self.assertNotIn('SIM-STK-1', accounts)
        self.assertNotIn('OTHER-FUT', accounts)

        # Switching model updates description and default name.
        dialog.model.setCurrentIndex(dialog.model.findData('ES18'))
        self.assertIn('研究回測 +78%，沒有驗收段', dialog.description.text())
        self.assertEqual(dialog.name.text(), 'ES18 微台日線均值回歸＋爆量腿')

        # Custom name is preserved when switching back.
        dialog.name.setText('我的 ES18 模擬')
        dialog.model.setCurrentIndex(dialog.model.findData('ES10'))
        self.assertEqual(dialog.name.text(), '我的 ES18 模擬')

    def test_allocation_range_validation_and_thousands_formatting(self):
        dialog = self._dialog()
        for bad in ('499999', '10000001', 'abc', ''):
            dialog.allocation.setText(bad)
            dialog.accept()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected, bad)
            self.assertEqual(dialog.error.text(), ui_text('research_model.invalid_allocation'), bad)

        dialog.allocation.setText('500000')
        dialog._format_allocation()
        self.assertEqual(dialog.allocation.text(), '500,000')
        form, params = dialog.build_payload()
        self.assertEqual(form.allocation, Decimal('500000'))
        self.assertEqual(params.entry_amount, Decimal('500000'))

        dialog.allocation.setText('10,000,000')
        form, params = dialog.build_payload()
        self.assertEqual(form.allocation, Decimal('10000000'))

    def test_build_payload_matches_spec_strategy_form_and_parameters(self):
        dialog = self._dialog()
        dialog.model.setCurrentIndex(dialog.model.findData('ES18'))
        dialog.allocation.setText('3,500,000')
        dialog.contracts.setValue(4)
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        form, params = dialog.accepted_form, dialog.accepted_parameters
        self.assertIsNotNone(form)
        self.assertIsNotNone(params)
        self.assertEqual(form.rule_kind, 'RESEARCH_MODEL')
        self.assertEqual(form.market, Market.INDEX_FUTURE)
        self.assertEqual(form.holding_kind, HoldingKind.CUSTOM)
        self.assertEqual((form.min_days, form.max_days), (0, 5))
        self.assertEqual(form.direction, Side.BUY)
        self.assertEqual(form.expiry_action, 'EXIT')
        self.assertEqual(form.risk_fraction, Decimal('0.03'))
        self.assertEqual(form.instrument_id, 'TAIFEX:TMF:202612')
        self.assertEqual(form.account_ref, 'SIM-FUT-1')
        self.assertEqual(form.environment, Environment.BROKER_SIMULATION)
        self.assertEqual(form.allocation, Decimal('3500000'))
        self.assertEqual(params.bar_interval, '1d')
        self.assertEqual(params.instrument_rule, 'TMF_NEAR')
        self.assertEqual(params.research_model, 'ES18')
        self.assertEqual(params.contracts, 4)
        self.assertEqual(params.stop_fraction, Decimal('0.02'))
        self.assertEqual(params.entry_amount, Decimal('3500000'))

    def test_revision_mode_opens_only_allocation_and_contracts(self):
        existing = _model_strategy(model='ES18', allocation=Decimal('2500000'), contracts=3)
        dialog = self._dialog(revision=existing)
        self.assertFalse(dialog.model.isEnabled())
        self.assertFalse(dialog.account.isEnabled())
        self.assertFalse(dialog.name.isEnabled())
        self.assertTrue(dialog.allocation.isEnabled())
        self.assertTrue(dialog.contracts.isEnabled())
        self.assertEqual(dialog.model.currentData(), 'ES18')
        self.assertEqual(dialog.allocation.text(), '2,500,000')
        self.assertEqual(dialog.contracts.value(), 3)
        self.assertEqual(dialog.name.text(), existing.name)

        dialog.allocation.setText('4,000,000')
        dialog.contracts.setValue(5)
        form, params = dialog.build_payload()
        self.assertEqual(form.parent_strategy_id, existing.strategy_id)
        self.assertEqual(form.allocation, Decimal('4000000'))
        self.assertEqual(params.contracts, 5)
        self.assertEqual(params.research_model, 'ES18')
        self.assertEqual(form.name, existing.name)

    def test_near_tmf_instrument_roll_expiry_and_revision_priority(self):
        base = _sim_state()
        nov = MarketView(
            'TAIFEX:TMF:202611',
            Market.INDEX_FUTURE,
            QuantityUnit.CONTRACT,
            Decimal('22500'),
            '2026-11-16T13:45:00+08:00',
            'FRESH',
            'BROKER',
            'TMF',
            '202611',
            '2026-11-18',
        )
        dec = MarketView(
            'TAIFEX:TMF:202612',
            Market.INDEX_FUTURE,
            QuantityUnit.CONTRACT,
            Decimal('22520'),
            '2026-11-16T13:45:00+08:00',
            'FRESH',
            'BROKER',
            'TMF',
            '202612',
            '2026-12-16',
        )
        markets = (nov, dec)

        # Normal day before T-1 roll: chooses front month (202611).
        normal_state = replace(base, trading_day='2026-11-16', markets=markets)
        self.assertEqual(_near_tmf_instrument(normal_state, None), 'TAIFEX:TMF:202611')

        # Day before expiry (T-1 roll): rolls to next month (202612), matching resolve_tmf_near.
        roll_state = replace(base, trading_day='2026-11-17', markets=markets)
        self.assertEqual(_near_tmf_instrument(roll_state, None), 'TAIFEX:TMF:202612')
        form, _params = self._dialog(roll_state).build_payload()
        self.assertEqual(form.instrument_id, 'TAIFEX:TMF:202612')

        # Expiry day (settlement day): excludes expiring contract, picks next month (202612); empty if none left.
        expiry_state = replace(base, trading_day='2026-11-18', markets=markets)
        self.assertEqual(_near_tmf_instrument(expiry_state, None), 'TAIFEX:TMF:202612')
        expiry_only_front = replace(base, trading_day='2026-11-18', markets=(nov,))
        self.assertEqual(_near_tmf_instrument(expiry_only_front, None), '')

        # After expiry: excludes expired contract, picks next month (202612); rejects when only expired exists.
        after_expiry_state = replace(base, trading_day='2026-11-19', markets=markets)
        self.assertEqual(_near_tmf_instrument(after_expiry_state, None), 'TAIFEX:TMF:202612')
        expired_only = replace(
            base,
            trading_day='2026-11-19',
            markets=(nov,),
            strategy_products=(StrategyProductView('TAIFEX:TMF:202611', Market.INDEX_FUTURE, QuantityUnit.CONTRACT, 'SIM-FUT-1'),),
        )
        self.assertEqual(_near_tmf_instrument(expired_only, None), '')
        expired_dialog = self._dialog(expired_only)
        with self.assertRaises(ValueError):
            expired_dialog.build_payload()

        # Revision mode prefers revision.resolved_instrument_id first even when markets list an earlier contract.
        rev = replace(_model_strategy(), instrument_id='TAIFEX:TMF:202611', resolved_instrument_id='TAIFEX:TMF:202612')
        self.assertEqual(_near_tmf_instrument(normal_state, rev), 'TAIFEX:TMF:202612')
        rev_form, _rev_params = self._dialog(normal_state, revision=rev).build_payload()
        self.assertEqual(rev_form.instrument_id, 'TAIFEX:TMF:202612')

    def test_ds18_model_option_defaults_payload_and_revision(self):
        dialog = self._dialog()
        ds18_idx = dialog.model.findData('DS18')
        self.assertGreaterEqual(ds18_idx, 0)
        dialog.model.setCurrentIndex(ds18_idx)
        self.assertIn('DS18 微台當沖（早盤順勢、午盤空頭），1 分 K，當天平倉', dialog.description.text())
        self.assertIn('未通過全部門檻', dialog.description.text())
        self.assertIn('+6.9%', dialog.description.text())
        self.assertEqual(dialog.allocation.text(), '1,000,000')
        self.assertEqual(dialog.contracts.value(), 5)
        self.assertEqual(dialog.name.text(), 'DS18 微台當沖')

        form, params = dialog.build_payload()
        self.assertEqual(form.rule_kind, 'RESEARCH_MODEL')
        self.assertEqual(form.market, Market.INDEX_FUTURE)
        self.assertEqual(form.holding_kind, HoldingKind.INTRADAY)
        self.assertEqual((form.min_days, form.max_days), (0, 0))
        self.assertEqual(form.direction, Side.BUY)
        self.assertEqual(form.expiry_action, 'EXIT')
        self.assertEqual(form.risk_fraction, Decimal('0.02'))
        self.assertEqual(form.allocation, Decimal('1000000'))
        self.assertEqual(params.bar_interval, '1m')
        self.assertEqual(params.instrument_rule, 'TMF_NEAR')
        self.assertEqual(params.research_model, 'DS18')
        self.assertEqual(params.contracts, 5)

        # Switching back to ES10 restores ES10 defaults when untouched.
        dialog.model.setCurrentIndex(dialog.model.findData('ES10'))
        self.assertEqual(dialog.allocation.text(), '2,000,000')
        self.assertEqual(dialog.contracts.value(), 2)
        self.assertEqual(dialog.name.text(), 'ES10 微台日線均值回歸')

        # Revision mode for DS18 locks model/account/name and keeps DS18 form/parameters.
        existing = _model_strategy(strategy_id='strat-ds18', model='DS18', allocation=Decimal('1500000'), contracts=3)
        rev_dialog = self._dialog(revision=existing)
        self.assertFalse(rev_dialog.model.isEnabled())
        self.assertFalse(rev_dialog.account.isEnabled())
        self.assertFalse(rev_dialog.name.isEnabled())
        self.assertTrue(rev_dialog.allocation.isEnabled())
        self.assertTrue(rev_dialog.contracts.isEnabled())
        self.assertEqual(rev_dialog.allocation.text(), '1,500,000')
        self.assertEqual(rev_dialog.contracts.value(), 3)
        rev_dialog.allocation.setText('2,000,000')
        rev_dialog.contracts.setValue(4)
        rev_form, rev_params = rev_dialog.build_payload()
        self.assertEqual(rev_form.parent_strategy_id, 'strat-ds18')
        self.assertEqual(rev_form.holding_kind, HoldingKind.INTRADAY)
        self.assertEqual((rev_form.min_days, rev_form.max_days), (0, 0))
        self.assertEqual(rev_form.risk_fraction, Decimal('0.02'))
        self.assertEqual(rev_form.allocation, Decimal('2000000'))
        self.assertEqual(rev_params.bar_interval, '1m')
        self.assertEqual(rev_params.research_model, 'DS18')
        self.assertEqual(rev_params.contracts, 4)


class ResearchModelWindowUiTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def setUp(self):
        with patch.object(support, 'TradingWindow', partial(TradingWindow, research_status_factory=AsyncStatus)):
            support.TradingUiTests.setUp(self)
        self.window.strategy_error_texts = {code: (entry.explanation, entry.action) for code, entry in ERROR_TABLE.items()}
        self.facade.state = _sim_state(strategies=(_model_strategy(),))
        self.window.apply_state(self.facade.state)
        self.window.navigation.setCurrentRow(1)

    def _apply(self, state):
        self.facade.state = replace(state, version=self.facade.state.version + 1)
        self.window.apply_state(self.facade.state)

    def test_create_button_enabled_only_in_broker_simulation_with_tooltip(self):
        button = self.window.findChild(QPushButton, 'research_model_create')
        self.assertIsNotNone(button)
        self.assertEqual(button.text(), ui_text('research_model.create_button'))
        self.assertTrue(button.isEnabled())
        self.assertEqual(button.toolTip(), '')

        expected_tip = ' '.join(self.window.strategy_error_texts['research_model_simulation_only'])
        for env in (Environment.LOCAL, Environment.LIVE):
            with self.subTest(env=env):
                self._apply(_sim_state(environment=env, strategies=(_model_strategy(environment=env),)))
                self.window.strategies.selectRow(0)
                self.assertFalse(button.isEnabled())
                self.assertEqual(button.toolTip(), expected_tip)
                # M14: version_button is also disabled with tooltip for research-model strategies outside BROKER_SIMULATION.
                self.assertFalse(self.window.version_button.isEnabled())
                self.assertEqual(self.window.version_button.toolTip(), expected_tip)
                before = len(self.facade.commands)
                with patch.object(QDialog, 'exec', side_effect=AssertionError('modal dialog must not open outside BROKER_SIMULATION')):
                    self.window.new_research_model_strategy()
                    self.window.new_version()
                self.assertEqual(len(self.facade.commands), before)
                self.assertIn('永豐模擬', self.window.feedback_bar.message.text())
                # Switching to a non-research-model strategy in LOCAL/LIVE restores version_button.
                normal = replace(support.state_fixture().strategies[0], environment=env)
                self._apply(_sim_state(environment=env, strategies=(normal,)))
                self.window.strategies.selectRow(0)
                self.assertTrue(self.window.version_button.isEnabled())
                self.assertEqual(self.window.version_button.toolTip(), '')

    def test_create_dialog_dispatches_existing_create_typed_strategy_command(self):
        def accept_dialog(dialog):
            dialog.allocation.setText('2,500,000')
            dialog.contracts.setValue(3)
            dialog.accept()
            return QDialog.DialogCode.Accepted

        with patch.object(ResearchModelDialog, 'exec', accept_dialog):
            self.window.research_model_create.click()
        self.drain()
        self.assertEqual([cmd.action for cmd in self.facade.commands], [UiAction.CREATE_TYPED_STRATEGY])
        cmd = self.facade.commands[0]
        self.assertEqual(cmd.strategy.rule_kind, 'RESEARCH_MODEL')
        self.assertEqual(cmd.strategy.allocation, Decimal('2500000'))
        self.assertEqual(cmd.strategy_parameters.research_model, 'ES10')
        self.assertEqual(cmd.strategy_parameters.contracts, 3)

    def test_revise_button_opens_research_model_dialog_and_dispatches_revise_strategy(self):
        self.window.strategies.selectRow(0)
        seen = {}

        def accept_revision(dialog):
            seen['model_enabled'] = dialog.model.isEnabled()
            seen['account_enabled'] = dialog.account.isEnabled()
            seen['name_enabled'] = dialog.name.isEnabled()
            seen['allocation_enabled'] = dialog.allocation.isEnabled()
            seen['contracts_enabled'] = dialog.contracts.isEnabled()
            dialog.allocation.setText('3,000,000')
            dialog.contracts.setValue(4)
            dialog.accept()
            return QDialog.DialogCode.Accepted

        with patch.object(ResearchModelDialog, 'exec', accept_revision):
            self.window.version_button.click()
        self.drain()
        self.assertEqual(seen, {'model_enabled': False, 'account_enabled': False, 'name_enabled': False, 'allocation_enabled': True, 'contracts_enabled': True})
        self.assertEqual([cmd.action for cmd in self.facade.commands], [UiAction.REVISE_STRATEGY])
        cmd = self.facade.commands[0]
        self.assertEqual(cmd.target_id, 'strat-es10:1')
        self.assertEqual(cmd.strategy.allocation, Decimal('3000000'))
        self.assertEqual(cmd.strategy_parameters.contracts, 4)

        # Revising a non-research-model strategy still opens StrategyWizard (no behavioral spill).
        normal = replace(support.state_fixture().strategies[0], environment=Environment.BROKER_SIMULATION)
        self._apply(_sim_state(strategies=(normal,)))
        self.window.strategies.selectRow(0)
        with (
            patch.object(ResearchModelDialog, 'exec', side_effect=AssertionError('should not open ResearchModelDialog')),
            patch.object(self.window, '_wizard') as wizard_mock,
        ):
            self.window.version_button.click()
        wizard_mock.assert_called_once()

    def test_strategy_list_display_and_all_decision_and_reason_texts(self):
        es10 = _model_strategy(strategy_id='s-es10', model='ES10', state='ACTIVE', recent_signal='ENTER:BUY')
        es18 = _model_strategy(strategy_id='s-es18', model='ES18', state='ACTIVE', recent_signal='HOLD')
        normal = replace(support.state_fixture().strategies[0], environment=Environment.BROKER_SIMULATION)
        t0 = datetime(2026, 11, 18, 5, 45, tzinfo=timezone.utc)
        t1 = datetime(2026, 11, 19, 0, 45, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 19, 1, 0, tzinfo=timezone.utc)
        intent = DailyIntentView(
            's-es10',
            1,
            'TAIFEX:TMF:202612',
            'ENTRY',
            '',
            t0,
            t0,
            '2026-11-19',
            t1,
            t2,
            'READY',
            side='BUY',
            stop_points=Decimal('400'),
            model_reason='dip2',
        )
        self._apply(_sim_state(strategies=(es10, es18, normal), daily_intents=(intent,)))

        self.assertEqual(self.window.strategies.item(0, 3).text(), '微台近月')
        self.assertEqual(self.window.strategies.item(0, 4).text(), '研究模型 ES10（1～4 天）')
        self.assertEqual(self.window.strategies.item(0, 7).text(), '研究模型回測證據')
        self.assertIn('做多', self.window.strategies.item(0, 10).text())
        self.assertIn('22,100', self.window.strategies.item(0, 10).text())

        self.assertEqual(self.window.strategies.item(1, 3).text(), '微台近月')
        self.assertEqual(self.window.strategies.item(1, 4).text(), '研究模型 ES18（1～4 天）')
        self.assertIn('續抱', self.window.strategies.item(1, 10).text())

        # Non-research-model row keeps its own instrument and policy label untouched.
        self.assertEqual(self.window.strategies.item(2, 3).text(), normal.instrument_id)
        self.assertNotIn('研究模型', self.window.strategies.item(2, 4).text())

        cases = (
            ('ENTER:SELL', '', (), Decimal('22500'), ('做空',)),
            ('EXIT:rule_exit', '', (), Decimal('22500'), ('平倉', '收盤突破前高／跌破前低或 RSI 回中')),
            ('EXIT:max_hold', '', (), Decimal('22500'), ('平倉', '持有到期')),
            ('EXIT:model_flat', '', (), Decimal('22500'), ('平倉', '模型已空手或反向')),
            ('NONE', '', (), Decimal('22500'), ('不追單',)),
            ('', 'research_model_data_missing', (), Decimal('22500'), ('模型資料未更新，今日不動作',)),
            ('', 'strategy_settlement_day', (), Decimal('22500'), ('結算日不進場',)),
            ('', 'research_model_size_zero', (), Decimal('22500'), ('資金不足 1 口',)),
            (
                'ENTER:BUY',
                '',
                (
                    DailyIntentView(
                        's-case', 1, 'TAIFEX:TMF:202612', 'ENTRY', '', t0, t0, '2026-11-19', t1, t2, 'READY', side='BUY', stop_points=Decimal('450')
                    ),
                ),
                None,
                ('做多', '450'),
            ),
        )
        for signal, notice_code, intents, price, expected_fragments in cases:
            with self.subTest(signal=signal, notice_code=notice_code, price=price):
                row = _model_strategy(strategy_id='s-case', state='ACTIVE', recent_signal=signal, model_notice_code=notice_code)
                self._apply(_sim_state(strategies=(row,), daily_intents=intents, tmf_price=price))
                self.window.strategies.selectRow(0)
                details = self.window.strategy_controls.details.text()
                for fragment in expected_fragments:
                    self.assertIn(fragment, details)

        # QA Blocker 1: stale historical size_zero intent must NOT override current recent_signal when model_notice_code == ''.
        stale_zero_intent = DailyIntentView(
            's-stale',
            1,
            'TAIFEX:TMF:202612',
            'ENTRY',
            '',
            t0,
            t0,
            '2026-10-26',
            t1,
            t2,
            'READY',
            code='research_model_size_zero',
        )
        for next_signal, expected_text in (
            ('NONE', '不追單'),
            ('HOLD', '續抱'),
            ('EXIT:rule_exit', '平倉'),
        ):
            with self.subTest(stale_intent_override=next_signal):
                row = _model_strategy(strategy_id='s-stale', state='ACTIVE', recent_signal=next_signal, model_notice_code='')
                stale_state = replace(_sim_state(strategies=(row,), daily_intents=(stale_zero_intent,)), trading_day='2026-10-28')
                self._apply(stale_state)
                self.window.strategies.selectRow(0)
                self.assertIn(expected_text, research_model_decision_text(row, stale_state))
                self.assertNotIn('資金不足 1 口', self.window.strategies.item(0, 10).text())
                self.assertNotIn('資金不足 1 口', self.window.strategy_controls.details.text())
                self.assertIn(expected_text, self.window.strategy_controls.details.text())

    def test_r1_informational_reasons_do_not_block_activation_and_disabled_can_reactivate(self):
        error_texts = self.window.strategy_error_texts
        for code, expected_text in (
            ('research_model_data_missing', '模型資料未更新，今日不動作'),
            ('strategy_settlement_day', '結算日不進場'),
            ('research_model_size_zero', '資金不足 1 口'),
        ):
            with self.subTest(code=code):
                # ACTIVE strategy displays the informational reason without blocking deploy_button.
                active = _model_strategy(strategy_id='s-r1', state='ACTIVE', recent_signal=code, model_notice_code=code)
                self.assertEqual(strategy_block_reason(active, error_texts), '')
                self.assertEqual(strategy_block_reason(replace(active, entry_block_code=code), error_texts), '')
                self._apply(_sim_state(strategies=(active,)))
                self.window.strategies.selectRow(0)
                self.assertIn(expected_text, self.window.strategy_controls.details.text())
                self.assertTrue(self.window.deploy_button.isEnabled())
                self.assertEqual(self.window.deploy_button.toolTip(), '')

                # Disabled strategy with stale recent_signal remains activatable with clean tooltip and no stale notice.
                disabled = _model_strategy(strategy_id='s-r1', state='DISABLED', recent_signal=code, model_notice_code='')
                self.assertEqual(strategy_block_reason(disabled, error_texts), '')
                self._apply(_sim_state(strategies=(disabled,)))
                self.window.strategies.selectRow(0)
                self.assertTrue(self.window.deploy_button.isEnabled())
                self.assertEqual(self.window.deploy_button.toolTip(), '')
                self.assertNotIn(expected_text, self.window.strategy_controls.details.text())
                self.assertNotIn(expected_text, self.window.deploy_button.toolTip())

        # Re-activating a disabled research-model strategy with stale recent_signal dispatches DEPLOY.
        disabled = _model_strategy(strategy_id='s-r1', state='DISABLED', recent_signal='research_model_data_missing')
        self._apply(_sim_state(strategies=(disabled,)))
        self.window.strategies.selectRow(0)
        before = len(self.facade.commands)
        with patch.object(self.window, '_confirm', return_value=True):
            self.window.deploy_button.click()
        self.drain()
        self.assertEqual(len(self.facade.commands), before + 1)
        self.assertEqual(self.facade.commands[-1].action, UiAction.DEPLOY)

        # Non-research-model strategy entry_block_code and deploy_button behavior remain unchanged.
        normal = replace(
            support.state_fixture().strategies[0],
            environment=Environment.BROKER_SIMULATION,
            state='RESEARCHED',
            evidence='OFFICIAL_DAILY_TRAINING',
            entry_block_code='strategy_settlement_day',
        )
        expected_normal_block = ' '.join(error_texts['strategy_settlement_day'])
        self.assertEqual(strategy_block_reason(normal, error_texts), expected_normal_block)
        self._apply(_sim_state(strategies=(normal,)))
        self.window.strategies.selectRow(0)
        self.assertFalse(self.window.deploy_button.isEnabled())
        self.assertEqual(self.window.deploy_button.toolTip(), expected_normal_block)

    def test_activation_confirmation_text_and_non_sim_guard(self):
        self.window.strategies.selectRow(0)
        captured = []

        def capture_confirm(text):
            captured.append(text)
            return True

        with patch.object(self.window, '_confirm', side_effect=capture_confirm):
            self.window.deploy_button.click()
        self.drain()
        self.assertEqual(len(captured), 1)
        summary = captured[0]
        for expected in (
            'ES10',
            '2,000,000',
            '3%',
            '2×ATR14',
            '2',
            '只在永豐模擬下單',
            research_model_record_text('ES10'),
            'ES10 與 ES18 不能在同一帳戶同時啟用',
        ):
            self.assertIn(expected, summary)
        self.assertEqual([cmd.action for cmd in self.facade.commands], [UiAction.DEPLOY])

        # ES18 confirmation uses ES18 record sentence.
        es18_text = research_model_activate_summary(_model_strategy(model='ES18'))
        self.assertIn('ES18', es18_text)
        self.assertIn(research_model_record_text('ES18'), es18_text)

        # LOCAL and LIVE block activation (patch _confirm so any missing guard fails immediately instead of hanging).
        for env in (Environment.LOCAL, Environment.LIVE):
            with self.subTest(env=env):
                self._apply(_sim_state(environment=env, strategies=(_model_strategy(environment=env),)))
                self.window.strategies.selectRow(0)
                self.assertFalse(self.window.deploy_button.isEnabled())
                before = len(self.facade.commands)
                with patch.object(self.window, '_confirm', side_effect=AssertionError('confirm dialog must not open outside BROKER_SIMULATION')):
                    self.window.deploy_selected()
                self.assertEqual(len(self.facade.commands), before)

    @contextmanager
    def _held_research(self, summary='55|780000|145000|2025-01-02 ~ 2026-08-31'):
        entered, release = Event(), Event()
        original = self.facade.state
        updated = replace(original.strategies[0], state='RESEARCHED', evidence='RESEARCH_MODEL_TRAINING', research_summary=summary)
        result_state = replace(original, version=original.version + 1, strategies=(updated,))

        def execute(command):
            self.facade.commands.append(command)
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test release missing')
            self.facade.state = result_state
            return UiReceipt(True, 'completed', '', command.target_id)

        with patch.object(self.facade, 'execute', side_effect=execute):
            self.window.research_button.click()
            try:
                self.assertTrue(entered.wait(1))
                yield
            finally:
                release.set()
                self.drain()

    def test_research_tab_dispatches_research_and_renders_stats_and_record(self):
        draft = _model_strategy(model='ES18', state='RULE_VALID', evidence='NONE', research_summary='')
        self._apply(_sim_state(strategies=(draft,)))
        self.window.strategies.selectRow(0)
        self.window.strategy_tabs.setCurrentIndex(1)

        with self._held_research():
            pass

        self.assertEqual([cmd.action for cmd in self.facade.commands], [UiAction.RESEARCH])
        feedback = self.window.strategy_controls.research_feedback.status.label.text()
        self.assertIn(ui_text('research.feedback.passed'), feedback)
        self.assertIn(ui_text('research_model.research_source'), feedback)
        self.assertIn('55', feedback)
        self.assertIn('+780,000', feedback)
        self.assertIn('145,000', feedback)
        self.assertIn('2025-01-02 ~ 2026-08-31', feedback)
        self.assertIn(research_model_record_text('ES18'), feedback)

        details = self.window.strategy_controls.research_details.text()
        self.assertIn('55', details)
        self.assertIn('+780,000', details)
        self.assertIn('2025-01-02 ~ 2026-08-31', details)
        self.assertIn(research_model_record_text('ES18'), details)

    def test_ds18_list_decisions_confirmation_and_research_tab(self):
        ds18 = _model_strategy(strategy_id='s-ds18', model='DS18', state='ACTIVE', recent_signal='')
        self._apply(_sim_state(strategies=(ds18,)))
        self.assertEqual(self.window.strategies.item(0, 3).text(), '微台近月')
        self.assertEqual(self.window.strategies.item(0, 4).text(), '研究模型 DS18（當沖）')
        self.assertEqual(self.window.strategies.item(0, 7).text(), '研究模型回測證據')
        self.assertIn('等待訊號', self.window.strategies.item(0, 10).text())

        # All DS18 active states render expected decision text and informational notices never block deploy_button.
        for signal, notice_code, expected in (
            ('', '', '等待訊號'),
            ('DS18:ds18_morn_L:19921', '', '早盤做多，停損 19,921'),
            ('DS18:ds18_morn_S:20320', '', '早盤做空，停損 20,320'),
            ('DS18:ds18_aft_S:20155', '', '午盤做空，停損 20,155'),
            ('DS18:EXITED', '', '已平倉'),
            ('research_model_size_zero', 'research_model_size_zero', '資金不足 1 口'),
            ('strategy_settlement_day', 'strategy_settlement_day', '結算日不交易'),
            ('research_model_session_incomplete', 'research_model_session_incomplete', '今日資料不完整（例如中途啟動），今日不進場'),
        ):
            with self.subTest(signal=signal, notice_code=notice_code):
                row = _model_strategy(strategy_id='s-ds18', model='DS18', state='ACTIVE', recent_signal=signal, model_notice_code=notice_code)
                self._apply(_sim_state(strategies=(row,)))
                self.window.strategies.selectRow(0)
                self.assertIn(expected, self.window.strategy_controls.details.text())
                self.assertEqual(strategy_block_reason(row, self.window.strategy_error_texts), '')
                self.assertTrue(self.window.deploy_button.isEnabled())

        # Activation confirmation text for DS18 includes all M9 spec clauses.
        summary = research_model_activate_summary(_model_strategy(strategy_id='s-ds18', model='DS18', state='RESEARCHED'))
        for expected in (
            'DS18',
            '1,000,000',
            '1%',
            '10 倍分鐘中位波幅',
            '5',
            '13:35 起強制平倉',
            '只在永豐模擬下單',
            research_model_record_text('DS18'),
            '同帳戶只能啟用一個研究模型策略',
        ):
            self.assertIn(expected, summary)

        # Research tab on DS18 uses UiAction.RESEARCH (NOT RESEARCH_MINUTES) because minute_capable(ds18) is False.
        draft_ds18 = _model_strategy(strategy_id='s-ds18', model='DS18', state='RULE_VALID', evidence='NONE', research_summary='')
        self.assertFalse(minute_capable(draft_ds18))
        self._apply(_sim_state(strategies=(draft_ds18,)))
        self.window.strategies.selectRow(0)
        self.window.strategy_tabs.setCurrentIndex(1)
        with self._held_research(summary='28|95000|42000|2025-01-02 ~ 2026-08-31'):
            pass
        self.assertEqual([cmd.action for cmd in self.facade.commands], [UiAction.RESEARCH])
        details = self.window.strategy_controls.research_details.text()
        self.assertIn('28', details)
        self.assertIn('+95,000', details)
        self.assertIn(research_model_record_text('DS18'), details)

        # LOCAL/LIVE block DS18 creation, revision, and deployment.
        for env in (Environment.LOCAL, Environment.LIVE):
            with self.subTest(ds18_env=env):
                self._apply(_sim_state(environment=env, strategies=(_model_strategy(strategy_id='s-ds18', model='DS18', environment=env),)))
                self.window.strategies.selectRow(0)
                self.assertFalse(self.window.research_model_create.isEnabled())
                self.assertFalse(self.window.version_button.isEnabled())
                self.assertFalse(self.window.deploy_button.isEnabled())


class ResearchModelProjectionAndStringsTests(unittest.TestCase):
    def test_engine_research_snapshot_and_codec_round_trip(self):
        fx = m8a_support._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        _days, bars = m8a_support._synthetic_entry_bars(today, total_days=135)
        fx.install_board(bars)
        ref = fx.engine.create_strategy(fx.make_form(), fx.make_params(model='ES10'))
        with fx.engine.lock:
            fx.engine.validate_strategy(ref)
            m8a_support.run_research(fx.engine, ref, ())
        result = loads(fx.engine.strategy(ref).research_blob)
        self.assertTrue(result.data_period)
        self.assertIn(' ~ ', result.data_period)

        view = snapshot(fx.engine)
        restored = loads(dumps(view))
        self.assertEqual(restored, view)
        strat_view = next(item for item in restored.strategies if f'{item.strategy_id}:{item.version}' == ref)
        self.assertEqual(strat_view.evidence, 'RESEARCH_MODEL_TRAINING')
        parts = strat_view.research_summary.split('|')
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], str(len(result.trades)))
        self.assertEqual(parts[3], result.data_period)

        # Also verify DailyIntent projection (side, stop_points, model_reason) and size_zero entry_block_code.
        with fx.engine.lock:
            fx.engine.deploy(ref)
        m8a_support.automatic.resume_automatic(fx.engine)
        tpe = timezone(timedelta(hours=8))
        fx.set_time(datetime(today.year, today.month, today.day, 14, 0, tzinfo=tpe))
        scripted_entry = m8a_support.ModelResult(
            'ES10',
            today,
            (),
            None,
            m8a_support.NextAction('ENTER', 1, 'dip2', Decimal('420'), Decimal('4200')),
            Decimal('2000000'),
        )
        fx.engine.research_model_source = m8a_support._ScriptedModelSource(scripted_entry)
        m8a_support.observe_models(fx.engine)
        after_entry = loads(dumps(snapshot(fx.engine)))
        intent_view = next(item for item in after_entry.automatic.daily_intents if f'{item.strategy_id}:{item.version}' == ref)
        self.assertEqual(intent_view.side, 'BUY')
        self.assertEqual(intent_view.stop_points, Decimal('420'))
        self.assertEqual(intent_view.model_reason, 'dip2')

        # Size-zero intent surfaces into StrategyView.model_notice_code (not entry_block_code) while ACTIVE
        # when target_trade_date >= trading_day (M17: both == and < boundary checked).
        size_zero_today = replace(fx.engine.state.automatic.daily.intents[-1], code='research_model_size_zero', target_trade_date=today)
        with fx.engine.lock:
            fx.engine.state = replace(
                fx.engine.state,
                automatic=replace(
                    fx.engine.state.automatic,
                    daily=replace(fx.engine.state.automatic.daily, intents=(size_zero_today,)),
                ),
            )
        after_zero = loads(dumps(snapshot(fx.engine)))
        strat_zero = next(item for item in after_zero.strategies if f'{item.strategy_id}:{item.version}' == ref)
        self.assertEqual(strat_zero.model_notice_code, 'research_model_size_zero')
        self.assertEqual(strat_zero.entry_block_code, '')

        # Past-dated size_zero intent (target_trade_date < trading_day) with recent_signal='NONE' must clear notice (QA Blocker 1 + M17).
        stale_zero = replace(size_zero_today, target_trade_date=today - timedelta(days=2))
        none_rec = replace(fx.engine.strategy(ref), recent_signal='NONE')
        with fx.engine.lock:
            fx.engine.update_strategy(none_rec, 'strategy_rules_validated')
            fx.engine.state = replace(
                fx.engine.state,
                automatic=replace(
                    fx.engine.state.automatic,
                    daily=replace(fx.engine.state.automatic.daily, intents=(stale_zero,)),
                ),
            )
        after_stale = loads(dumps(snapshot(fx.engine)))
        strat_stale = next(item for item in after_stale.strategies if f'{item.strategy_id}:{item.version}' == ref)
        self.assertEqual(strat_stale.model_notice_code, '')
        self.assertEqual(strat_stale.entry_block_code, '')
        self.assertIn('不追單', research_model_decision_text(strat_stale, after_stale))
        self.assertNotIn('資金不足 1 口', research_model_decision_text(strat_stale, after_stale))

        # M6: on settlement day (trading_day == front_spec.expiry), research-model raw_block does NOT become entry_block_code;
        # while ACTIVE it projects into model_notice_code, whereas a non-model TMF_NEAR strategy still gets entry_block_code.
        normal_tmf_form = replace(
            fx.make_form(name='Normal TMF', rule_kind='MA_CROSS', allocation=Decimal('30000')),
            holding_kind=HoldingKind.INTRADAY,
            min_days=0,
            max_days=0,
            risk_fraction=Decimal('0.02'),
        )
        normal_tmf_params = StrategyParameters('5m', Decimal('0.01'), Decimal('30000'), contracts=1, instrument_rule='TMF_NEAR')
        normal_ref = fx.engine.create_strategy(normal_tmf_form, normal_tmf_params)
        settle_day = fx.front_spec.expiry
        with fx.engine.lock:
            fx.engine.state = replace(fx.engine.state, trading_day=settle_day)
        settle_snap = snapshot(fx.engine)
        model_on_settle = next(item for item in settle_snap.strategies if f'{item.strategy_id}:{item.version}' == ref)
        normal_on_settle = next(item for item in settle_snap.strategies if f'{item.strategy_id}:{item.version}' == normal_ref)
        self.assertEqual(model_on_settle.entry_block_code, '')
        self.assertEqual(model_on_settle.model_notice_code, 'strategy_settlement_day')
        self.assertEqual(normal_on_settle.entry_block_code, 'strategy_settlement_day')
        with fx.engine.lock:
            fx.engine.state = replace(fx.engine.state, trading_day=today)

        # After disabling the strategy while recent_signal still holds a stale reason, neither entry_block_code nor model_notice_code is populated.
        stale_rec = replace(fx.engine.strategy(ref), recent_signal='research_model_data_missing')
        with fx.engine.lock:
            fx.engine.update_strategy(stale_rec, 'strategy_rules_validated')
            fx.engine.disable_strategy(ref)
        after_disable = loads(dumps(snapshot(fx.engine)))
        strat_disabled = next(item for item in after_disable.strategies if f'{item.strategy_id}:{item.version}' == ref)
        self.assertEqual(strat_disabled.state, 'DISABLED')
        self.assertEqual(strat_disabled.recent_signal, 'research_model_data_missing')
        self.assertEqual(strat_disabled.entry_block_code, '')
        self.assertEqual(strat_disabled.model_notice_code, '')

    def test_m12_strategy_view_new_fields_omitted_from_wire_bytes_when_default(self):
        default_view = _model_strategy(research_summary='', model_notice_code='')
        wire = dumps(default_view)
        self.assertNotIn('"research_summary"', wire)
        self.assertNotIn('"model_notice_code"', wire)
        self.assertEqual(loads(wire), default_view)

        populated = replace(default_view, research_summary='12|50000|10000|2025-01-02 ~ 2026-08-31', model_notice_code='research_model_size_zero')
        wire_populated = dumps(populated)
        self.assertIn('"research_summary"', wire_populated)
        self.assertIn('"model_notice_code"', wire_populated)
        self.assertEqual(loads(wire_populated), populated)

    def test_all_research_model_ui_keys_come_from_dedicated_string_module(self):
        declared = {key for _phase, _order, key, _text in RESEARCH_MODEL_ENTRIES}
        root = Path(__file__).resolve().parents[1]
        sources = (
            root / 'desktop_app/features/trading/research_model_view.py',
            root / 'desktop_app/features/trading/research_model_dialog.py',
            root / 'desktop_app/features/trading/labels.py',
            root / 'desktop_app/features/trading/workspaces.py',
            root / 'desktop_app/features/trading/workspace_strategy.py',
            root / 'desktop_app/features/trading/strategy_research_feedback.py',
        )
        used: set[str] = set()
        for path in sources:
            used.update(re.findall(r"'(research_model\.[a-z0-9_]+)'", path.read_text(encoding='utf-8')))
        self.assertTrue(used)
        self.assertTrue(used.issubset(declared), f'Missing keys: {sorted(used - declared)}')
        for key in sorted(used):
            self.assertTrue(ui_text(key), key)


if __name__ == '__main__':
    unittest.main()
