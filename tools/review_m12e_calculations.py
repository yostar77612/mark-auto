"""Independent recalculation of the research and backtest code (M12-E): synthetic data only, nothing is changed.

Every check writes the rule down a second time, from the documented rules and in another form (trade by trade instead of
bar by bar, plain lists and fractions instead of running state), and compares it with the product code. No stored market
data is read, so no reserved period can be touched. The numbers of rounds are fixed: every run says the same.
usage: python tools/review_m12e_calculations.py [scale of the rounds, 1] [check ...]
"""

from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import math
from pathlib import Path
import random
import statistics
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quantlab import paper, significance, trade_statistics  # noqa: E402
from quantlab.backtest import run_backtest  # noqa: E402
from quantlab.core import BacktestConfig, Bar, CostSpec, Dataset, StrategySpec, content_hash  # noqa: E402
from quantlab.research_core.domain import validation_metrics  # noqa: E402
from quantlab.strategies import builtin_strategies, generate_signals  # noqa: E402
from quantlab.trading.domain import intraday_models as ds  # noqa: E402
from quantlab.trading.domain import research_strategies as es  # noqa: E402
from quantlab import walk_forward  # noqa: E402

D, F = Decimal, Fraction
TAIPEI = es.TAIPEI


def up(value):
    return math.ceil(value)


def leg_cost(price, quantity, point, fee):
    """Commission and futures transaction tax (0.002 %) of one side, rounded up to whole TWD."""
    return up(F(fee) * quantity + F(price) * point * quantity * F(2, 100000))


# --- synthetic days -------------------------------------------------------------------------------------------------


def walk(rng, start, minutes, size, drift, missing=0.0, shocks=0.0):
    """Whole-point one-minute bars; a missing minute is simply absent, as in the store."""
    price, rows = start, []
    for minute in range(minutes):
        opened = price + rng.randint(-size, size) // 4 + (rng.choice((-1, 1)) * rng.randint(3, 14) * size if rng.random() < shocks else 0)
        closed = opened + round(rng.gauss(drift, size / 2))
        high = max(opened, closed) + rng.randint(0, size)
        low = min(opened, closed) - rng.randint(0, size)
        price = closed
        if minute == 0 or rng.random() >= missing:
            rows.append((minute, opened, high, low, closed))
    return rows


# --- DS18: every candidate entry is followed to its exit ------------------------------------------------------------


def ds18_size(cash, opened, stop, point, fee):
    """Contracts that lose at most 1 % at the stop, costs and slippage included, with half of the money as margin."""
    n = 0
    while F(15, 100) * opened * point * (n + 1) <= F(cash) / 2:
        q = n + 1
        if abs(opened - stop) * point * q + leg_cost(opened, q, point, fee) + leg_cost(stop, q, point, fee) + 2 * point * q > F(cash) / 100:
            break
        n = q
    return n


def ds18_by_trade(rows, length, fixed, point, fee, cash):
    ranges = [F(h - lo) for _, _, h, lo, _ in rows]

    def usual(i):
        window = ranges[max(0, i - 59) : i + 1]
        return statistics.median(window) if len(window) >= 10 else None

    candidates, afternoon = [], False
    for i, (minute, _, _, _, close) in enumerate(rows):
        med = usual(i)
        top, bottom = max(r[2] for r in rows[: i + 1]), min(r[3] for r in rows[: i + 1])
        if not med or top == bottom or med / close * 10000 < F(11, 2):
            continue
        move, place = close - rows[0][1], F(close - bottom, top - bottom)
        if minute == 45 and move >= F(11, 2) * med and place >= F(3, 4):
            candidates.append((i, 1, med, 95))
        elif minute == 45 and move <= -F(11, 2) * med and place <= F(1, 4):
            candidates.append((i, -1, med, 95))
        if not afternoon and minute >= 142 and 120 <= length - minute <= 150 and move < -2 * med and place <= F(3, 10):
            candidates.append((i, -1, med, None))
            afternoon = True
    trades, flat_from = [], 0
    if len(rows) <= 11:
        return trades
    for i, side, med, hold in candidates:
        if i < flat_from or i < 10 or i + 1 >= len(rows) or rows[i + 1][0] != rows[i][0] + 1:
            continue
        first = i + 1
        fill = rows[first][1] + side
        stop = math.floor(fill - 10 * med) if side > 0 else math.ceil(fill + 10 * med)
        quantity = fixed or ds18_size(cash, rows[first][1], stop, point, fee)
        if not quantity:
            continue
        for j in range(first, len(rows)):
            minute, opened, high, low, _ = rows[j]
            reached = low <= stop if side > 0 else high >= stop
            beyond = opened <= stop if side > 0 else opened >= stop
            if j > first and length - minute <= 5:
                out, why = opened, 'forced_close'
            elif j > first and hold and j - first >= hold:
                out, why = opened, 'time_exit'
            elif reached:
                out, why = (opened if beyond and j > first else stop), 'stop'
            else:
                continue
            break
        else:
            j, out, why = len(rows) - 1, rows[-1][4], 'forced_close_tail_missing'
        out -= side
        profit = (out - fill) * side * point * quantity - leg_cost(fill, quantity, point, fee) - leg_cost(out, quantity, point, fee)
        trades.append((side, quantity, rows[first][0], fill, stop, rows[j][0], out, why, profit))
        cash += profit
        flat_from = j
    return trades


def ds18_rows(rng, length):
    """Days that move enough, days whose usual range is close to the 5.5 bps that an entry asks for, and wild entry minutes."""
    near_limit = rng.random() < 0.5
    price, size = (rng.randint(18000, 26000), rng.randint(5, 11)) if near_limit else (rng.randint(14000, 26000), rng.choice((14, 20, 30, 45)))
    drift = rng.choice((-1, 1)) * rng.uniform(0.8, 2.5) if near_limit else rng.choice((-3, -1.5, 0, 1.5, 3))
    rows = walk(rng, price, length, size, drift, rng.choice((0, 0, 0.02, 0.3)), rng.choice((0, 0, 0.01, 0.03)))
    if rng.random() < 0.3:  # the minutes in which an entry can fill reach far to both sides
        rows = [(m, o, h + 14 * size, lo - 14 * size, c) if m == 46 or 143 <= m <= 182 else (m, o, h, lo, c) for m, o, h, lo, c in rows]
    return rows


