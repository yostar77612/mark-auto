"""Durable event storage contract. No SQLite types cross this boundary."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from quantlab.trading.domain.validation import DomainError


class LeaseExpired(DomainError):
    """The same writer still owns the expired generation."""


@dataclass(frozen=True)
class Fence:
    scope: str
    owner: str
    generation: int


@dataclass(frozen=True)
class StoredEvent:
    sequence: int
    kind: str
    payload: str
    previous_hash: str
    digest: str


class Journal(Protocol):
    def append(self, kind: str, payload: str, now: datetime, *, expected_sequence: int) -> StoredEvent: ...
    def replay(self) -> tuple[StoredEvent, ...]: ...
    def replay_ends(self) -> tuple[StoredEvent, ...]:
        """The first and last event (one or none in a shorter journal), after verifying every event as `replay` does."""
        ...

    def heartbeat(self, now: datetime) -> None: ...
    def reacquire(self, now: datetime) -> tuple[datetime, datetime]: ...
    def backup(self, destination: Path) -> None: ...
    def close(self) -> None: ...
