"""One copy a day of the ledgers, the settings and the shadow record; K lines can be downloaded again and are left out."""

from contextlib import closing, nullcontext
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.storage import daily_backup
from quantlab.trading.adapters.storage.daily_backup import KEEP_DAYS, copy_day
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import server
from quantlab.trading.runtime.unix_socket import unix_endpoint

NOW = datetime(2026, 12, 23, 1, tzinfo=timezone.utc)
DAY = date(2026, 12, 23)


class DailyBackupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.ledger = Ledger(self.root / 'manual-trading-v2.sqlite', 'scope', NOW)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.append('STATE', 'first', NOW, expected_sequence=0)
        (self.root / 'market').mkdir()

    def record(self, name, rows=1):
        with closing(sqlite3.connect(self.root / 'market' / name)) as db:
            db.execute('CREATE TABLE seen(n INTEGER)')
            db.executemany('INSERT INTO seen VALUES(?)', ((n,) for n in range(rows)))
            db.commit()

    def names(self, folder):
        return sorted(path.relative_to(folder).as_posix() for path in folder.rglob('*') if path.is_file())

    def test_the_copy_holds_what_cannot_be_downloaded_again(self):
        for name in ('settings.json', 'stock_maintenance.json', '.sinopac-account-alias.key', 'engine-session-v2.json', 'engine-startup.log'):
            (self.root / name).write_text(name, encoding='utf-8')
        for name in ('sector_groups.json', 'alert_rules.json', 'alert_events.jsonl', 'symbol_directory.json'):
            (self.root / 'market' / name).write_text('{}', encoding='utf-8')
        for name in ('shadow_record.sqlite3', 'notices.sqlite3', 'klines.sqlite3', 'market_daily.sqlite3'):
            self.record(name)
        folder = copy_day(self.root, DAY)
        self.assertEqual(folder, self.root / 'backups' / '2026-12-23')
        self.assertEqual(
            self.names(folder),
            [
                '.sinopac-account-alias.key',
                'manual-trading-v2.sqlite',
                'market/alert_rules.json',
                'market/notices.sqlite3',
                'market/sector_groups.json',
                'market/shadow_record.sqlite3',
                'settings.json',
                'stock_maintenance.json',
            ],
        )
        self.assertEqual((folder / 'settings.json').read_text(encoding='utf-8'), 'settings.json')

    def test_an_open_ledger_is_copied_whole_and_goes_on(self):
        """What the write-ahead log still holds is part of the ledger; copying the file alone would lose it."""
        self.assertTrue((self.root / 'manual-trading-v2.sqlite-wal').stat().st_size)
        folder = copy_day(self.root, DAY)
        self.ledger.append('STATE', 'second', NOW, expected_sequence=1)
        with closing(Ledger(folder / 'manual-trading-v2.sqlite', 'scope', NOW + timedelta(minutes=1))) as copy:
            self.assertEqual([event.payload for event in copy.replay()], ['first'])
        self.assertEqual([event.payload for event in self.ledger.replay()], ['first', 'second'])

    def test_one_copy_a_day_that_is_never_written_again(self):
        folder = copy_day(self.root, DAY)
        before = (folder / 'manual-trading-v2.sqlite').read_bytes()
        self.ledger.append('STATE', 'second', NOW, expected_sequence=1)
        self.assertIsNone(copy_day(self.root, DAY))
        self.assertEqual((folder / 'manual-trading-v2.sqlite').read_bytes(), before)
        self.assertIsNotNone(copy_day(self.root, DAY + timedelta(days=1)))

    def test_a_copy_that_failed_is_no_copy_and_is_made_again(self):
        """Neither a damaged source nor a full disk may leave a folder that looks like a backup, or push out a good one."""
        good = [copy_day(self.root, DAY - timedelta(days=n)) for n in range(KEEP_DAYS, 0, -1)]
        for name, broken in (('_checked', DomainError('journal_failed', 'damaged')), ('_checked', OSError('full'))):
            with self.subTest(error=broken), patch.object(daily_backup, name, side_effect=broken), self.assertRaises(type(broken)):
                copy_day(self.root, DAY)
            self.assertFalse((self.root / 'backups' / '2026-12-23').exists())
            self.assertTrue(all(folder.exists() for folder in good))
        (self.root / 'backups' / '.partial').mkdir(exist_ok=True)
        (self.root / 'backups' / '.partial' / 'gone-since.json').write_text('{}', encoding='utf-8')
        self.assertEqual(self.names(copy_day(self.root, DAY)), ['manual-trading-v2.sqlite'], 'nothing of the failed attempt')

    def damaged(self, path):
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE seen(n INTEGER)')
            db.executemany('INSERT INTO seen VALUES(?)', ((n,) for n in range(5000)))
            db.commit()
        raw = bytearray(path.read_bytes())
        raw[8192:12288] = b'\xff' * 4096
        path.write_bytes(raw)
        return bytes(raw)

    def test_a_damaged_source_is_refused(self):
        self.damaged(self.root / 'another-ledger.sqlite')
        with self.assertRaises((DomainError, sqlite3.DatabaseError)):
            copy_day(self.root, DAY)
        self.assertFalse((self.root / 'backups' / '2026-12-23').exists())

    def test_a_damaged_shadow_record_is_left_out_and_reported_and_the_ledger_is_copied(self):
        """It is a record beside the ledgers: they are copied without it, and the failure still reaches the engine log."""
        for name, raw in (('torn', None), ('no database', b'not a database' * 500)):
            with self.subTest(name):
                day = DAY if raw is None else DAY + timedelta(days=1)
                path = self.root / 'market' / 'shadow_record.sqlite3'
                path.unlink(missing_ok=True)
                before = self.damaged(path) if raw is None else raw
                path.write_bytes(before)
                with self.assertLogs(daily_backup.logger, 'ERROR'), self.assertRaises((DomainError, sqlite3.DatabaseError)):
                    copy_day(self.root, day)
                folder = self.root / 'backups' / day.isoformat()
                self.assertEqual(self.names(folder), ['manual-trading-v2.sqlite'])
                with closing(Ledger(folder / 'manual-trading-v2.sqlite', 'scope', NOW + timedelta(minutes=1))) as copy:
                    self.assertEqual([event.payload for event in copy.replay()], ['first'])
                self.assertEqual(path.read_bytes(), before)  # left as it is
                self.assertIsNone(copy_day(self.root, day))  # the day has its copy; nothing is made again

    def test_a_damaged_notice_file_costs_neither_the_ledger_nor_the_shadow_record_its_copy(self):
        self.record('shadow_record.sqlite3')
        self.damaged(self.root / 'market' / 'notices.sqlite3')
        with self.assertLogs(daily_backup.logger, 'ERROR') as logs, self.assertRaises((DomainError, sqlite3.DatabaseError)):
            copy_day(self.root, DAY)
        self.assertIn('without notices.sqlite3', logs.output[0])
        self.assertEqual(self.names(self.root / 'backups' / DAY.isoformat()), ['manual-trading-v2.sqlite', 'market/shadow_record.sqlite3'])

    def test_old_copies_still_go_when_the_shadow_record_is_left_out(self):
        for n in range(KEEP_DAYS, 0, -1):
            copy_day(self.root, DAY - timedelta(days=n))
        (self.root / 'market' / 'shadow_record.sqlite3').write_bytes(b'not a database' * 500)
        with self.assertLogs(daily_backup.logger, 'ERROR'), self.assertRaises(sqlite3.DatabaseError):
            copy_day(self.root, DAY)
        self.assertEqual(len([path for path in (self.root / 'backups').iterdir() if path.name[0] != '.']), KEEP_DAYS)

    def test_only_the_oldest_of_its_own_copies_are_removed(self):
        backups = self.root / 'backups'
        for name in ('2019-01-01-mine', 'notes'):
            (backups / name).mkdir(parents=True)
        for n in range(KEEP_DAYS + 2):
            copy_day(self.root, DAY + timedelta(days=n))
        kept = sorted(path.name for path in backups.iterdir())
        self.assertEqual(kept, ['2019-01-01-mine', *((DAY + timedelta(days=n)).isoformat() for n in range(2, KEEP_DAYS + 2)), 'notes'])

    def test_an_old_copy_that_is_in_use_is_kept_whole(self):
        """Removing it file by file would leave a folder with the name of a day and without its ledger."""
        oldest = copy_day(self.root, DAY - timedelta(days=KEEP_DAYS))
        for n in range(KEEP_DAYS - 1, 0, -1):
            copy_day(self.root, DAY - timedelta(days=n))
        original = shutil.rmtree

        def held(path, *args, **kwargs):  # as when another program reads a file of the folder
            next(path.rglob('*.sqlite')).unlink()
            raise PermissionError(path)

        with patch.object(shutil, 'rmtree', held), self.assertRaises(PermissionError):
            copy_day(self.root, DAY)
        self.assertTrue((self.root / 'backups' / DAY.isoformat()).exists())
        self.assertFalse(oldest.exists())
        self.assertIs(shutil.rmtree, original)
        self.assertIsNotNone(copy_day(self.root, DAY + timedelta(days=1)))
        self.assertEqual(sum(path.is_dir() for path in (self.root / 'backups').iterdir()), KEEP_DAYS, 'and the remains are gone')

    def test_what_cannot_be_removed_yet_does_not_cost_the_copy_of_today(self):
        for n in range(KEEP_DAYS, 0, -1):
            copy_day(self.root, DAY - timedelta(days=n))
        (self.root / 'backups' / '.removed').mkdir()
        with patch.object(shutil, 'rmtree', side_effect=PermissionError), self.assertRaises(PermissionError):
            copy_day(self.root, DAY)
        self.assertEqual(self.names(self.root / 'backups' / DAY.isoformat()), ['manual-trading-v2.sqlite'])

    def test_the_copy_of_a_read_only_file_can_be_removed(self):
        """Windows deletes no read-only file: such a copy would stop every later backup for good."""
        settings = self.root / 'settings.json'
        settings.write_text('{}', encoding='utf-8')
        settings.chmod(0o444)
        self.addCleanup(settings.chmod, 0o644)
        self.assertTrue((copy_day(self.root, DAY) / 'settings.json').stat().st_mode & 0o200)


