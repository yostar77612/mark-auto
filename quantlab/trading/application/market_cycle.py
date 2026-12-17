"""Schedule shared market application work; no threads, SDK or transport logic."""

from dataclasses import replace
from typing import TYPE_CHECKING

from .research_model_execution import is_research_model_record, resolve_research_model_spec
from quantlab.trading.domain.validation import DomainError

if TYPE_CHECKING:
    from .engine import TradingEngine


def poll_market(engine: 'TradingEngine') -> None:
    """Allocate strategy subscriptions first and pass verified session facts."""
    service = engine.live_market
    if service is None:
        return
    strategies = tuple(
        resolve_research_model_spec(engine, record, allow_settlement_day=True).instrument_id if is_research_model_record(record) else record.form.instrument_id
        for record in engine.state.strategies
        if record.state == 'ACTIVE'
    )
    watches = service.watchlist if service.watchlist is not None else tuple(spec.instrument_id for spec in engine.catalog.instruments)
    try:
        service.allocate(strategies, watches)
        service.poll()
    except DomainError as exc:
        # The host's existing coordinator catches typed failures; publish the
        # issue first so a failed drain/allocation cannot disappear there.
        if exc.code not in engine.state.issues:
            engine._persist('live_market_requires_attention', replace(engine.state, issues=tuple(sorted((*engine.state.issues, exc.code)))))
        raise
