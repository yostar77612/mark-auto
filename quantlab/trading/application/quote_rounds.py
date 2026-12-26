"""Which instruments the trading engine asks a quote for in this round. One query a round, for several contracts at once.

A position, a working order: in every round. The others of a running session: every two seconds, well within the ten seconds
a decision allows. Out of its session a quote is refused anyway, so it is asked for only once in five minutes, for the last
price on screen; `running` starts and ends some minutes around the session.
"""

from datetime import datetime
from typing import Callable

from quantlab.trading.domain.models import Quote
from quantlab.trading.domain.validation import DomainError

OTHERS_SECONDS = 1.9  # the rounds are at least half a second apart, so this is every fourth
CLOSED_SECONDS = 300
UNANSWERED_ROUNDS = 3
ALONE_SECONDS = 1.4  # with a position at most every fourth round of a lasting fault is taken from the others
ALONE_OTHERS_SECONDS = 5
UNANSWERED = ('quote missing', 'quote query failed')


class QuoteRounds:
    def __init__(self) -> None:
        self.asked: dict[str, datetime] = {}
        self.unanswered: dict[str, int] = {}  # joint queries in a row that brought nothing for it
        self.responsive: set[str] = set()
        self.alone: dict[str, datetime] = {}
        self.was_alone = False

    @staticmethod
    def _passed(since: datetime | None, now: datetime, seconds: float) -> bool:
        return since is None or now < since or (now - since).total_seconds() >= seconds

    def choose(self, instruments: tuple[str, ...], held: frozenset[str], running: Callable[[str], bool], now: datetime) -> tuple[tuple[str, ...], bool]:
        """The instruments to ask for, and whether it is a single one that joint queries kept leaving out."""
        open_now = {key for key in instruments if running(key)}
        due = tuple(
            key for key in instruments if self._passed(self.asked.get(key), now, (0 if key in held else OTHERS_SECONDS) if key in open_now else CLOSED_SECONDS)
        )
        if not self.was_alone:
            protected = open_now & held & self.responsive
            left_out = [
                key
                for key in open_now
                if self.unanswered.get(key, 0) >= UNANSWERED_ROUNDS
                and (key in held or not protected)
                and self._passed(self.alone.get(key), now, ALONE_SECONDS if key in held else ALONE_OTHERS_SECONDS)
            ]
            if left_out:
                key = min(left_out, key=lambda item: (item not in held, self.alone[item].timestamp() if item in self.alone else 0, item))
                self.alone[key], self.was_alone = now, True
                return (key,), True
        self.was_alone = False
        self.asked.update((key, now) for key in due)
        return due, False

    def answered(self, answers: dict[str, object]) -> None:
        """The outcome of a joint query. A single one proves nothing about the next joint one."""
        for key, answer in answers.items():
            if isinstance(answer, Quote):
                self.responsive.add(key)
            else:
                self.responsive.discard(key)
            if isinstance(answer, DomainError) and answer.detail in UNANSWERED:
                self.unanswered[key] = self.unanswered.get(key, 0) + 1
            else:
                self.unanswered.pop(key, None)
