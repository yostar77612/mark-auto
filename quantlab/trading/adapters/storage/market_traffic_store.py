"""The daily tallies of the broker queries as small JSON files beside the K-line store. Losing one costs an estimate, never data."""

from datetime import date
import json
import logging
import os
from pathlib import Path

from quantlab.trading.domain.account_quota import BURST_LIMIT

logger = logging.getLogger(__name__)
_FIELDS = {'day': str, 'spent': int, 'extra': int, 'reading': int, 'session': str, 'queries': int, 'asked': float}


def _valid(body: object, fields: dict[str, type]) -> bool:
    if not isinstance(body, dict) or body.keys() != fields.keys() or any(type(body[name]) is not kind for name, kind in fields.items()):
        return False
    try:
        for name, kind in fields.items():
            if kind is str and body[name]:
                date.fromisoformat(body[name])
    except ValueError:
        return False
    return all(0 <= body[name] < float('inf') for name, kind in fields.items() if kind is not str)


class MarketTrafficStore:
    fields: dict[str, type] = _FIELDS
    name = 'market traffic tally'

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            body = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as error:
            logger.warning('%s unreadable (%s)', self.name, type(error).__name__)
            return {}
        if not self.valid(body):
            logger.warning('%s ignored', self.name)
            return {}
        return body

    def valid(self, body: object) -> bool:
        return _valid(body, self.fields)

    def save(self, body: dict) -> None:
        temporary = self.path.with_name(self.path.name + '.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(body), encoding='utf-8')
            os.replace(temporary, self.path)
        except OSError as error:  # the tally goes on in memory
            logger.warning('%s not saved (%s)', self.name, type(error).__name__)


class AccountQueryStore(MarketTrafficStore):
    fields = {'today': str, 'asked_today': int, 'traffic_day': str, 'asked_since_reset': int}
    name = 'account query tally'

    def valid(self, body: object) -> bool:
        if not isinstance(body, dict):
            return False
        data = body.copy()
        recent = data.pop('recent', [])  # older tallies only have daily counters
        return (
            _valid(data, self.fields)
            and isinstance(recent, list)
            and len(recent) <= BURST_LIMIT
            and all(type(asked) in (float, int) and 0 <= asked < float('inf') for asked in recent)
            and recent == sorted(recent)
        )
