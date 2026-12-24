"""Researched daily mean-reversion models for the TMF day session (ES10, ES18): pure rules, no I/O.

Ported from the E-track research (``MarkAuto-research``: LOCK_E.md, addenda 1-10, STRATEGY_RECORD_ES10.md) and checked
trade by trade against it. The model reads the day session only: settlement days end at 13:30, a session with less
than 60% of its minutes is skipped, indicators see a causally roll-neutralised daily series (an earlier contract's
prices are shifted by every roll gap that has already happened), while entries, stops, exits and P&L use real prices.

These are research models for the owner to watch and try by hand. Nothing here places an order or feeds the
automatic strategy path.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from statistics import median
from zoneinfo import ZoneInfo

from .live_bars import LiveBar
from .validation import DomainError

TAIPEI = ZoneInfo('Asia/Taipei')
SESSION_OPEN = time(8, 45)
NORMAL_MINUTES = 300  # 08:45-13:45
SETTLEMENT_MINUTES = 285  # 08:45-13:30 on a TAIFEX final settlement day
MIN_COVERAGE = Decimal('0.6')
FORCED_MINUTES_TO_CLOSE = 5
WARMUP_SESSIONS = 80

POINT_VALUE = Decimal('10')  # TMF: 10 TWD per index point
FEE_PER_SIDE = Decimal('30')
TAX_RATE = Decimal('0.00002')
SLIPPAGE_POINTS = Decimal('1')
MARGIN_RATE = Decimal('0.15')
MARGIN_CAP = Decimal('0.50')

STRATEGY_IDS = ('ES10', 'ES18')
DEFAULT_RISK_FRACTION = Decimal('0.03')
DEFAULT_CAPITAL = Decimal('1000000')

# ES10 G2 (E-0057), frozen. ES18 G0 (E-0103) adds leg 5 in front with the same values.
IBS_TH = Decimal('0.20')
RSI_TH = Decimal('25')
SMA_LEN = 20
STOP_ATR = Decimal('2')
LEG5_VOL_MULT = Decimal('1.20')
LEG5_BODY_FRAC = Decimal('0.55')
LEG5_MAX_HOLD = 2


@dataclass(frozen=True)
class Minute:
    index: int  # minutes after 08:45 Taipei
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class Session:
    """One kept day session: minutes in order, plus whether it is a settlement day."""

    trade_date: date
    settlement: bool
    minutes: tuple[Minute, ...]

    @property
    def expected(self) -> int:
        return SETTLEMENT_MINUTES if self.settlement else NORMAL_MINUTES

    @property
    def open(self) -> Decimal:
        return self.minutes[0].open

    @property
    def high(self) -> Decimal:
        return max(m.high for m in self.minutes)

    @property
    def low(self) -> Decimal:
        return min(m.low for m in self.minutes)

    @property
    def close(self) -> Decimal:
        return self.minutes[-1].close

    @property
    def volume(self) -> int:
        return sum(m.volume for m in self.minutes)

    def median_range(self) -> Decimal | None:
        """Median high-low of the last 60 present minutes up to the last minute (at least 10), as in the research."""
        last = self.minutes[-1].index
        ranges = [m.high - m.low for m in self.minutes if last - 59 <= m.index <= last]
        return Decimal(median(ranges)) if len(ranges) >= 10 else None


@dataclass(frozen=True)
class SessionSet:
    sessions: tuple[Session, ...]
    skipped: tuple[date, ...]  # trade dates that had minutes but under 60% of them
    settlement_days: frozenset[date] = frozenset()  # every known final settlement date, kept session or not


def build_sessions(minutes: Sequence[LiveBar], settlement_days: frozenset[date], *, min_coverage: Decimal = MIN_COVERAGE) -> SessionSet:
    """Group stored minutes into day sessions. Night minutes are ignored; settlement sessions end at 13:30.

    A day with less than ``min_coverage`` of its minutes is skipped; a day still in progress is replayed with 0."""
    by_date: dict[date, dict[int, Minute]] = {}
    for bar in minutes:
        if bar.session.upper() != 'DAY':
            continue
        local = bar.start.astimezone(TAIPEI)
        index = (local.hour * 60 + local.minute) - (SESSION_OPEN.hour * 60 + SESSION_OPEN.minute)
        expected = SETTLEMENT_MINUTES if bar.trade_date in settlement_days else NORMAL_MINUTES
        if not 0 <= index < expected:
            continue
        by_date.setdefault(bar.trade_date, {})[index] = Minute(index, bar.open, bar.high, bar.low, bar.close, bar.volume)
    kept, skipped = [], []
    for day in sorted(by_date):
        session = Session(day, day in settlement_days, tuple(by_date[day][i] for i in sorted(by_date[day])))
        if Decimal(len(session.minutes)) >= min_coverage * session.expected:
            kept.append(session)
        else:
            skipped.append(day)
    return SessionSet(tuple(kept), tuple(skipped), frozenset(settlement_days))


@dataclass(frozen=True)
class ModelTrade:
    leg: str
    side: int
    quantity: int
    entry_date: date
    entry_minute: int
    entry_fill: Decimal
    stop: Decimal
    exit_date: date
    exit_minute: int
    exit_fill: Decimal
    reason: str
    net_pnl: Decimal

    @property
    def points(self) -> Decimal:
        return (self.exit_fill - self.entry_fill) * self.side


@dataclass(frozen=True)
class ModelPosition:
    leg: str
    side: int
    quantity: int
    entry_date: date
    entry_fill: Decimal
    stop: Decimal
    sessions_held: int
    max_hold: int


@dataclass(frozen=True)
class NextAction:
    """What the model does at the next session's open. kind: NONE, ENTER, EXIT or HOLD.

    ENTER carries the side, the leg, the stop distance in points and the risk of one contract in TWD (stop loss plus
    round-trip fee, tax and slippage at today's close), so the screen can size it for any capital."""

    kind: str
    side: int = 0
    leg: str = ''
    stop_points: Decimal | None = None
    risk_per_contract: Decimal | None = None
    reason: str = ''


@dataclass(frozen=True)
class ModelResult:
    strategy_id: str
    last_date: date | None
    trades: tuple[ModelTrade, ...]
    position: ModelPosition | None
    action: NextAction
    final_cash: Decimal


def fee_tax(price: Decimal, quantity: int) -> Decimal:
    """One side: 30 TWD per contract plus futures transaction tax, rounded up to whole TWD."""
    return (FEE_PER_SIDE * quantity + price * POINT_VALUE * quantity * TAX_RATE).to_integral_value(rounding=ROUND_CEILING)


def _stop_price(entry: Decimal, distance: Decimal, side: int) -> Decimal:
    raw = entry - side * distance
    return raw.to_integral_value(rounding=ROUND_FLOOR if side > 0 else ROUND_CEILING)


class _Daily:
    """Day-bar view of the kept sessions with the causal roll neutralisation.

    A roll happened between two kept sessions when a settlement date falls on the earlier one or between them (the
    settlement session itself may be missing from the store); the gap at the later session's open is removed."""

    def __init__(self, sessions: Sequence[Session], settlement_days: frozenset[date] = frozenset()) -> None:
        self.s = sessions
        self.O = [x.open for x in sessions]
        self.H = [x.high for x in sessions]
        self.L = [x.low for x in sessions]
        self.C = [x.close for x in sessions]
        self.V = [x.volume for x in sessions]
        cum, total = [], Decimal('0')
        for k in range(len(sessions)):
            if k > 0 and (sessions[k - 1].settlement or _between(sessions[k - 1].trade_date, sessions[k].trade_date, settlement_days, inclusive=True)):
                total += self.O[k] - self.C[k - 1]
            cum.append(total)
        self.cum = cum

    def adj(self, series: list[Decimal], j: int, k: int) -> Decimal:
        return series[j] + (self.cum[k] - self.cum[j])

    def tr(self, j: int, k: int) -> Decimal:
        h, l, pc = self.adj(self.H, j, k), self.adj(self.L, j, k), self.adj(self.C, j - 1, k)
        return max(h - l, abs(h - pc), abs(l - pc))

    def atr14(self, k: int) -> Decimal:
        return sum(self.tr(j, k) for j in range(k - 13, k + 1)) / 14

    def atr_rank60(self, k: int) -> int:
        """How many of the last 60 ATR14 values (today included) are at or below today's."""
        values = [sum(self.tr(j, k) for j in range(e - 13, e + 1)) / 14 for e in range(k - 59, k + 1)]
        return sum(1 for v in values if v <= values[-1])

    def sma(self, k: int, n: int) -> Decimal:
        return sum(self.adj(self.C, j, k) for j in range(k - n + 1, k + 1)) / n

    def rsi2(self, k: int) -> Decimal:
        closes = [self.adj(self.C, j, k) for j in range(0, k + 1)]
        gains = [max(closes[i] - closes[i - 1], Decimal('0')) for i in range(1, len(closes))]
        losses = [max(closes[i - 1] - closes[i], Decimal('0')) for i in range(1, len(closes))]
        avg_g, avg_l = (gains[0] + gains[1]) / 2, (losses[0] + losses[1]) / 2
        for g, lo in zip(gains[2:], losses[2:]):
            avg_g, avg_l = (avg_g + g) / 2, (avg_l + lo) / 2
        if avg_l == 0:
            return Decimal('100') if avg_g > 0 else Decimal('50')
        return Decimal('100') - Decimal('100') / (1 + avg_g / avg_l)

    def ibs(self, k: int) -> Decimal | None:
        h, l = self.H[k], self.L[k]
        return (self.C[k] - l) / (h - l) if h > l else None


def _signal(d: _Daily, k: int, strategy_id: str):
    """Entry decided at the close of session k: (side, leg, max_hold) or None. Leg order is the research priority."""
    if k < max(SMA_LEN, WARMUP_SESSIONS):
        return None
    if strategy_id == 'ES18':
        avg_v = Decimal(sum(d.V[k - 20 : k])) / 20
        rng, body = d.H[k] - d.L[k], d.C[k] - d.O[k]
        if avg_v > 0 and rng > 0 and d.V[k] >= LEG5_VOL_MULT * avg_v:
            if body <= -LEG5_BODY_FRAC * rng:
                return 1, 'leg5', LEG5_MAX_HOLD
            if body >= LEG5_BODY_FRAC * rng:
                return -1, 'leg5', LEG5_MAX_HOLD
    ibs = d.ibs(k)
    if ibs is None:
        return None
    ck, sma, rank = d.C[k], d.sma(k, SMA_LEN), d.atr_rank60(k)
    if ck > sma and ibs < IBS_TH:
        return 1, 'leg1', 4
    if ck < sma and ibs > 1 - IBS_TH:
        return -1, 'leg1', 4
    if rank * 100 >= 40 * 60 and ibs < Decimal('0.25'):  # ATR percentile >= 0.40
        return 1, 'leg2', 2
    if rank * 100 <= 70 * 60 and ibs < IBS_TH:  # ATR percentile <= 0.70
        return 1, 'leg3', 3
    if rank * 100 <= 70 * 60 and ibs > 1 - IBS_TH:
        return -1, 'leg3', 3
    rsi = d.rsi2(k)
    if ck > sma and rsi < RSI_TH:
        return 1, 'leg4', 4
    if ck < sma and rsi > 100 - RSI_TH:
        return -1, 'leg4', 4
    return None


def _rule_exit(d: _Daily, k: int, leg: str, side: int) -> bool:
    ck = d.C[k]
    if leg in ('leg1', 'leg3'):
        return (side > 0 and ck > d.adj(d.H, k - 1, k)) or (side < 0 and ck < d.adj(d.L, k - 1, k))
    if leg == 'leg4':
        rsi = d.rsi2(k)
        return (side > 0 and rsi > 60) or (side < 0 and rsi < 40)
    return False


def _between(previous: date, current: date, days, *, inclusive: bool = False) -> bool:
    return any((previous <= day if inclusive else previous < day) and day < current for day in days)


def _gap(previous: date, current: date, sessions: SessionSet) -> bool:
    """A low-data session, or a settlement session missing from the store, lies between two kept sessions."""
    return _between(previous, current, sessions.skipped) or _between(previous, current, sessions.settlement_days)


def run_model(
    sessions: SessionSet,
    strategy_id: str,
    *,
    capital: Decimal = DEFAULT_CAPITAL,
    risk_fraction: Decimal = DEFAULT_RISK_FRACTION,
    signal_from: date | None = None,
) -> ModelResult:
    """Replay the model over the kept sessions, oldest first, starting flat with ``capital``.

    Entries are decided at a session's close and fill at the next session's first minute open plus one point. The
    protective stop is ``2 x ATR14`` from the fill (rounded away from the entry); a minute that opens through it
    exits at that open, a minute that trades through it exits at the stop, both with one point of slippage. Exits
    decided at a close (rule exit, holding limit) fill at the next open; a settlement day flattens at the open of the
    13:25 minute. A skipped low-data session, or a settlement session missing from the store, between two kept
    sessions flattens a position at the next open and voids a pending entry. An entry whose signal session has no
    median one-minute range (fewer than 10 of its last 60 minutes) or a zero one (a limit-locked session) is refused, as
    in the research engine.
    """
    if strategy_id not in STRATEGY_IDS:
        raise DomainError('validation_failed', 'research strategy id')
    if not Decimal('0') < risk_fraction <= Decimal('0.05') or capital <= 0:
        raise DomainError('validation_failed', 'research strategy sizing')
    ss = sessions.sessions
    d = _Daily(ss, sessions.settlement_days)
    cash = Decimal(capital)
    trades: list[ModelTrade] = []
    pos: dict | None = None
    pending_entry = None
    pending_exit = False
    for k, session in enumerate(ss):
        cross = False
        if pos is not None:
            pos['held'] += 1
            cross = k > 0 and _gap(ss[k - 1].trade_date, session.trade_date, sessions)
        first = session.minutes[0].index
        for m in session.minutes:
            o, h, l = m.open, m.high, m.low
            entered = False
            if m.index == first and pending_entry is not None and pos is None:
                side, distance, med, leg, max_hold = pending_entry
                pending_entry = None
                if not (k > 0 and _gap(ss[k - 1].trade_date, session.trade_date, sessions)):
                    fill = o + side * SLIPPAGE_POINTS
                    stop = _stop_price(fill, distance, side)
                    if med is not None and med > 0 and distance > 2 * med and abs(fill - stop) > 2 * med:
                        cap = int((MARGIN_CAP * cash) / (MARGIN_RATE * o * POINT_VALUE))
                        quantity = 0
                        for q in range(1, cap + 1):
                            loss = abs(o - stop) * POINT_VALUE * q + fee_tax(o, q) + fee_tax(stop, q) + 2 * SLIPPAGE_POINTS * POINT_VALUE * q
                            if loss <= risk_fraction * cash:
                                quantity = q
                            else:
                                break
                        if quantity:
                            entry_fee = fee_tax(fill, quantity)
                            cash -= entry_fee
                            pos = {
                                'side': side,
                                'q': quantity,
                                'fill': fill,
                                'stop': stop,
                                'date': session.trade_date,
                                'minute': m.index,
                                'fee': entry_fee,
                                'held': 1,
                                'leg': leg,
                                'max_hold': max_hold,
                            }
                            entered = True
            if pos is not None and not entered:
                reason = ''
                if m.index == first and cross:
                    reason = 'skipped_session_exit'
                elif session.settlement and session.expected - m.index <= FORCED_MINUTES_TO_CLOSE:
                    reason = 'settlement_forced_close'
                elif m.index == first and pos['held'] > pos['max_hold']:
                    reason = 'max_hold'
                elif m.index == first and pending_exit:
                    reason = 'rule_exit'
                if reason:
                    pos, cash = None, _close(trades, pos, session.trade_date, m.index, o - pos['side'] * SLIPPAGE_POINTS, reason, cash)
                    pending_exit = False
            if pos is not None:
                side = pos['side']
                exit_fill, reason = None, ''
                if not entered and ((side > 0 and o <= pos['stop']) or (side < 0 and o >= pos['stop'])):
                    exit_fill, reason = o - side * SLIPPAGE_POINTS, 'stop_gap'
                elif (side > 0 and l <= pos['stop']) or (side < 0 and h >= pos['stop']):
                    exit_fill, reason = pos['stop'] - side * SLIPPAGE_POINTS, 'stop'
                if exit_fill is not None:
                    pos, cash = None, _close(trades, pos, session.trade_date, m.index, exit_fill, reason, cash)
                    pending_exit = False
        # close of session k
        if pos is not None and not pending_exit and k >= 20 and _rule_exit(d, k, pos['leg'], pos['side']):
            pending_exit = True
        if pos is None and k >= 20 and (signal_from is None or session.trade_date >= signal_from):
            signal = _signal(d, k, strategy_id)
            pending_entry = (signal[0], STOP_ATR * d.atr14(k), session.median_range(), signal[1], signal[2]) if signal else None
        elif pos is not None:
            pending_entry = None
    position = None
    if pos is not None:
        position = ModelPosition(pos['leg'], pos['side'], pos['q'], pos['date'], pos['fill'], pos['stop'], pos['held'], pos['max_hold'])
    action = _next_action(d, ss, pos, pending_entry, pending_exit)
    return ModelResult(strategy_id, ss[-1].trade_date if ss else None, tuple(trades), position, action, cash)


def _close(trades: list[ModelTrade], pos: dict, day: date, minute: int, exit_fill: Decimal, reason: str, cash: Decimal) -> Decimal:
    exit_fee = fee_tax(exit_fill, pos['q'])
    gross = (exit_fill - pos['fill']) * POINT_VALUE * pos['q'] * pos['side']
    trades.append(
        ModelTrade(
            pos['leg'],
            pos['side'],
            pos['q'],
            pos['date'],
            pos['minute'],
            pos['fill'],
            pos['stop'],
            day,
            minute,
            exit_fill,
            reason,
            gross - pos['fee'] - exit_fee,
        )
    )
    return cash + gross - exit_fee


def _next_action(d: _Daily, ss: Sequence[Session], pos: dict | None, pending_entry, pending_exit: bool) -> NextAction:
    if pos is not None:
        if pending_exit:
            return NextAction('EXIT', pos['side'], pos['leg'], reason='rule_exit')
        if pos['held'] >= pos['max_hold']:
            return NextAction('EXIT', pos['side'], pos['leg'], reason='max_hold')
        return NextAction('HOLD', pos['side'], pos['leg'])
    if pending_entry is not None:
        side, distance, _med, leg, _hold = pending_entry
        close = d.C[-1]
        stop = _stop_price(close + side * SLIPPAGE_POINTS, distance, side)
        risk = abs(close - stop) * POINT_VALUE + fee_tax(close, 1) + fee_tax(stop, 1) + 2 * SLIPPAGE_POINTS * POINT_VALUE
        return NextAction('ENTER', side, leg, distance.quantize(Decimal('0.1')), risk)
    return NextAction('NONE')


def contracts_for(capital: Decimal, risk_per_contract: Decimal, price: Decimal, risk_fraction: Decimal = DEFAULT_RISK_FRACTION) -> int:
    """Whole TMF contracts the model would trade for ``capital``: risk within ``risk_fraction``, margin within half."""
    if capital <= 0 or risk_per_contract <= 0 or price <= 0:
        return 0
    by_risk = int((risk_fraction * capital) / risk_per_contract)
    by_margin = int((MARGIN_CAP * capital) / (MARGIN_RATE * price * POINT_VALUE))
    return max(0, min(by_risk, by_margin))


def session_closed(day: date, settlement: bool, now: datetime) -> bool:
    """A day session is final once its close has passed (13:30 on a settlement day, else 13:45)."""
    local = now.astimezone(TAIPEI)
    close = time(13, 30) if settlement else time(13, 45)
    return local.date() > day or (local.date() == day and local.time() >= close)


def window_start(today: date, sessions: int = 260) -> date:
    """Calendar start that covers roughly ``sessions`` trading days (weekends plus a holiday allowance)."""
    return today - timedelta(days=int(sessions * 7 / 5) + 30)
