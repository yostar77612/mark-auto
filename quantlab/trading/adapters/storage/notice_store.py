"""Notices, daily summaries and closing points on disk (M12-B): their own SQLite file, rows are only ever added.

The first row of a key stays, so writing something again after a restart changes nothing. A closing point that turned out to be
wrong gets another revision beside the first one. Only what is older than the time
it is kept goes. A file that cannot be read is left exactly as it is, and nothing is written to it.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
import sqlite3
from threading import Lock

from quantlab.trading.domain.notices import Notice
from quantlab.trading.domain.validation import DomainError

SCHEMA_VERSION = 1
DAMAGED = 'notice_store_damaged'
UNWRITTEN = 'journal_failed'
_CLOSE = 'trade_date,source,strategy_id,version'
# Version 1 readers require a known code for every notice and prune orphan marks.
_EXTRA_CODES = {'LEDGER_USAGE', 'ENGINE_RECOVERED'}
_NOTICE_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS {prefix}notices(notice_id TEXT PRIMARY KEY, code TEXT NOT NULL, subject TEXT NOT NULL, level TEXT NOT NULL,'
    ' position TEXT NOT NULL, detail TEXT NOT NULL, started_at TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS {prefix}marks(notice_id TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL, level TEXT NOT NULL, position TEXT NOT NULL,'
    ' PRIMARY KEY(notice_id, kind, at))',
)
_SCHEMA = (
    *(statement.format(prefix='') for statement in _NOTICE_SCHEMA),
    # The minutes of the day session in which somebody looked at the program, and those with the market connected.
    'CREATE TABLE IF NOT EXISTS looked(trade_date TEXT NOT NULL, minute INTEGER NOT NULL, PRIMARY KEY(trade_date, minute))',
    'CREATE TABLE IF NOT EXISTS seen(trade_date TEXT NOT NULL, minute INTEGER NOT NULL, PRIMARY KEY(trade_date, minute))',
    'CREATE TABLE IF NOT EXISTS summaries(trade_date TEXT NOT NULL, complete INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(trade_date, complete))',
    f'CREATE TABLE IF NOT EXISTS closes(trade_date TEXT NOT NULL, source TEXT NOT NULL, strategy_id TEXT NOT NULL, version TEXT NOT NULL,'
    f' realized TEXT NOT NULL, unrealized TEXT NOT NULL, costs TEXT NOT NULL, equity TEXT NOT NULL, model TEXT NOT NULL, began INTEGER NOT NULL,'
    f' revision INTEGER NOT NULL, written_at TEXT NOT NULL, PRIMARY KEY({_CLOSE},revision))',
    f'CREATE TABLE IF NOT EXISTS revoked(trade_date TEXT NOT NULL, source TEXT NOT NULL, strategy_id TEXT NOT NULL, version TEXT NOT NULL,'
    f' revision INTEGER NOT NULL, PRIMARY KEY({_CLOSE},revision))',  # that one and every former one
    'CREATE TABLE IF NOT EXISTS remembered(id INTEGER PRIMARY KEY, name TEXT NOT NULL, value TEXT NOT NULL)',
)
_ADD = {
    'notice': 'INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?,?,?)',
    'mark': 'INSERT OR IGNORE INTO marks VALUES(?,?,?,?,?)',
    'extra_notice': 'INSERT OR IGNORE INTO extra_notices VALUES(?,?,?,?,?,?,?)',
    'extra_mark': 'INSERT OR IGNORE INTO extra_marks VALUES(?,?,?,?,?)',
    'looked': 'INSERT OR IGNORE INTO looked VALUES(?,?)',
    'seen': 'INSERT OR IGNORE INTO seen VALUES(?,?)',
    'summary': 'INSERT OR IGNORE INTO summaries VALUES(?,?,?)',
    'close': 'INSERT OR IGNORE INTO closes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
    'revoked': 'INSERT OR IGNORE INTO revoked VALUES(?,?,?,?,?)',
    'remembered': 'INSERT INTO remembered(name,value) VALUES(?,?)',
}
Row = tuple[str, tuple]  # a name of _ADD and the values


class NoticeStore:
    """One connection shared by the notice thread, which writes, and by the readers of the screen."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self._damaged = False
        self._closed = False

    def _open(self) -> sqlite3.Connection:
        """The caller holds the lock. The file is checked before anything is written to it."""
        if self._closed:
            raise DomainError(UNWRITTEN, 'notice store closed')
        if self._damaged:
            raise DomainError(DAMAGED, 'kept as it is')
        if self._db is not None:
            return self._db
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2, check_same_thread=False, isolation_level=None)
        try:
            healthy = db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if not healthy or version > SCHEMA_VERSION:
                raise sqlite3.DatabaseError('unreadable notice store')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            for statement in _NOTICE_SCHEMA:
                db.execute(statement.format(prefix='extra_'))
            if version != SCHEMA_VERSION:
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        except sqlite3.OperationalError:  # locked or unreachable for now; asked again later
            db.close()
            raise
        except sqlite3.DatabaseError:
            db.close()
            self._damaged = True
            raise DomainError(DAMAGED, 'kept as it is') from None
        self._db = db
        return db

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                db = self._open()
                db.execute('BEGIN IMMEDIATE')
                try:
                    yield db
                    db.execute('COMMIT')
                except BaseException:
                    if db.in_transaction:  # a full disk has rolled it back already
                        db.execute('ROLLBACK')
                    raise
            except (sqlite3.Error, OSError) as error:
                raise DomainError(UNWRITTEN, 'notice store write') from error

    def _rows(self, query: str, values: tuple = ()) -> list[tuple]:
        with self._lock:
            if self._db is None and not self.path.exists():
                return []  # nothing recorded yet: reading must not create the file
            try:
                return self._open().execute(query, values).fetchall()
            except (sqlite3.Error, OSError) as error:
                raise DomainError(UNWRITTEN, 'notice store read') from error

    def add(self, rows: Sequence[Row]) -> None:
        """All of them or none."""
        with self._transaction() as db:
            for name, values in rows:
                if name == 'notice' and values[1] in _EXTRA_CODES:
                    name = 'extra_notice'
                elif name == 'mark' and db.execute('SELECT 1 FROM extra_notices WHERE notice_id=?', (values[0],)).fetchone():
                    name = 'extra_mark'
                db.execute(_ADD[name], values)

    def prune(self, before: date) -> None:
        """Remove what is older. A notice that still lasts stays, and so does every closing point."""
        day = before.isoformat()
        with self._transaction() as db:
            for prefix in ('', 'extra_'):
                db.execute(
                    f"DELETE FROM {prefix}notices WHERE substr(started_at,1,10)<? AND notice_id IN "
                    f"(SELECT notice_id FROM {prefix}marks WHERE kind IN ('END','REPLACED','CLOSED') AND substr(at,1,10)<?)",
                    (day, day),
                )
                db.execute(f'DELETE FROM {prefix}marks WHERE notice_id NOT IN (SELECT notice_id FROM {prefix}notices)')
            for table in ('looked', 'seen', 'summaries'):
                db.execute(f'DELETE FROM {table} WHERE trade_date<?', (day,))
            db.execute('DELETE FROM remembered WHERE id NOT IN (SELECT max(id) FROM remembered GROUP BY name)')

    def notices(self, since: datetime | None = None, limit: int = 500) -> tuple[Notice, ...]:
        """The newest of those that began or ended since then or still last, newest first."""
        query = (
            "SELECT n.notice_id,n.code,n.subject,n.level,n.position,n.detail,n.started_at,max(CASE WHEN m.kind='REPEAT' THEN m.at END),"
            " max(CASE WHEN m.kind IN ('END','REPLACED','CLOSED') THEN m.at END),max(m.kind IN ('REPLACED','CLOSED')),max(m.level='URGENT'),max(m.kind='CLOSED')"
            ' FROM {prefix}notices n LEFT JOIN {prefix}marks m ON m.notice_id=n.notice_id GROUP BY n.notice_id'
        )
        rows = []
        positions = 'SELECT notice_id,position,max(at) FROM {prefix}marks GROUP BY notice_id'
        latest = {row[0]: row[1] for row in self._rows(positions.format(prefix='') + ' UNION ALL ' + positions.format(prefix='extra_'))}
        for row in self._rows(query.format(prefix='') + ' UNION ALL ' + query.format(prefix='extra_')):
            started = datetime.fromisoformat(row[6])
            ended = datetime.fromisoformat(row[8]) if row[8] else None
            if since is not None and ended is not None and ended < since:
                continue
            repeated = datetime.fromisoformat(row[7]) if row[7] else started
            level = 'URGENT' if row[10] else row[3]
            rows.append(Notice(row[0], row[1], row[2], level, latest.get(row[0], row[4]), row[5], started, repeated, ended, bool(row[9]), bool(row[11])))
        rows.sort(key=lambda row: row.started_at, reverse=True)
        return tuple(rows[:limit])

    def seen(self, day: date) -> frozenset[int]:
        return frozenset(row[0] for row in self._rows('SELECT minute FROM seen WHERE trade_date=?', (day.isoformat(),)))

    def looked(self, day: date) -> frozenset[int]:
        return frozenset(row[0] for row in self._rows('SELECT minute FROM looked WHERE trade_date=?', (day.isoformat(),)))

    def seen_dates(self) -> tuple[date, ...]:
        return tuple(date.fromisoformat(row[0]) for row in self._rows('SELECT DISTINCT trade_date FROM seen ORDER BY trade_date'))

    def last_seen(self) -> tuple[date, int] | None:
        rows = self._rows('SELECT trade_date,minute FROM seen ORDER BY trade_date DESC,minute DESC LIMIT 1')
        return (date.fromisoformat(rows[0][0]), rows[0][1]) if rows else None

    def summary(self, day: date) -> tuple[bool, str] | None:
        """The complete one once there is one."""
        rows = self._rows('SELECT complete,payload FROM summaries WHERE trade_date=? ORDER BY complete DESC LIMIT 1', (day.isoformat(),))
        return (bool(rows[0][0]), rows[0][1]) if rows else None

    def summary_dates(self) -> dict[date, bool]:
        rows = self._rows('SELECT trade_date,max(complete) FROM summaries GROUP BY trade_date ORDER BY trade_date DESC')
        return {date.fromisoformat(row[0]): bool(row[1]) for row in rows}

    def closes(self) -> list[tuple]:
        """The last revision of each point the program still stands by."""
        return self._rows(
            f'SELECT {_CLOSE},realized,unrealized,costs,equity,model,began,max(revision) FROM closes AS c WHERE NOT EXISTS (SELECT 1 FROM revoked AS r'
            ' WHERE (r.trade_date,r.source,r.strategy_id,r.version)=(c.trade_date,c.source,c.strategy_id,c.version) AND r.revision>=c.revision)'
            f' GROUP BY {_CLOSE} ORDER BY {_CLOSE}'
        )

    def revisions(self) -> dict[tuple[str, ...], int]:
        """The last revision of every point, those taken back as well."""
        return {row[:4]: row[4] for row in self._rows(f'SELECT {_CLOSE},max(revision) FROM closes GROUP BY {_CLOSE}')}

    def remembered(self) -> dict[str, str]:
        return {row[0]: row[1] for row in self._rows('SELECT name,value,max(id) FROM remembered GROUP BY name')}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            db, self._db = self._db, None
            if db is not None:
                db.close()
