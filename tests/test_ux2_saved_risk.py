"""The saved risk fraction is shown where it is edited, and saving without touching it sends it back unchanged.

findData compares Python objects by identity, so an equal Decimal was not found: both boxes stayed blank after loading
and the first save sent no risk at all, which the engine refuses.
"""

from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QDialog

from desktop_app.features.trading.wizard import StrategyWizard
from quantlab.trading.application.contracts import SettingsForm, UiAction
from quantlab.trading.domain.models import Side
from tests import test_trading_ui as support

# loaded value -> the entry shown for it; an unlisted value leaves the box blank rather than showing another one
CASES = (('0.02', 0), ('0.03', 1), ('0.025', -1))


class SavedRiskTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    setUp = support.TradingUiTests.setUp
    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)

    def test_the_settings_page_shows_and_saves_back_the_saved_risk(self):
        for text, shown in CASES:
            with self.subTest(risk=text):
                saved = Decimal(text)  # a new object every time, as a decoded engine answer is
                self.apply(settings=SettingsForm(Decimal('60000'), Decimal('40000'), saved))
                self.assertEqual(self.window.setting_risk.currentIndex(), shown)
                self.window.advanced.setChecked(True)
                self.window.findChild(support.QPushButton, 'save_settings_button').click()
                self.drain()
                command = self.facade.commands[-1]
                self.assertEqual((command.action, command.settings.risk_fraction), (UiAction.SAVE_SETTINGS, saved))

    def test_adjusting_parameters_shows_and_sends_back_the_strategy_s_risk(self):
        for text, shown in CASES:
            with self.subTest(risk=text):
                strategy = replace(self.window.state.strategies[0], allocation=Decimal('60000'), risk_fraction=Decimal(text))
                markets = tuple(replace(item, price=item.price or Decimal('40')) for item in self.window.state.markets)
                self.apply(strategies=(strategy,), positions=(), markets=markets)
                self.window.strategies.selectRow(0)
                seen = {}

                def accept(wizard):
                    seen['shown'] = wizard.risk.currentIndex()
                    # Direction and rules are cleared on purpose; the risk is left as it was loaded.
                    wizard.direction.setCurrentIndex(wizard.direction.findData(Side.BUY))
                    wizard.rules.setCurrentIndex(wizard.rules.findData('MA_CROSS'))
                    wizard.allocation.setText('60000')  # sizes the estimate, which reads the risk
                    seen['hint'] = wizard.options.size_hint.text()
                    wizard._summary()
                    wizard.accept()
                    return QDialog.DialogCode.Accepted

                with patch.object(StrategyWizard, 'exec', accept):
                    self.window.version_button.click()
                self.drain()
                command = self.facade.commands[-1]
                self.assertEqual(seen['shown'], shown)
                self.assertTrue(seen['hint'])
                self.assertEqual((command.action, command.strategy.risk_fraction), (UiAction.REVISE_STRATEGY, Decimal(text)))
                self.window._clear_pending_wizard()


if __name__ == '__main__':
    unittest.main()
