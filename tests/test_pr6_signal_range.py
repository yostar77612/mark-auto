from decimal import Decimal as D
import unittest


class DailySignalRangeTests(unittest.TestCase):
    def test_signal_range_adjusts_with_prices_without_changing_raw_fills(self):
        from test_daily_previous_close import PreviousCloseValidationTests

        case = PreviousCloseValidationTests()
        case.setUp()
        signal = case.history.signal_history(case.calendar, case.days[1])[0]
        raw = case.history.raw_completed(case.calendar)[0]
        self.assertEqual((signal.high, signal.low), (D('99.99'), D('98.01')))
        self.assertEqual((raw.high, raw.low), (D('101'), D('99')))
