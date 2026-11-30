"""Shared irreversible authority for E1 plans, source capture and completion.

E1 rows and the legacy reservations/coverage rows commit in one SQLite transaction.
The database lives in bootstrap controls, never in restorable research output.
"""

from contextlib import closing, contextmanager
import sqlite3
import time

from quantlab.core import canonical_json, content_hash
from quantlab.trading.runtime.e1_protocol import calendar_for, decode, is_hash, refuse, reservation_values, text_time, timestamp
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.windows_paths import native_path, sqlite_uri

SCHEMA = {
    'reservations': 'CREATE TABLE IF NOT EXISTS reservations (reservation_id TEXT PRIMARY KEY, holdout_hash TEXT NOT NULL, campaign_id TEXT NOT NULL, selection_hash TEXT NOT NULL, source_directory TEXT NOT NULL)',
    'coverage': 'CREATE TABLE IF NOT EXISTS coverage (reservation_id TEXT NOT NULL, contract_id TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, PRIMARY KEY(reservation_id,contract_id))',
    'e1_plans': 'CREATE TABLE IF NOT EXISTS e1_plans (reference TEXT PRIMARY KEY, workspace TEXT NOT NULL, plan TEXT NOT NULL, status TEXT NOT NULL, dataset_binding TEXT, receipt TEXT, reserved_at TEXT)',
    'e1_captures': 'CREATE TABLE IF NOT EXISTS e1_captures (reference TEXT NOT NULL, slot INTEGER NOT NULL, payload TEXT NOT NULL, captured_at TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(reference,slot))',
}
COLUMNS = {
    'reservations': ('reservation_id', 'holdout_hash', 'campaign_id', 'selection_hash', 'source_directory'),
    'coverage': ('reservation_id', 'contract_id', 'start', 'end'),
    'e1_plans': ('reference', 'workspace', 'plan', 'status', 'dataset_binding', 'receipt', 'reserved_at'),
    'e1_captures': ('reference', 'slot', 'payload', 'captured_at', 'digest'),
}


def safe_paths(workspace, registry):
    workspace, registry = native_path(workspace).absolute(), native_path(registry).absolute()
    for target in (workspace, registry):
        for part in (target, *target.parents):
            if part.is_symlink():
                refuse()
    workspace, registry = workspace.resolve(), registry.resolve()
    if not workspace.is_dir() or registry.is_relative_to(workspace):
        refuse()
    return workspace, registry


def validate_schema(db):
    for name, expected in COLUMNS.items():
        row = db.execute('SELECT type, sql FROM sqlite_master WHERE name=?', (name,)).fetchall()
        if len(row) != 1 or row[0][0] != 'table' or 'VIRTUAL' in row[0][1].upper():
            refuse()
        if tuple(item[1] for item in db.execute('PRAGMA table_xinfo(' + name + ')')) != expected:
            refuse()
        if db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND tbl_name=?', ('trigger', name)).fetchone():
            refuse()


@contextmanager
def connection(registry, *, write=False, create=False, busy_ms=0, commit_busy_ms=0):
    """Fail fast on a held lock unless the caller names a bounded wait.

    ``busy_ms`` applies to the whole transaction. ``commit_busy_ms`` applies only to
    the final COMMIT, which needs every reader gone. A competitor that is merely
    probing the lock briefly holds one, and must not fail a transaction that already
    owns the write lock.
    """
    if not create and not registry.is_file():
        refuse()
    if create:
        registry.parent.mkdir(parents=True, exist_ok=True)
    for wait in (busy_ms, commit_busy_ms):
        if type(wait) is not int or not 0 <= wait <= 2000:
            refuse()
    mode = 'rwc' if create else 'rw' if write else 'ro'
    with closing(sqlite3.connect(sqlite_uri(registry) + '?mode=' + mode, uri=True, timeout=0)) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2_000_000)
        deadline = time.monotonic() + 5
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA busy_timeout=' + str(busy_ms))
        if not write:
            db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            if create:
                for sql in SCHEMA.values():
                    db.execute(sql)
            validate_schema(db)
            yield db
            if write:
                if commit_busy_ms:
                    db.execute('PRAGMA busy_timeout=' + str(commit_busy_ms))
                db.commit()
        finally:
            if db.in_transaction:
                db.rollback()


def coverage_product(contract_id):
    """The market a coverage row consumes: every delivery month of one futures product is one market.

    A TAIFEX:TMF:YYYYMM month and its neighbour trade the same index over the same
    dates, so dates seen on one month are seen for all of them. Other identifiers
    are their own product.
    """
    parts = contract_id.split(':')
    if len(parts) == 3 and parts[0] == 'TAIFEX' and len(parts[2]) == 6 and parts[2].isdigit():
        return parts[0] + ':' + parts[1]
    return contract_id


# Rows stay keyed by their exact contract (verify_reservation compares them exactly);
# an E1 plan conflicts with any earlier E1 or campaign row of the same product.
# Campaign holdouts (quantlab.research) keep their per-contract check: every E1
# window is frozen before its first session, so they cannot inform an E1 receipt.
_PRODUCT_OVERLAP_SQL = 'SELECT 1 FROM coverage WHERE (contract_id=? OR substr(contract_id,1,?)=?) AND start < ? AND end > ? LIMIT 1'


