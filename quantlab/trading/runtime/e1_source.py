"""Host-only official HTTPS capture; no imported source labels confer authority.

The transport is fixed code, never a handler/module/URL supplied by a model. Tests
mock the transport; the application has no fixture producer or fallback endpoint.

Daily plans read the official daily report. Minute plans read the official per-trading-date
tick archive that TAIFEX links from its 30-day page, keep one session's outright TMF ticks of
the planned contract, and store the complete 1-minute grid the repository's own tick importer
builds from them. A minute nobody traded in is never filled in: such a session is not captured.
"""

import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from http.client import HTTPException
import io
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from quantlab import downloads
from quantlab.core import Bar, ValidationError, canonical_json, content_hash

# The underscore names are the importer's own dataset constructor and quality record; a minute
# dataset must be built by exactly the code that builds every other official dataset.
from quantlab.data import OFFICIAL_TICK_COLUMNS, SessionCalendar, _dataset, _quality, import_taifex, validate_dataset
from quantlab.strict_json import loads
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.e1_protocol import (
    INTERVAL_MINUTES,
    POLICY,
    SOURCE_URL,
    TICK_SOURCE_URL,
    calendar_for,
    expected_bars,
    is_hash,
    refuse,
    text_time,
    timestamp,
)

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
FIELDS = ('Date', 'Contract', 'ContractMonth(Week)', 'Open', 'High', 'Low', 'Last', 'Volume', 'TradingSession')
SESSIONS = {'day': '\u4e00\u822c', 'night': '\u76e4\u5f8c'}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        refuse()


def fetch_daily():
    """One bounded request, no retry, credentials, user parameters or logging."""
    request = Request(SOURCE_URL, headers={'Accept': 'application/json', 'User-Agent': 'MarkAuto-E1/1'})
    with build_opener(_NoRedirect()).open(request, timeout=10) as response:
        if response.status != 200 or response.geturl() != SOURCE_URL or response.headers.get_content_type() != 'application/json':
            refuse()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if not raw or len(raw) > MAX_RESPONSE_BYTES:
        refuse()
    return raw


def projected_rows(raw, plan, request_started_at):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_RESPONSE_BYTES:
        refuse()
    rows = loads(raw.decode('utf-8-sig'))
    if type(rows) is not list or len(rows) > 10000:
        refuse()
    calendar = calendar_for(plan)
    keys = {(row['trade_date'].replace('-', ''), SESSIONS[row['session']]): index for index, row in enumerate(calendar.sessions)}
    selected = {}
    for row in rows:
        if type(row) is not dict:
            refuse()
        if row.get('Contract') != 'TMF' or row.get('ContractMonth(Week)') != plan['contract_id'][-6:]:
            continue
        slot = keys.get((row.get('Date'), row.get('TradingSession')))
        if slot is None or calendar.sessions[slot]['end'] > request_started_at:
            continue
        if slot in selected or any(type(row.get(key)) is not str or len(row[key]) > 128 for key in FIELDS):
            refuse()
        selected[slot] = {key: row[key] for key in FIELDS}
    return selected, hashlib.sha256(raw).hexdigest()


ORIGINS = ('official_site', 'local_file')
ARCHIVE_NAME = r'Daily_(\d{4})_(\d{2})_(\d{2})\.zip'
MAX_LOCAL_FILES = 5000
MAX_LOCAL_FOLDERS = 5000
MAX_LOCAL_DEPTH = 4
_REPARSE_POINT = 0x400


class SourceUnavailable(Exception):
    """The official files cannot be reached or are not listed yet; trying consumed nothing."""


def _transport(function, *arguments):
    try:
        return function(*arguments)
    except (ValidationError, OSError, HTTPException):
        raise SourceUnavailable from None


def fetch_page():
    """The official page that links one tick archive per trading date (the last 30)."""
    return downloads.fetch(TICK_SOURCE_URL, limit=downloads.MAX_PAGE)


def fetch_archive(url):
    return downloads.fetch(url, limit=downloads.MAX_DOWNLOAD)


def _linked(info):
    """A symbolic link or a Windows reparse point (junction); the scan never follows either."""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT)


def _local_candidate(root, current, name):
    """(trade date, path) for a file in a layout we accept, else None.

    Accepted: a flat official name (Daily_YYYY_MM_DD.zip, as downloaded from the official page), or the
    app's own download cache entry <date>/csv/<sha256>/archive.zip, whose directory names the archive's digest.
    """
    match = re.fullmatch(ARCHIVE_NAME, name)
    if match is not None:
        return '-'.join(match.groups()), os.path.join(current, name)
    relative = Path(current).relative_to(root).parts
    if name == 'archive.zip' and len(relative) == 3 and relative[1] == 'csv' and re.fullmatch('[a-f0-9]{64}', relative[2]):
        try:
            return date.fromisoformat(relative[0]).isoformat(), os.path.join(current, name)
        except ValueError:
            return None
    return None


