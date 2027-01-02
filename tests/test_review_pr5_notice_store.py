from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from quantlab.trading.adapters.storage.notice_store import NoticeStore
from quantlab.trading.application.notice_center import Fill, NoticeCenter
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.domain.notices import REPEAT_EVERY, Snapshot


class NoticeDowngradeTests(TestCase):
    def test_old_reader_sees_only_known_codes_and_restart_keeps_escalation_and_event(self):
        path = Path(self.enterContext(TemporaryDirectory())) / 'notices.sqlite3'
        start = datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
        urgent = start + timedelta(seconds=10)
        recovered = Fill('recovered:1', 'ENGINE_RECOVERED', 'TRADING')
        with closing(NoticeStore(path)) as store:
            center = NoticeCenter(store, ())
            center.turn(Snapshot(start, ledger_percent=50, lock='LEDGER'), (recovered,))
            center.turn(Snapshot(urgent, ledger_percent=75, lock='LEDGER'))
            self.assertFalse(center.fault)

        # The old product reads every code in notices and prunes marks without a matching notice.
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT code FROM notices').fetchall(), [('LEDGER_FAILED',)])
            db.execute('DELETE FROM marks WHERE notice_id NOT IN (SELECT notice_id FROM notices)')
            db.commit()

        with closing(NoticeStore(path)) as store:
            center = NoticeCenter(store, ())
            center.turn(Snapshot(urgent + REPEAT_EVERY, ledger_percent=75), (recovered,))
            self.assertFalse(center.fault)
            shown = center.board(NoticeQuery(), 'RECORDING').notices
            (usage,) = (row for row in shown if row.code == 'LEDGER_USAGE')
            (event,) = (row for row in shown if row.code == 'ENGINE_RECOVERED')
            self.assertEqual((usage.started_at, usage.notified_at, usage.level, usage.ended_at), (start, urgent, 'URGENT', None))
            self.assertEqual((event.notified_at, event.ended_at), (start, start))