def check_ds18(rng, rounds):
    days = found = at_once = close = 0
    reasons = Counter()
    for _ in range(rounds):
        settlement = rng.random() < 0.2
        length = 285 if settlement else 300
        rows = ds18_rows(rng, length)
        session = ds.IntradaySession(date(2026, 1, 5), settlement, length, tuple(ds.IntradayBar(r[0], *map(D, r[1:])) for r in rows))
        fixed, point, fee, capital = rng.choice(((1, 50, 40, 300000), (3, 10, 30, 1000000), (None, 10, 30, 1000000), (None, 50, 40, 5000000)))
        result = ds.run_ds18((session,), D(capital), fixed_quantity=fixed, point_value=D(point), fee_per_side=D(fee))
        got = [(t.side, t.quantity, t.entry_minute, t.entry_fill, t.stop, t.exit_minute, t.exit_fill, t.reason, t.net_pnl) for t in result.trades]
        assert all(t.leg == ('ds18_aft_S' if t.entry_minute > 46 else 'ds18_morn_L' if t.side > 0 else 'ds18_morn_S') for t in result.trades)
        want = ds18_by_trade(rows, length, fixed, point, fee, capital)
        assert got == want, (got, want)
        assert result.net_pnl == sum(row[-1] for row in want)
        money, peak, worst = capital, capital, 0
        for row in want:
            money += row[-1]
            peak = max(peak, money)
            worst = max(worst, peak - money)
        assert result.max_drawdown == worst
        cut = rng.randrange(11, len(rows))  # what comes later must not change what was decided: replay with another future
        other = rows[: cut + 1] + [(m, o + 500, h + 900, lo + 100, c + 400) for m, o, h, lo, c in rows[cut + 1 :]]
        changed = ds.IntradaySession(session.trade_date, settlement, length, tuple(ds.IntradayBar(r[0], *map(D, r[1:])) for r in other))
        assert ds.ds18_signal(session, cut) == ds.ds18_signal(changed, cut)
        days, found = days + 1, found + len(want)
        at_once += sum(row[7] == 'stop' and row[5] == row[2] for row in want)
        usual = statistics.median(h - lo for _, _, h, lo, _ in rows[:46][-60:]) / rows[min(45, len(rows) - 1)][4] * 10000
        close += 5 <= usual <= 6
        reasons.update(row[7] for row in want)
    return f'{days} days ({close} near the entry limit), {found} trades {dict(reasons)}, {at_once} stopped in the entry minute'


# --- stored minutes to trading days --------------------------------------------------------------------------------------


def check_sessions(rng, rounds):
    days = 0
    for _ in range(rounds):
        settlements, stored, want, skipped = set(), [], [], []
        day = date(2026, 1, 4)
        for _day in range(8):
            day += timedelta(days=3 if day.weekday() == 4 else 1)
            settlement = rng.random() < 0.4
            length = 285 if settlement else 300
            settlements.update({day} if settlement else ())
            enough = math.ceil(F(3, 5) * length)
            kept = sorted(rng.sample(range(length), rng.choice((enough, enough - 1, length, rng.randint(1, length)))))
            rows = {m: (o, h, lo, c) for m, o, h, lo, c in walk(rng, 20000, 300, 20, 0)}
            late = [m for m in range(length, 300) if rng.random() < 0.8]  # after 13:30 of a settlement day: the next contract
            opens = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI)
            for minute in (*kept, *late):
                stored.append(('DAY', opens + timedelta(minutes=minute), day, *rows[minute]))
            for minute in range(0, 600, 7):  # the night session belongs to the next trading day
                stored.append(('NIGHT', opens - timedelta(hours=17, minutes=45) + timedelta(minutes=minute), day, *rows[minute % 300]))
            if len(kept) >= enough:
                want.append((day, settlement, [(m, *rows[m]) for m in kept]))
            else:
                skipped.append(day)
            days += 1
        rng.shuffle(stored)
        bars = [
            SimpleNamespace(session=s, start=at.astimezone(timezone.utc), trade_date=d, open=D(o), high=D(h), low=D(lo), close=D(c), volume=1)
            for s, at, d, o, h, lo, c in stored
        ]
        minutes = es.build_sessions(bars, frozenset(settlements))
        assert [(s.trade_date, s.settlement, [(m.index, m.open, m.high, m.low, m.close) for m in s.minutes]) for s in minutes.sessions] == want
        assert list(minutes.skipped) == skipped
        intraday = ds.build_intraday_sessions(bars, frozenset(settlements))
        assert [(s.trade_date, s.settlement, [(m.minute_idx, m.open, m.high, m.low, m.close) for m in s.bars]) for s in intraday] == want
        assert all(s.session_minutes == (285 if s.settlement else 300) for s in intraday)
    return f'{days} days, at and just under 60 % of their minutes, with nights and settlement afternoons'


# --- ES10 and ES18: a table of days, then trade by trade --------------------------------------------------------------


class Days:
    """Each day sees all earlier prices moved by the roll gaps that have happened since."""

    def __init__(self, days, rolls):
        self.days = days
        self.gap = [(days[k]['open'] - days[k - 1]['close']) if k and rolls[k] else 0 for k in range(len(days))]

    def seen(self, k):
        shift, rows = 0, []
        for j in range(k, -1, -1):
            row = self.days[j]
            rows.append({name: F(row[name] + shift) for name in ('open', 'high', 'low', 'close')})
            shift += self.gap[j]
        return rows[::-1]


def ranges_of(rows):
    return [max(r['high'] - r['low'], abs(r['high'] - p['close']), abs(r['low'] - p['close'])) for p, r in zip(rows, rows[1:])]


def rsi2_of(rows):
    moves = [b['close'] - a['close'] for a, b in zip(rows, rows[1:])]
    gain, loss = (sum(max(m, 0) for m in moves[:2]) / F(2)), (sum(max(-m, 0) for m in moves[:2]) / F(2))
    for move in moves[2:]:
        # Halving at every step for ever would only lengthen the fraction; 1e-30 of a point decides nothing.
        gain, loss = ((x + max(m, 0)) / 2 for x, m in ((gain, move), (loss, -move)))
        gain, loss = gain.limit_denominator(10**30), loss.limit_denominator(10**30)
    return F(100) if not loss and gain else F(50) if not loss else 100 - 100 / (1 + gain / loss)


