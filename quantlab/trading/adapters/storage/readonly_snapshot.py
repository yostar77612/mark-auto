"""Read-only SQLite snapshot adapter for offline research.

Opens K-line snapshots strictly via ``file:<path>?mode=ro&immutable=1`` with
``PRAGMA query_only=ON`` so read-only snapshot files never trigger -wal/-shm
creation or open-token writes.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3

from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.stock_future_research import StockFutureSpecRecord, parse_stock_future_specs
from quantlab.trading.domain.validation import DomainError, identity, trading_date

_DISTINCT_IDS = (
    'WITH RECURSIVE ids(id) AS (SELECT MIN(instrument_id) FROM bars_1m '
    'UNION ALL SELECT (SELECT MIN(instrument_id) FROM bars_1m WHERE instrument_id > ids.id) FROM ids WHERE ids.id IS NOT NULL) '
    'SELECT id FROM ids WHERE id IS NOT NULL'
)
_READ_RANGE = (
    'SELECT instrument_id, start_utc, end_utc, trade_date, session, open, high, low, close, volume, source '
    'FROM bars_1m WHERE instrument_id=? AND start_utc>=? AND start_utc<? ORDER BY start_utc'
)


def _readonly_sqlite_uri(path: Path) -> str:
    resolved = path.resolve()
    posix = resolved.as_posix()
    prefix = 'file://' if posix.startswith('/') else 'file:/'
    return f'{prefix}{posix}?mode=ro&immutable=1'


def _decode_row(row: tuple) -> LiveBar:
    try:
        return LiveBar(
            instrument_id=row[0],
            start=datetime.fromisoformat(row[1]),
            end=datetime.fromisoformat(row[2]),
            trade_date=date.fromisoformat(row[3]),
            session=row[4],
            open=Decimal(row[5]),
            high=Decimal(row[6]),
            low=Decimal(row[7]),
            close=Decimal(row[8]),
            volume=int(row[9]),
            final=True,
        )
    except (ValueError, TypeError, InvalidOperation, IndexError) as exc:
        raise DomainError('kline_store_unavailable', 'invalid snapshot minute row') from exc


class ReadOnlyKlineSnapshot:
    """Strictly read-only reader for an offline ``klines.sqlite3`` snapshot."""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path) or not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise DomainError('validation_failed', 'existing absolute non-symlink snapshot path required')
        self.path = path
        try:
            self._db = sqlite3.connect(_readonly_sqlite_uri(path), uri=True, check_same_thread=False)
            self._db.execute('PRAGMA query_only=ON')
        except sqlite3.Error as exc:
            raise DomainError('kline_store_unavailable', 'cannot open read-only kline snapshot') from exc

    def __enter__(self) -> ReadOnlyKlineSnapshot:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def instrument_ids(self, *, prefix: str = '') -> tuple[str, ...]:
        """Return sorted distinct ``instrument_id`` values via PK index-hopping."""
        if not isinstance(prefix, str):
            raise DomainError('validation_failed', 'prefix must be a string')
        rows = self._db.execute(_DISTINCT_IDS).fetchall()
        ids = [row[0] for row in rows if not prefix or row[0].startswith(prefix)]
        return tuple(ids)

    def date_extent(self, instrument_id: str, *, session: str | None = 'DAY') -> tuple[date, date] | None:
        """Return (first_trade_date, last_trade_date) for an instrument, or None if absent."""
        identity(instrument_id, 'instrument_id')
        if session is not None:
            row = self._db.execute(
                'SELECT MIN(trade_date), MAX(trade_date) FROM bars_1m WHERE instrument_id=? AND session=?',
                (instrument_id, session),
            ).fetchone()
        else:
            row = self._db.execute(
                'SELECT MIN(trade_date), MAX(trade_date) FROM bars_1m WHERE instrument_id=?',
                (instrument_id,),
            ).fetchone()
        if not row or row[0] is None or row[1] is None:
            return None
        return date.fromisoformat(row[0]), date.fromisoformat(row[1])

    def read_minutes(
        self,
        instrument_id: str,
        start_date: date,
        end_date: date,
        *,
        session: str | None = 'DAY',
    ) -> tuple[LiveBar, ...]:
        """Read 1m bars for ``instrument_id`` across inclusive Taipei ``[start_date, end_date]``."""
        identity(instrument_id, 'instrument_id')
        trading_date(start_date)
        trading_date(end_date)
        if start_date > end_date:
            raise DomainError('validation_failed', 'start_date cannot exceed end_date')
        # Widen UTC search bounds by 1 day on each side so indexed start_utc lookup never clips Taipei sessions.
        utc_start = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc) - timedelta(days=1)
        utc_end = datetime(end_date.year, end_date.month, end_date.day, tzinfo=timezone.utc) + timedelta(days=2)
        rows = self._db.execute(
            _READ_RANGE,
            (
                instrument_id,
                utc_start.isoformat(timespec='microseconds'),
                utc_end.isoformat(timespec='microseconds'),
            ),
        ).fetchall()
        result: list[LiveBar] = []
        for row in rows:
            if session is not None and row[4] != session:
                continue
            bar = _decode_row(row)
            if start_date <= bar.trade_date <= end_date:
                result.append(bar)
        return tuple(result)


def load_stock_future_specs(path: Path) -> dict[str, StockFutureSpecRecord]:
    """Load and validate TAIFEX stock-future specs JSON from a local file."""
    if not isinstance(path, Path) or not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise DomainError('validation_failed', 'existing absolute non-symlink specs JSON path required')
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise DomainError('validation_failed', 'unreadable stock future specs JSON') from exc
    return parse_stock_future_specs(payload)
