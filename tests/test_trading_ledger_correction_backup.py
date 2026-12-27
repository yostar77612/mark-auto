"""Real SQLite in a disposable directory; no broker or user state."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.ledger_correction_backup import back_up_before_correction


class CorrectionBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = datetime.now(timezone.utc)
        self.path = Path(temp.name).resolve() / 'mock.sqlite'
        self.book = Ledger(self.path, 'isolated', self.now)
        self.addCleanup(self.book.close)
        self.book.append('first', 'old', self.now, expected_sequence=0)
        self.book.append('pending', 'sentinel' * 1024, self.now, expected_sequence=1)
        self.original = self.book.replay()

    def test_wal_and_compressed_event_survive_independent_reopen(self):
        self.assertGreater(Path(str(self.path) + '-wal').stat().st_size, 32)
        filename = back_up_before_correction(self.book, 2, self.now)
        self.assertIn('-before-ledger-correction-', filename)
        copy = Ledger(self.path.parent / 'backups' / filename, 'isolated', self.now)
        try:
            self.assertEqual(copy.replay(), self.original)
        finally:
            copy.close()
        self.assertNotEqual(filename, back_up_before_correction(self.book, 2, self.now))
        self.assertEqual(self.original, self.book.replay())

    def test_no_admission_after_stale_version_corrupt_copy_or_disk_failure(self):
        with self.assertRaises(DomainError):
            back_up_before_correction(self.book, 1, self.now)
        for failure in (OSError('no space'), lambda source, path, expired: path.write_bytes(b'not a database')):
            with patch('quantlab.trading.runtime.ledger_correction_backup._copy_snapshot', side_effect=failure), self.assertRaises(DomainError):
                back_up_before_correction(self.book, 2, self.now)
            self.assertEqual(self.original, self.book.replay())
            self.assertFalse(list((self.path.parent / 'backups').glob('*.sqlite')))
