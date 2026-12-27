"""Durable one-minute market cache; coverage describes successful queries, not bars."""

from bisect import bisect_left
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3
from threading import Condition, Event, Lock, RLock, Thread
from time import monotonic
from typing import Callable
from urllib.parse import quote
from uuid import uuid4

from .daily_stock_store import DailyStockStorage
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.validation import DomainError, aware, decimal_value, identity, integer, trading_date
from quantlab.trading.ports.history import StoreUnavailable


def _utc(value: datetime) -> str:
    return aware(value).astimezone(timezone.utc).isoformat(timespec='microseconds')


def _range(instrument_id: str, start: datetime, end: datetime) -> tuple[str, str, str]:
    identity(instrument_id)
    first, last = _utc(start), _utc(end)
    if first >= last:
        raise DomainError('validation_failed', 'empty history range')
    return instrument_id, first, last


def _bar_row(bar: LiveBar, source: str) -> tuple:
    identity(bar.instrument_id)
    identity(bar.session, 'session')
    trading_date(bar.trade_date)
    start, end = _utc(bar.start), _utc(bar.end)
    if bar.end - bar.start != timedelta(minutes=1) or bar.start.second or bar.start.microsecond or not bar.final or bar.incomplete:
        raise DomainError('validation_failed', 'only complete final minute bars may be cached')
    values = tuple(decimal_value(value, 'OHLC', nonnegative=True) for value in (bar.open, bar.high, bar.low, bar.close))
    if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close) or bar.low > bar.high:
        raise DomainError('validation_failed', 'OHLC ordering')
    integer(bar.volume, 'volume')
    return (bar.instrument_id, start, end, bar.trade_date.isoformat(), bar.session, *(str(value) for value in values), bar.volume, source)


def _decode(row: tuple) -> LiveBar:
    try:
        bar = LiveBar(
            row[0],
            datetime.fromisoformat(row[1]),
            datetime.fromisoformat(row[2]),
            date.fromisoformat(row[3]),
            row[4],
            *(Decimal(value) for value in row[5:9]),
            row[9],
            final=True,
        )
        if row[10] not in ('SHIOAJI_KBARS', 'LIVE_TICKS'):
            raise ValueError('source')
        _bar_row(bar, row[10])
        return bar
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        raise DomainError('kline_store_unavailable', 'invalid cached minute') from None


def _decode_day(instrument_id: str, row: tuple) -> LiveBar:
    try:
        opening, closing = Decimal(row[3]), Decimal(row[6])
        # Only a price finer than a double can round across its own day's open or close; keep the bar ordered then.
        high, low = max(Decimal(repr(row[4])), opening, closing), min(Decimal(repr(row[5])), opening, closing)
        return LiveBar(
            instrument_id,
            datetime.fromisoformat(row[1]),
            datetime.fromisoformat(row[2]),
            date.fromisoformat(row[0]),
            'ALL',
            opening,
            high,
            low,
            closing,
            row[7],
            final=True,
        )
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        raise DomainError('kline_store_unavailable', 'invalid cached minute') from None


_READ = 'SELECT * FROM bars_1m WHERE instrument_id=? AND start_utc>=? AND start_utc<? ORDER BY start_utc'
_LAST = 'SELECT * FROM bars_1m WHERE instrument_id=? ORDER BY start_utc DESC LIMIT 1'
# A daily or weekly chart of several years would decode about 65,000 minutes per year; SQLite sums them per trade date
# instead (five years of one stock, 2026-11-26: 0.2 s, where fetching the plain rows alone took 1.9 s). The extremes come
# back as REAL and are compared as numbers: for the SDK's K-bar rows, stored as the text of a float, repr gives back the
# very text; live-tick rows hold decimal text ('2250') and come back equal in value ('2250.0'), as does any price a
# double holds. Open and close are read from the first and last minute rows themselves, so they keep their stored text.
_DAILY = '''
    WITH days AS (
        SELECT trade_date, MIN(start_utc) AS first, MAX(start_utc) AS last, MAX(end_utc) AS stop,
            MAX(CAST(high AS REAL)) AS high, MIN(CAST(low AS REAL)) AS low, SUM(volume) AS volume
        FROM bars_1m WHERE instrument_id=? AND start_utc>=? AND start_utc<? GROUP BY trade_date)
    SELECT days.trade_date, days.first, days.stop, opening.open, days.high, days.low, closing.close, days.volume
    FROM days
    JOIN bars_1m AS opening ON opening.instrument_id=? AND opening.start_utc=days.first
    JOIN bars_1m AS closing ON closing.instrument_id=? AND closing.start_utc=days.last
    ORDER BY days.first
'''
_DISTINCT_IDS = (
    'WITH RECURSIVE ids(id) AS (SELECT MIN(instrument_id) FROM {table} '
    'UNION ALL SELECT (SELECT MIN(instrument_id) FROM {table} WHERE instrument_id > ids.id) FROM ids WHERE ids.id IS NOT NULL) '
    'SELECT id FROM ids'
)
_CACHED_INSTRUMENTS = 4
# OPT-1 P10: the full integrity check runs after an unclean exit, with a non-empty WAL, or when it is this old
# (30 days since 2026-11-21: the owner chose a longer period because a multi-GB store takes tens of seconds to check).
_FULL_CHECK_INTERVAL = timedelta(days=30)
# Each open store keeps one meta row under this prefix until close(); a row left behind marks an unclean exit.
_OPEN_TOKEN = 'open:'