class DailyBackupThreadTests(unittest.TestCase):
    def test_a_failure_is_logged_and_tried_again(self):
        """The thread is the outermost place: a full disk must stop neither the engine nor tomorrow's copy."""
        stopped, seen = Event(), []
        faults = [OSError('full'), sqlite3.DatabaseError('damaged'), DomainError('journal_failed', 'damaged')]

        def copy(root, day):
            seen.append((root, day))
            if faults:
                raise faults.pop(0)
            stopped.set()

        clock = SimpleNamespace(now=lambda zone: datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc).astimezone(zone))
        with patch.object(server, 'copy_day', copy), patch.object(server, '_BACKUP_CHECK_SECONDS', 0.01), patch.object(server, 'datetime', clock):
            with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
                worker = Thread(target=server._backup_daily, args=(Path('engine'), stopped), daemon=True)
                worker.start()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(seen, [(Path('engine'), date(2026, 12, 24))] * 4, 'the day of Taipei')
        self.assertEqual([('daily backup' in line) for line in logs.output], [True] * 3)

    def test_the_engine_runs_it(self):
        started = {}

        class Recorded(Thread):
            def start(self):
                started[self.name] = self
                super().start()

        with tempfile.TemporaryDirectory() as folder, nullcontext() if os.name == 'nt' else unix_endpoint(Path(folder).resolve()) as endpoint:
            root = Path(folder).resolve()
            with patch.object(server, 'Thread', Recorded), patch.object(server, '_BACKUP_CHECK_SECONDS', 0.01):
                with patch.object(server, 'copy_day', side_effect=lambda *a: Event().wait(1)) as copied:  # a slow disk
                    engine = Thread(target=server._serve, args=(root,), kwargs={'launch': None, 'engine_factory': None, 'endpoint': endpoint}, daemon=True)
                    with patch.object(server, 'build_runtime') as build:
                        build.return_value.closed = False
                        with patch.object(server, '_heartbeat'), patch.object(server, '_coordinate'), patch.object(server, '_poll_broker'):
                            engine.start()
                            for _ in range(500):
                                if copied.called:
                                    break
                                engine.join(0.01)
                            build.return_value.closed = True
                            engine.join(10)
            self.assertFalse(engine.is_alive())
        self.assertFalse(started['markauto-daily-backup'].is_alive(), 'the engine waits for it: nothing may hold its files afterwards')
        self.assertEqual(copied.call_args.args[0], root)


if __name__ == '__main__':
    unittest.main()