def es_signal(table, k, model):
    if k < 80:
        return None
    rows, day = table.seen(k), table.days[k]
    spread, body, close = day['high'] - day['low'], day['close'] - day['open'], rows[-1]['close']
    volume = F(sum(d['volume'] for d in table.days[k - 20 : k]), 20)
    if model == 'ES18' and volume and spread and day['volume'] >= F(6, 5) * volume and abs(body) >= F(55, 100) * spread:
        return (1 if body < 0 else -1), 'leg5', 2
    if not spread:
        return None
    place, average = F(day['close'] - day['low'], spread), sum(r['close'] for r in rows[-20:]) / 20
    true = ranges_of(rows)
    atr = [sum(true[e - 13 : e + 1]) / 14 for e in range(len(true) - 60, len(true))]
    share = F(sum(a <= atr[-1] for a in atr), 60)
    rsi = rsi2_of(rows)
    for applies, answer in (
        (close > average and place < F(1, 5), (1, 'leg1', 4)),
        (close < average and place > F(4, 5), (-1, 'leg1', 4)),
        (share >= F(2, 5) and place < F(1, 4), (1, 'leg2', 2)),
        (share <= F(7, 10) and place < F(1, 5), (1, 'leg3', 3)),
        (share <= F(7, 10) and place > F(4, 5), (-1, 'leg3', 3)),
        (close > average and rsi < 25, (1, 'leg4', 4)),
        (close < average and rsi > 75, (-1, 'leg4', 4)),
    ):
        if applies:
            return answer
    return None


def es_leaves(table, k, leg, side):
    rows = table.seen(k)
    if leg in ('leg1', 'leg3'):
        return rows[-1]['close'] > rows[-2]['high'] if side > 0 else rows[-1]['close'] < rows[-2]['low']
    return leg == 'leg4' and (rsi2_of(rows) > 60 if side > 0 else rsi2_of(rows) < 40)


def es_by_trade(days, rolls, breaks, model, capital, risk):
    table, cash, trades, k = Days(days, rolls), F(capital), [], 0
    while k < len(days) - 1:
        signal = es_signal(table, k, model)
        if signal is None or breaks[k + 1]:
            k += 1
            continue
        side, leg, longest = signal
        distance = sum(ranges_of(table.seen(k))[-14:]) / 14
        last = days[k]['rows'][-1][0]
        recent = [h - lo for m, _, h, lo, _ in days[k]['rows'] if m > last - 60]
        usual = statistics.median(recent) if len(recent) >= 10 else 0
        entry = k + 1
        minute, opened = days[entry]['rows'][0][:2]
        fill = opened + side
        stop = math.floor(fill - 2 * distance) if side > 0 else math.ceil(fill + 2 * distance)
        quantity = 0
        while (quantity + 1) * F(15, 100) * opened * 10 <= cash / 2:
            n = quantity + 1
            if abs(opened - stop) * 10 * n + leg_cost(opened, n, 10, 30) + leg_cost(stop, n, 10, 30) + 20 * n > F(risk) * cash:
                break
            quantity = n
        if not usual or not 2 * distance > 2 * usual or not abs(fill - stop) > 2 * usual or not quantity:
            k += 1
            continue
        done = None
        for s in range(entry, len(days)):
            leaving = s > entry and any(es_leaves(table, j, leg, side) for j in range(entry, s))
            for index, (m, o, h, lo, _) in enumerate(days[s]['rows']):
                fresh = s == entry and index == 0
                if not fresh and index == 0 and s > entry and breaks[s]:
                    done = (o, 'skipped_session_exit')
                elif not fresh and days[s]['settlement'] and 285 - m <= 5:
                    done = (o, 'settlement_forced_close')
                elif not fresh and index == 0 and s - entry >= longest:
                    done = (o, 'max_hold')
                elif not fresh and index == 0 and leaving:
                    done = (o, 'rule_exit')
                elif not fresh and (o <= stop if side > 0 else o >= stop):
                    done = (o, 'stop_gap')
                elif lo <= stop if side > 0 else h >= stop:
                    done = (stop, 'stop')
                if done:
                    break
            if done:
                break
        if not done:
            return trades, (side, leg, fill, stop, quantity)
        out = done[0] - side
        profit = (out - fill) * side * 10 * quantity - leg_cost(fill, quantity, 10, 30) - leg_cost(out, quantity, 10, 30)
        trades.append((leg, side, quantity, entry, minute, fill, stop, s, m, out, done[1], profit))
        cash += profit
        k = s
    return trades, None


def es_world(rng, count):
    """Trading days with settlements, low-data days and settlement days that the store lacks."""
    day, price, days, sessions, skipped, settlements = date(2025, 1, 1), 20000, [], [], [], set()
    broken = rolled = False
    size = rng.choice((8, 14, 25))
    rolls, breaks = [], []
    while len(days) < count:
        day += timedelta(days=1)
        if day.weekday() >= 5:
            continue
        settlement = day.weekday() == 2 and 15 <= day.day <= 21
        fate = rng.random()
        length = 285 if settlement else 300
        price += rng.choice((-1, 1)) * rng.randint(0, 120)
        drift = rng.choice((-1, -0.5, 0, 0, 0.5, 1)) + (20000 - price) / 20000
        rows = walk(rng, price, length, size, drift, rng.choice((0, 0, 0.05, 0.2)), rng.choice((0, 0, 0.004)))
        price = rows[-1][4]
        if settlement:
            settlements.add(day)
        if fate < 0.02:  # too few minutes: skipped
            skipped.append(day)
            broken, rolled = True, rolled or settlement
            continue
        if settlement and fate < 0.2:  # nothing stored at all
            broken = rolled = True
            continue
        rolls.append(rolled)
        breaks.append(broken)
        broken, rolled = False, settlement
        volumes = [rng.randint(1, 60) for _ in rows]
        if rng.random() < 0.3:
            volumes = [v * 2 for v in volumes]
        days.append(
            {
                'day': day,
                'settlement': settlement,
                'rows': rows,
                'open': rows[0][1],
                'close': rows[-1][4],
                'high': max(r[2] for r in rows),
                'low': min(r[3] for r in rows),
                'volume': sum(volumes),
            }
        )
        sessions.append(es.Session(day, settlement, tuple(es.Minute(r[0], *map(D, r[1:]), v) for r, v in zip(rows, volumes))))
    return days, rolls, breaks, es.SessionSet(tuple(sessions), tuple(skipped), frozenset(settlements))


