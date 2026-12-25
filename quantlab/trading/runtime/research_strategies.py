"""Compose the read-only research-strategy board with stored minutes and TAIFEX settlement dates."""

from collections.abc import Callable
from datetime import date, datetime, timezone

from quantlab.taifex_expiries import load_expiries
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.stock_future_research import third_wednesday
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future
from .sinopac_calendar import built_in_calendar


def _is_tmf_spec(spec) -> bool:
    return (
        getattr(spec, 'expiry', None) is not None
        and getattr(spec, 'market', None) is Market.INDEX_FUTURE
        and (getattr(spec, 'underlying', '') == 'TMF' or 'TMF' in getattr(spec, 'instrument_id', '').split(':'))
    )


def _bundled_settlement_days() -> frozenset[date]:
    try:
        data = load_expiries()
        return frozenset(date.fromisoformat(row['expiry_date']) for row in data['expiries'])
    except Exception as error:
        raise DomainError('settlement_days_unavailable', 'bundled TAIFEX expiries unavailable') from error


def _catalog_tmf_expiries(bundle) -> frozenset[date]:
    found: set[date] = set()
    for owner in (getattr(bundle, 'engine', None), getattr(bundle, 'resources', None)):
        catalog = getattr(owner, 'catalog', None)
        if catalog is None:
            continue
        for spec in getattr(catalog, 'instruments', ()):
            if _is_tmf_spec(spec):
                found.add(spec.expiry)
    return frozenset(found)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _fallback_settlement_days(bundled: frozenset[date], known: frozenset[date], today: date, days: tuple[date, ...]) -> frozenset[date]:
    """The third Wednesday, or the next trading day after it when that one is a holiday, for months not settled yet."""
    if not bundled:
        return frozenset()
    last = max(bundled)
    year, month = _next_month(last.year, last.month)
    end_ym = _next_month(today.year, today.month)
    covered = {(day.year, day.month) for day in known}
    extra: set[date] = set()
    while (year, month) <= end_ym:
        if (year, month) not in covered:
            usual = third_wednesday(year, month)
            extra.add(next((day for day in days if day >= usual), usual))
        year, month = _next_month(year, month)
    return frozenset(extra)


def _resolve_calendar(bundle, fallback_calendar):
    for owner in (getattr(bundle, 'engine', None), getattr(bundle, 'resources', None)):
        calendar = getattr(owner, 'calendar', None)
        if calendar is not None and getattr(calendar, 'days', ()):
            return calendar
    return fallback_calendar


def attach_research_strategies(bundle, *, now: Callable[[], datetime] | None = None) -> ResearchStrategyBoard:
    """Attach the ES10/ES18/DS18 board to ``bundle``; no order path. It may ask for days of the series that are missing."""
    clock = now or (lambda: datetime.now(timezone.utc))
    bundled: frozenset[date] | None = None
    default_calendar = built_in_calendar()

    def settlement_days() -> frozenset[date]:
        nonlocal bundled
        if bundled is None:
            bundled = _bundled_settlement_days()
        known = bundled | _catalog_tmf_expiries(bundle)
        today = clock().astimezone(TAIPEI).date()
        return known | _fallback_settlement_days(bundled, known, today, default_calendar.days)

    def is_trading_day(day: date) -> bool:
        calendar = _resolve_calendar(bundle, default_calendar)
        days = calendar.days
        if days and days[0] <= day <= days[-1]:
            return any(s.trade_date == day and s.kind == 'DAY' for s in calendar.sessions)
        return day.weekday() < 5

    terminal = getattr(bundle, 'market_terminal', None)

    def download(ranges) -> bool:
        return terminal is not None and terminal.download_background(ranges)

    board = ResearchStrategyBoard(getattr(bundle, 'kline_store', None), settlement_days, clock, is_trading_day=is_trading_day, download=download)
    bundle.research_strategies = board
    engine = getattr(bundle, 'engine', None)
    if engine is not None and getattr(getattr(engine, 'configuration', None), 'environment', None) is Environment.BROKER_SIMULATION:
        engine.research_model_source = board
    if terminal is not None:
        terminal.keep_synced((watch_future('TMFR1'),))
    return board
