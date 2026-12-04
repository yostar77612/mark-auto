"""Strictly read-only SQLite adapter for KlineStore-format official daily stock databases.

Opens ``official.sqlite3`` exclusively via ``file:<path>?mode=ro&immutable=1`` with
``PRAGMA query_only=ON`` so read-only snapshot files never trigger -wal/-shm creation
or open-token mutations. Reads ``bars_1d``, ``corporate_actions``,
``stock_cash_entitlements``, and optionally parses stored official TWSE TWT49U / TPEX
exDailyQ payloads in ``official_stock_payloads`` to recover exact cash and stock
dividend entitlements.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sqlite3

from quantlab.trading.domain.stock_daily_portfolio import StockDailySeries, StockEntitlementFacts, parse_stock_instrument_id
from quantlab.trading.domain.stock_history import CashDividendAction, CorporateAction, DailyStockBar
from quantlab.trading.domain.validation import DomainError, identity, trading_date


def _readonly_sqlite_uri(path: Path) -> str:
    resolved = path.resolve()
    posix = resolved.as_posix()
    prefix = 'file://' if posix.startswith('/') else 'file:/'
    return f'{prefix}{posix}?mode=ro&immutable=1'


def _parse_roc_date(raw: str) -> date | None:
    text = raw.strip()
    matched = re.fullmatch(r'(\d{2,3})年(\d{1,2})月(\d{1,2})日', text)
    if matched is None:
        matched = re.fullmatch(r'(\d{2,3})/(\d{1,2})/(\d{1,2})', text)
    if matched is None:
        return None
    year, month, day = int(matched.group(1)) + 1911, int(matched.group(2)), int(matched.group(3))
    return date(year, month, day)


def _parse_decimal(raw: object) -> Decimal | None:
    if not isinstance(raw, str):
        return None
    text = raw.replace(',', '').strip()
    if not text or text in ('--', '-', 'N/A'):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _parse_payload_entitlements(raw: bytes, instrument_id: str) -> dict[date, StockEntitlementFacts]:
    """Extract exact cash and/or stock dividend facts from official TWSE TWT49U or TPEX exDailyQ JSON."""
    exchange, code = parse_stock_instrument_id(instrument_id)
    try:
        body = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}

    result: dict[date, StockEntitlementFacts] = {}
    if exchange == 'TWSE':
        fields = body.get('fields')
        rows = body.get('data')
        if not isinstance(fields, list) or not isinstance(rows, list):
            return {}
        for row in rows:
            if not isinstance(row, list) or len(row) != len(fields):
                continue
            item = dict(zip(fields, row))
            if str(item.get('股票代號', '')).strip() != code:
                continue
            ex_d = _parse_roc_date(str(item.get('資料日期', '')))
            if ex_d is None:
                continue
            kind = str(item.get('權/息', '')).strip()
            total_val = _parse_decimal(item.get('權值+息值', ''))
            if kind == '息' and total_val is not None and total_val >= 0:
                result[ex_d] = StockEntitlementFacts(
                    instrument_id=instrument_id,
                    ex_date=ex_d,
                    cash_dividend_per_share=total_val,
                    stock_dividend_ratio=Decimal('0'),
                    payment_date=None,
                    source='TWSE_TWT49U_PAYLOAD',
                )
    else:
        tables = body.get('tables')
        if isinstance(tables, list) and tables and isinstance(tables[0], dict):
            fields = tables[0].get('fields')
            rows = tables[0].get('data')
        else:
            fields = body.get('fields')
            rows = body.get('data')
        if not isinstance(fields, list) or not isinstance(rows, list):
            return {}
        for row in rows:
            if not isinstance(row, list) or len(row) != len(fields):
                continue
            item = dict(zip(fields, row))
            if str(item.get('代號', '')).strip() != code:
                continue
            ex_d = _parse_roc_date(str(item.get('除權息日期', '')))
            if ex_d is None:
                continue
            cash_val = _parse_decimal(item.get('現金股利', ''))
            bonus_per_1000 = _parse_decimal(item.get('每仟股無償配股', ''))
            if cash_val is not None or bonus_per_1000 is not None:
                cash_div = cash_val if (cash_val is not None and cash_val >= 0) else Decimal('0')
                stock_ratio = (bonus_per_1000 / Decimal('1000')) if (bonus_per_1000 is not None and bonus_per_1000 >= 0) else Decimal('0')
                result[ex_d] = StockEntitlementFacts(
                    instrument_id=instrument_id,
                    ex_date=ex_d,
                    cash_dividend_per_share=cash_div,
                    stock_dividend_ratio=stock_ratio,
                    payment_date=None,
                    source='TPEX_EXDAILYQ_PAYLOAD',
                )
    return result


class ReadOnlyOfficialDailySnapshot:
    """Strictly read-only reader for an offline KlineStore-format ``official.sqlite3``."""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path) or not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise DomainError('validation_failed', 'existing absolute non-symlink official daily snapshot path required')
        self.path = path
        try:
            self._db = sqlite3.connect(_readonly_sqlite_uri(path), uri=True, check_same_thread=False)
            self._db.execute('PRAGMA query_only=ON')
        except sqlite3.Error as exc:
            raise DomainError('official_stock_invalid', 'cannot open read-only official daily snapshot') from exc
        self._tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {'bars_1d', 'corporate_actions'}.issubset(self._tables):
            self._db.close()
            raise DomainError('official_stock_invalid', 'official daily snapshot missing bars_1d or corporate_actions table')

    def __enter__(self) -> ReadOnlyOfficialDailySnapshot:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def instrument_ids(self, *, prefix: str = '') -> tuple[str, ...]:
        """Return sorted distinct ``instrument_id`` values present in ``bars_1d``."""
        if not isinstance(prefix, str):
            raise DomainError('validation_failed', 'prefix must be a string')
        rows = self._db.execute('SELECT DISTINCT instrument_id FROM bars_1d ORDER BY instrument_id').fetchall()
        return tuple(row[0] for row in rows if not prefix or row[0].startswith(prefix))

    def read_daily_bars(self, instrument_id: str, start_date: date, end_date: date) -> tuple[DailyStockBar, ...]:
        """Read RAW official daily bars for ``instrument_id`` across inclusive ``[start_date, end_date]``."""
        identity(instrument_id, 'instrument_id')
        trading_date(start_date)
        trading_date(end_date)
        if start_date > end_date:
            raise DomainError('validation_failed', 'start_date cannot exceed end_date')
        rows = self._db.execute(
            'SELECT instrument_id, trade_date, open, high, low, close, volume, source_digest, source '
            'FROM bars_1d WHERE instrument_id=? AND trade_date>=? AND trade_date<=? ORDER BY trade_date',
            (instrument_id, start_date.isoformat(), end_date.isoformat()),
        ).fetchall()
        try:
            return tuple(
                DailyStockBar(
                    instrument_id=row[0],
                    trade_date=date.fromisoformat(row[1]),
                    open=Decimal(row[2]),
                    high=Decimal(row[3]),
                    low=Decimal(row[4]),
                    close=Decimal(row[5]),
                    volume=int(row[6]),
                    source_digest=row[7],
                    source=row[8],
                )
                for row in rows
            )
        except (ValueError, TypeError, InvalidOperation, IndexError) as exc:
            raise DomainError('official_stock_invalid', 'invalid official daily bar row') from exc

    def read_corporate_actions(self, instrument_id: str, start_date: date, end_date: date) -> tuple[CorporateAction, ...]:
        """Read official corporate actions across inclusive ``[start_date, end_date]``."""
        identity(instrument_id, 'instrument_id')
        trading_date(start_date)
        trading_date(end_date)
        if start_date > end_date:
            raise DomainError('validation_failed', 'start_date cannot exceed end_date')
        event_rows = self._db.execute(
            'SELECT instrument_id, ex_date, previous_close, reference_price, source_digest, source_url '
            'FROM corporate_actions WHERE instrument_id=? AND ex_date>=? AND ex_date<=? ORDER BY ex_date',
            (instrument_id, start_date.isoformat(), end_date.isoformat()),
        ).fetchall()
        cash_map: dict[str, tuple] = {}
        if 'stock_cash_entitlements' in self._tables:
            cash_rows = self._db.execute(
                'SELECT ex_date, cash_per_share, payment_date, source_digest '
                'FROM stock_cash_entitlements WHERE instrument_id=? AND ex_date>=? AND ex_date<=?',
                (instrument_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
            cash_map = {row[0]: row[1:] for row in cash_rows}
        try:
            result: list[CorporateAction] = []
            for row in event_rows:
                ex_str = row[1]
                base_args = (row[0], date.fromisoformat(ex_str), Decimal(row[2]), Decimal(row[3]), row[4], row[5])
                if ex_str in cash_map:
                    cash_per_share, pay_str, cash_digest = cash_map[ex_str]
                    if cash_digest == row[4]:
                        result.append(CashDividendAction(*base_args, Decimal(cash_per_share), date.fromisoformat(pay_str)))
                        continue
                result.append(CorporateAction(*base_args))
            return tuple(result)
        except (ValueError, TypeError, InvalidOperation, IndexError) as exc:
            raise DomainError('official_stock_invalid', 'invalid official corporate action row') from exc

    def read_entitlement_facts(
        self,
        instrument_id: str,
        start_date: date,
        end_date: date,
        *,
        events: tuple[CorporateAction, ...] | None = None,
    ) -> tuple[StockEntitlementFacts, ...]:
        """Resolve explicit cash/stock dividend facts from ``stock_cash_entitlements`` and stored payloads."""
        resolved_events = self.read_corporate_actions(instrument_id, start_date, end_date) if events is None else events
        facts_by_date: dict[date, StockEntitlementFacts] = {}

        # 1. Explicit CashDividendAction rows take highest priority (carry payment_date).
        for ev in resolved_events:
            if isinstance(ev, CashDividendAction):
                facts_by_date[ev.ex_date] = StockEntitlementFacts(
                    instrument_id=instrument_id,
                    ex_date=ev.ex_date,
                    cash_dividend_per_share=ev.cash_per_share,
                    stock_dividend_ratio=Decimal('0'),
                    payment_date=ev.payment_date,
                    source='STOCK_CASH_ENTITLEMENTS',
                )

        # 2. Enrich remaining events from stored raw official TWSE TWT49U / TPEX exDailyQ payloads when present.
        if 'official_stock_payloads' in self._tables:
            missing_sources = {(ev.source_url, ev.source_digest) for ev in resolved_events if ev.ex_date not in facts_by_date}
            for src_url, src_digest in sorted(missing_sources):
                row = self._db.execute(
                    'SELECT raw FROM official_stock_payloads WHERE source_url=? AND digest=?',
                    (src_url, src_digest),
                ).fetchone()
                if row is None or not isinstance(row[0], bytes):
                    continue
                parsed = _parse_payload_entitlements(row[0], instrument_id)
                for ex_d, fact in parsed.items():
                    if start_date <= ex_d <= end_date and ex_d not in facts_by_date:
                        facts_by_date[ex_d] = fact

        return tuple(facts_by_date[d] for d in sorted(facts_by_date))

    def read_stock_series(self, instrument_id: str, start_date: date, end_date: date) -> StockDailySeries:
        """Load bars, corporate actions, and entitlement facts into a validated ``StockDailySeries``."""
        bars = self.read_daily_bars(instrument_id, start_date, end_date)
        events = self.read_corporate_actions(instrument_id, start_date, end_date)
        entitlements = self.read_entitlement_facts(instrument_id, start_date, end_date, events=events)
        return StockDailySeries(instrument_id=instrument_id, bars=bars, events=events, entitlements=entitlements)
