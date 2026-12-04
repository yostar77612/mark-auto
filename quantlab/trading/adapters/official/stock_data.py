"""Bounded native-schema stock parsers with an injected, consent-gated transport.

The schema fixtures are synthetic, not evidence that a live exchange endpoint
was queried. An unsupported or incomplete response fails the complete refresh.
"""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from typing import Callable
from urllib.parse import urlencode

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.stock_history import CorporateAction, DailyStockBar, OfficialNoTradeDay
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.stock_history import OfficialPayload

MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50000


def stock_identity(instrument_id: str) -> tuple[str, str]:
    match = re.fullmatch(r'(TWSE|TPEX):([0-9]{4,6})', instrument_id)
    if match is None:
        raise DomainError('validation_failed', 'explicit listed/OTC stock identity required')
    return match[1], match[2]


def daily_url(instrument_id: str, month: date) -> str:
    exchange, code = stock_identity(instrument_id)
    if exchange == 'TWSE':
        return 'https://www.twse.com.tw/exchangeReport/STOCK_DAY?' + urlencode({'response': 'json', 'date': month.strftime('%Y%m01'), 'stockNo': code})
    return 'https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?' + urlencode({'code': code, 'date': month.strftime('%Y/%m/01'), 'response': 'json'})


TPEX_EVENT_PATH = '/web/stock/exright/dailyquo/exDailyQ_result.php'


def _roc_text(day: date) -> str:
    return f'{day.year - 1911:03d}/{day.month:02d}/{day.day:02d}'


def tpex_events_url(start: date, end: date) -> str:
    """The official TPEx endpoint ignores any stock filter and always answers for the whole market; end is exclusive."""
    return 'https://www.tpex.org.tw' + TPEX_EVENT_PATH + '?' + urlencode({'l': 'zh-tw', 'd': _roc_text(start), 'ed': _roc_text(end - timedelta(days=1))})


def events_url(instrument_id: str, start: date, end: date) -> str:
    exchange, code = stock_identity(instrument_id)
    if exchange == 'TWSE':
        return 'https://www.twse.com.tw/exchangeReport/TWT48U?' + urlencode(
            {'response': 'json', 'startDate': start.strftime('%Y%m%d'), 'endDate': end.strftime('%Y%m%d'), 'stockNo': code}
        )
    return tpex_events_url(start, end)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _document(raw: bytes) -> dict:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise DomainError('official_stock_invalid', 'bounded response required')
    try:
        result = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))
        if type(result) is not dict:
            raise ValueError('object required')
        if 'stat' in result and str(result['stat']).upper() != 'OK':  # TWSE says OK, TPEx says ok
            raise ValueError('official result not OK')
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise DomainError('official_stock_invalid', 'unsupported or invalid response') from None


def _number(value) -> Decimal:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('decimal text required')
    text = value.strip()
    if not re.fullmatch(r'(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?', text):
        raise ValueError('missing or invalid number')
    return Decimal(text.replace(',', ''))


def _day(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r'\d{3,4}/\d{2}/\d{2}', value):
        raise ValueError('native date')
    year, month, day = map(int, value.split('/'))
    return date(year + 1911 if year < 1911 else year, month, day)


def _table(body: dict, *, tpex: bool = False) -> tuple[list, list]:
    if tpex and 'aaData' in body:
        # The legacy TPEx st43 schema uses thousand shares, never lots.
        return ['日期', '成交仟股', '成交仟元', '開盤', '最高', '最低', '收盤', '漲跌', '筆數'], body['aaData']
    if 'tables' in body:
        if not isinstance(body['tables'], list) or len(body['tables']) != 1:
            raise ValueError('one native table required')
        body = body['tables'][0]
    fields, rows = body['fields'], body['data']
    if 'totalCount' in body and body['totalCount'] != len(rows):
        raise ValueError('native row count not attested')
    if type(fields) is not list or len(fields) != len(set(fields)) or any(type(f) is not str for f in fields):
        raise ValueError('unique column names required')
    return fields, rows


def _rows(fields, rows):
    if type(rows) is not list or len(rows) > MAX_ROWS:
        raise ValueError('bounded native table required')
    for row in rows:
        if type(row) is not list or len(row) != len(fields):
            raise ValueError('native column count')
        yield dict(zip(fields, row))


def _is_official_no_trade_row(row: dict, prices: tuple[str, ...], volume: Decimal) -> bool:
    """Return True only when the exchange explicitly marks zero regular-lot volume and all four OHLC as '--'."""
    return volume == 0 and all(isinstance(row[key], str) and row[key].strip() == '--' for key in prices)