def check_es(rng, rounds):
    worlds = found = 0
    reasons, legs, actions = Counter(), Counter(), Counter()
    for _ in range(rounds):
        days, rolls, breaks, sessions = es_world(rng, 130)
        for model in es.STRATEGY_IDS:
            capital, risk = rng.choice(((1000000, '0.03'), (300000, '0.05')))
            result = es.run_model(sessions, model, capital=D(capital), risk_fraction=D(risk))
            index = {row['day']: k for k, row in enumerate(days)}
            got = [
                (
                    t.leg,
                    t.side,
                    t.quantity,
                    index[t.entry_date],
                    t.entry_minute,
                    t.entry_fill,
                    t.stop,
                    index[t.exit_date],
                    t.exit_minute,
                    t.exit_fill,
                    t.reason,
                    t.net_pnl,
                )
                for t in result.trades
            ]
            want, still = es_by_trade(days, rolls, breaks, model, capital, risk)
            assert got == want, next((a, b) for a, b in zip([*got, None], [*want, None]) if a != b)
            held = result.position
            assert (held and (held.side, held.leg, held.entry_fill, held.stop, held.quantity)) == still, (held, still)
            found += len(want)
            reasons.update(row[10] for row in want)
            legs.update(row[0] for row in want)
            # Another future must leave every trade that ended before it as it was, and the plan for the next open.
            cut = rng.randint(85, 129)
            early = es.run_model(
                es.SessionSet(sessions.sessions[:cut], sessions.skipped, sessions.settlement_days), model, capital=D(capital), risk_fraction=D(risk)
            )
            assert early.trades == result.trades[: len(early.trades)]
            actions[es_next_open(days[:cut], rolls[:cut], breaks[:cut], model, capital, risk, early.action)] += 1
        worlds += 1
    return f'{worlds} worlds of 130 days, {found} trades {dict(reasons)} {dict(legs)}, plans {dict(actions)}'


def es_next_open(days, rolls, breaks, model, capital, risk, action):
    """The plan at the close of the last day, from the trades found by hand."""
    trades, still = es_by_trade(days, rolls, breaks, model, capital, risk)
    table, last = Days(days, rolls), len(days) - 1
    if still:
        side, leg, *_ = still
        entry = next(k for k in range(last, -1, -1) if days[k]['rows'][0][1] + side == still[2] and k > (trades[-1][7] if trades else -1) - 1)
        if (
            any(es_leaves(table, j, leg, side) for j in range(entry, last + 1))
            or last - entry + 1 >= {'leg1': 4, 'leg2': 2, 'leg3': 3, 'leg4': 4, 'leg5': 2}[leg]
        ):
            assert (action.kind, action.side, action.leg) == ('EXIT', side, leg), (action, still)
            return 'EXIT'
        assert (action.kind, action.side, action.leg) == ('HOLD', side, leg), (action, still)
        return 'HOLD'
    signal = es_signal(table, last, model)
    if signal is None:
        assert action.kind == 'NONE', action
        return 'NONE'
    side, leg, _ = signal
    distance, close = sum(ranges_of(table.seen(last))[-14:]) / 7, days[last]['close']
    stop = math.floor(close + side - distance) if side > 0 else math.ceil(close + side + distance)
    assert (action.kind, action.side, action.leg) == ('ENTER', side, leg), (action, signal)
    assert abs(F(action.stop_points) - distance) <= F(1, 20)
    assert action.risk_per_contract == abs(close - stop) * 10 + leg_cost(close, 1, 10, 30) + leg_cost(stop, 1, 10, 30) + 20
    return 'ENTER'