# How long a question about the state of the cache waits for a read of another thread, which holds the lock for a few
# milliseconds. An update holds it longer and is still refused.
_READ_WAIT_SECONDS = 0.05

# Bound how long close() waits after interrupting an in-flight background quick_check, and then the readers.
_CLOSE_INTERRUPT_WAIT_SECONDS = 1.0

# The primary SQLite codes of a database that did not answer. Every other one is about the content that was read.
_NO_ANSWER = (
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_CANTOPEN,
    sqlite3.SQLITE_PROTOCOL,
    sqlite3.SQLITE_INTERRUPT,
)


@contextmanager
def _disk_io() -> Iterator[None]:
    """Report a database that is locked past the busy timeout, full or unreadable as an OSError.

    The history worker calls these methods from the application layer, which may not import sqlite3; it retries an
    OSError with backoff like every other external I/O failure.
    """
    try:
        yield
    except sqlite3.Error as error:
        # Python's own errors, such as for a text it cannot decode, have no SQLite code. They mean damaged content.
        if getattr(error, 'sqlite_errorcode', 0) & 0xFF in _NO_ANSWER:
            raise StoreUnavailable('K-line store did not answer') from error
        raise OSError('K-line store I/O failed') from error


def _wal_bytes(path: Path) -> int | None:
    """Size of the database's -wal file, 0 when absent, None when it cannot be read."""
    try:
        return Path(str(path) + '-wal').stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