def local_archives(directory, dates):
    """trade date -> the bytes of the one official archive for that date found under ``directory``.

    Only regular files in the two accepted layouts, never through a link, at most MAX_LOCAL_FILES files,
    MAX_LOCAL_FOLDERS folders (the root included) and MAX_LOCAL_DEPTH levels; more raises SourceUnavailable.
    A sub-folder the operating system will not list is skipped. A date with several different files (the app
    keeps a copy per content hash) is ambiguous and left out, so it stays pending until the folder holds exactly
    one. An app cache entry whose bytes do not match the digest in its folder name is ignored.
    """
    root = Path(directory)
    try:
        info = root.lstat()
    except OSError:
        raise SourceUnavailable from None
    if not root.is_absolute() or _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise SourceUnavailable
    candidates, scanned, visited = {}, 0, 0
    try:
        for current, folders, names in os.walk(root, followlinks=False):
            visited += 1
            if visited > MAX_LOCAL_FOLDERS:
                raise SourceUnavailable
            depth = len(Path(current).relative_to(root).parts)
            folders[:] = [] if depth >= MAX_LOCAL_DEPTH else [name for name in folders if not _linked(os.lstat(os.path.join(current, name)))]
            for name in names:
                scanned += 1
                if scanned > MAX_LOCAL_FILES:
                    raise SourceUnavailable
                found = _local_candidate(root, current, name)
                if found is not None and found[0] in dates:
                    candidates.setdefault(found[0], []).append(found[1])
    except OSError:
        raise SourceUnavailable from None
    archives = {}
    for day, paths in candidates.items():
        blobs = {}
        for path in paths:
            try:
                info = os.lstat(path)
                if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_size > downloads.MAX_DOWNLOAD:
                    continue
                with open(path, 'rb') as stream:
                    raw = stream.read(downloads.MAX_DOWNLOAD + 1)
            except OSError:
                raise SourceUnavailable from None
            digest = hashlib.sha256(raw).hexdigest()
            if os.path.basename(path) == 'archive.zip' and Path(path).parent.name != digest:
                continue
            blobs[digest] = raw
            if len(blobs) > 1:
                break  # ambiguous: no need to hold any more bytes
        if len(blobs) == 1:
            archives[day] = next(iter(blobs.values()))
    return archives


def pending_slots(calendar, have, request_started_at):
    """Sessions worth asking for: not captured, closed, and from an earlier Taipei calendar day.

    A trading date's archive is published progressively (a real Monday file already existed on the
    Sunday before, holding only its night session), so a session is conservatively asked for only
    once the Taipei calendar day has moved on.
    """
    today = request_started_at.astimezone(ZoneInfo('Asia/Taipei')).date()
    return [
        slot
        for slot, row in enumerate(calendar.sessions)
        if slot not in have and row['end'] <= request_started_at and date.fromisoformat(row['trade_date']) < today
    ]


def _text(content):
    for encoding in ('utf-8-sig', 'cp950'):
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if '\x00' in text:
            refuse()
        return text
    refuse()


def _day_rows(contract_id, session, text):
    """Outright rows of the planned contract inside the session's own clock window, nothing else."""
    taipei = ZoneInfo('Asia/Taipei')
    stamp = session['trade_date'].replace('-', '')
    first, last = (session[key].astimezone(taipei).strftime('%H%M%S') for key in ('open', 'end'))
    month = contract_id.rsplit(':', 1)[1]
    kept = []
    try:
        reader = csv.reader(io.StringIO(text, newline=''), strict=True)
        if tuple(name.strip().lstrip('\ufeff') for name in next(reader)) != OFFICIAL_TICK_COLUMNS:
            refuse()
        for fields in reader:
            if not fields:  # a blank line is not a tick; the repository importer skips it too
                continue
            if len(fields) != len(OFFICIAL_TICK_COLUMNS):
                refuse()
            day, product, expiry, clock = (value.strip() for value in fields[:4])
            if product != 'TMF' or expiry != month or day != stamp:
                continue
            if len(clock) != 6 or not clock.isdigit():
                refuse()
            if first <= clock <= last:
                kept.append(fields)
    except (csv.Error, StopIteration):
        refuse()
    return kept


def _bar_row(bar):
    return [text_time(bar.timestamp), text_time(bar.end), str(bar.open), str(bar.high), str(bar.low), str(bar.close), bar.volume]