def reserve(registry, workspace, plan):
    reference = content_hash(plan)
    values, coverage = reservation_values(reference, plan)
    contract, start, end = coverage
    # BEGIN still fails fast for a competing freeze; only this durable commit may wait for its probe to end.
    with connection(registry, write=True, create=True, commit_busy_ms=2000) as db:
        product = coverage_product(contract)
        if db.execute(_PRODUCT_OVERLAP_SQL, (product, len(product) + 1, product + ':', end, start)).fetchone():
            refuse()
        db.execute('INSERT INTO reservations VALUES (?,?,?,?,?)', values)
        db.execute('INSERT INTO coverage VALUES (?,?,?,?)', (values[0], *coverage))
        if protocol.utc_now() >= min(row['open'] for row in calendar_for(plan).sessions):
            refuse()
        db.execute('INSERT INTO e1_plans VALUES (?,?,?,?,?,?,?)', (reference, str(workspace), canonical_json(plan), 'committing', None, None, None))
    # Observe the clock AFTER durable reservation. A crash here is an unknown,
    # consumed attempt, never resumable. Late commits can never become eligible.
    confirmed = protocol.utc_now()
    # A competing freeze may hold the lock right now only to find this reservation and
    # refuse; waiting briefly keeps the durable winner from failing its own confirmation.
    with connection(registry, write=True, busy_ms=2000) as db:
        if confirmed >= min(row['open'] for row in calendar_for(plan).sessions):
            db.execute("UPDATE e1_plans SET status='failed' WHERE reference=?", (reference,))
        else:
            db.execute("UPDATE e1_plans SET status='reserved',reserved_at=? WHERE reference=? AND status='committing'", (text_time(confirmed), reference))
    if confirmed >= min(row['open'] for row in calendar_for(plan).sessions):
        refuse()
    return reference


def load(db, reference, workspace):
    if not is_hash(reference):
        refuse()
    rows = db.execute(
        'SELECT plan,status,dataset_binding,receipt,reserved_at FROM e1_plans WHERE reference=? AND workspace=?', (reference, str(workspace))
    ).fetchmany(2)
    if len(rows) != 1:
        refuse()
    plan, status, binding, receipt, reserved_at = rows[0]
    plan = decode(plan)
    if content_hash(plan) != reference:
        refuse()
    verify_reservation(db, reference, plan)
    if reserved_at is None:
        if status not in ('committing', 'failed'):
            refuse()
    elif not timestamp(plan['created_at']) <= timestamp(reserved_at) < min(row['open'] for row in calendar_for(plan).sessions):
        refuse()
    return plan, status, decode(binding) if binding is not None else None, decode(receipt) if receipt is not None else None


def verify_reservation(db, reference, plan):
    values, coverage = reservation_values(reference, plan)
    if db.execute('SELECT * FROM reservations WHERE reservation_id=?', (values[0],)).fetchall() != [values]:
        refuse()
    if db.execute('SELECT contract_id,start,end FROM coverage WHERE reservation_id=?', (values[0],)).fetchall() != [coverage]:
        refuse()


def release_capture(registry, workspace, reference, status):
    """Hand an unproductive capture claim back; only the claim itself, never a result."""
    if status not in ('reserved', 'captured'):
        refuse()
    with connection(registry, write=True, busy_ms=2000, commit_busy_ms=2000) as db:
        load(db, reference, workspace)
        db.execute("UPDATE e1_plans SET status=? WHERE reference=? AND status='capturing'", (status, reference))


def window_taken(registry, plan):
    """Would reserve() refuse this plan's window as already taken? Read-only, so a dry run can say so."""
    if not registry.is_file():
        return False
    _, (contract, start, end) = reservation_values(content_hash(plan), plan)
    product = coverage_product(contract)
    with connection(registry, busy_ms=2000) as db:
        return db.execute(_PRODUCT_OVERLAP_SQL, (product, len(product) + 1, product + ':', end, start)).fetchone() is not None


MAX_OVERVIEW_PLANS = 200


def overview(registry, workspace):
    """Calendar facts and state of this workspace's plans: never prices, bars, verdicts or results.

    A plan that no longer verifies against its own reservation is listed as ``unreadable``
    without detail, so one damaged row cannot hide the others.
    """
    rows = []
    with connection(registry, busy_ms=2000) as db:
        references = [
            row[0]
            for row in db.execute('SELECT reference FROM e1_plans WHERE workspace=? ORDER BY reference LIMIT ?', (str(workspace), MAX_OVERVIEW_PLANS + 1))
        ]
        if len(references) > MAX_OVERVIEW_PLANS:
            refuse()
        for reference in references:
            try:
                plan, status, _, _ = load(db, reference, workspace)
                days = [row['trade_date'] for row in calendar_for(plan).sessions]
            except Exception:
                rows.append({'reference': reference, 'status': 'unreadable'})
                continue
            captured = {slot for (slot,) in db.execute('SELECT slot FROM e1_captures WHERE reference=?', (reference,))}
            rows.append(
                {
                    'reference': reference,
                    'status': status,
                    'interval': plan['dataset_interval'],
                    'contract_id': plan['contract_id'],
                    'evidence_mode': plan['evidence_mode'],
                    'sessions': len(days),
                    'first_date': days[0],
                    'last_date': days[-1],
                    'captured': len(captured),
                    'pending_dates': [day for slot, day in enumerate(days) if slot not in captured],
                    # A plan is bound to the exact E1 source it was frozen under; after any update of
                    # those files it can no longer be captured, evaluated or read as evidence.
                    'source_current': plan['source_digest'] == protocol.RUNTIME_SOURCE_DIGEST,
                    'frozen_digest': plan['source_digest'][:12],
                }
            )
    return tuple(rows)


def terminate(registry, workspace, reference, status):
    if status not in ('failed', 'cancelled'):
        refuse()
    with connection(registry, write=True, busy_ms=2000, commit_busy_ms=2000) as db:
        load(db, reference, workspace)
        db.execute("UPDATE e1_plans SET status=? WHERE reference=? AND status IN ('reserved','captured','capturing','evaluating')", (status, reference))
