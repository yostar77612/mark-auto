"""Append-only hash chained state events and fenced single writer in SQLite."""

from collections import deque
from collections.abc import Iterator
from datetime import datetime
from contextlib import closing, contextmanager
from hashlib import sha256
from itertools import islice
from pathlib import Path
import sqlite3
from threading import Lock
import zlib
from uuid import uuid4

from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.storage import Fence, LeaseExpired, StoredEvent


SCHEMA_VERSION = 3  # 2: every payload is plain text; 3: large payloads may be stored compressed
COMPRESSED = b'MAZ1'
COMPRESS_FROM_BYTES = 1024
MAX_PAYLOAD_BYTES = 4 * 1024 * 1024


def pack(payload: str):
    """Large payloads are stored zlib-compressed; the hash chain always covers the plain text."""
    raw = payload.encode('utf-8')
    return COMPRESSED + zlib.compress(raw, 6) if len(raw) >= COMPRESS_FROM_BYTES else payload


def unpack(stored) -> str:
    if type(stored) is str:
        return stored  # schema-2 rows and small payloads
    if type(stored) is bytes and stored.startswith(COMPRESSED):
        inflater = zlib.decompressobj()
        raw = inflater.decompress(stored[len(COMPRESSED) :], MAX_PAYLOAD_BYTES + 1)
        if len(raw) > MAX_PAYLOAD_BYTES or inflater.unconsumed_tail or not inflater.eof:
            raise ValueError('compressed payload size')
        return raw.decode('utf-8')
    raise ValueError('unknown payload encoding')


