"""Repair the trade date of futures night-session minutes stored before the next_trade_day fix (PR #292).

Until PR #292, `futures_hours.next_trade_day` answered any evening before the app's verified calendar (which starts on
2026-01-02) with that calendar's first day. Every night-session minute older than 2026 in the K-line store therefore carries
trade_date 2026-01-02, and the daily and weekly futures charts lump years of night trading into that one day. Downloading
again does not help, because ranges that are already covered are skipped. This tool rewrites those rows in place.

Rule: a night minute from 15:00 Taipei on calendar day D up to 05:00 on D+1 belongs to the first trading date after D. The
trading dates are every date on which any TAIFEX instrument in the store has day-session minutes (the index futures trade on
every trading date), plus the app's verified calendar, so every evening in scope has a later trading date. Only evenings before the verified
calendar starts are touched, because those are the only evenings the bug could reach. A minute whose next stored trading date
is more than 14 days after its evening is left alone and reported. Day-session rows, prices, volumes and coverage are never
touched.

Dry run by default. With --commit the tool writes one transaction per instrument; closing its connection removes the WAL,
so the next MarkAuto start needs no extra integrity check. It refuses while MarkAuto.exe runs, and it refuses to write while
any K-line store holds an open token (another tool has the file open, or MarkAuto did not close cleanly), checked again under
the write lock before every instrument.

    .venv\\Scripts\\python.exe tools\\repair_futures_night_trade_dates.py            # dry run: counts and samples only
    .venv\\Scripts\\python.exe tools\\repair_futures_night_trade_dates.py --commit   # with MarkAuto closed
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from quantlab.trading.runtime.sinopac_calendar import built_in_calendar  # noqa: E402
from tools.bulk_kline_backfill import DEFAULT_CONTEXT, markauto_running  # noqa: E402

TAIPEI = ZoneInfo('Asia/Taipei')
NIGHT_OPEN = time(15)
# The longest real gap between an evening and the trading date it belongs to is the Lunar New Year closure.
MAX_GAP = timedelta(days=14)
# KlineStore keeps one meta row under this prefix for as long as a store holds the file open (kline_store._OPEN_TOKEN).
OPEN_TOKEN = 'open:'
_FUTURES_IDS = '''
    WITH RECURSIVE ids(id) AS (
        SELECT MIN(instrument_id) FROM bars_1m WHERE instrument_id >= 'TAIFEX:' AND instrument_id < 'TAIFEX;'
        UNION ALL
        SELECT (SELECT MIN(instrument_id) FROM bars_1m WHERE instrument_id > ids.id AND instrument_id < 'TAIFEX;')
        FROM ids WHERE ids.id IS NOT NULL)
    SELECT id FROM ids WHERE id IS NOT NULL
'''


@dataclass
class InstrumentPlan:
    instrument_id: str
    night_rows: int = 0
    in_scope: int = 0
    unresolved: int = 0
    changes: list[tuple[str, str, str]] = field(default_factory=list)  # (start_utc, old trade_date, new trade_date)


def evening_of(start_utc: str) -> date:
    """The calendar day whose evening session the minute belongs to (15:00 that day up to 05:00 the next)."""
    local = datetime.fromisoformat(start_utc).astimezone(TAIPEI)
    return local.date() if local.time() >= NIGHT_OPEN else local.date() - timedelta(days=1)


def trade_date_for(evening: date, calendar: list[date]) -> date | None:
    """The first known trading date after the evening; None when it lies implausibly far away (or none is known)."""
    index = bisect_right(calendar, evening)
    if index == len(calendar):
        return None
    found = calendar[index]
    return found if found - evening <= MAX_GAP else None


def futures_ids(db: sqlite3.Connection) -> list[str]:
    return [row[0] for row in db.execute(_FUTURES_IDS)]


def trading_calendar(db: sqlite3.Connection, instrument_ids: list[str], verified: tuple[date, ...] = ()) -> list[date]:
    """Stored TAIFEX day-session dates plus the verified calendar, so a store whose history ends early still finds 2026-01-02."""
    days: set[date] = set(verified)
    for instrument_id in instrument_ids:
        days.update(
            date.fromisoformat(row[0])
            for row in db.execute("SELECT DISTINCT trade_date FROM bars_1m WHERE instrument_id=? AND session='DAY'", (instrument_id,))
        )
    return sorted(days)


def plan_instrument(db: sqlite3.Connection, instrument_id: str, calendar: list[date], boundary: date) -> InstrumentPlan:
    plan = InstrumentPlan(instrument_id)
    for start_utc, stored in db.execute(
        "SELECT start_utc, trade_date FROM bars_1m WHERE instrument_id=? AND session='NIGHT' ORDER BY start_utc", (instrument_id,)
    ):
        plan.night_rows += 1
        evening = evening_of(start_utc)
        if evening >= boundary:
            continue  # labelled with the verified calendar, which the bug never reached
        plan.in_scope += 1
        correct = trade_date_for(evening, calendar)
        if correct is None:
            plan.unresolved += 1
        elif correct.isoformat() != stored:
            plan.changes.append((start_utc, stored, correct.isoformat()))
    return plan


def build_plan(db: sqlite3.Connection, verified: tuple[date, ...]) -> tuple[list[date], list[InstrumentPlan]]:
    ids = futures_ids(db)
    calendar = trading_calendar(db, ids, verified)
    return calendar, [plan_instrument(db, instrument_id, calendar, verified[0]) for instrument_id in ids]


class RepairRefused(Exception):
    """The store changed under the tool (an open token appeared, or a row no longer holds the planned value)."""


def apply_plan(db: sqlite3.Connection, plan: InstrumentPlan) -> None:
    """Rewrite one instrument's rows in a single transaction; the stored value is re-checked so nothing else is overwritten.

    The open-token check repeats under the write lock: a store that opened while the plan was being built must not be
    written behind its back. The WAL is left to SQLite (automatic checkpoints, removed when the last connection closes).
    """
    db.execute('BEGIN IMMEDIATE')
    try:
        if open_tokens(db):
            raise RepairRefused('K 線庫在試算期間被開啟（出現開啟中的標記），已停止寫入。')
        changed = db.executemany(
            "UPDATE bars_1m SET trade_date=? WHERE instrument_id=? AND start_utc=? AND session='NIGHT' AND trade_date=?",
            ((new, plan.instrument_id, start_utc, old) for start_utc, old, new in plan.changes),
        ).rowcount
        if changed != len(plan.changes):
            raise RepairRefused(f'{plan.instrument_id}：預計改 {len(plan.changes):,} 根，實際只對得上 {changed:,} 根（資料在試算後被改動），這一檔已還原。')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def describe(calendar: list[date], plans: list[InstrumentPlan], boundary: date) -> list[str]:
    gaps = [(later - earlier, earlier, later) for earlier, later in zip(calendar, calendar[1:]) if earlier < boundary]
    widest = max(gaps, default=None)
    lines = [
        f'期貨商品 {len(plans)} 檔；交易日（K 線庫的日盤日期加上 App 內建的 2026 日曆）{len(calendar)} 天'
        + (f'（{calendar[0]} ～ {calendar[-1]}）' if calendar else '')
        + f'；只重算 {boundary} 以前的夜盤。',
    ]
    if widest is not None:
        lines.append(f'{boundary} 以前相鄰交易日的最大間隔：{widest[0].days} 天（{widest[1]} → {widest[2]}）。')
    for plan in plans:
        if not plan.night_rows:
            continue
        lines.append(
            f'  {plan.instrument_id}: 夜盤 {plan.night_rows:,} 根，在範圍內 {plan.in_scope:,} 根，要改 {len(plan.changes):,} 根，'
            f'無法判定（14 天內找不到交易日）{plan.unresolved:,} 根'
        )
        for start_utc, old, new in plan.changes[:3]:
            local = datetime.fromisoformat(start_utc).astimezone(TAIPEI)
            lines.append(f'      {local:%Y-%m-%d %H:%M} 台北：{old} → {new}')
    total = sum(len(plan.changes) for plan in plans)
    lines.append(f'合計要改 {total:,} 根夜盤 K 的交易日；無法判定 {sum(plan.unresolved for plan in plans):,} 根（不會改）。')
    return lines


def open_tokens(db: sqlite3.Connection) -> int:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
        return 0
    return db.execute('SELECT COUNT(*) FROM meta WHERE key GLOB ?', (OPEN_TOKEN + '*',)).fetchone()[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--context', type=Path, default=DEFAULT_CONTEXT, help='MarkAuto context-engine folder')
    parser.add_argument('--commit', action='store_true', help='write the corrections (default: dry run)')
    args = parser.parse_args(argv)
    if markauto_running():
        print('MarkAuto 正在執行：請先關閉 MarkAuto 再執行（App 開著時不能動 K 線庫）。')
        return 2
    store = args.context / 'market' / 'klines.sqlite3'
    if not store.is_file():
        print(f'找不到 K 線庫：{store}')
        return 2
    verified = built_in_calendar().days
    boundary = verified[0]
    db = sqlite3.connect(store, timeout=2, isolation_level=None)
    try:
        tokens = open_tokens(db)
        if tokens and args.commit:
            print(
                f'K 線庫還有 {tokens} 個開啟中的標記：可能有其他工具正在使用它，或 MarkAuto 上次沒有正常關閉。'
                '請確認沒有下載工具在跑，或把 MarkAuto 開一次再正常關閉，然後重試。'
            )
            return 2
        calendar, plans = build_plan(db, verified)
        for line in describe(calendar, plans, boundary):
            print(line)
        pending = [plan for plan in plans if plan.changes]
        if not args.commit:
            print('這是試算（dry run），K 線庫沒有任何改動。確認無誤後加上 --commit 執行。' if pending else '沒有需要修正的夜盤 K。')
            return 0
        for plan in pending:
            try:
                apply_plan(db, plan)
            except RepairRefused as refused:
                print(f'{refused} 先前已修正的商品保留；確認沒有其他程式使用 K 線庫後重跑即可接續。')
                return 2
            print(f'  已修正 {plan.instrument_id} 的 {len(plan.changes):,} 根。')
        _, after = build_plan(db, verified)
        left = sum(len(plan.changes) for plan in after)
        print('完成：重新檢查後沒有剩下要改的夜盤 K。' if not left else f'重新檢查後仍有 {left:,} 根不一致，請回報。')
        return 0 if not left else 1
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
