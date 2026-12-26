"""One copy a day of what cannot be downloaded again: the ledgers, the settings, the shadow record and the notices.

The engine only makes the copies. Putting one back is a deliberate act of the owner with the program closed, because a
ledger of yesterday knows nothing of the orders of today.
"""

from contextlib import closing
from datetime import date
import logging
from pathlib import Path
import re
import shutil
import sqlite3

from quantlab.trading.domain.validation import DomainError

logger = logging.getLogger(__name__)
FOLDER = 'backups'
KEEP_DAYS = 30
_SESSION = 'engine-session-v2.json'  # the address and key of the running engine
_RECORDS = ('shadow_record.sqlite3', 'notices.sqlite3')  # beside the ledgers: a fault of theirs must not cost those their copy
_MARKET = (*_RECORDS, 'sector_groups.json', 'alert_rules.json')  # the K lines beside them can be had again


def _sources(root: Path) -> list[Path]:
    own = [path for pattern in ('*.sqlite', '*.json', '.sinopac-account-alias.key') for path in root.glob(pattern)]
    return [path for path in (*own, *(root / 'market' / name for name in _MARKET)) if path.name != _SESSION and path.is_file()]


def _checked(source: Path, copy: Path) -> None:
    """SQLite reads the source: a file that is open keeps a part of itself in its write-ahead log."""
    with closing(sqlite3.connect(f'{source.as_uri()}?mode=ro', uri=True, timeout=2)) as db, closing(sqlite3.connect(copy)) as other:
        db.backup(other)
        if other.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise DomainError('journal_failed', 'the daily copy of ' + source.name + ' is damaged')


def copy_day(root: Path, day: date) -> Path | None:
    """The folder of the new copy, or None when the day already has one. It gets its name only once it is whole.

    A shadow record or a notice file that cannot be copied is left out; everything else is copied and the failure is raised afterwards,
    for the caller's log. Anything else that fails leaves no copy.
    """
    folder = root / FOLDER
    target, partial, removed = folder / day.isoformat(), folder / '.partial', folder / '.removed'
    if target.exists():
        return None
    if partial.exists():
        shutil.rmtree(partial)  # of an attempt that failed
    left_out: Exception | None = None
    for source in _sources(root):
        copy = partial / source.relative_to(root)
        copy.parent.mkdir(parents=True, exist_ok=True)
        if source.parent == root / 'market' and source.name in _RECORDS:
            try:
                _checked(source, copy)
            except (DomainError, sqlite3.Error, OSError) as error:
                copy.unlink(missing_ok=True)
                logger.error('the daily copy is made without %s (%s)', source.name, type(error).__name__)
                left_out = error
        elif source.suffix.startswith('.sqlite'):
            _checked(source, copy)
        else:
            shutil.copyfile(source, copy)  # not its attributes: Windows removes no read-only file
    partial.replace(target)
    for old in sorted(path for path in folder.iterdir() if re.fullmatch(r'\d{4}-\d{2}-\d{2}', path.name))[:-KEEP_DAYS]:
        if removed.exists():
            shutil.rmtree(removed)  # what could not be removed the last time
        old.replace(removed)  # at once: a folder with the name of a day is whole
        shutil.rmtree(removed)
    if left_out is not None:
        raise left_out
    return target
