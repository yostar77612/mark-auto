"""Independent offline acceptance witnesses; no network. See sibling rehearsal support."""

import unittest
from ledger_correction_rehearsal_support import exercise


class PublicCorrectionBaselineTests(unittest.TestCase):
    def test_observed(self):
        exercise(self, 'observed')

    def test_reboot(self):
        exercise(self, 'reboot')

    def test_mapfailure(self):
        exercise(self, 'mapfailure')

    def test_full(self):
        exercise(self, 'full')

    def test_partial(self):
        exercise(self, 'partial')

    def test_observed_cancel(self):
        exercise(self, 'observed_cancel')

    def test_multi_full(self):
        exercise(self, 'multi_full')
