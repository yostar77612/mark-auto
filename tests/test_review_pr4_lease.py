"""A resumed writer races a new process on the same expired lease."""

from datetime import datetime, timedelta, timezone
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.domain.validation import DomainError

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATE = NOW + timedelta(seconds=31)


def contender(root, barrier):
    for index in range(100):
        path = root / str(index)
        barrier.wait()
        try:
            ledger = Ledger(path, 'book', LATE)
        except DomainError as error:
            if error.code != 'ownership_conflict':
                raise

        else:
            ledger.append('winner', 'new', LATE, expected_sequence=1)
            ledger.abandon()
        barrier.wait()


class LeaseTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_race(self):
        ctx = get_context('spawn')

        barrier = ctx.Barrier(2, timeout=15)
        process = ctx.Process(target=contender, args=(self.root, barrier), daemon=True)
        process.start()

        self.addCleanup(process.join, 5)

        for index in range(100):
            ledger = Ledger(self.root / str(index), 'book', NOW)
            try:
                ledger.append('start', 'first', NOW, expected_sequence=0)

                barrier.wait()
                try:
                    ledger.reacquire(LATE)
                except DomainError as error:
                    self.assertEqual(error.code, 'ownership_conflict')
                    won = False
                else:
                    won = True
                    ledger.append('winner', 'old', LATE, expected_sequence=1)
                barrier.wait()
                self.assertEqual([e.payload for e in ledger.replay()], ['first', 'old' if won else 'new'])
            finally:
                ledger.close()
        process.join(5)
        self.assertEqual(process.exitcode, 0)

    def test_only_expiry_and_verified_own_tip_allow_recovery(self):
        for case in ('active', 'corruption', 'foreign', 'generation'):
            with self.subTest(case=case):
                ledger = Ledger(self.root / case, 'book', NOW)
                self.addCleanup(ledger.close)
                ledger.append('start', 'first', NOW, expected_sequence=0)
                if case == 'corruption':
                    ledger._db.execute("UPDATE events SET payload='broken'")
                if case == 'foreign':
                    other = Ledger(ledger.path, 'different', NOW)
                    other.append('other', 'second', NOW, expected_sequence=1)
                    other.close()
                if case == 'generation':
                    ledger._db.execute('UPDATE owner SET generation=generation+1')
                before = ledger._db.execute('SELECT * FROM owner').fetchall()
                with self.assertRaises(DomainError):
                    ledger.reacquire(NOW if case == 'active' else LATE)
                self.assertEqual(ledger._db.execute('SELECT * FROM owner').fetchall(), before)
