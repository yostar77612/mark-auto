"""Market-data times the way the SDK encodes them; fakes must use these and never a true epoch.

The documentation prints the closing trade of 2330, ts 1779114600000000000, as 2026-05-18 14:30:00 in Taiwan: the Taipei
wall clock is counted as if it were UTC. Callback objects carry the same wall clock as a naive datetime. Order and deal
reports are different, they are true epoch seconds.
https://sinotrade.github.io/zh/tutor/market_data/snapshot/ and .../historical/
"""

from datetime import datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))
_EPOCH = datetime(1970, 1, 1)


def wall_clock(moment: datetime) -> datetime:
    """The naive datetime of a tick, bid/ask or scanner callback."""
    if moment.tzinfo is None:
        raise ValueError('an exact moment is required')
    return moment.astimezone(TAIPEI).replace(tzinfo=None)


def wall_ns(moment: datetime) -> int:
    """The numeric ts of a snapshot, a historical tick or a K-line."""
    return (wall_clock(moment) - _EPOCH) // timedelta(microseconds=1) * 1000


def true_epoch_ns(moment: datetime) -> int:
    """What the ts is not. Only for tests of what happens if the broker ever changed it."""
    return (moment.astimezone(timezone.utc).replace(tzinfo=None) - _EPOCH) // timedelta(microseconds=1) * 1000
