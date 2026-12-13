"""Compose the read-only research-strategy board with stored minutes and TAIFEX settlement dates."""

from collections.abc import Callable
from datetime import date, datetime, timezone

from quantlab.taifex_expiries import load_expiries
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.domain.models import Market


def _is_tmf_spec(spec) -> bool:
    return (
        getattr(spec, 'expiry', None) is not None
        and getattr(spec, 'market', None) is Market.INDEX_FUTURE
        and (getattr(spec, 'underlying', '') == 'TMF' or 'TMF' in getattr(spec, 'instrument_id', '').split(':'))
    )


def _bundled_settlement_days() -> frozenset[date]:
    data = load_expiries()
    return frozenset(date.fromisoformat(row['expiry_date']) for row in data['expiries'])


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


def attach_research_strategies(bundle, *, now: Callable[[], datetime] | None = None) -> ResearchStrategyBoard:
    """Attach the read-only ES10/ES18 board to ``bundle``; never touches any order or download path."""
    bundled = _bundled_settlement_days()
    clock = now or (lambda: datetime.now(timezone.utc))

    def settlement_days() -> frozenset[date]:
        return bundled | _catalog_tmf_expiries(bundle)

    board = ResearchStrategyBoard(getattr(bundle, 'kline_store', None), settlement_days, clock)
    bundle.research_strategies = board
    return board
