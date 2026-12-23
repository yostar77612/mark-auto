"""Whether the market data proves that the instruments that trade can trade now (UX-2 section 3); no Qt.

One way through: the instruments that trade -> the session of each -> the freshness of each -> one judgement. What does
not trade never changes the answer, except as evidence that the feed runs at all.
"""

from dataclasses import dataclass
from datetime import datetime, time
import re
from zoneinfo import ZoneInfo

from quantlab.trading.domain.models import Environment, Market, OrderStatus
from quantlab.trading.domain.watch import FUTURE_NAMES, is_future

_TAIPEI = ZoneInfo('Asia/Taipei')
# The hours the engine trades in (domain/automatic_calendar.py). The architecture gate keeps that module out of the
# presentation layer; test_ux2_market_judgement compares every minute of a day with it, so the two cannot drift apart.
_STOCK_HOURS = (time(9), time(13, 30))
_FUTURE_HOURS = (time(8, 45), time(13, 45))
_EXPIRY_CLOSE = time(13, 30)
_STOCK_PREFIXES = ('TWSE', 'TPEX', 'INDEX')
# The engine's own set of orders that may still be filled (application/state.py ACTIVE, compared by the same test).
OPEN_ORDERS = frozenset(
    status.value for status in (OrderStatus.SUBMITTING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCEL_PENDING, OrderStatus.UNKNOWN)
)
_TICKING = ('LIVE', 'DELAYED')


@dataclass(frozen=True)
class MarketJudgement:
    closed: bool  # nothing that trades is in its session
    interrupted: bool = False  # a quote that should run has stopped
    unproven: bool = False  # nothing proves that the quotes are live
    stale: bool = False  # the engine's own quote of an instrument in session is not fresh
    history_error: bool = False


def contract_of(instrument_id: str) -> tuple[str, str] | None:
    """(product, delivery month) of an index-future contract; the local engine writes the exchange in front of it."""
    found = re.fullmatch(r'(?:TAIFEX:)?([A-Z]{3}):?([0-9]{6})', instrument_id)
    return (found[1], found[2]) if found is not None and found[1] + 'R1' in FUTURE_NAMES else None


def front_contract(state, product: str, today: str) -> str:
    """The listed contract the continuous near-month row follows: the first one that has not expired; '' when none is listed.

    Strategies roll one trading day before the settlement, the continuous row does not. On that day the contract they
    trade is the next month here, and the near-month row says nothing about it.
    """
    listed = [
        (contract[1], row.instrument_id)
        for row in state.markets
        if (contract := contract_of(row.instrument_id)) is not None and contract[0] == product and not (row.expiry_day and row.expiry_day < today)
    ]
    return min(listed)[1] if listed else ''


def trading_instruments(state, today: str) -> frozenset[str]:
    """What trades: an enabled strategy, a held position or an order that may still be filled. A draft does not."""

    def traded_by(row) -> str:
        rule = row.parameters.instrument_rule if row.parameters is not None and row.market is not Market.STOCK else ''
        if row.resolved_instrument_id or not rule.endswith('_NEAR'):
            return row.resolved_instrument_id or row.instrument_id
        return front_contract(state, rule.removesuffix('_NEAR'), today) or row.instrument_id  # unresolved on a settlement day

    return frozenset(
        [traded_by(row) for row in state.strategies if row.state == 'ACTIVE']
        + [row.instrument_id for row in state.positions if row.quantity]
        + [row.instrument_id for row in state.orders if row.state in OPEN_ORDERS]
    )


def within_hours(instrument_id: str, now: datetime, expiry_day: str = '') -> bool | None:
    """The day session of the product on a weekday; None for a product this version does not know."""
    local = now.astimezone(_TAIPEI)
    prefix, _, code = instrument_id.partition(':')
    if prefix in _STOCK_PREFIXES:
        opens, closes = _STOCK_HOURS
    elif contract_of(instrument_id) is not None or is_future(instrument_id) and code in FUTURE_NAMES:
        opens, closes = _FUTURE_HOURS
        if expiry_day == local.date().isoformat():
            closes = _EXPIRY_CLOSE
    else:
        return None
    return local.weekday() < 5 and opens <= local.time() <= closes