def _session_row(plan, session, content, member_sha256, origin):
    """The session's complete 1-minute grid, or None while the archive is not complete."""
    kept = _day_rows(plan['contract_id'], session, _text(content))
    if not kept:
        return None
    with TemporaryDirectory(prefix='markauto-e1-') as temporary:
        path = Path(temporary) / 'ticks.csv'
        with path.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream, lineterminator='\n')
            writer.writerow(OFFICIAL_TICK_COLUMNS)
            writer.writerows(kept)
        calendar = SessionCalendar([dict(session)], version=plan['calendar']['version'])
        kind = 'ticks_csv' if plan['evidence_mode'] == 'production' else 'synthetic_taifex_ticks'
        try:
            dataset = import_taifex(path, kind=kind, calendar=calendar, contract_id=plan['contract_id'])
        except ValidationError:
            refuse()
    quality = dataset.quality
    if quality['malformed_rows'] or quality['duplicate_rows']:
        refuse()
    if quality['missing_intervals'] or quality['session_coverage_gaps']:
        return None
    if not quality['valid'] or quality['errors'] or len(dataset.bars) != int((session['end'] - session['open']) / timedelta(minutes=1)):
        refuse()
    return {'bars': [_bar_row(bar) for bar in dataset.bars], 'tick_count': len(kept), 'member_sha256': member_sha256, 'origin': origin}


def _archive_row(plan, session, raw, origin):
    try:
        members = downloads.inspect_archive(raw, 'csv')
    except Exception:  # untrusted bytes: zipfile raises more than BadZipFile (a bad directory offset is a ValueError)
        refuse()
    if len(members) != 1:
        refuse()
    return _session_row(plan, session, members[0]['content'], members[0]['sha256'], origin)


def minute_rows(plan, have, request_started_at, *, directory=None):
    """slot -> (row, archive digest) for sessions whose official archive is complete.

    The archives come from the official page, or, with ``directory``, from files already on this computer
    (no request is made). A transport or listing problem raises SourceUnavailable. From the official page a file
    that is present but wrong (bad archive, unexpected schema, malformed ticks) refuses and ends the plan; a
    damaged or mis-saved file of the owner's is only an unusable day, which stays pending, so a download that
    stopped half way can be replaced without losing a window that took months to observe.
    """
    calendar = calendar_for(plan)
    pending = pending_slots(calendar, have, request_started_at)
    if not pending:
        return {}
    cap = POLICY['max_capture_sessions']
    if directory is not None:
        archives = local_archives(directory, {calendar.sessions[slot]['trade_date'] for slot in pending})
        wanted = [slot for slot in pending if calendar.sessions[slot]['trade_date'] in archives][:cap]
        fetch = lambda session: archives[session['trade_date']]  # noqa: E731
        origin = 'local_file'
    else:
        try:
            links = {item['trade_date']: item['source_url'] for item in downloads.discover(_transport(fetch_page)) if item['format'] == 'csv'}
        except ValidationError:
            raise SourceUnavailable from None
        wanted = [slot for slot in pending if calendar.sessions[slot]['trade_date'] in links][:cap]
        fetch = lambda session: _transport(fetch_archive, links[session['trade_date']])  # noqa: E731
        origin = 'official_site'
    # The cap counts files that are actually available, so sessions the page no longer (or not
    # yet) offers, or the folder does not hold, can never starve the ones behind them.
    selected = {}
    for slot in wanted:
        session = calendar.sessions[slot]
        raw = fetch(session)
        try:
            row = _archive_row(plan, session, raw, origin)
        except DomainError:
            if origin == 'official_site':
                raise
            continue
        if row is not None:
            selected[slot] = (row, hashlib.sha256(raw).hexdigest())
    return selected


def _minute_bars(plan, session, row, source_id):
    minutes = int((session['end'] - session['open']) / timedelta(minutes=1))
    if (
        type(row) is not dict
        or set(row) != {'bars', 'tick_count', 'member_sha256', 'origin'}
        or row['origin'] not in ORIGINS
        or type(row['bars']) is not list
        or len(row['bars']) != minutes
        or type(row['tick_count']) is not int
        or row['tick_count'] <= 0
        or not is_hash(row['member_sha256'])
    ):
        refuse()
    bars = []
    for index, item in enumerate(row['bars']):
        if type(item) is not list or len(item) != 7 or type(item[6]) is not int:
            refuse()
        start = session['open'] + timedelta(minutes=index)
        if timestamp(item[0]) != start or timestamp(item[1]) != start + timedelta(minutes=1):
            refuse()
        try:
            prices = [Decimal(value) for value in item[2:6]]
            bars.append(Bar(start, start + timedelta(minutes=1), session['trade_date'], 'day', plan['contract_id'], *prices, item[6], source_id))
        except (InvalidOperation, TypeError, ValidationError):
            refuse()
    return bars


