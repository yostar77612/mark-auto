"""Independent offline acceptance witnesses; no network. See sibling rehearsal support."""

import unittest
from ledger_correction_rehearsal_support import exercise


class PublicCorrectionRefusalTests(unittest.TestCase):
    def test_larger(self):
        exercise(self, 'larger')

    def test_reverse(self):
        exercise(self, 'reverse')

    def test_unknown_contract(self):
        exercise(self, 'unknown_contract')

    def test_unknown_local(self):
        exercise(self, 'unknown_local')

    def test_multi_partial(self):
        exercise(self, 'multi_partial')

    def test_multi_span(self):
        exercise(self, 'multi_span')

    def test_changed(self):
        exercise(self, 'changed')

    def test_stale(self):
        exercise(self, 'stale')

    def test_quick(self):
        exercise(self, 'quick')

    def test_no_owner(self):
        exercise(self, 'no_owner')

    def test_expired(self):
        exercise(self, 'expired')

    def test_envelope_inner_account(self):
        exercise(self, 'envelope_inner_account')

    def test_envelope_inner_env(self):
        exercise(self, 'envelope_inner_env')

    def test_backup_error(self):
        exercise(self, 'backup_error')
