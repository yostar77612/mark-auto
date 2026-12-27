"""Independent offline acceptance witnesses; no network. See sibling rehearsal support."""

import unittest
from ledger_correction_rehearsal_support import exercise


class PublicSelectedAccountTests(unittest.TestCase):
    def test_nonprimary_observed(self):
        exercise(self, 'nonprimary_observed')