def check_signals(rng, rounds):
    """Every signal and rule exit of days without minutes: far more of the rare legs than whole trades give."""
    seen, leaving, sizes = Counter(), Counter(), 0
    for _ in range(rounds):
        day, price, days, sessions, rolls, settled = date(2025, 1, 1), 20000, [], [], [], False
        trend, swing = rng.choice((-60, -25, 0, 25, 60)), rng.choice((60, 120, 250))
        while len(days) < 125:
            day += timedelta(days=1)
            if day.weekday() >= 5:
                continue
            opened = price + rng.randint(-swing, swing) // 3
            close = opened + trend + rng.randint(-swing, swing)
            high, low = max(opened, close) + rng.randint(0, swing // 2), min(opened, close) - rng.randint(0, swing // 2)
            volume, price = rng.randint(50, 150), close
            rolls.append(settled)
            settled = day.weekday() == 2 and 15 <= day.day <= 21
            days.append({'open': opened, 'high': high, 'low': low, 'close': close, 'volume': volume})
            sessions.append(es.Session(day, settled, (es.Minute(0, D(opened), D(high), D(low), D(close), volume),)))
        table, daily = Days(days, rolls), es._Daily(tuple(sessions), frozenset())
        for k in range(78, 125):
            for model in es.STRATEGY_IDS:
                want = es_signal(table, k, model)
                assert es._signal(daily, k, model) == want, (k, model, want)
                seen[want and want[1] + ('L' if want[0] > 0 else 'S')] += 1
            for leg in ('leg1', 'leg2', 'leg3', 'leg4', 'leg5'):
                for side in (1, -1):
                    want = es_leaves(table, k, leg, side)
                    assert es._rule_exit(daily, k, leg, side) == want, (k, leg, side)
                    leaving[leg] += want
        for _n in range(20):
            capital, risk, price_now = rng.randint(1000, 3000000), rng.randint(500, 30000), rng.randint(10000, 30000)
            n = 0
            while risk * (n + 1) <= F(3, 100) * capital and F(15, 100) * price_now * 10 * (n + 1) <= F(capital) / 2:
                n += 1
            assert es.contracts_for(D(capital), D(risk), D(price_now)) == n
            sizes += 1
    return f'signals {dict(seen)}, rule exits {dict(leaving)}, {sizes} sizes'


# --- the event backtest: the order book of one contract, written as a list of targets ------------------------------------


def family_targets(rows, spec):
    """The wanted position after each bar, from the family rules alone."""
    p, state, since, targets = spec.parameters, 0, None, []
    close = [F(r.close) for r in rows]
    for i, row in enumerate(rows):
        want = state
        mean = lambda n, end: sum(close[end - n + 1 : end + 1]) / n  # noqa: E731
        if not row.volume:
            targets.append(state)
            continue
        if spec.family == 'trend' and i >= p['slow']:
            now, before = (mean(p['fast'], e) - mean(p['slow'], e) for e in (i, i - 1))
            want = 1 if now > 0 >= before else -1 if now < 0 <= before else state
        elif spec.family == 'mean_reversion' and i >= p['lookback']:
            middle = mean(p['lookback'], i - 1)
            off = (close[i] / middle - 1) * 10000
            if state:
                want = 0 if (close[i] >= middle) == (state > 0) or close[i] == middle else state
            else:
                want = 1 if off <= -F(p['entry_bps']) else -1 if off >= F(p['entry_bps']) else 0
        elif spec.family in ('channel_breakout', 'volatility_compression') and i >= p['lookback']:
            before = rows[i - p['lookback'] : i]
            top, bottom = max(F(r.high) for r in before), min(F(r.low) for r in before)
            if spec.family == 'channel_breakout' or (top - bottom) / bottom * 10000 <= F(p['max_range_bps']):
                want = 1 if close[i] > top else -1 if close[i] < bottom else state
        elif spec.family == 'momentum' and i >= p['lookback']:
            change = (close[i] / close[i - p['lookback']] - 1) * 10000
            if state:
                want = 0 if i - since >= p['max_holding_bars'] else state
            else:
                want = 1 if change >= F(p['threshold_bps']) else -1 if change <= -F(p['threshold_bps']) else 0
        if want != state:
            state, since = want, i if want else since
        targets.append(state)
    return targets


def backtest_by_hand(rows, targets, *, cash, fee, slip, stop_ticks, target_ticks, limit):
    held = 0
    entry = entry_cost = F(0)
    closed, marks, money, pending, costs = [], [], F(cash), None, F(0)

    def trade(price, signed):
        nonlocal costs, money
        fill = F(price) + (slip if signed > 0 else -slip)
        paid = fee * abs(signed) + math.floor(fill * 10 * abs(signed) * F(2, 100000) + F(1, 2))
        costs, money = costs + paid, money - paid
        return fill, paid

    def leave(price):
        nonlocal held, money
        fill, paid = trade(price, -held)
        gross = (fill - entry) * 10 * held
        money += gross
        closed.append(gross - entry_cost - paid)
        held = 0

    previous = 0
    for row, wanted in zip(rows, targets):
        if row.volume and pending is not None:
            if held and pending * held <= 0 and abs(pending) <= limit:
                leave(row.open)
            size = abs(pending)
            paid = fee * size + math.floor((F(row.open) + (slip if pending > 0 else -slip)) * 10 * size * F(2, 100000) + F(1, 2)) if pending else 0
            if pending and not held and size <= limit and money - paid - 10 * slip * size >= 20000 * size:
                held = pending
                entry, entry_cost = trade(row.open, pending)
            pending = None
        if row.volume and held:
            side = 1 if held > 0 else -1
            stop = entry - side * stop_ticks if stop_ticks else None
            goal = entry + side * target_ticks if target_ticks else None
            hit_stop = stop is not None and (row.low <= stop if held > 0 else row.high >= stop)
            hit_goal = goal is not None and (row.high >= goal if held > 0 else row.low <= goal)
            through_stop = hit_stop and (F(row.open) - stop) * held <= 0
            through_goal = hit_goal and (F(row.open) - goal) * held >= 0
            if through_stop or through_goal:
                leave(row.open)
            elif hit_stop:
                leave(stop)
            elif hit_goal:
                leave(goal)
        marks.append((row.trade_date, money + (F(row.close) - entry) * 10 * held))
        if wanted != previous:
            pending, previous = wanted, wanted
    return closed, marks, costs, held


def day_bars(rng, count):
    """Five-minute bars of day sessions, some without a trade."""
    rows, price, day = [], rng.randint(15000, 25000), date(2026, 1, 1)
    while len(rows) < count:
        day += timedelta(days=1)
        if day.weekday() >= 5:
            continue
        for _, o, h, lo, c in walk(rng, price, 12, rng.choice((15, 40)), rng.choice((-4, 0, 4))):
            start = datetime(day.year, day.month, day.day, 1, tzinfo=timezone.utc) + timedelta(minutes=5 * (len(rows) % 12))
            volume = 0 if rng.random() < 0.03 else rng.randint(1, 99)
            rows.append(Bar(start, start + timedelta(minutes=5), day.isoformat(), 'day', 'TAIFEX:TMF:202612', D(o), D(h), D(lo), D(c), volume, 'synthetic'))
            price = c
    return tuple(rows[:count])


def dataset(rows):
    return Dataset(tuple(rows), {'data_hash': content_hash(tuple(rows)), 'validation_status': 'valid', 'source_type': 'synthetic'}, {'valid': True})


def config(cash=1000000, fee='30', slip=1, limit=3):
    return BacktestConfig(
        D(cash),
        CostSpec(D(fee), D('0.00002'), slip, 'half_up_twd', '2020-01-01', 'review'),
        initial_margin_per_contract=D('20000'),
        max_position=limit,
        margin_version='review',
    )


def near(value, wanted, what, tolerance=1e-9):
    assert (value is None) == (wanted is None), (what, value, wanted)
    assert value is None or abs(float(value) - float(wanted)) <= tolerance * max(1.0, abs(float(wanted))), (what, value, wanted)


def check_backtest(rng, rounds):
    runs = lots = refused = 0
    for _ in range(rounds):
        rows = day_bars(rng, 240)
        base = rng.choice(builtin_strategies())
        extra = rng.choice(({}, {'stop_ticks': rng.randint(20, 200)}, {'target_ticks': rng.randint(20, 200)}, {'stop_ticks': 60, 'target_ticks': 60}))
        quantity, cash, limit, slip = rng.randint(1, 3), rng.choice((1000000, 1000000, 45000, 62000)), rng.choice((3, 3, 2)), rng.choice((0, 1, 3))
        spec = StrategySpec(base.strategy_id, base.family, {**base.parameters, **extra, 'quantity': quantity}, {})
        result = run_backtest(dataset(rows), spec, config(cash, slip=slip, limit=limit))
        targets = [quantity * side for side in family_targets(rows, spec)]
        closed, marks, costs, held = backtest_by_hand(
            rows, targets, cash=cash, fee=30, slip=slip, stop_ticks=extra.get('stop_ticks'), target_ticks=extra.get('target_ticks'), limit=limit
        )
        metrics = result.metrics
        assert len(result.ledger) == len(closed), spec
        for row, profit in zip(result.ledger, closed):  # a third of a cost has no last digit
            near(row['net_pnl'], profit, 'closed lot', 1e-20)
        assert [F(row['equity']) for row in result.equity] == [value for _, value in marks]
        assert (F(metrics['total_costs']), metrics['open_position'], F(metrics['net_pnl'])) == (costs, held, marks[-1][1] - cash)
        peak = worst = worst_share = F(0)
        for value in (F(cash), *(value for _, value in marks)):
            peak = max(peak, value)
            worst, worst_share = max(worst, peak - value), max(worst_share, (peak - value) / peak)
        near(metrics['max_drawdown'], worst, 'drawdown')
        near(metrics['max_drawdown_pct'], worst_share, 'drawdown share')
        last = dict(marks)  # the last mark of each day
        values = [F(cash), *last.values()]
        if min(values) <= 0:
            assert metrics['sharpe'] is None
        else:
            returns = [float(b / a - 1) for a, b in zip(values, values[1:])]
            spread = statistics.stdev(returns)
            near(metrics['sharpe'], statistics.mean(returns) / spread * math.sqrt(252) if spread else None, 'sharpe', 1e-6)
        gain, loss = sum(x for x in closed if x > 0), -sum(x for x in closed if x < 0)
        near(metrics['profit_factor'], gain / loss if loss else None, 'profit factor')
        near(metrics['win_rate'], F(sum(x > 0 for x in closed), len(closed)) if closed else None, 'win rate')
        cut = rng.randrange(30, len(rows))
        assert generate_signals(rows[:cut], spec) == tuple(s for s in generate_signals(rows, spec) if s.timestamp <= rows[cut - 1].end), 'looks ahead'
        if closed:
            told = trade_statistics.describe(result.ledger)
            near(told['expectancy'], sum(closed) / len(closed), 'expectancy', 1e-7)
            near(told['largest_win_share'], max(closed) / gain if gain else None, 'largest win', 1e-7)
            won, lost = sum(x > 0 for x in closed), sum(x < 0 for x in closed)
            near(told['payoff_ratio'], (gain / won) / (loss / lost) if won and lost else None, 'payoff', 1e-7)
            marks_of = ''.join('L' if x < 0 else '.' for x in closed)
            assert told['max_losing_streak'] == max(map(len, marks_of.split('.')))
        runs, lots = runs + 1, lots + len(closed)
        refused += sum(row['reason'] in ('max position exceeded', 'insufficient cash or initial margin') for row in result.rejects)
    return f'{runs} runs, {lots} closed lots, {refused} entries refused for margin or size'


# --- rules of an own or a generated strategy ---------------------------------------------------------------------------------


def random_number(rng, depth=0):
    kind = rng.choice(('const', 'field', 'sma', 'highest', 'lowest', 'return_bps'))
    if kind == 'const':
        return {'op': 'const', 'value': str(rng.choice((0, 5, -5, 20000, 19950)))}
    name = rng.choice(('open', 'high', 'low', 'close', 'volume'))
    node = {'op': kind, 'name' if kind == 'field' else 'field': name, 'lag': rng.randint(0, 4)}
    return node if kind == 'field' else {**node, 'period': rng.randint(1, 12)}


def random_rule(rng, depth=0):
    kind = rng.choice(('gt', 'gte', 'lt', 'lte', 'eq') * 2 + (('and', 'or', 'not') if depth < 2 else ()))
    if kind == 'not':
        return {'op': 'not', 'arg': random_rule(rng, depth + 1)}
    if kind in ('and', 'or'):
        return {'op': kind, 'args': [random_rule(rng, depth + 1) for _ in range(rng.randint(2, 3))]}
    return {'op': kind, 'left': random_number(rng), 'right': random_number(rng)}


def rule_value(node, rows, i):
    """None as soon as any part lacks history, whatever the other parts say."""
    kind = node['op']
    if kind == 'const':
        return F(node['value'])
    if kind in ('and', 'or', 'not'):
        parts = [rule_value(part, rows, i) for part in node.get('args', [node.get('arg')])]
        if None in parts:
            return None
        return not parts[0] if kind == 'not' else all(parts) if kind == 'and' else any(parts)
    if kind in ('gt', 'gte', 'lt', 'lte', 'eq'):
        left, right = rule_value(node['left'], rows, i), rule_value(node['right'], rows, i)
        if left is None or right is None:
            return None
        return {'gt': left > right, 'gte': left >= right, 'lt': left < right, 'lte': left <= right, 'eq': left == right}[kind]
    last, count = i - node['lag'], node.get('period', 1) + (kind == 'return_bps')
    if last - count + 1 < 0:
        return None
    values = [F(getattr(row, node.get('name', node.get('field')))) for row in rows[last - count + 1 : last + 1]]
    if kind == 'return_bps':
        return (values[-1] / values[0] - 1) * 10000 if values[0] else None
    return {'field': values[-1], 'sma': sum(values) / len(values), 'highest': max(values), 'lowest': min(values)}[kind]


def check_rules(rng, rounds):
    strategies = found = 0
    for _ in range(rounds):
        rows = day_bars(rng, 120)
        rules = {name: random_rule(rng) for name in ('long', 'short', *(('exit',) if rng.random() < 0.5 else ()))}
        family = rng.choice(builtin_strategies())
        got = [(s.timestamp, s.target_position) for s in generate_signals(rows, StrategySpec('own', family.family, dict(family.parameters), rules))]
        want, state = [], 0
        for i, row in enumerate(rows):
            values = {name: rule_value(rule, rows, i) for name, rule in rules.items()}
            if not row.volume or None in values.values():
                continue
            target = 0 if values.get('exit') or values['long'] and values['short'] else 1 if values['long'] else -1 if values['short'] else state
            if target != state:
                want.append((row.end, target))
                state = target
        assert got == want, rules
        strategies, found = strategies + 1, found + len(want)
    return f'{strategies} rule sets, {found} signals'


# --- the paper account: first in, first out, one contract at a time ----------------------------------------------------------


def check_paper(rng, rounds):
    accounts = trips = 0
    for _ in range(rounds):
        state = paper._initial()
        state['cash'] = '1000000'
        cash, queue, done, day = F(1000000), [], [], date(2026, 1, 5)
        daily, finished = Counter(), []
        for number in range(rng.randint(5, 60)):
            day += timedelta(days=rng.random() < 0.2)
            side, quantity, price = rng.choice((-1, 1)), rng.randint(1, 5), rng.randint(19000, 21000)
            fee, tax = rng.randint(0, 200), rng.randint(0, 50)
            intent = {'side': 'buy' if side > 0 else 'sell', 'quantity': quantity, 'contract_id': 'TAIFEX:TMF:202612'}
            order = {'intent': intent, 'trade_date': day.isoformat(), 'filled_quantity': 0, 'status': 'accepted'}
            event = {'fill_id': f'f{number}', 'quantity': quantity, 'price': str(price), 'commission': str(fee), 'tax': str(tax)}
            paper._reduce_fill(state, order, {**event, 'multiplier': '10', 'timestamp': '2026-01-05T01:00:00Z'})
            cash -= fee + tax
            daily[day.isoformat()] -= fee + tax
            for _ in range(quantity):  # single contracts: (entry fill, side, price, its share of the cost)
                share = F(fee + tax, quantity)
                if queue and queue[0][1] != side:
                    name, was, bought, paid = queue.pop(0)
                    cash += (price - bought) * was * 10
                    daily[day.isoformat()] += (price - bought) * was * 10
                    done.append((name, (price - bought) * was * 10 - paid - share))
                    if not queue or queue[0][0] != name:
                        finished.append(name)
                else:
                    queue.append((f'f{number}', side, price, share))
        near(state['cash'], cash, 'cash')
        for name, profit in daily.items():
            near(state['daily_pnl'][name], profit, 'profit of a day')
        assert state['positions'].get('TAIFEX:TMF:202612', 0) == sum(row[1] for row in queue)
        still = {row[0] for row in queue}
        want = Counter()
        for name, profit in done:
            want[name] += profit
        got = {row['entry_fill_id']: F(row['net_pnl']) for row in state['round_trips']}
        assert set(got) == set(want) - still
        for name, profit in got.items():
            near(profit, want[name], 'round trip')
        row = longest = 0
        for name in finished:
            row = row + 1 if want[name] < 0 else 0
            longest = max(longest, row)
        assert (state['consecutive_losses'], state['max_consecutive_losses_observed']) == (row, longest)
        accounts, trips = accounts + 1, trips + len(got)
    return f'{accounts} accounts, {trips} round trips'


# --- statistics ---------------------------------------------------------------------------------------------------------


def student_tail(t, df, steps=20000):
    """P(T >= t) by Simpson's rule on the density, with t = tan(angle) to reach infinity."""
    scale = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)
    low, high = math.atan(t), math.pi / 2
    width = (high - low) / steps

    def density(angle):
        if angle >= high:
            return 0.0 if df > 1 else scale * df
        x = math.tan(angle)
        return scale * (1 + x * x / df) ** (-(df + 1) / 2) * (1 + x * x)

    return width / 3 * sum(density(low + i * width) * (1 if i in (0, steps) else 4 if i % 2 else 2) for i in range(steps + 1))


