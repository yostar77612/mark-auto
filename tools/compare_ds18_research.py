"""Manual local parity tool: compare research D-SCALP DS18 vs App domain run_ds18.

Not run in CI. Opens the given research SQLite snapshot strictly read-only via ``sqlite3``
(``?mode=ro&immutable=1`` + ``PRAGMA query_only=ON``; never uses ``KlineStore``).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path, PurePath
import sqlite3
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quantlab.trading.domain.intraday_models import (  # noqa: E402
    DEFAULT_CAPITAL,
    MTX_FEE_PER_SIDE,
    MTX_POINT_VALUE,
    IntradaySession,
    build_intraday_sessions,
    run_ds18,
)
from quantlab.trading.domain.research_strategies import (  # noqa: E402
    FEE_PER_SIDE,
    MIN_COVERAGE,
    NORMAL_MINUTES,
    POINT_VALUE,
    SESSION_OPEN,
    SETTLEMENT_MINUTES,
    TAIPEI,
)

UTC = timezone.utc
DEFAULT_RESEARCH_SCRIPTS = Path(r'C:\Users\Mark\Documents\MarkAuto-research\scripts')


def _ro_sqlite_uri(path: PurePath) -> str:
    """Build a cross-platform RFC 8089 SQLite read-only URI (POSIX and Windows)."""
    return f'{path.as_uri()}?mode=ro&immutable=1'


def _ro_connect(snapshot_path: Path) -> sqlite3.Connection:
    resolved = snapshot_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f'SQLite snapshot not found: {resolved}')
    conn = sqlite3.connect(_ro_sqlite_uri(resolved), uri=True)
    conn.execute('PRAGMA query_only=ON')
    return conn


def _parse_utc_iso(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _read_snapshot_rows(
    snapshot_path: Path,
    instrument_id: str,
    start_date: date,
    end_date: date,
    settlement_from: str | None = None,
) -> tuple[list[tuple], list[date]]:
    # Query strictly bounded by [start_date, end_date] in UTC so rows outside range are never read.
    utc_start = f'{start_date.isoformat()}T00:00:00'
    utc_end = f'{end_date.isoformat()}T06:00:00'
    conn = _ro_connect(snapshot_path)
    try:
        cal_dates: list[date] = []
        if settlement_from is not None:
            cal_rows = conn.execute(
                "SELECT DISTINCT start_utc FROM bars_1m WHERE instrument_id=? AND session='DAY' AND start_utc >= ? AND start_utc < ?",
                (settlement_from, utc_start, utc_end),
            ).fetchall()
            cal_dates = sorted(
                {_parse_utc_iso(s).astimezone(TAIPEI).date() for (s,) in cal_rows if start_date <= _parse_utc_iso(s).astimezone(TAIPEI).date() <= end_date}
            )
        rows = conn.execute(
            "SELECT start_utc, open, high, low, close, volume FROM bars_1m "
            "WHERE instrument_id=? AND session='DAY' AND start_utc >= ? AND start_utc < ? ORDER BY start_utc",
            (instrument_id, utc_start, utc_end),
        ).fetchall()
    finally:
        conn.close()
    return rows, cal_dates


def _rows_to_bar_inputs(rows: list[tuple]) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            start=_parse_utc_iso(start_s),
            open=Decimal(str(o_s)),
            high=Decimal(str(h_s)),
            low=Decimal(str(l_s)),
            close=Decimal(str(c_s)),
            session='DAY',
        )
        for start_s, o_s, h_s, l_s, c_s, _vol in rows
    ]


def load_app_sessions(
    snapshot_path: Path,
    instrument_id: str,
    start_date: date,
    end_date: date,
    settlement_days: frozenset[date],
) -> tuple[IntradaySession, ...]:
    """Read ``bars_1m`` read-only and convert via the shared ``build_intraday_sessions`` helper."""
    rows, _cal = _read_snapshot_rows(snapshot_path, instrument_id, start_date, end_date)
    return build_intraday_sessions(_rows_to_bar_inputs(rows), settlement_days, start_date=start_date, end_date=end_date)


def _load_dual_sessions(
    snapshot_path: Path,
    instrument_id: str,
    start_date: date,
    end_date: date,
    settlement_from: str,
    research_sessions_mod,
):
    import numpy as np

    rows, cal_dates = _read_snapshot_rows(snapshot_path, instrument_id, start_date, end_date, settlement_from=settlement_from)
    grouped: dict[date, list[tuple[int, int, str, str, str, str, float]]] = defaultdict(list)
    for start_s, o_s, h_s, l_s, c_s, vol in rows:
        dt_utc = _parse_utc_iso(start_s)
        local = dt_utc.astimezone(TAIPEI)
        day = local.date()
        if day < start_date or day > end_date or day.weekday() >= 5:
            continue
        tod = local.time()
        if tod < SESSION_OPEN or tod >= time(13, 45):
            continue
        min_idx = (tod.hour * 60 + tod.minute) - (SESSION_OPEN.hour * 60 + SESSION_OPEN.minute)
        grouped[day].append((int(dt_utc.timestamp()), min_idx, str(o_s), str(h_s), str(l_s), str(c_s), float(vol or 0.0)))

    all_dates = sorted(grouped)
    settlement_dates = frozenset(research_sessions_mod.compute_tmf_settlement_days(cal_dates or all_dates))

    research_sessions = []
    market_label = 'TMFR1' if instrument_id == 'TAIFEX:TMFR1' else 'TMF'

    for day in all_dates:
        is_settle = day in settlement_dates
        expected = SETTLEMENT_MINUTES if is_settle else NORMAL_MINUTES
        day_rows = [r for r in grouped[day] if r[1] < expected]
        day_rows.sort(key=lambda r: r[0])
        deduped = []
        last_ts = -1
        for row in day_rows:
            if row[0] == last_ts:
                continue
            last_ts = row[0]
            deduped.append(row)
        if not deduped or Decimal(len(deduped)) < MIN_COVERAGE * expected:
            continue

        ts_arr = np.array([r[0] for r in deduped], dtype=np.int64)
        min_arr = np.array([r[1] for r in deduped], dtype=np.int32)
        o_arr = np.array([float(r[2]) for r in deduped], dtype=np.float64)
        h_arr = np.array([float(r[3]) for r in deduped], dtype=np.float64)
        l_arr = np.array([float(r[4]) for r in deduped], dtype=np.float64)
        c_arr = np.array([float(r[5]) for r in deduped], dtype=np.float64)
        v_arr = np.array([r[6] for r in deduped], dtype=np.float64)
        mins_to_close = (expected - min_arr).astype(np.int32)
        bar_range = h_arr - l_arr
        rolling_med = research_sessions_mod.compute_causal_rolling_median_range(h_arr, l_arr, window=60, min_periods=10)
        for arr in (ts_arr, min_arr, mins_to_close, o_arr, h_arr, l_arr, c_arr, v_arr, bar_range, rolling_med):
            arr.flags.writeable = False

        research_sessions.append(
            research_sessions_mod.SessionBars(
                market=market_label,
                session_date=day,
                expected_minutes=expected,
                session_length_min=expected,
                is_settlement_day=is_settle,
                is_early_close=False,
                ts_utc=ts_arr,
                minute_idx=min_arr,
                mins_to_close=mins_to_close,
                open=o_arr,
                high=h_arr,
                low=l_arr,
                close=c_arr,
                volume=v_arr,
                bar_range=bar_range,
                rolling_med_range=rolling_med,
            )
        )
    app_sessions: tuple[IntradaySession, ...] = build_intraday_sessions(_rows_to_bar_inputs(rows), settlement_dates, start_date=start_date, end_date=end_date)
    return tuple(research_sessions), app_sessions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Trade-by-trade parity check: research DS18 vs App run_ds18.')
    parser.add_argument('--snapshot', required=True, type=Path, help='Path to research SQLite snapshot (read-only).')
    parser.add_argument('--start', required=True, help='Start date YYYY-MM-DD (inclusive).')
    parser.add_argument('--end', required=True, help='End date YYYY-MM-DD (inclusive).')
    parser.add_argument('--instrument', default='TAIFEX:TMFR1', help='Instrument ID (default: TAIFEX:TMFR1).')
    parser.add_argument('--settlement-from', default='TAIFEX:TXFR1', help='Instrument for deriving settlement calendar.')
    parser.add_argument('--capital', default=str(DEFAULT_CAPITAL), help='Initial capital in TWD (default: 1000000).')
    parser.add_argument('--contract', choices=('tmf', 'mtx'), default='tmf', help='Cost/multiplier spec: tmf (10 TWD, 30 fee) or mtx (50 TWD, 40 fee).')
    parser.add_argument('--fixed-qty', type=int, default=None, help='Optional fixed contract quantity (e.g. 1 for M10 forward record).')
    parser.add_argument('--research-scripts', type=Path, default=DEFAULT_RESEARCH_SCRIPTS, help='Path to MarkAuto-research/scripts.')
    args = parser.parse_args(argv)

    scripts_dir = args.research_scripts.resolve()
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    from scalp import engine as research_engine  # type: ignore[import-not-found]
    from scalp import markets as research_markets  # type: ignore[import-not-found]
    from scalp import sessions as research_sessions_mod  # type: ignore[import-not-found]
    from scalp.families_b4 import DS18DualPhaseMorningAfternoon  # type: ignore[import-not-found]
    from scalp.families_b9b import DS18_FROZEN  # type: ignore[import-not-found]

    start_date = date.fromisoformat(args.start)
    end_date = date.fromisoformat(args.end)
    capital = Decimal(args.capital)

    r_sessions, a_sessions = _load_dual_sessions(args.snapshot, args.instrument, start_date, end_date, args.settlement_from, research_sessions_mod)
    base_spec = research_markets.TMFR1_SPEC if args.instrument == 'TAIFEX:TMFR1' else research_markets.TMF_SPEC
    if args.contract == 'mtx':
        spec = replace(base_spec, multiplier=float(MTX_POINT_VALUE), fee_per_contract=float(MTX_FEE_PER_SIDE))
        point_value, fee_per_side = MTX_POINT_VALUE, MTX_FEE_PER_SIDE
    else:
        spec = base_spec
        point_value, fee_per_side = POINT_VALUE, FEE_PER_SIDE
    r_res = research_engine.run_backtest(
        r_sessions,
        DS18DualPhaseMorningAfternoon(DS18_FROZEN),
        spec,
        initial_equity=float(capital),
        fixed_qty=float(args.fixed_qty) if args.fixed_qty is not None else None,
    )
    a_res = run_ds18(
        a_sessions,
        capital=capital,
        fixed_quantity=args.fixed_qty,
        point_value=point_value,
        fee_per_side=fee_per_side,
    )

    print(f'Instrument: {args.instrument} | Range: {start_date} .. {end_date} | Sessions: {len(a_sessions)}')
    print(f'Research trades: {len(r_res.trades)} | Final equity: {r_res.final_equity:,.2f}')
    print(f'App      trades: {len(a_res.trades)} | Final equity: {a_res.final_capital:,.2f}')

    mismatches = 0
    if len(r_res.trades) != len(a_res.trades):
        print(f'COUNT MISMATCH: research={len(r_res.trades)} vs app={len(a_res.trades)}')
        mismatches += 1

    for idx, (rt, at) in enumerate(zip(r_res.trades, a_res.trades)):
        diffs = []
        if rt.session_date != at.entry_date or rt.session_date != at.exit_date:
            diffs.append(f'date r={rt.session_date} a={at.entry_date}/{at.exit_date}')
        if rt.entry_minute != at.entry_minute:
            diffs.append(f'entry_min r={rt.entry_minute} a={at.entry_minute}')
        if rt.exit_minute != at.exit_minute:
            diffs.append(f'exit_min r={rt.exit_minute} a={at.exit_minute}')
        if rt.side != at.side:
            diffs.append(f'side r={rt.side} a={at.side}')
        if int(round(rt.qty)) != at.quantity:
            diffs.append(f'qty r={rt.qty} a={at.quantity}')
        if Decimal(str(rt.entry_fill)) != at.entry_fill:
            diffs.append(f'entry_fill r={rt.entry_fill} a={at.entry_fill}')
        if Decimal(str(rt.stop_price)) != at.stop:
            diffs.append(f'stop r={rt.stop_price} a={at.stop}')
        if Decimal(str(rt.exit_fill)) != at.exit_fill:
            diffs.append(f'exit_fill r={rt.exit_fill} a={at.exit_fill}')
        if rt.exit_reason != at.reason:
            diffs.append(f'reason r={rt.exit_reason} a={at.reason}')
        if rt.tag != at.leg:
            diffs.append(f'leg r={rt.tag} a={at.leg}')
        if abs(Decimal(str(round(rt.net_pnl, 6))) - at.net_pnl) > Decimal('0.01'):
            diffs.append(f'net_pnl r={rt.net_pnl} a={at.net_pnl}')
        if diffs:
            mismatches += 1
            print(f'Trade #{idx} ({rt.session_date}): ' + '; '.join(diffs))

    if abs(Decimal(str(round(r_res.final_equity, 6))) - a_res.final_capital) > Decimal('0.01'):
        mismatches += 1
        print(f'FINAL EQUITY MISMATCH: research={r_res.final_equity} vs app={a_res.final_capital}')

    print(f'Total mismatches: {mismatches}')
    return 0 if mismatches == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
