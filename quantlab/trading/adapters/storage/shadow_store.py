"""The shadow record on disk (M12-A): its own SQLite file, rows are only ever added.

Nothing here updates or deletes. The first row of a key stays: a restart that decides the same thing again changes
nothing. A file that cannot be read is left exactly as it is, and nothing is written to it.
"""

from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from threading import Lock

from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.shadow_events import ShadowDecision, ShadowEvent
from quantlab.trading.domain.validation import DomainError

SCHEMA_VERSION = 1
_DAMAGED = 'shadow_store_damaged'
_UNWRITTEN = 'journal_failed'
_SCHEMA = (
    # The first day each version of the rules was recording; earlier days are not judged against it.
    'CREATE TABLE IF NOT EXISTS versions(strategy_id TEXT NOT NULL, version TEXT NOT NULL, since TEXT NOT NULL, PRIMARY KEY(strategy_id, version))',
    'CREATE TABLE IF NOT EXISTS minutes(trade_date TEXT NOT NULL, minute INTEGER NOT NULL, open TEXT NOT NULL, high TEXT NOT NULL,'
    ' low TEXT NOT NULL, close TEXT NOT NULL, volume INTEGER NOT NULL, incomplete INTEGER NOT NULL, PRIMARY KEY(trade_date, minute))',
    'CREATE TABLE IF NOT EXISTS notes(trade_date TEXT NOT NULL, strategy_id TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(trade_date, strategy_id, code))',
    'CREATE TABLE IF NOT EXISTS decisions(strategy_id TEXT NOT NULL, version TEXT NOT NULL, trade_date TEXT NOT NULL,'
    ' decision_minute INTEGER NOT NULL, action TEXT NOT NULL, entry_date TEXT NOT NULL, leg TEXT NOT NULL, side INTEGER NOT NULL,'
    ' minute INTEGER NOT NULL, reason TEXT NOT NULL, quantity INTEGER NOT NULL, model_price TEXT NOT NULL, seen_price TEXT NOT NULL,'
    ' source_at TEXT NOT NULL, received_at TEXT NOT NULL, delay_seconds TEXT NOT NULL, params TEXT NOT NULL, commit_id TEXT NOT NULL,'
    ' PRIMARY KEY(strategy_id, version, trade_date, decision_minute, action))',
    'CREATE TABLE IF NOT EXISTS days(trade_date TEXT NOT NULL, strategy_id TEXT NOT NULL, version TEXT NOT NULL,'
    ' status TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(trade_date, strategy_id, version))',
    'CREATE TABLE IF NOT EXISTS model_events(strategy_id TEXT NOT NULL, version TEXT NOT NULL, trade_date TEXT NOT NULL,'
    ' action TEXT NOT NULL, leg TEXT NOT NULL, entry_date TEXT NOT NULL, side INTEGER NOT NULL, minute INTEGER NOT NULL,'
    ' price TEXT NOT NULL, reason TEXT NOT NULL, quantity INTEGER NOT NULL, net_pnl TEXT NOT NULL,'
    ' PRIMARY KEY(strategy_id, version, trade_date, action, leg))',
    'CREATE TABLE IF NOT EXISTS history_minutes(trade_date TEXT NOT NULL, minute INTEGER NOT NULL, open TEXT NOT NULL,'
    ' high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL, PRIMARY KEY(trade_date, minute))',
)