def check_statistics(rng, rounds):
    samples = 0
    for _ in range(rounds):
        n, carry = rng.randint(3, 400), rng.choice((0, 0, 0.5))
        rows, previous = [], 0.0
        for _ in range(n):
            previous = carry * previous + rng.gauss(rng.choice((0, 0.0005)), 0.01)
            rows.append(round(previous, 8))
        told = significance.mean_positive_test([str(x) for x in rows], n_bootstrap=2000, seed=samples)
        mean, spread = sum(rows) / n, statistics.stdev(rows)
        t = mean / spread * math.sqrt(n)
        near(told['t'], t, 't', 1e-6)
        near(told['p_value_t'], student_tail(t, n - 1), 'p', 1e-6)
        lag = int(4 * (n / 100) ** (2 / 9))
        long_run = sum(
            (1 - abs(d) / (lag + 1)) * sum((rows[i] - mean) * (rows[i + d] - mean) for i in range(max(0, -d), min(n, n - d))) for d in range(-lag, lag + 1)
        ) / (n - 1)
        near(told['t_hac'], mean / math.sqrt(long_run / n), 'Newey-West t', 1e-6)
        near(told['p_value_t_hac'], student_tail(mean / math.sqrt(long_run / n), n - 1), 'Newey-West p', 1e-6)
        other = [round(rng.gauss(rng.choice((-0.004, 0, 0.004)), 0.02), 8) for _ in range(rng.randint(3, 100))]
        one, two = statistics.variance(rows) / n, statistics.variance(other) / len(other)
        welch, freedom = (mean - statistics.mean(other)) / math.sqrt(one + two), (one + two) ** 2 / (one**2 / (n - 1) + two**2 / (len(other) - 1))
        change = significance.welch_decline_test([str(x) for x in rows], [str(x) for x in other])
        near(change['t'], welch, 'Welch t', 1e-6)
        near(change['df'], freedom, 'Welch df', 1e-6)
        near(change['p_value'], student_tail(welch, freedom), 'Welch p', 1e-6)
        share = student_tail(welch, freedom)
        assert change['classification'] == ('significant_decline' if share < 0.05 else 'significant_increase' if share > 0.95 else 'no_significant_difference')
        own, size, reached, drawn = random.Random(samples + 99), math.ceil(round(n ** (1 / 3), 9)), [0, 0], []
        for _draw in range(2000):
            drawn.append(sum(own.choice(rows) for _ in range(n)) / n)
            reached[0] += drawn[-1] - mean >= mean
            draw = []
            while len(draw) < n:
                at = own.randrange(n)
                draw += [rows[(at + i) % n] for i in range(size)]
            reached[1] += sum(draw[:n]) / n - mean >= mean
        drawn.sort()
        for name, place in (('ci_lower', 50), ('ci_upper', 1949)):  # two sets of 2,000 draws differ by some 0.1 standard errors
            assert abs(float(told[name]) - drawn[place]) <= 0.45 * spread / math.sqrt(n), (name, told[name], drawn[place])
        for name, count in zip(('p_value_bootstrap', 'p_value_block_bootstrap'), reached):
            share = count / 2000
            assert abs(float(told[name]) - share) <= 5 * math.sqrt(max(share * (1 - share), 0.002) * 2 / 2000), (name, told[name], share)
        trials = rng.choice((1, 5, 108))
        deflated = validation_metrics.deflated_sharpe_ratio([str(x) for x in rows], trial_count=trials)
        sharpe, normal = mean / spread, statistics.NormalDist()
        moment = lambda power: sum((x - mean) ** power for x in rows) / n  # noqa: E731
        skew, tails = moment(3) / moment(2) ** 1.5, moment(4) / moment(2) ** 2
        expected = 0.0
        if trials > 1:
            euler = 0.5772156649015329
            expected = ((1 - euler) * normal.inv_cdf(1 - 1 / trials) + euler * normal.inv_cdf(1 - 1 / (trials * math.e))) / math.sqrt(n - 1)
        near(
            deflated.dsr,
            normal.cdf((sharpe - expected) * math.sqrt(n - 1) / math.sqrt(1 - skew * sharpe + (tails - 1) / 4 * sharpe**2)),
            'deflated Sharpe',
            1e-6,
        )
        dated = [(date(2026, 1, 1) + timedelta(days=i), str(x)) for i, x in enumerate(rows)]
        level = [1.0]
        for x in rows:
            level.append(level[-1] * (1 + x))
        drawdown = max(1 - level[j] / max(level[: j + 1]) for j in range(len(level)))
        near(validation_metrics.max_drawdown_recovery(dated).max_drawdown_pct, drawdown, 'compounded drawdown', 1e-7)
        samples += 1
    return f'{samples} samples'