class Ledger:
    """All mutations commit ownership validation and event append atomically.

    Lease time is supplied by an injectable clock. A new generation permanently
    fences an expired owner, including after that owner's process resumes.
    """

    def __init__(self, path: Path, scope: str, now: datetime, *, lease_seconds: int = 30):
        if sqlite3.sqlite_version_info < (3, 53, 0):
            raise DomainError('validation_failed', 'patched SQLite runtime required')
        if not path.is_absolute() or path.is_symlink() or not scope or lease_seconds < 1:
            raise DomainError('validation_failed', 'ledger path/scope/lease')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.scope, self.lease_seconds = path, scope, lease_seconds
        self.fail_writes = False
        self._writing = Lock()
        self._db = sqlite3.connect(path, timeout=2, isolation_level=None, check_same_thread=False)
        try:
            self._initialize(now)
        except BaseException:
            self._db.close()
            raise

    def _initialize(self, now: datetime) -> None:
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=FULL')
        self._db.executescript('''
            CREATE TABLE IF NOT EXISTS metadata(schema_version INTEGER NOT NULL);
            INSERT INTO metadata SELECT 3 WHERE NOT EXISTS(SELECT 1 FROM metadata);
            CREATE TABLE IF NOT EXISTS owner(scope TEXT PRIMARY KEY, owner TEXT NOT NULL, generation INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, previous_hash TEXT NOT NULL, digest TEXT NOT NULL);
        ''')
        found = self._db.execute('SELECT schema_version FROM metadata').fetchall()
        if found == [(2,)]:
            # Old rows stay as they are; only new large rows are compressed. Builds that predate version 3
            # refuse this file with 'unsupported ledger schema' instead of misreading it.
            self._db.execute('UPDATE metadata SET schema_version=3')
        elif found != [(SCHEMA_VERSION,)]:
            raise DomainError('validation_failed', 'unsupported ledger schema')
        self.fence = self._acquire(now)

    @staticmethod
    def _epoch(now: datetime) -> float:
        if now.tzinfo is None or now.utcoffset() is None:
            raise DomainError('validation_failed', 'naive ledger clock')
        return now.timestamp()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._writing:  # the heartbeat thread shares this connection with the thread that appends
            if self.fail_writes:
                raise DomainError('journal_failed', 'injected storage failure')
            self._db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def _acquire(self, now: datetime) -> Fence:
        epoch = self._epoch(now)
        with self._transaction():
            prior = self._db.execute('SELECT owner,generation,expires FROM owner WHERE scope=?', (self.scope,)).fetchone()
            if prior and prior[2] > epoch:
                raise DomainError('ownership_conflict', 'another active writer')
            generation = prior[1] + 1 if prior else 1
            owner = uuid4().hex
            self._tip = self._db.execute('SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1').fetchone()
            self._db.execute('INSERT OR REPLACE INTO owner VALUES(?,?,?,?)', (self.scope, owner, generation, epoch + self.lease_seconds))
        return Fence(self.scope, owner, generation)

    def _validate(self, now: datetime) -> None:
        epoch = self._epoch(now)
        row = self._db.execute('SELECT owner,generation,expires FROM owner WHERE scope=?', (self.scope,)).fetchone()
        if row is None or row[:2] != (self.fence.owner, self.fence.generation):
            raise DomainError('ownership_conflict', 'expired or fenced writer')
        if row[2] <= epoch:
            raise LeaseExpired('ownership_conflict', 'expired or fenced writer')
        self._db.execute('UPDATE owner SET expires=? WHERE scope=?', (epoch + self.lease_seconds, self.scope))

    def assert_current_owner(self, now: datetime, *, expected_sequence: int) -> str:
        """Read the current fence without extending its lease or modifying the journal."""
        epoch = self._epoch(now)
        if not self._writing.acquire(blocking=False):
            raise DomainError('engine_busy', 'ledger busy')
        try:
            row = self._db.execute('SELECT owner,generation,expires FROM owner WHERE scope=?', (self.scope,)).fetchone()
            if row is None or row[:2] != (self.fence.owner, self.fence.generation) or row[2] <= epoch:
                raise DomainError('ownership_conflict', 'expired or fenced writer')
            tip = self._db.execute('SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1').fetchone()
            if not tip or tip[0] != expected_sequence:
                raise DomainError('state_conflict', 'ledger tip changed')
            return tip[1]
        finally:
            self._writing.release()

    def reacquire(self, now: datetime) -> tuple[datetime, datetime]:
        """Recheck the expired generation and the last event we wrote under one writer lock."""
        epoch = self._epoch(now)
        with self._transaction():
            row = self._db.execute('SELECT owner,generation,expires FROM owner WHERE scope=?', (self.scope,)).fetchone()
            if row is None or row[:2] != (self.fence.owner, self.fence.generation) or row[2] > epoch:
                raise DomainError('ownership_conflict', 'writer changed or still active')
            events = self.replay_ends()
            tip = (events[-1].sequence, events[-1].digest) if events else None
            if tip != self._tip:
                raise DomainError('state_conflict', 'ledger tip changed')
            fence = Fence(self.scope, self.fence.owner, self.fence.generation + 1)
            self._db.execute('UPDATE owner SET generation=?, expires=? WHERE scope=?', (fence.generation, epoch + self.lease_seconds, self.scope))
        self.fence = fence
        return datetime.fromtimestamp(row[2] - self.lease_seconds, now.tzinfo), datetime.fromtimestamp(epoch, now.tzinfo)

    def heartbeat(self, now: datetime) -> None:
        with self._transaction():
            self._validate(now)

    def append(self, kind: str, payload: str, now: datetime, *, expected_sequence: int) -> StoredEvent:
        if not kind or type(payload) is not str or len(payload.encode()) > MAX_PAYLOAD_BYTES:
            raise DomainError('validation_failed', 'invalid journal event')
        with self._transaction():
            self._validate(now)
            row = self._db.execute('SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1').fetchone()
            sequence, previous = (row[0] + 1, row[1]) if row else (1, '0' * 64)
            if sequence != expected_sequence + 1:
                raise DomainError('state_conflict', 'journal version changed')
            digest = sha256(f'{sequence}\n{kind}\n{previous}\n{payload}'.encode()).hexdigest()
            self._db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (sequence, kind, pack(payload), previous, digest))
            self._tip = sequence, digest
        return StoredEvent(sequence, kind, payload, previous, digest)

    def _verified(self) -> Iterator[StoredEvent]:
        """Each event once its own payload, sequence and link are proved; the chain is proved only when exhausted."""
        sequence, previous = 0, '0' * 64
        for row in self._db.execute('SELECT seq,kind,payload,previous_hash,digest FROM events ORDER BY seq'):
            sequence += 1
            try:
                item = StoredEvent(row[0], row[1], unpack(row[2]), row[3], row[4])
            except (ValueError, zlib.error):
                raise DomainError('journal_failed', 'journal integrity mismatch') from None
            expected = sha256(f'{item.sequence}\n{item.kind}\n{previous}\n{item.payload}'.encode()).hexdigest()
            if item.sequence != sequence or item.previous_hash != previous or item.digest != expected:
                raise DomainError('journal_failed', 'journal integrity mismatch')
            previous = item.digest
            yield item

    def replay(self) -> tuple[StoredEvent, ...]:
        return tuple(self._verified())

    def replay_ends(self) -> tuple[StoredEvent, ...]:
        events = self._verified()
        return (*islice(events, 1), *deque(events, maxlen=1))

    def backup(self, destination: Path) -> None:
        if not destination.is_absolute() or destination.exists() or destination == self.path:
            raise DomainError('validation_failed', 'fresh backup path required')
        with closing(sqlite3.connect(destination)) as other:
            self._db.backup(other)
            # A consistent backup contains durable events, never a live lease.
            # On restore a new generation/owner must reconcile before execution.
            other.execute('DELETE FROM owner')
            other.commit()
            other.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def close(self) -> None:
        with self._writing:  # a heartbeat may still be inside; closing the connection under it would crash the process
            try:
                self._db.execute('DELETE FROM owner WHERE scope=? AND owner=? AND generation=?', (self.scope, self.fence.owner, self.fence.generation))
            finally:
                self._db.close()

    def abandon(self) -> None:
        """Crash simulation: leave lease intact, close handle only."""
        with self._writing:
            self._db.close()