def _rebucket(bars, width):
    """Whole-bucket OHLCV of consecutive complete 1-minute bars; the grid has no partial bucket."""
    if width == 1:
        return bars
    if len(bars) % width:
        refuse()
    buckets = []
    for index in range(0, len(bars), width):
        chunk = bars[index : index + width]
        buckets.append(
            Bar(
                chunk[0].timestamp,
                chunk[-1].end,
                chunk[0].trade_date,
                'day',
                chunk[0].contract_id,
                chunk[0].open,
                max(bar.high for bar in chunk),
                min(bar.low for bar in chunk),
                chunk[-1].close,
                sum(bar.volume for bar in chunk),
                chunk[0].source_id,
            )
        )
    return buckets


def _minute_dataset(plan, captures):
    calendar = calendar_for(plan)
    if [row[0] for row in captures] != list(range(len(calendar.sessions))):
        refuse()
    width = INTERVAL_MINUTES[plan['dataset_interval']]
    bars, bindings, archives = [], [], []
    for slot, encoded, captured_at, digest in captures:
        captured = loads(encoded)
        session = calendar.sessions[slot]
        if (
            type(captured) is not dict
            or set(captured) != {'row', 'response_digest'}
            or not is_hash(captured['response_digest'])
            or content_hash(captured) != digest
            or timestamp(captured_at) < session['end']
        ):
            refuse()
        bars.extend(_rebucket(_minute_bars(plan, session, captured['row'], captured['response_digest']), width))
        bindings.append({'slot': slot, 'captured_at': captured_at, 'digest': digest})
        archives.append(captured['response_digest'])
    extra = {
        'source_filename': 'taifex-daily-tick-archives',
        'source_hash': content_hash(archives),
        'source_url': TICK_SOURCE_URL,
        'schema': 'taifex_30day_csv_observed_20261008_v1',
        'official_schema_status': 'observed',
        'aggregation_version': 'e1-session-ticks-to-' + plan['dataset_interval'] + '-v1',
        'volume_convention': 'outright B+S / 2; spread rows excluded',
        'bar_granularity': plan['dataset_interval'],
    }
    source_type = 'official_local' if plan['evidence_mode'] == 'production' else 'synthetic'
    dataset = _dataset(bars, calendar=calendar, source_type=source_type, quality=_quality(), extra=extra)
    validate_dataset(dataset)
    if len(dataset.bars) != expected_bars(plan, calendar) or dataset.quality['session_coverage_gaps']:
        refuse()
    binding = {
        'data_hash': dataset.manifest['data_hash'],
        'source_hash': dataset.manifest['source_hash'],
        'calendar_hash': calendar.hash,
        'capture_hash': content_hash(bindings),
        'source_type': dataset.manifest['source_type'],
        'bar_count': len(dataset.bars),
    }
    return dataset, binding


def captured_dataset(plan, captures):
    """Only the durable, host-captured exact planned sessions enter evaluation."""
    if plan['dataset_interval'] != '1d':
        return _minute_dataset(plan, captures)
    calendar = calendar_for(plan)
    if [row[0] for row in captures] != list(range(len(calendar.sessions))):
        refuse()
    payload = []
    bindings = []
    for slot, encoded, captured_at, digest in captures:
        captured = loads(encoded)
        if (
            type(captured) is not dict
            or set(captured) != {'row', 'response_digest'}
            or not is_hash(captured['response_digest'])
            or content_hash(captured) != digest
            or timestamp(captured_at) < calendar.sessions[slot]['end']
        ):
            refuse()
        payload.append(captured['row'])
        bindings.append({'slot': slot, 'captured_at': captured_at, 'digest': digest})
    # Reuse the original importer/validation; no alternate OHLC/DSL interpreter.
    with TemporaryDirectory(prefix='markauto-e1-') as temporary:
        path = Path(temporary) / 'captured.json'
        path.write_text(canonical_json(payload), encoding='utf-8')
        kind = 'daily_json' if plan['evidence_mode'] == 'production' else 'synthetic_daily_json'
        dataset = import_taifex(path, kind=kind, calendar=calendar, contract_id=plan['contract_id'])
    validate_dataset(dataset)
    expected = [(row['open'], row['end'], row['trade_date'], row['session'], plan['contract_id']) for row in calendar.sessions]
    actual = [(bar.timestamp, bar.end, bar.trade_date, bar.session, bar.contract_id) for bar in dataset.bars]
    if actual != expected or dataset.quality.get('missing_intervals', 0) or dataset.quality.get('session_coverage_gaps'):
        refuse()
    binding = {
        'data_hash': dataset.manifest['data_hash'],
        'source_hash': dataset.manifest['source_hash'],
        'calendar_hash': calendar.hash,
        'capture_hash': content_hash(bindings),
        'source_type': dataset.manifest['source_type'],
        'bar_count': len(dataset.bars),
    }
    return dataset, binding