class KlineReader:
    """The bars through a read-only connection of its own; for the one thread that opened it."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._ended = False

    def read(self, instrument_id: str, start: datetime, end: datetime) -> tuple[LiveBar, ...]:
        return tuple(_decode(row) for row in self._rows(_READ, _range(instrument_id, start, end)))

    def last_bar(self, instrument_id: str) -> LiveBar | None:
        rows = self._rows(_LAST, (identity(instrument_id),))
        return _decode(rows[0]) if rows else None

    @_disk_io()
    def _rows(self, query: str, values: tuple[str, ...]) -> list[tuple]:
        if self._ended:
            raise StoreUnavailable('K-line store is closing')
        return self._db.execute(query, values).fetchall()

    def end(self) -> None:
        """From another thread: break off the query that is running and refuse the next one."""
        self._ended = True
        self._db.interrupt()


class KlineStore:
    """Thread-safe SQLite cache with official-history precedence and preserved recovery."""

    def __init__(self, path: Path, *, arrival_clock=None, background_check: bool = False):
        if sqlite3.sqlite_version_info < (3, 53, 0):
            raise DomainError('validation_failed', 'patched SQLite runtime required')
        if not path.is_absolute() or path.is_symlink():
            raise DomainError('validation_failed', 'absolute regular K-line path required')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = RLock()
        self._state_lock = Lock()
        self._readers: set[KlineReader] = set()
        self._reader_gone = Condition(self._state_lock)
        self.warning_code = ''
        self._arrival_clock = arrival_clock
        self.recovered_path: Path | None = None
        # Decoded ranges of read_cached and read_watched as (first, last, starts, bars); upsert marks the span it touched in
        # the matching dirty map, so the next read decodes only that span and what lies past the range's end.
        self._recent: dict[str, tuple[str, str, list[str], tuple[LiveBar, ...]]] = {}
        self._dirty: dict[str, tuple[str, str]] = {}
        self._watched: dict[str, tuple[str, str, list[str], tuple[LiveBar, ...]]] = {}
        self._watched_dirty: dict[str, tuple[str, str]] = {}
        self._instrument_revisions: dict[str, int] = {}
        self._outside_revision = 0
        self._token = _OPEN_TOKEN + uuid4().hex
        self._checking = False
        self._closing = False
        self._closed = False
        self._thread_done = True
        self._db_closed = True
        self._check_revision = 0
        self._check_error: DomainError | None = None
        self._check_thread: Thread | None = None
        self._check_callbacks: list[Callable[[], None]] = []
        self._check_done = Event()
        self._check_done.set()
        try:
            self._open(allow_background=background_check)
        except (sqlite3.DatabaseError, DomainError) as exc:
            if isinstance(exc, sqlite3.OperationalError):
                self._close_db_once()
                raise DomainError('kline_store_unavailable', 'cache is temporarily unavailable') from None
            self._preserve_and_reopen()

    def _close_db_once(self) -> None:
        with self._state_lock:
            if self._db_closed:
                return
            self._db_closed = True
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    def _close_without_checkpoint(self) -> None:
        """Close a corrupt connection without letting SQLite checkpoint WAL frames into the main file."""
        guard = None
        try:
            guard = sqlite3.connect(f'{self.path.as_uri()}?mode=ro', uri=True, timeout=0.5)
            guard.execute('BEGIN')
            guard.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall()
        except sqlite3.Error:
            if guard is not None:
                try:
                    guard.close()
                except sqlite3.Error:
                    pass
                guard = None
        try:
            self._close_db_once()
        finally:
            if guard is not None:
                try:
                    guard.close()
                except sqlite3.Error:
                    pass

    def _preserve_and_reopen(self) -> None:
        self._close_without_checkpoint()
        suffix = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid4().hex[:8]
        preserved = self.path.with_name(self.path.name + '.bad-' + suffix)
        # Keep the WAL beside the preserved database too: it may contain user data.
        for ending in ('', '-wal', '-shm'):
            original = Path(str(self.path) + ending)
            if original.exists():
                original.rename(Path(str(preserved) + ending))
        self._forget_decoded()
        self.recovered_path = preserved
        self.warning_code = 'kline_store_unavailable'
        self._open(allow_background=False)

    def _open(self, *, allow_background: bool = False) -> None:
        existed = self.path.exists()
        wal_pending = _wal_bytes(self.path) != 0  # unreadable counts as pending
        self._db = sqlite3.connect(self.path, timeout=2, check_same_thread=False)
        with self._state_lock:
            self._db_closed = False
        full = wal_pending or self._full_check_due()
        defer_check = allow_background and existed and full
        if full and not defer_check:
            self._full_check()
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=FULL')
        if self._db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
            if self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchall() != [('1',)]:
                raise DomainError('kline_store_unavailable', 'unsupported cache schema')
        self._db.executescript('''
            CREATE TABLE IF NOT EXISTS bars_1m (
                instrument_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
                trade_date TEXT NOT NULL, session TEXT NOT NULL,
                open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
                volume INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(instrument_id,start_utc));
            CREATE TABLE IF NOT EXISTS coverage (
                instrument_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL, PRIMARY KEY(instrument_id,start_utc));
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT OR IGNORE INTO meta VALUES('schema_version','1');
        ''')
        if self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchall() != [('1',)]:
            raise DomainError('kline_store_unavailable', 'unsupported cache schema')
        for table, expected in (('bars_1m', 11), ('coverage', 3), ('meta', 2)):
            if len(self._db.execute(f'PRAGMA table_info({table})').fetchall()) != expected:
                raise DomainError('kline_store_unavailable', 'invalid cache schema')
        self._db.commit()
        recorded = self._record_open(full and not defer_check)
        if not recorded and not full:
            if allow_background and existed:
                defer_check = True
            else:
                self._full_check()  # without the open flag an unclean exit could go unseen, so check now
        self.daily = DailyStockStorage(self._db, self._lock, arrival_clock=self._arrival_clock)
        if defer_check:
            with self._state_lock:
                self._checking = True
                self._thread_done = False
                self.warning_code = 'kline_store_checking'
                self._check_done.clear()
            self._check_thread = Thread(target=self._run_background_check, name='kline-store-check', daemon=True)
            self._check_thread.start()

    def _is_closing(self) -> bool:
        with self._state_lock:
            return self._closing

    def _require_ready(self) -> None:
        with self._state_lock:
            if self._checking:
                raise DomainError('kline_store_checking', 'K-line store integrity check in progress')
            if self._check_error is not None:
                # A new object each time: one shared exception would keep the frames of every raise alive.
                raise DomainError(self._check_error.code, self._check_error.detail)

    def wait_for_check(self, timeout: float | None = None) -> bool:
        """Wait until any background integrity check finishes; True when no check is pending."""
        return self._check_done.wait(timeout=timeout)

    def on_check_done(self, callback: Callable[[], None]) -> None:
        """Register a one-shot callback invoked once an in-flight background check completes."""
        with self._state_lock:
            if not self._checking:
                fire = True
            else:
                self._check_callbacks.append(callback)
                fire = False
        if fire:
            callback()

    def _run_background_check(self) -> None:
        try:
            if self._is_closing():
                return
            try:
                self._full_check()
            except (sqlite3.DatabaseError, DomainError) as exc:
                if self._is_closing():
                    return
                if isinstance(exc, sqlite3.OperationalError):
                    with self._lock, self._state_lock:
                        if self._closing:
                            return
                        self._check_error = DomainError('kline_store_unavailable', 'cache is temporarily unavailable')
                        self.warning_code = 'kline_store_temporarily_unavailable'
                        self._check_revision += 1
                        self._checking = False
                    return
                with self._lock:
                    if self._is_closing():
                        return
                    try:
                        self._preserve_and_reopen()
                    except (OSError, sqlite3.Error, DomainError):
                        self._close_db_once()
                        with self._state_lock:
                            self._check_error = DomainError('kline_store_unavailable', 'cache recovery failed')
                            self.warning_code = 'kline_store_recovery_failed'
                            self._check_revision += 1
                            self._checking = False
                        return
                    with self._state_lock:
                        self._check_revision += 1
                        self._checking = False
                return
            with self._lock:
                if self._is_closing():
                    return
                self._record_open(full_checked=True)
                with self._state_lock:
                    if self._closing:
                        return
                    if self.warning_code == 'kline_store_checking':
                        self.warning_code = ''
                    self._check_revision += 1
                    self._checking = False
        finally:
            with self._state_lock:
                self._thread_done = True
                closing = self._closed
                callbacks = tuple(self._check_callbacks)
                self._check_callbacks.clear()
            if closing:
                self._close_db_once()
            self._check_done.set()
            for callback in callbacks:
                try:
                    callback()
                except Exception:
                    pass

    def _full_check(self) -> None:
        if self._db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise DomainError('kline_store_unavailable', 'database integrity')

    def _full_check_due(self) -> bool:
        """True unless every earlier store closed cleanly and a full check passed within _FULL_CHECK_INTERVAL."""
        if not self._db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
            return True
        if self._db.execute('SELECT 1 FROM meta WHERE key GLOB ? LIMIT 1', (_OPEN_TOKEN + '*',)).fetchone():
            return True  # a store that is still open, or one that exited without close()
        row = self._db.execute("SELECT value FROM meta WHERE key='last_full_check'").fetchone()
        try:
            checked = datetime.fromisoformat(row[0])
        except (TypeError, ValueError):
            return True
        now = datetime.now(timezone.utc)
        return checked.tzinfo is None or not now - _FULL_CHECK_INTERVAL < checked <= now

    def _checkpoint_truncate(self) -> None:
        """Best-effort WAL truncation after a passing full check; failure never prevents stale-token cleanup."""
        try:
            self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
        except sqlite3.Error:
            pass

    def _try_exclusive(self) -> tuple[bool, int]:
        """Acquire an immediate EXCLUSIVE transaction; succeeds only when no other SQLite connection is open."""
        old_timeout = self._db.execute('PRAGMA busy_timeout').fetchone()[0]
        self._db.execute('PRAGMA busy_timeout=0')
        try:
            self._db.execute('PRAGMA locking_mode=EXCLUSIVE')
            self._db.execute('BEGIN EXCLUSIVE')
            return True, old_timeout
        except sqlite3.Error as exc:
            try:
                self._db.rollback()
            except sqlite3.Error:
                pass
            try:
                self._db.execute('PRAGMA locking_mode=NORMAL')
            except sqlite3.Error:
                pass
            try:
                self._db.execute(f'PRAGMA busy_timeout={old_timeout}')
            except sqlite3.Error:
                pass
            if isinstance(exc, sqlite3.OperationalError):
                return False, old_timeout
            raise

    def _release_exclusive(self, old_timeout: int) -> None:
        try:
            self._db.execute('PRAGMA locking_mode=NORMAL')
            self._db.execute('SELECT 1 FROM meta LIMIT 1').fetchall()
        except sqlite3.Error:
            pass
        try:
            self._db.execute(f'PRAGMA busy_timeout={old_timeout}')
        except sqlite3.Error:
            pass

    def _record_open(self, full_checked: bool) -> bool:
        """Keep this store's open token until close(); False when it could not be written.

        After a passing full check on this open, attempt a best-effort WAL truncate and clear earlier open:* tokens
        whenever no other SQLite connection is live (verified via an immediate EXCLUSIVE lock, regardless of WAL size
        or checkpoint outcome). If another connection is still open, keep its token intact. Never clear tokens without
        a passing check.
        """
        if full_checked:
            self._checkpoint_truncate()
        exclusive, old_timeout = (False, 0)
        try:
            if full_checked:
                exclusive, old_timeout = self._try_exclusive()
            if not exclusive:
                self._db.execute('BEGIN IMMEDIATE')
            if full_checked and exclusive:
                self._db.execute('DELETE FROM meta WHERE key GLOB ?', (_OPEN_TOKEN + '*',))
            self._db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (self._token, datetime.now(timezone.utc).isoformat()))
            if full_checked:
                self._db.execute("INSERT OR REPLACE INTO meta VALUES('last_full_check',?)", (datetime.now(timezone.utc).isoformat(),))
            self._db.commit()
        except sqlite3.Error:
            self._db.rollback()
            return False
        finally:
            if exclusive:
                self._release_exclusive(old_timeout)
        return True

    @property
    def revision(self) -> int:
        with self._lock:
            self._require_ready()
            return self.daily.revision + self._check_revision

    @property
    def verification_revision(self) -> int:
        self._require_ready()
        if not self._lock.acquire(timeout=_READ_WAIT_SECONDS):
            raise DomainError('official_stock_invalid', 'official cache is being updated')
        try:
            self._require_ready()
            return self.daily.verification_revision
        finally:
            self._lock.release()

    def model_revision(self, instrument_id: str | None = None, *, wait: bool) -> int | tuple[int, int, int]:
        """Use the bounded revision check when the caller holds the trading locks."""
        if wait:
            with self._lock:
                self._require_ready()
                total = self.daily.revision
                if instrument_id is None:
                    return total + self._check_revision
                return (self._instrument_revisions.get(instrument_id, 0), self.daily._outside_revision, self._check_revision)
        self._require_ready()
        if not self._lock.acquire(timeout=_READ_WAIT_SECONDS):
            raise DomainError('official_stock_invalid', 'official cache is being updated')
        try:
            self._require_ready()
            total = self.daily.verification_revision
            if instrument_id is None:
                return total + self._check_revision
            return (self._instrument_revisions.get(instrument_id, 0), self.daily._outside_revision, self._check_revision)
        finally:
            self._lock.release()

    def import_daily(self, batch) -> None:
        with self._lock:
            self._require_ready()
            self.daily.import_daily(batch)

    def official_payload_arrival(self, source_url, digest):
        with self._lock:
            self._require_ready()
            return self.daily.official_payload_arrival(source_url, digest)

    def official_manifest_archive(self, source_digest):
        with self._lock:
            self._require_ready()
            return self.daily.official_manifest_archive(source_digest)

    def official_payload(self, source_url, digest):
        with self._lock:
            self._require_ready()
            return self.daily.official_payload(source_url, digest)

    def daily_history(self, instrument_id, start, end):
        with self._lock:
            self._require_ready()
            return self.daily.daily_history(instrument_id, start, end)

    def daily_coverage(self, instrument_id, start, end):
        with self._lock:
            self._require_ready()
            return self.daily.daily_coverage(instrument_id, start, end)

    @_disk_io()
    def upsert(self, bars: tuple[LiveBar, ...], *, source: str = 'SHIOAJI_KBARS') -> None:
        if source not in ('SHIOAJI_KBARS', 'LIVE_TICKS'):
            raise DomainError('validation_failed', 'unknown minute source')
        rows = tuple(_bar_row(bar, source) for bar in bars)
        with self._lock:
            self._require_ready()
            with self._db:
                self.daily._observe_revision()
                result = self._db.executemany(
                    '''
                    INSERT INTO bars_1m VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(instrument_id,start_utc) DO UPDATE SET
                    end_utc=excluded.end_utc,trade_date=excluded.trade_date,session=excluded.session,
                    open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,volume=excluded.volume,source=excluded.source
                    WHERE bars_1m.source!='SHIOAJI_KBARS' OR excluded.source='SHIOAJI_KBARS'
                ''',
                    rows,
                )
                self.daily._record_changes(result.rowcount, changed=bool(rows))
                for ranges, dirty in ((self._recent, self._dirty), (self._watched, self._watched_dirty)):
                    for instrument_id, start, end, *_ in rows:
                        if instrument_id in ranges:
                            low, high = dirty.get(instrument_id, (start, end))
                            dirty[instrument_id] = min(low, start), max(high, end)
            for instrument_id in {row[0] for row in rows}:
                self._instrument_revisions[instrument_id] = self._instrument_revisions.get(instrument_id, 0) + 1

    @_disk_io()
    def mark_coverage(self, instrument_id: str, start: datetime, end: datetime) -> None:
        instrument_id, first, last = _range(instrument_id, start, end)
        with self._lock:
            self._require_ready()
            with self._db:
                self.daily._observe_revision()
                ranges = self._db.execute(
                    'SELECT start_utc,end_utc FROM coverage WHERE instrument_id=? AND end_utc>=? AND start_utc<=?', (instrument_id, first, last)
                ).fetchall()
                first = min([first, *(row[0] for row in ranges)])
                last = max([last, *(row[1] for row in ranges)])
                removed = self._db.execute('DELETE FROM coverage WHERE instrument_id=? AND end_utc>=? AND start_utc<=?', (instrument_id, first, last))
                inserted = self._db.execute('INSERT INTO coverage VALUES(?,?,?)', (instrument_id, first, last))
                self.daily._record_changes(removed.rowcount + inserted.rowcount)
            self._instrument_revisions[instrument_id] = self._instrument_revisions.get(instrument_id, 0) + 1

    @_disk_io()
    def missing_ranges(self, instrument_id: str, start: datetime, end: datetime) -> tuple[tuple[datetime, datetime], ...]:
        instrument_id, first, last = _range(instrument_id, start, end)
        with self._lock:
            self._require_ready()
            rows = self._db.execute(
                'SELECT start_utc,end_utc FROM coverage WHERE instrument_id=? AND end_utc>? AND start_utc<? ORDER BY start_utc', (instrument_id, first, last)
            ).fetchall()
        missing = []
        for left, right in rows:
            if left > first:
                missing.append((datetime.fromisoformat(first), datetime.fromisoformat(min(left, last))))
            first = max(first, right)
        if first < last:
            missing.append((datetime.fromisoformat(first), datetime.fromisoformat(last)))
        return tuple(missing)

    @_disk_io()
    def history_downloaded(self, instrument_id: str, start: datetime, end: datetime) -> bool:
        """Whether every minute stored in the range came with the history download, none from live trades. Reads only."""
        wanted = _range(instrument_id, start, end)
        with self._lock:
            self._require_ready()
            live = self._db.execute(
                "SELECT 1 FROM bars_1m WHERE instrument_id=? AND start_utc>=? AND start_utc<? AND source!='SHIOAJI_KBARS' LIMIT 1", wanted
            ).fetchone()
        return live is None

    @_disk_io()
    def read(self, instrument_id: str, start: datetime, end: datetime) -> tuple[LiveBar, ...]:
        instrument_id, first, last = _range(instrument_id, start, end)
        with self._lock:
            self._require_ready()
            rows = self._db.execute(_READ, (instrument_id, first, last)).fetchall()
        return tuple(_decode(row) for row in rows)

    @contextmanager
    def reader(self) -> Iterator[KlineReader]:
        """For a long read in the background: it neither waits for the lock of this store nor keeps others waiting for it."""
        self._require_ready()
        name = quote(self.path.as_posix(), safe='/:')  # Path.as_uri gives a network folder as a host, which SQLite refuses
        with _disk_io():
            db = sqlite3.connect(f"file://{'' if name.startswith('/') else '/'}{name}?mode=ro", timeout=2, uri=True)
        reader = KlineReader(db)
        with self._state_lock:
            closing = self._closing
            if not closing:
                self._readers.add(reader)
        if closing:
            db.close()
            raise StoreUnavailable('K-line store is closing')
        try:
            yield reader
        finally:
            with self._reader_gone:
                db.close()
                self._readers.discard(reader)
                self._reader_gone.notify_all()

    @_disk_io()
    def read_cached(self, instrument_id: str, start: datetime, end: datetime) -> tuple[LiveBar, ...]:
        """Same answer as read; the chart's repeated year-long reads decode only rows new or upserted since the last one.

        A year of minutes is about 65 MB decoded, so only the few most recent instruments are kept. The range kept is the
        widest one read, so narrower readers do not shrink it.
        """
        with self._lock:
            bars = self._read_decoded(self._recent, self._dirty, _range(instrument_id, start, end), sliding=False)
            if len(self._recent) > _CACHED_INSTRUMENTS:
                oldest = next(iter(self._recent))
                del self._recent[oldest]
                self._dirty.pop(oldest, None)
            return bars

    @_disk_io()
    def read_watched(self, instrument_id: str, start: datetime, end: datetime, watched: tuple[str, ...]) -> tuple[LiveBar, ...]:
        """Same answer as read, for the quote table, which reads a sliding month of every watched instrument over and over.

        Exactly the watched instruments stay decoded, and only from start on. A fixed number would not do: one instrument
        too many would evict another on every read, and the whole table would be decoded again each time.
        """
        with self._lock:
            for dropped in self._watched.keys() - watched:
                del self._watched[dropped]
                self._watched_dirty.pop(dropped, None)
            return self._read_decoded(self._watched, self._watched_dirty, _range(instrument_id, start, end), sliding=True)

    def _read_decoded(
        self,
        ranges: dict[str, tuple[str, str, list[str], tuple[LiveBar, ...]]],
        dirty: dict[str, tuple[str, str]],
        wanted: tuple[str, str, str],
        *,
        sliding: bool,
    ) -> tuple[LiveBar, ...]:
        """The caller holds the lock."""
        instrument_id, first, last = wanted
        self._require_ready()
        outside = self.daily.observed_revisions()[1]
        if outside != self._outside_revision:
            self._forget_decoded()  # another connection may have written any row
            self._outside_revision = outside
        # A read that fails leaves nothing behind, so the next one starts over.
        kept, touched = ranges.pop(instrument_id, None), dirty.pop(instrument_id, None)
        if kept is None or first < kept[0]:
            since, until = first, last
            starts, bars = self._decoded_rows(instrument_id, since, until)
        else:
            since, until, starts, bars = kept
            if touched is not None:
                low, high = max(touched[0], since), min(touched[1], until)
                if low < high:
                    new_starts, new_bars = self._decoded_rows(instrument_id, low, high)
                    left, right = bisect_left(starts, low), bisect_left(starts, high)
                    starts[left:right] = new_starts
                    bars = bars[:left] + new_bars + bars[right:]
            if last > until:
                new_starts, new_bars = self._decoded_rows(instrument_id, until, last)
                starts += new_starts
                bars += new_bars
                until = last
            gone = bisect_left(starts, first) if sliding else 0
            if gone:
                del starts[:gone]
                since, bars = first, bars[gone:]
        ranges[instrument_id] = since, until, starts, bars
        return bars[bisect_left(starts, first) : bisect_left(starts, last)]

    def _decoded_rows(self, instrument_id: str, first: str, last: str) -> tuple[list[str], tuple[LiveBar, ...]]:
        rows = self._db.execute(_READ, (instrument_id, first, last)).fetchall()
        return [row[1] for row in rows], tuple(_decode(row) for row in rows)

    def _forget_decoded(self) -> None:
        for held in (self._recent, self._dirty, self._watched, self._watched_dirty):
            held.clear()

    @_disk_io()
    def read_daily(self, instrument_id: str, start: datetime, end: datetime) -> tuple[LiveBar, ...]:
        """One bar per trade date of the stored minutes that start from start to before end, in start order.

        Each equals in value what aggregate_bars gives for that trade date's minutes from read: the first minute's
        start and open, the last minute's end and close, the extremes and the summed volume, in session 'ALL'. All
        stored minutes are final, so the bar is final; whether its trade date is closed is the caller's to decide.
        """
        instrument_id, first, last = _range(instrument_id, start, end)
        with self._lock:
            self._require_ready()
            rows = self._db.execute(_DAILY, (instrument_id, first, last, instrument_id, instrument_id)).fetchall()
        return tuple(_decode_day(instrument_id, row) for row in rows)

    @_disk_io()
    def last_bar(self, instrument_id: str) -> LiveBar | None:
        identity(instrument_id)
        with self._lock:
            self._require_ready()
            row = self._db.execute(_LAST, (instrument_id,)).fetchone()
        return _decode(row) if row is not None else None

    @_disk_io()
    def queried_bars(self, day: date) -> int:
        with self._lock:
            self._require_ready()
            row = self._db.execute('SELECT value FROM meta WHERE key=?', ('queried_bars:' + day.isoformat(),)).fetchone()
        return int(row[0]) if row else 0

    @_disk_io()
    def instrument_ids(self) -> tuple[str, ...]:
        # Hop from one instrument to the next along each table's (instrument_id, ...) primary key: one index seek per
        # instrument instead of a scan of every bar. The scan took about 1.2 s per call at 12 million minute bars, and
        # connecting called it 8 times, which overran the 8 s connection deadline (2026-11-20).
        with self._lock:
            self._require_ready()
            ids = {row[0] for table in ('bars_1m', 'bars_1d') for row in self._db.execute(_DISTINCT_IDS.format(table=table)) if row[0] is not None}
        return tuple(sorted(ids))

    @_disk_io()
    def minute_extent(self, instrument_id: str) -> tuple[datetime, datetime, datetime | None] | None:
        """First and last stored minute of one instrument, and where its coverage last reached; None without minute bars.

        MIN and MAX of the (instrument_id, start_utc) primary key are one index seek each, so listing every stored
        instrument costs no table scan and no COUNT (a year of one stock is about 65,000 rows)."""
        identity(instrument_id)
        with self._lock:
            self._require_ready()
            # Two scalar subqueries, not MIN and MAX in one SELECT: SQLite turns a lone min() or max() into one index seek,
            # but a pair is a walk over every row of the instrument (13 ms for a year of minutes against 0.03 ms).
            first, last = self._db.execute(
                'SELECT (SELECT MIN(start_utc) FROM bars_1m WHERE instrument_id=?), (SELECT MAX(start_utc) FROM bars_1m WHERE instrument_id=?)',
                (instrument_id, instrument_id),
            ).fetchone()
            covered = self._db.execute('SELECT MAX(end_utc) FROM coverage WHERE instrument_id=?', (instrument_id,)).fetchone()[0]
        if first is None:
            return None
        return datetime.fromisoformat(first), datetime.fromisoformat(last), datetime.fromisoformat(covered) if covered else None

    @_disk_io()
    def record_queried_bars(self, day: date, count: int) -> None:
        integer(count, 'queried bars')
        with self._lock:
            self._require_ready()
            with self._db:
                self.daily._observe_revision()
                result = self._db.execute(
                    'INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+?',
                    ('queried_bars:' + day.isoformat(), str(count), count),
                )
                self.daily._record_changes(result.rowcount)

    def close(self) -> None:
        with self._state_lock:
            self._closing = True
            thread = self._check_thread
            checking = self._checking
        if checking and thread is not None:
            deadline = monotonic() + _CLOSE_INTERRUPT_WAIT_SECONDS
            while thread.is_alive() and monotonic() < deadline:
                try:
                    self._db.interrupt()
                except sqlite3.Error:
                    pass
                thread.join(timeout=min(0.1, max(0.0, deadline - monotonic())))
        with self._reader_gone:  # the last connection to close empties the write-ahead log, and a read-only one cannot
            for reader in self._readers:
                reader.end()
            self._reader_gone.wait_for(lambda: not self._readers, _CLOSE_INTERRUPT_WAIT_SECONDS)
        with self._lock:
            with self._state_lock:
                if self._closed:
                    return
                self._closed = True
                leave_token = self._checking or self._check_error is not None
                thread_done = self._thread_done
            if not leave_token and thread_done:
                try:
                    self._db.rollback()  # closing has always discarded an unfinished transaction
                    self._db.execute('DELETE FROM meta WHERE key=?', (self._token,))
                    self._db.commit()
                except sqlite3.Error:
                    pass  # the token stays, so the next open runs the full check
            if thread_done:
                self._close_db_once()
