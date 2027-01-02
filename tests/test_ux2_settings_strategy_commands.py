"""UX-2 sections 6 and 7: every settings save and strategy operation sends what it sent before the redesign.

The expected commands and confirmation texts were recorded against the window before the settings and strategy pages
were split (commit da4d9004), and this module passes unchanged there. The one new name it knows is the button of the
fee tab: before the split the fees were saved by the connection button, so it falls back to that one.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QDialog, QFileDialog, QInputDialog, QPushButton

from desktop_app.features.trading.research_model_dialog import ResearchModelDialog
from desktop_app.features.trading.wizard import StrategyWizard
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import (
    AccountRiskLimits,
    AccountRiskView,
    ContextOption,
    SettingsForm,
    SinopacConnectionSettings,
    StrategyForm,
    StrategyParameters,
    UiAction,
    UiCommand,
)
from quantlab.trading.domain.models import Environment, HoldingKind, Market, Side
from tests import test_trading_ui as support
from tests.test_research_model_strategy_ui import _model_strategy, _sim_state
from tests.test_sinopac_panel_ui import connected_view

ACCOUNT = 'local-stock'
KEY = 'MarkAuto/v2/broker/pinned'


class SettingsAndStrategyPinTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def setUp(self):
        support.TradingUiTests.setUp(self)
        # The folded groups disable their fields, on the old page as on the new one.
        self.window.advanced.setChecked(True)
        self.window.broker_panel.certificate_group.setChecked(True)

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        return state

    def press(self, name, *, answer=True):
        """The commands and the confirmation texts one press of the named button leads to."""
        control = self.window.findChild(QPushButton, name)
        self.assertIsNotNone(control, name)
        self.assertTrue(control.isEnabled(), name)
        sent, asked = len(self.facade.commands), []
        with patch.object(self.window, '_confirm', side_effect=lambda text: asked.append(text) or answer):
            control.click()
            self.drain()
        return tuple(self.facade.commands[sent:]), tuple(asked)

    def command(self, action, target_id='', **fields):
        return UiCommand(action, self.window.state.version, target_id, context_id=self.window.state.context_id, **fields)

    def connected(self, **settings):
        """A connected view whose accepted settings are not the defaults, so a save that loses one shows."""
        accepted = SinopacConnectionSettings(
            key_ref='MarkAuto/v2/broker/accepted',
            certificate_path='C:/fake/accepted.pfx',
            fee_discount=Decimal('0.6'),
            api_key_expires_on=date(2027, 3, 1),
            minimum_fee=Decimal('1'),
            tmf_fee_per_contract=Decimal('11'),
            mxf_fee_per_contract=Decimal('22'),
        )
        accepted = replace(accepted, **settings)
        self.apply(sinopac_connection=replace(connected_view(), settings=accepted))
        return accepted

    def connection_command(self, action, **fields):
        return self.command(action, connection_revision=1, connection_generation='fixture-generation', **fields)

    def test_budget_settings_save(self):
        self.window.stock_budget.setText('55000')
        self.window.futures_budget.setText('45000')
        self.window.setting_risk.setCurrentIndex(1)  # the second choice, 3%
        self.window._dirty_settings()
        expected = self.command(UiAction.SAVE_SETTINGS, settings=SettingsForm(Decimal('55000'), Decimal('45000'), Decimal('0.03')))
        self.assertEqual(self.press('save_settings_button'), ((expected,), ()))

    def test_account_risk_save(self):
        risk = AccountRiskView(ACCOUNT, AccountRiskLimits(ACCOUNT, Decimal('0.1'), Decimal('100000'), 3), None, Decimal('10000'), 0, False)
        self.apply(account_risks=(risk,))
        controls = self.window.account_risk_controls
        controls.daily.setText('5')
        controls.daily.textEdited.emit('5')
        controls.order.setText('80000')
        controls.order.textEdited.emit('80000')
        controls.positions.setValue(2)
        expected = self.command(UiAction.SAVE_ACCOUNT_RISK, account_ref=ACCOUNT, account_risk=AccountRiskLimits(ACCOUNT, Decimal('0.05'), Decimal('80000'), 2))
        self.assertEqual(self.press('save_account_risk'), ((expected,), ()))

    def test_connection_save_keeps_the_saved_fees(self):
        accepted = self.connected()
        panel = self.window.broker_panel
        panel.key_ref.setText(KEY)
        panel.key_ref.textEdited.emit(KEY)
        panel.key_expiry.setText('2027-04-05')
        panel.key_expiry.textEdited.emit('2027-04-05')
        settings = replace(accepted, key_ref=KEY, api_key_expires_on=date(2027, 4, 5))
        self.assertEqual(self.press('sinopac_save_connect'), ((self.connection_command(UiAction.SAVE_AND_CONNECT_SINOPAC, sinopac_settings=settings),), ()))

    def test_fee_save_keeps_the_saved_connection(self):
        accepted = self.connected()
        panel = self.window.broker_panel
        for field, text in ((panel.fee_discount, '0.25'), (panel.minimum_fee, '5'), (panel.tmf_fee, '12'), (panel.mxf_fee, '23')):
            field.setText(text)
            field.textEdited.emit(text)
        settings = replace(
            accepted, fee_discount=Decimal('0.25'), minimum_fee=Decimal('5'), tmf_fee_per_contract=Decimal('12'), mxf_fee_per_contract=Decimal('23')
        )
        name = 'sinopac_save_fee' if self.window.findChild(QPushButton, 'sinopac_save_fee') else 'sinopac_save_connect'
        self.assertEqual(self.press(name), ((self.connection_command(UiAction.SAVE_AND_CONNECT_SINOPAC, sinopac_settings=settings),), ()))

    def test_certificate_activation_account_selection_and_disconnect(self):
        accepted = self.connected(certificate_path='')
        panel = self.window.broker_panel
        with patch.object(QFileDialog, 'getOpenFileName', return_value=('C:/fake/chosen.pfx', '')):
            panel.choose_certificate.click()
        settings = replace(accepted, certificate_path='C:/fake/chosen.pfx')
        self.assertEqual(self.press('sinopac_activate_certificate'), ((self.connection_command(UiAction.ACTIVATE_SINOPAC_CA, sinopac_settings=settings),), ()))
        sent = len(self.facade.commands)
        panel.account_boxes['future-1'].click()
        self.drain()
        expected = self.connection_command(UiAction.SELECT_SINOPAC_ACCOUNTS, sinopac_accounts=('stock-1', 'future-1'))
        self.assertEqual(self.facade.commands[sent:], [expected])
        sent, asked = self.press('sinopac_disconnect')
        self.assertEqual(asked, (ui_text('m2.connection.disconnect_confirm'),))
        self.assertEqual(sent, (self.connection_command(UiAction.DISCONNECT_SINOPAC),))
        self.assertEqual(self.press('sinopac_disconnect', answer=False), ((), (ui_text('m2.connection.disconnect_confirm'),)))

    def test_add_context_and_shutdown(self):
        caption = ui_text('v2.broker_sim')
        with (
            patch.object(QInputDialog, 'getItem', return_value=(caption, True)),
            patch.object(QFileDialog, 'getOpenFileName', return_value=('C:/fake/profile.json', '')),
        ):
            sent, asked = self.press('add_context_button')
        expected = self.command(UiAction.ADD_CONTEXT, environment=Environment.BROKER_SIMULATION, profile_ref='C:/fake/profile.json')
        self.assertEqual((sent, asked), ((expected,), ()))
        summary = ui_text('v2.shutdown_summary').format(len(self.window.state.positions), len(self.window.state.orders))
        self.assertEqual(self.press('shutdown_button'), ((self.command(UiAction.SHUTDOWN_ENGINE),), (summary,)))

    def test_switching_account_with_an_unsaved_draft_confirms_and_sends_the_switch(self):
        contexts = (ContextOption('book', 'Book', Environment.LOCAL, (ACCOUNT, 'local-future')),)
        self.apply(contexts=contexts, context_id='book', positions=())
        self.window.stock_budget.setText('55000')
        self.window._dirty_settings()
        sent, asked = len(self.facade.commands), []
        with patch.object(self.window, '_confirm', side_effect=lambda text: asked.append(text) or True):
            index = next(i for i in range(self.window.account.count()) if tuple(self.window.account.itemData(i)) == ('book', 'local-future'))
            self.window.account.setCurrentIndex(index)
            self.drain()
        self.assertEqual(asked, [ui_text('m2.connection.unsaved')])
        expected = UiCommand(
            UiAction.SWITCH_CONTEXT,
            self.window.state.version,
            environment=Environment.LOCAL,
            account_ref='local-future',
            context_id='book',
            context_epoch=self.window.state.context_epoch,
        )
        self.assertEqual(self.facade.commands[sent:], [expected])

    def select(self, **changes):
        strategy = replace(self.window.state.strategies[0], allocation=Decimal('60000'), **changes)
        self.apply(strategies=(strategy,), positions=())
        self.window.strategies.selectRow(0)
        return strategy

    def test_activate(self):
        strategy = self.select()
        text = ui_text('v2.deploy_summary').format(
            strategy.name,
            1,
            ui_text('v2.local'),
            ACCOUNT,
            'TWSE:2330',
            ui_text('v2.policy_range').format(ui_text('v2.swing'), '3', '5'),
            Decimal('60000'),
            strategy.risk_fraction * 100,
        )
        text += '\n' + ui_text('v2.expiry_summary').format(ui_text('v2.expiry_exit'), ui_text('v2.no_roll_target'))
        text += '\n' + ui_text('m4.sale')
        text += '\n' + ui_text('m4.example').format(self.window.state.trading_day, ui_text('watch.unknown'))
        self.assertEqual(self.press('deploy_button'), ((self.command(UiAction.DEPLOY, 'strategy-1:1'),), (text,)))
        self.assertEqual(self.press('deploy_button', answer=False), ((), (text,)))

    def test_disable_delete_and_clone(self):
        strategy = self.select(state='ACTIVE')
        for name, action, warning in (
            ('disable_strategy_button', UiAction.DISABLE_STRATEGY, 'u3.disable_warning'),
            ('delete_strategy_button', UiAction.DELETE_STRATEGY, 'u3.delete_warning'),
        ):
            with self.subTest(button=name):
                text = ui_text('m2m.confirm_scope').format(ACCOUNT, strategy.name + '\n' + ui_text(warning))
                self.assertEqual(self.press(name), ((self.command(action, 'strategy-1:1'),), (text,)))
                self.assertEqual(self.press(name, answer=False), ((), (text,)))
        self.assertEqual(self.press('clone_strategy_button'), ((self.command(UiAction.CLONE_STRATEGY, 'strategy-1:1'),), ()))

    def test_local_step_and_research_navigation(self):
        self.select()
        self.assertEqual(self.press('strategy_step'), ((self.command(UiAction.STEP),), ()))
        self.assertEqual(self.press('go_strategy_research'), ((), ()))
        self.assertEqual(self.window.strategy_tabs.currentIndex(), 1)

    def test_adjusting_parameters_sends_the_revision_the_wizard_built(self):
        self.select()

        def accept(wizard):
            wizard.direction.setCurrentIndex(wizard.direction.findData(Side.BUY))
            wizard.rules.setCurrentIndex(wizard.rules.findData('MA_CROSS'))
            # The wizard cannot preselect the saved risk (findData does not match a Decimal), so the user picks it.
            wizard.risk.setCurrentIndex(0)
            wizard.accept()
            return QDialog.DialogCode.Accepted

        with patch.object(StrategyWizard, 'exec', accept):
            sent, asked = self.press('version_button')
        form = StrategyForm(
            'Local strategy',
            Market.STOCK,
            HoldingKind.SWING,
            3,
            5,
            Side.BUY,
            'TWSE:2330',
            ACCOUNT,
            Environment.LOCAL,
            Decimal('60000'),
            Decimal('0.02'),
            'MA_CROSS',
            'strategy-1',
        )
        parameters = StrategyParameters('1d', Decimal('0.03'), Decimal('100000'), 1, False, False, 'EXACT')
        expected = self.command(UiAction.REVISE_STRATEGY, 'strategy-1:1', strategy=form, strategy_parameters=parameters)
        self.assertEqual((sent, asked), ((expected,), ()))

    def test_creating_a_strategy_sends_the_draft_the_wizard_built(self):
        forms = []

        def accept(wizard):
            wizard.accept()
            forms.append((wizard.accepted_form, wizard.accepted_parameters))
            return QDialog.DialogCode.Accepted

        with patch.object(StrategyWizard, 'exec', accept):
            sent, asked = self.press('new_strategy_button')
        ((form, parameters),) = forms
        expected = self.command(UiAction.CREATE_TYPED_STRATEGY, strategy=form, strategy_parameters=parameters)
        self.assertEqual((sent, asked), ((expected,), ()))

    def test_creating_from_a_research_model_sends_what_the_dialog_built(self):
        state = replace(_sim_state(strategies=(_model_strategy(),)), version=self.window.state.version + 1)
        self.facade.state = state
        self.window.apply_state(state)
        forms = []

        def accept(dialog):
            dialog.accept()
            forms.append((dialog.accepted_form, dialog.accepted_parameters))
            return QDialog.DialogCode.Accepted

        with patch.object(ResearchModelDialog, 'exec', accept):
            sent, asked = self.press('research_model_create')
        ((form, parameters),) = forms
        expected = self.command(UiAction.CREATE_TYPED_STRATEGY, strategy=form, strategy_parameters=parameters)
        self.assertEqual((sent, asked), ((expected,), ()))


if __name__ == '__main__':
    unittest.main()