@decimal_operation
def parse_daily_month(raw: bytes, instrument_id: str, month: date) -> tuple[tuple[DailyStockBar, ...], tuple[OfficialNoTradeDay, ...]]:
    """Parse one monthly TWSE/TPEX response into traded bars and attested zero-volume '--' no-trade days."""
    exchange, _ = stock_identity(instrument_id)
    body = _document(raw)
    digest = sha256(raw).hexdigest()
    try:
        fields, rows = _table(body, tpex=exchange == 'TPEX')
        # TPEx counts thousand shares (the current schema calls them lots of 1,000), never single shares.
        volume_key = '成交股數' if exchange == 'TWSE' else '成交張數' if '成交張數' in fields else '成交仟股'
        day_key = '日 期' if '日 期' in fields else '日期'
        prices = ('開盤價', '最高價', '最低價', '收盤價') if exchange == 'TWSE' else ('開盤', '最高', '最低', '收盤')
        if exchange == 'TPEX' and body.get('code', stock_identity(instrument_id)[1]) != stock_identity(instrument_id)[1]:
            raise ValueError('response stock mismatch')
        bars: list[DailyStockBar] = []
        no_trade: list[OfficialNoTradeDay] = []
        seen_days: set[date] = set()
        for row in _rows(fields, rows):
            day = _day(row[day_key])
            if (day.year, day.month) != (month.year, month.month):
                raise ValueError('response month mismatch')
            if day in seen_days:
                raise ValueError('duplicate daily observation')
            seen_days.add(day)
            volume = _number(row[volume_key]) * (1 if exchange == 'TWSE' else 1000)
            if volume != volume.to_integral_value():
                raise ValueError('fractional shares')
            if _is_official_no_trade_row(row, prices, volume):
                no_trade.append(OfficialNoTradeDay(instrument_id, day, digest))
            else:
                bars.append(DailyStockBar(instrument_id, day, *(_number(row[key]) for key in prices), int(volume), digest))
        if not seen_days:
            raise ValueError('empty daily observations')
        return tuple(sorted(bars, key=lambda bar: bar.trade_date)), tuple(sorted(no_trade, key=lambda item: item.trade_date))
    except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError):
        raise DomainError('official_stock_invalid', 'daily response rejected; old history retained') from None


@decimal_operation
def parse_daily(raw: bytes, instrument_id: str, month: date) -> tuple[DailyStockBar, ...]:
    return parse_daily_month(raw, instrument_id, month)[0]


def parse_events(raw: bytes, instrument_id: str, start: date, end: date, source_url: str) -> tuple[CorporateAction, ...]:
    exchange, code = stock_identity(instrument_id)
    if exchange == 'TPEX':
        from .daily_signal_events import parse_daily_signal_events

        try:
            return parse_daily_signal_events(raw, instrument_id, source_url)
        except DomainError:
            raise DomainError('official_stock_invalid', 'event response rejected; old history retained') from None
    body = _document(raw)
    digest = sha256(raw).hexdigest()
    try:
        fields, rows = _table(body)
        required = {'股票代號', '除權息日期', '除權息前收盤價', '除權息參考價'}
        if not required.issubset(fields):
            raise ValueError('unverified event schema')
        result = []
        for row in _rows(fields, rows):
            if row['股票代號'] != code:
                continue
            day = _day(row['除權息日期'])
            if not start <= day < end:
                raise ValueError('event outside requested range')
            result.append(CorporateAction(instrument_id, day, _number(row['除權息前收盤價']), _number(row['除權息參考價']), digest, source_url))
        if len({e.ex_date for e in result}) != len(result):
            raise ValueError('duplicate combined event')
        return tuple(sorted(result, key=lambda event: event.ex_date))
    except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError):
        raise DomainError('official_stock_invalid', 'event response rejected; old history retained') from None


class StockDataSource:
    def __init__(self, transport: Callable[[str], bytes]):
        self.transport = transport

    def month(self, instrument_id: str, month: date):
        url = daily_url(instrument_id, month)
        raw = self.transport(url)
        return parse_daily(raw, instrument_id, month), OfficialPayload(url, sha256(raw).hexdigest(), raw)

    def month_observations(self, instrument_id: str, month: date):
        url = daily_url(instrument_id, month)
        raw = self.transport(url)
        bars, no_trade_days = parse_daily_month(raw, instrument_id, month)
        return bars, no_trade_days, OfficialPayload(url, sha256(raw).hexdigest(), raw)

    def events(self, instrument_id: str, start: date, end: date):
        url = events_url(instrument_id, start, end)
        raw = self.transport(url)
        return parse_events(raw, instrument_id, start, end, url), OfficialPayload(url, sha256(raw).hexdigest(), raw)
