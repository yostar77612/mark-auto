"""A verified, WAL-aware pre-correction snapshot without touching the live writer handle."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from time import monotonic_ns
from uuid import uuid4
import zlib

from quantlab.trading.adapters.storage.ledger import Ledger, SCHEMA_VERSION, unpack
from quantlab.trading.domain.validation import DomainError, aware


def _check(condition: bool) -> None:
    if not condition:
        raise DomainError('journal_failed', 'correction backup could not be verified')


def _verify(path: Path, sequence: int, digest: str, expired) -> None:
    # An immutable connection cannot replay a stray WAL. The single published file must suffice.
    _check(path.is_file() and not path.is_symlink() and not any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')))
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.set_progress_handler(expired, 20000)
        _check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)])
        _check(db.execute('SELECT schema_version FROM metadata').fetchall() == [(SCHEMA_VERSION,)])
        _check(db.execute('SELECT 1 FROM owner LIMIT 1').fetchone() is None)
        previous, count = '0' * 64, 0
        for seq, kind, raw, link, actual in db.execute('SELECT seq,kind,payload,previous_hash,digest FROM events ORDER BY seq'):
            count += 1
            _check(not expired() and seq == count and link == previous)
            previous = sha256(f'{seq}\n{kind}\n{link}\n{unpack(raw)}'.encode()).hexdigest()
            _check(previous == actual)
        _check(count == sequence and previous == digest)


def _source_matches(db, fence, sequence, digest, now):
    aware(now)
    _check(db.execute('SELECT schema_version FROM metadata').fetchall() == [(SCHEMA_VERSION,)])
    owner = db.execute('SELECT owner,generation,expires FROM owner WHERE scope=?', (fence.scope,)).fetchone()
    _check(owner is not None and owner[:2] == (fence.owner, fence.generation) and owner[2] > now.timestamp())
    tip = db.execute('SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1').fetchone()
    _check(tip == (sequence, digest))


def _copy_snapshot(source, path, expired):
    """The caller exclusively owns source, a read transaction pinned to a checked tip."""

    def progress(status, remaining, total):
        _check(not expired())

    # Own a new path even in the improbable case of a nonce collision.
    with path.open('xb'):
        pass
    with closing(sqlite3.connect(path)) as target:
        source.backup(target, pages=128, progress=progress, sleep=0.025)
        target.execute('DELETE FROM owner')
        target.commit()
        target.execute('PRAGMA wal_checkpoint(TRUNCATE)')


def back_up_before_correction(
    journal: Ledger, version: int, now: datetime, *, expected_digest=None, ownership_clock=None, deadline_ns=None, monotonic_clock=monotonic_ns
) -> str:
    """No shared sqlite handle is used while copying or verifying.

    A controller captures the expected digest under the live engine/owner locks;
    standalone callers may obtain it via the journal's short read-only fence check.
    The ownership clock (writer lease) is separate from the brokerage session clock.
    """
    aware(now)
    ownership_clock = ownership_clock or (lambda: now)
    if deadline_ns is None:
        deadline_ns = monotonic_clock() + 30_000_000_000

    def expired():
        return monotonic_clock() > deadline_ns

    source = journal.path
    folder = source.parent / 'backups'
    stamp = now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    target = folder / f'{source.stem}-before-ledger-correction-{stamp}-{uuid4().hex}{source.suffix}'
    partial = target.with_name(target.name + '.partial')
    try:
        _check(source.is_file() and not source.is_symlink() and not expired())
        fence = journal.fence
        if expected_digest is None:
            expected_digest = journal.assert_current_owner(ownership_clock(), expected_sequence=version)
        folder.mkdir(exist_ok=True)
        _check(folder.resolve() == source.parent.resolve() / 'backups' and not folder.is_symlink())
        # Do not use immutable=1 here: a new source connection must see committed WAL pages.
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, isolation_level=None, timeout=0.25)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            _source_matches(db, fence, version, expected_digest, ownership_clock())
            _copy_snapshot(db, partial, expired)
            db.execute('ROLLBACK')
            _verify(partial, version, expected_digest, expired)
            db.execute('BEGIN')
            _source_matches(db, fence, version, expected_digest, ownership_clock())
            _check(not expired() and not target.exists() and not target.is_symlink())
            partial.rename(target)
            _verify(target, version, expected_digest, expired)
        # Even a concurrent source replacement must prove the same owner and tip.
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, isolation_level=None, timeout=0.25)) as latest:
            latest.execute('BEGIN')
            _source_matches(latest, fence, version, expected_digest, ownership_clock())
        _check(not expired())
    except (OSError, sqlite3.Error, ValueError, zlib.error, DomainError) as error:
        raise DomainError('journal_failed', 'cannot verify backup before ledger correction') from error
    return target.name