def history_downloaded(path: Path, instrument_id: str, start: datetime, end: datetime) -> bool:
    """Whether every minute the bar store holds in the range came with the history download, none from live trades.

    Asked of the store's file, read-only: its own reads do not say where a minute came from.
    """
    first, last = (value.astimezone(timezone.utc).isoformat(timespec='microseconds') for value in (start, end))
    try:
        with closing(sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as db:
            row = db.execute(
                "SELECT 1 FROM bars_1m WHERE instrument_id=? AND start_utc>=? AND start_utc<? AND source!='SHIOAJI_KBARS' LIMIT 1",
                (instrument_id, first, last),
            ).fetchone()
    except sqlite3.Error as error:
        raise DomainError('kline_store_unavailable', 'bar store read') from error
    return row is None


def _day(value: str) -> date:
    return date.fromisoformat(value)


def _event(action, entry_date, trade_date, leg, side, minute, price, reason, quantity, net_pnl='') -> ShadowEvent:
    return ShadowEvent(action, _day(entry_date), _day(trade_date), leg, side, minute, Decimal(price), reason, quantity, Decimal(net_pnl) if net_pnl else None)


class ShadowStore:
    """One connection shared by the shadow thread, which writes, and by the readers of the screen."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self._damaged = False
        self._closed = False

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def _open(self) -> sqlite3.Connection:
        """The caller holds the lock. The file is checked before anything is written to it."""
        if self._closed:
            raise DomainError(_UNWRITTEN, 'shadow record closed')
        if self._damaged:
            raise DomainError(_DAMAGED, 'kept as it is')
        if self._db is not None:
            return self._db
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2, check_same_thread=False, isolation_level=None)
        try:
            healthy = db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if not healthy or version > SCHEMA_VERSION:
                raise sqlite3.DatabaseError('unreadable shadow record')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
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
            raise DomainError(_DAMAGED, 'kept as it is') from None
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
                    db.execute('ROLLBACK')
                    raise
            except (sqlite3.Error, OSError) as error:
                raise DomainError(_UNWRITTEN, 'shadow record write') from error

    def _rows(self, query: str, values: tuple = ()) -> list[tuple]:
        with self._lock:
            if self._db is None and not self.path.exists():
                return []  # nothing recorded yet: reading must not create the file
            try:
                return self._open().execute(query, values).fetchall()
            except (sqlite3.Error, OSError) as error:
                raise DomainError(_UNWRITTEN, 'shadow record read') from error

    def add_minute(self, day: date, index: int, bar: LiveBar, incomplete: bool) -> None:
        with self._transaction() as db:
            db.execute(
                'INSERT OR IGNORE INTO minutes VALUES(?,?,?,?,?,?,?,?)',
                (day.isoformat(), index, str(bar.open), str(bar.high), str(bar.low), str(bar.close), bar.volume, int(incomplete)),
            )

    def minutes(self, day: date) -> dict[int, tuple[tuple[Decimal, ...], bool]]:
        rows = self._rows('SELECT minute,open,high,low,close,incomplete FROM minutes WHERE trade_date=?', (day.isoformat(),))
        return {row[0]: (tuple(Decimal(value) for value in row[1:5]), bool(row[5])) for row in rows}

    def add_version(self, day: date, strategy_id: str, version: str) -> None:
        with self._transaction() as db:
            db.execute('INSERT OR IGNORE INTO versions VALUES(?,?,?)', (strategy_id, version, day.isoformat()))

    def since(self, strategy_id: str, version: str) -> date | None:
        rows = self._rows('SELECT since FROM versions WHERE strategy_id=? AND version=?', (strategy_id, version))
        return _day(rows[0][0]) if rows else None

    def add_note(self, day: date, strategy_id: str, code: str) -> None:
        with self._transaction() as db:
            db.execute('INSERT OR IGNORE INTO notes VALUES(?,?,?)', (day.isoformat(), strategy_id, code))

    def notes(self, day: date) -> list[tuple[str, str]]:
        """(strategy or '*' for all, code), in the order they were noted."""
        return self._rows('SELECT strategy_id,code FROM notes WHERE trade_date=? ORDER BY rowid', (day.isoformat(),))

    def add_decision(self, decision: ShadowDecision) -> None:
        event = decision.event
        with self._transaction() as db:
            db.execute(
                'INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    decision.strategy_id,
                    decision.version,
                    event.trade_date.isoformat(),
                    decision.decision_minute,
                    event.action,
                    event.entry_date.isoformat(),
                    event.leg,
                    event.side,
                    event.minute,
                    event.reason,
                    event.quantity,
                    str(event.price),
                    str(decision.seen_price),
                    decision.source_at.isoformat(),
                    decision.received_at.isoformat(),
                    str(decision.delay_seconds),
                    decision.params,
                    decision.commit,
                ),
            )

    def decisions(self, strategy_id: str, version: str, day: date | None = None) -> tuple[ShadowDecision, ...]:
        query = (
            'SELECT decision_minute,action,entry_date,trade_date,leg,side,minute,model_price,reason,quantity,seen_price,source_at,'
            'received_at,delay_seconds,params,commit_id FROM decisions WHERE strategy_id=? AND version=?'
        )
        values = (strategy_id, version)
        if day is not None:
            query, values = query + ' AND trade_date=?', (*values, day.isoformat())
        return tuple(
            ShadowDecision(
                strategy_id,
                version,
                row[14],
                row[15],
                row[0],
                _event(*row[1:10]),
                Decimal(row[10]),
                datetime.fromisoformat(row[11]),
                datetime.fromisoformat(row[12]),
                Decimal(row[13]),
            )
            for row in self._rows(query + ' ORDER BY trade_date,minute', values)
        )

    def finalize(
        self, day: date, strategy_id: str, version: str, status: str, code: str, events: Sequence[ShadowEvent], history: dict[int, tuple[Decimal, ...]]
    ) -> None:
        """The verdict of one day with the model's replay of it and the stored minutes, all or nothing."""
        with self._transaction() as db:
            db.execute('INSERT OR IGNORE INTO days VALUES(?,?,?,?,?)', (day.isoformat(), strategy_id, version, status, code))
            db.executemany(
                'INSERT OR IGNORE INTO model_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                [
                    (
                        strategy_id,
                        version,
                        day.isoformat(),
                        event.action,
                        event.leg,
                        event.entry_date.isoformat(),
                        event.side,
                        event.minute,
                        str(event.price),
                        event.reason,
                        event.quantity,
                        '' if event.net_pnl is None else str(event.net_pnl),
                    )
                    for event in events
                ],
            )
            db.executemany(
                'INSERT OR IGNORE INTO history_minutes VALUES(?,?,?,?,?,?)',
                [(day.isoformat(), index, *(str(value) for value in prices)) for index, prices in history.items()],
            )

    def days(self, strategy_id: str, version: str) -> dict[date, tuple[str, str]]:
        rows = self._rows('SELECT trade_date,status,code FROM days WHERE strategy_id=? AND version=?', (strategy_id, version))
        return {_day(row[0]): (row[1], row[2]) for row in rows}

    def model_events(self, strategy_id: str, version: str) -> tuple[ShadowEvent, ...]:
        rows = self._rows(
            'SELECT action,entry_date,trade_date,leg,side,minute,price,reason,quantity,net_pnl FROM model_events'
            ' WHERE strategy_id=? AND version=? ORDER BY trade_date,minute',
            (strategy_id, version),
        )
        return tuple(_event(*row) for row in rows)

    def history_minutes(self, day: date) -> dict[int, tuple[Decimal, ...]]:
        rows = self._rows('SELECT minute,open,high,low,close FROM history_minutes WHERE trade_date=?', (day.isoformat(),))
        return {row[0]: tuple(Decimal(value) for value in row[1:]) for row in rows}

    def recorded_dates(self) -> tuple[date, ...]:
        """Every trade date the record knows anything about, oldest first."""
        rows = self._rows('SELECT trade_date FROM minutes UNION SELECT trade_date FROM notes UNION SELECT trade_date FROM days')
        return tuple(sorted(_day(row[0]) for row in rows))

    def close(self) -> None:
        with self._lock:
            self._closed = True
            db, self._db = self._db, None
            if db is not None:
                db.close()