# --- what each fold may see ------------------------------------------------------------------------------------------------


def check_folds(rng, rounds):
    plans = 0
    rows = day_bars(rng, 400)
    source = dataset(rows)
    for _ in range(rounds):
        width, gap = rng.randint(10, 40), rng.randint(0, 6)
        plan = walk_forward.build_walk_forward_plan(
            backtest_config=config(), train_bars=60, validation_bars=width, oos_bars=width, fold_count=3, final_holdout=(380, 400),
            mode=rng.choice(('rolling', 'expanding')), gap_bars=gap,
        )  # fmt: skip
        calls, profits = [], {}

        def evaluate(fold, role, split, spec):
            calls.append((fold, role, split, spec))
            profit, trades, fall = profits.setdefault(
                (fold, role, content_hash(spec)), (rng.randint(-50, 50), rng.choice((0, 1, 9)), rng.choice(('0.01', '0.10', '0.11')))
            )
            metrics = {'net_pnl': D(profit), 'trade_count': trades, 'max_drawdown_pct': D(fall)}
            return {'status': 'evaluated', 'result': {'metrics': metrics, 'result_hash': 'x'}}

        state = {'folds': []}
        walk_forward._score_walk_forward_folds(source, plan, state, evaluate, lambda: None)
        for index, fold in enumerate(plan.folds):
            mine = [call for call in calls if call[0] == index]
            chosen = [call for call in mine if call[1] == 'oos']
            validated = [profits[index, 'validation', content_hash(spec)] for spec in plan.candidate_pool]
            validated = [profit if profit >= 0 and trades and fall != '0.11' else -1 for profit, trades, fall in validated]
            assert len(chosen) == (max(validated) >= 0), 'one winner, and none that misses a limit'
            if chosen:
                assert mine[-1] is chosen[0], 'the test period is read after the choice'
                assert content_hash(chosen[0][3]) == content_hash(plan.candidate_pool[validated.index(max(validated))])
                before = max(call[2].bars[-1].end for call in mine[:-1])
                assert chosen[0][2].bars[0].timestamp >= before and chosen[0][2].bars == rows[fold.oos[0] : fold.oos[1]]
            assert all(call[2].bars[-1].end <= rows[380].timestamp for call in mine), 'the final period is never read'
        plans += 1
    return f'{plans} plans of 3 folds'


