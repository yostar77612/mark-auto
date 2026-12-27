"""Independent offline acceptance witnesses; no network. See sibling rehearsal support."""

import unittest
from ledger_correction_rehearsal_support import exercise


class PublicCorrectionRiskTests(unittest.TestCase):
    def test_manual_loss(self):
        exercise(self, 'manual_loss')

    def test_manual_normal(self):
        exercise(self, 'manual_normal')
