"""The daily market-data tally as a small JSON file beside the K-line store. Losing it costs an estimate, never data."""

from datetime import date
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)
_FIELDS = {'day': str, 'spent': int, 'extra': int, 'reading': int, 'session': str, 'queries': int, 'asked': float}


def _valid(body: object) -> bool:
    if not isinstance(body, dict) or body.keys() != _FIELDS.keys() or any(type(body[name]) is not kind for name, kind in _FIELDS.items()):
        return False
    try:
        for name in ('day', 'session'):
            if body[name]:
                date.fromisoformat(body[name])
    except ValueError:
        return False
    return all(0 <= body[name] < float('inf') for name, kind in _FIELDS.items() if kind is not str)


class MarketTrafficStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            body = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as error:
            logger.warning('market traffic tally unreadable (%s)', type(error).__name__)
            return {}
        if not _valid(body):
            logger.warning('market traffic tally ignored')
            return {}
        return body

    def save(self, body: dict) -> None:
        temporary = self.path.with_name(self.path.name + '.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(body), encoding='utf-8')
            os.replace(temporary, self.path)
        except OSError as error:  # the tally goes on in memory
            logger.warning('market traffic tally not saved (%s)', type(error).__name__)
