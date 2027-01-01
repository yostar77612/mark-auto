"""A settings file that cannot be read still pauses automatic trading; only a lost fee record does not."""

import unittest

from quantlab.trading.application.research_model_execution import NON_PAUSING_INTRADAY_CODES


class PauseCodeTests(unittest.TestCase):
    def test_settings_unavailable_still_pauses(self):
        self.assertNotIn('settings_unavailable', NON_PAUSING_INTRADAY_CODES)
        self.assertIn('fee_schedule_invalid', NON_PAUSING_INTRADAY_CODES)