class _Facts:
    """The rows of one state, read for one moment."""

    def __init__(self, state, now: datetime):
        self.state, self.now = state, now
        local = now.astimezone(_TAIPEI)
        self.today = local.date().isoformat()
        self.rows = {row.instrument_id: row for row in state.market_health.instruments}
        self.quotes = {row.instrument_id: row for row in state.markets}
        # The engine's verified calendar moves its trading day on at the open; after that an older day means a holiday.
        self.holiday = bool(state.trading_day) and state.trading_day < self.today and local.time() >= _STOCK_HOURS[0]

    def row_of(self, instrument_id: str):
        """The health row that speaks of this instrument: its own, or the continuous row of a near-month contract."""
        if instrument_id in self.rows:
            return self.rows[instrument_id]
        contract = contract_of(instrument_id)
        if contract is None:
            return None
        same = next((row for name, row in self.rows.items() if contract_of(name) == contract), None)
        if same is None and contract_of(front_contract(self.state, contract[0], self.today)) == contract:
            return self.rows.get(f'TAIFEX:{contract[0]}R1')
        return same

    def in_session(self, instrument_id: str, freshness: str) -> bool:
        """The engine's reading decides; the hours decide what it leaves open and what a wider continuous row covers."""
        quote = self.quotes.get(instrument_id)
        hours = within_hours(instrument_id, self.now, quote.expiry_day if quote is not None else '')
        if freshness == 'CLOSED' or hours is False and (contract_of(instrument_id) is not None or is_future(instrument_id)):
            return False  # the near-month row also runs at night and past an expiry, when nothing here trades
        if freshness in _TICKING:
            return True
        if self.holiday:
            return False
        return freshness == 'STOPPED' or hours is not False

    def quotes_fresh(self, instruments) -> bool:
        """The engine's own judgement of each instrument, or of everything it quotes when it does not list one."""
        if all(name in self.quotes for name in instruments):
            return all(self.quotes[name].availability == 'FRESH' for name in instruments)
        return self.state.quote_status == 'FRESH'


def judge_market(state, now: datetime, session_ahead: bool) -> MarketJudgement:
    """`session_ahead`: the engine waits for a session it names. It closes the market only where nothing trades."""
    facts = _Facts(state, now)
    trading = trading_instruments(state, facts.today)
    if state.environment is Environment.LOCAL:
        return _judge_local(facts, trading)
    running = tuple(row for row in facts.rows.values() if facts.in_session(row.instrument_id, row.freshness))
    if trading:
        return _judge_trading(facts, trading, running)
    # Nothing trades: one live row (the watched indices tick every few seconds) proves the feed, a quiet stock says nothing.
    live = any(row.freshness == 'LIVE' for row in running)
    known = any(row.freshness != 'UNKNOWN' for row in running)
    closed = session_ahead and not known or bool(facts.rows) and not running
    return MarketJudgement(
        closed,
        interrupted=not closed and not live and any(row.freshness == 'STOPPED' for row in running),
        unproven=not closed and not (live and state.quote_status in ('FRESH', 'STALE')),  # one old quote is normal, none at all is not
        history_error=any(row.history_error for row in facts.rows.values()),
    )


def _judge_trading(facts: _Facts, trading, running) -> MarketJudgement:
    rows = {name: facts.row_of(name) for name in trading}
    current = [name for name in trading if facts.in_session(name, rows[name].freshness if rows[name] is not None else 'UNKNOWN')]
    # An instrument without a row is judged by the engine's quote of it: the feed only has to run, where anything runs now.
    feed = any(row.freshness == 'LIVE' for row in running) or bool(facts.rows) and not running
    proven = all(rows[name].freshness == 'LIVE' if rows[name] is not None else feed for name in current)
    stopped = any(rows[name] is not None and rows[name].freshness == 'STOPPED' for name in current)
    outage = bool(running) and all(row.freshness == 'STOPPED' for row in running)
    return MarketJudgement(
        closed=not current,
        interrupted=bool(current) and (stopped or outage),
        unproven=not proven,
        stale=bool(current) and not facts.quotes_fresh(current),
        history_error=any(row is not None and row.history_error for row in rows.values()),
    )


def _judge_local(facts: _Facts, trading) -> MarketJudgement:
    """The local engine moves its own days on and keeps no feed: only its quotes count, whatever the clock says."""
    rows = [facts.rows[name] for name in trading if name in facts.rows] or list(facts.rows.values())
    closed = bool(rows) and all(row.freshness == 'CLOSED' for row in rows)
    return MarketJudgement(closed, stale=not closed and not facts.quotes_fresh(trading or ('',)))
