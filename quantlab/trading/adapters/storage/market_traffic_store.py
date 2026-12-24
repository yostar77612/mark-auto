"""The daily market-data tally as a small JSON file beside the K-line store. Losing it costs an estimate, never data."""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)
_FIELDS = {'day': str, 'anchor': int, 'rows': int, 'bars': int, 'session': str, 'queries': int}


class MarketTrafficStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            body = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            logger.warning('market traffic tally unreadable (%s)', type(error).__name__)
            return {}
        valid = isinstance(body, dict) and body.keys() == _FIELDS.keys() and all(type(body[name]) is kind for name, kind in _FIELDS.items())
        if not valid or min(body[name] for name, kind in _FIELDS.items() if kind is int) < 0:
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