# --- behaviour that the report describes; each is shown, not judged -----------------------------------------------------------


def show_open_position_costs():
    """A position that is open at the end of a period is marked at the close and pays nothing for leaving."""
    rows = day_bars(random.Random(3), 60)
    spec = next(s for s in builtin_strategies() if s.family == 'trend')
    result = run_backtest(dataset(rows), spec, config())
    metrics = result.metrics
    return f"position {metrics['open_position']}, unrealized {metrics['unrealized_pnl']} counted in net_pnl {metrics['net_pnl']}, exit cost charged: none"


def show_skipped_folds():
    """Folds without a winner stay out of the mean although the procedure would have earned nothing in them."""
    good = {
        'result': {'metrics': {'daily_returns': [{'trade_date': f'2026-01-{d:02d}', 'return': '0.01' if d % 3 else '-0.005'} for d in range(1, 21)]}},
        'status': 'evaluated',
    }
    state = {
        'final_holdout_status': 'excluded_not_evaluated',
        'folds': [{'index': 0, 'status': 'evaluated', 'oos': good}, {'index': 1, 'status': 'no_eligible_candidate', 'oos': None}],
    }
    merged = significance.merge_oos_daily_returns(state)
    alone = significance.mean_positive_test(merged['returns'])
    whole = significance.mean_positive_test([*merged['returns'], *(['0'] * 20)])
    return f"{merged['skipped_folds']} fold left out: mean {alone['mean']} t {alone['t']}; with 20 flat days mean {whole['mean']} t {whole['t']}"


def show_roll():
    """After a roll only signals of the new contract count, and it has none before its own history is long enough."""
    closes = [20000] * 25 + [19850] * 3 + [20050] * 8
    old, new = [], []
    for i, close in enumerate(closes):
        start = datetime(2026, 1, 5, 1, tzinfo=timezone.utc) + timedelta(minutes=5 * i)
        for name, target in (('TAIFEX:TMF:202601', old), ('TAIFEX:TMF:202602', new)):
            c = D(close)
            if name.endswith('01') or i >= 27:
                target.append(Bar(start, start + timedelta(minutes=5), '2026-01-05', 'day', name, c, c + 5, c - 5, c, 10, 'synthetic'))
    rows = tuple(sorted(old + new, key=lambda bar: (bar.timestamp, bar.contract_id)))
    base, spec, said = config(), next(s for s in builtin_strategies() if s.family == 'mean_reversion'), []
    for at in (27, 26):
        when = rows[-1].timestamp - timedelta(minutes=5 * (len(closes) - 1 - at))
        with_new = tuple(b for b in rows if b.contract_id.endswith('01') or at == 27)
        if at == 26:  # the signal of bar 25 is still waiting when the roll comes
            with_new = tuple(sorted((*with_new, *(replace(b, contract_id='TAIFEX:TMF:202602') for b in old[26:])), key=lambda b: (b.timestamp, b.contract_id)))
        roll = {'known_at': when, 'effective_at': when, 'from_contract': 'TAIFEX:TMF:202601', 'to_contract': 'TAIFEX:TMF:202602'}
        settings = replace(base, roll_events=(roll,))
        result = run_backtest(dataset(with_new), spec, settings)
        fills = [(f.contract_id[-2:], f.side, f.reason) for f in result.fills]
        said.append(
            f"signals {[(s.contract_id[-2:], s.target_position) for s in result.signals]} fills {fills} rejects {len(result.rejects)} open {result.metrics['open_position']}"
        )
    return ' | '.join(said)


CHECKS = {
    'ds18': (check_ds18, 1200),
    'sessions': (check_sessions, 60),
    'es': (check_es, 40),
    'signals': (check_signals, 30),
    'backtest': (check_backtest, 500),
    'rules': (check_rules, 200),
    'paper': (check_paper, 3000),
    'statistics': (check_statistics, 100),
    'folds': (check_folds, 300),
}


def main():
    scale = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
    failed = False
    for name in sys.argv[2:] or CHECKS:
        check, rounds = CHECKS[name]
        try:
            print(f'{name}: SAME, {check(random.Random(20261223), max(1, int(rounds * scale)))}', flush=True)
        except AssertionError as error:
            failed = True
            print(f'{name}: DIFFERENT, {str(error)[:900]}', flush=True)
    if not sys.argv[2:]:
        for show in (show_open_position_costs, show_skipped_folds, show_roll):
            print(f'{show.__name__}: {show()}', flush=True)
    return failed


if __name__ == '__main__':
    sys.exit(main())
