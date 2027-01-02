"""Explicit, fail-closed cleanup of installer payload directories.

The caller supplies the payload root and active version, never a user workspace.
All descendants are inspected without following links; immutable plans record
identities and are re-planned before each deletion. This is not protection
against a hostile same-user process racing rmtree.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import sys

_LNK_CLSID = bytes.fromhex('0114020000000000c000000000000046')
_MAX_LNK_BYTES = 1024 * 1024
_INSTALL_NAME = r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
_RESERVED_NAMES = frozenset({'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))})
_INVENTORY_NAME = 'payload-inventory.txt'


def parse_version(value):
    """Canonical numeric release versions, two or three components only."""
    if not isinstance(value, str) or not re.fullmatch(r'(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})(\.(0|[1-9][0-9]{0,8}))?', value):
        raise ValueError('bad_version')
    parts = tuple(int(part) for part in value.split('.'))
    return parts + (0,) * (3 - len(parts))


def _valid_install_name(name):
    if not isinstance(name, str) or re.fullmatch(_INSTALL_NAME, name) is None or '..' in name or name.endswith('.'):
        raise ValueError('bad_install_name')
    if name.split('.', 1)[0].upper() in _RESERVED_NAMES:
        raise ValueError('bad_install_name')


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def _check_no_link_ancestors(path):
    for parent in (path, *path.parents):
        if _is_link(parent.lstat()):
            raise ValueError('unsafe_link')


def _read_c_bytes(data, offset, end):
    if offset < 0 or offset >= end:
        raise ValueError('shortcut_unreadable')
    nul = data.find(b'\x00', offset, end)
    chunk = data[offset : end if nul == -1 else nul]
    encoding = 'mbcs' if sys.platform == 'win32' else 'utf-8'
    try:
        return chunk.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError('shortcut_unreadable') from exc


def _read_c_utf16(data, offset, end):
    if offset < 0 or offset >= end:
        raise ValueError('shortcut_unreadable')
    pos = offset
    while pos + 1 < end:
        if data[pos] == 0 and data[pos + 1] == 0:
            break
        pos += 2
    return data[offset:pos].decode('utf-16le')


def read_shortcut_target(path):
    """Parse a Windows MS-SHLLINK (.lnk) file using stdlib only; fail closed on any ambiguity."""
    shortcut = Path(path)
    if '..' in shortcut.parts:
        raise ValueError('shortcut_unreadable')
    try:
        info = shortcut.lstat()
        if not stat.S_ISREG(info.st_mode) or not 76 <= info.st_size <= _MAX_LNK_BYTES:
            raise ValueError('shortcut_unreadable')
        raw = shortcut.read_bytes()
    except (OSError, ValueError) as exc:
        raise ValueError('shortcut_unreadable') from exc
    if len(raw) < 76:
        raise ValueError('shortcut_unreadable')
    header_size, clsid, flags = struct.unpack_from('<I16sI', raw, 0)
    if header_size != 76 or clsid != _LNK_CLSID:
        raise ValueError('shortcut_unreadable')
    pos = 76
    if flags & 0x00000001:  # HasLinkTargetIDList
        if pos + 2 > len(raw):
            raise ValueError('shortcut_unreadable')
        id_size = struct.unpack_from('<H', raw, pos)[0]
        pos += 2 + id_size
        if pos > len(raw):
            raise ValueError('shortcut_unreadable')
    target = ''
    if flags & 0x00000002:  # HasLinkInfo
        if pos + 28 > len(raw):
            raise ValueError('shortcut_unreadable')
        li_size, li_hdr, li_flags, _vol_off, local_off, _net_off, suffix_off = struct.unpack_from('<7I', raw, pos)
        if li_size < li_hdr or li_hdr < 28 or pos + li_size > len(raw):
            raise ValueError('shortcut_unreadable')
        li_end = pos + li_size
        if li_flags & 0x00000001:  # VolumeIDAndLocalBasePath
            if li_hdr >= 36:
                local_u_off, suffix_u_off = struct.unpack_from('<2I', raw, pos + 28)
                if local_u_off:
                    base = _read_c_utf16(raw, pos + local_u_off, li_end)
                    suffix = _read_c_utf16(raw, pos + suffix_u_off, li_end) if suffix_u_off else ''
                    target = os.path.join(base, suffix) if suffix else base
            if not target and local_off:
                base = _read_c_bytes(raw, pos + local_off, li_end)
                suffix = _read_c_bytes(raw, pos + suffix_off, li_end) if suffix_off else ''
                target = os.path.join(base, suffix) if suffix else base
        pos = li_end
    if not target:
        char_width = 2 if flags & 0x00000080 else 1  # IsUnicode
        for mask in (0x04, 0x08, 0x10, 0x20, 0x40):
            if flags & mask:
                if pos + 2 > len(raw):
                    raise ValueError('shortcut_unreadable')
                count = struct.unpack_from('<H', raw, pos)[0]
                pos += 2 + count * char_width
                if pos > len(raw):
                    raise ValueError('shortcut_unreadable')
        while pos + 4 <= len(raw):
            block_size = struct.unpack_from('<I', raw, pos)[0]
            if block_size < 4 or pos + block_size > len(raw):
                break
            if block_size >= 8:
                signature = struct.unpack_from('<I', raw, pos + 4)[0]
                if signature == 0xA0000001 and block_size >= 788:  # EnvironmentVariableDataBlock
                    raw_target = _read_c_utf16(raw, pos + 268, pos + 788) or _read_c_bytes(raw, pos + 8, pos + 268)
                    if raw_target:
                        target = os.path.expandvars(raw_target)
                        break
            pos += block_size
    if not target or not target.strip() or '\x00' in target:
        raise ValueError('shortcut_unreadable')
    return Path(target.strip())


def _known_folder(csidl, fallback):
    if sys.platform == 'win32':
        # Load ctypes lazily on Windows only to honor redirected user folders.
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buffer) == 0 and buffer.value:
            return Path(buffer.value)
    return fallback


def installed_shortcut_paths():
    """Return the Start Menu and Desktop shortcut locations created by markauto.iss."""
    appdata = os.environ.get('APPDATA', '')
    profile = os.environ.get('USERPROFILE', '')
    programs = _known_folder(0x0002, Path(appdata) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' if appdata else None)
    desktop = _known_folder(0x0010, Path(profile) / 'Desktop' if profile else None)
    paths = []
    if programs is not None:
        paths.append(programs / 'Mark Auto' / 'Mark Auto.lnk')
        paths.append(programs / 'Mark Auto' / 'Mark Auto 多市場平台.lnk')
    if desktop is not None:
        paths.append(desktop / 'Mark Auto.lnk')
    return tuple(paths)


def read_installed_shortcut_targets(shortcut_paths=None):
    """Read target paths from existing Start Menu/Desktop shortcuts; fail closed if unreadable or none exist."""
    paths = installed_shortcut_paths() if shortcut_paths is None else tuple(Path(item) for item in shortcut_paths)
    if not paths:
        raise ValueError('shortcut_unreadable')
    targets = []
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError('shortcut_unreadable') from exc
        targets.append(read_shortcut_target(path))
    if not targets:
        raise ValueError('shortcut_unreadable')
    return tuple(targets)


@dataclass(frozen=True)
class CleanupPlan:
    root: Path
    current_version: str
    candidates: tuple[Path, ...] = ()
    reason: str = ''
    identities: tuple = ()
    incomplete: tuple[Path, ...] = ()
    reclaimable_bytes: int = 0
    current_install: Path | None = None
    shortcut_targets: tuple[Path, ...] = ()


@dataclass(frozen=True)
class CleanupResult:
    deleted: tuple[Path, ...] = ()
    reason: str = ''


def _inspect(path, root, identities):
    info = path.lstat()
    if _is_link(info):
        raise ValueError('unsafe_link')
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError('outside_root')
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError('unsafe_entry')
    identities.append((str(path.relative_to(root)), info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size))
    if stat.S_ISDIR(info.st_mode):
        for child in sorted(path.iterdir()):
            _inspect(child, root, identities)


def _subtree_bytes(candidates, root, identities):
    prefixes = tuple(str(candidate.relative_to(root)) + os.sep for candidate in candidates)
    exact = {str(candidate.relative_to(root)) for candidate in candidates}
    total = 0
    for rel, _dev, _ino, mode, _mtime, size in identities:
        if stat.S_ISREG(mode) and (rel in exact or any(rel.startswith(prefix) for prefix in prefixes)):
            total += size
    return total


def _resolve_shortcut_installs(shortcut_targets, resolved_root, install_set):
    if shortcut_targets is None:
        raise ValueError('shortcut_unreadable')
    try:
        raw_targets = shortcut_targets() if callable(shortcut_targets) else shortcut_targets
        raw_list = list(raw_targets)
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError('shortcut_unreadable') from exc
    if not raw_list:
        raise ValueError('shortcut_unreadable')
    resolved_targets = []
    protected = set()
    for raw in raw_list:
        target = Path(raw)
        if '..' in target.parts:
            raise ValueError('shortcut_unreadable')
        try:
            _check_no_link_ancestors(target)
            resolved = target.resolve(strict=True)
            rel = resolved.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise ValueError('shortcut_unreadable') from exc
        if len(rel.parts) < 2:
            raise ValueError('shortcut_unreadable')
        install_dir = resolved_root / rel.parts[0] / rel.parts[1]
        if install_dir not in install_set:
            raise ValueError('shortcut_unreadable')
        resolved_targets.append(resolved)
        protected.add(install_dir)
    return tuple(sorted(set(resolved_targets))), protected


def _inventory_time(install):
    try:
        marker = (install / _INVENTORY_NAME).lstat()
    except FileNotFoundError:
        return None
    if _is_link(marker):
        raise ValueError('unsafe_link')
    return marker.st_mtime_ns if stat.S_ISREG(marker.st_mode) else None


def plan_payload_cleanup(payload_root, current_version, *, current_install=None, shortcut_targets=None):
    """Keep running install, shortcut targets and newest complete rollback install; refuse unsafe trees."""
    return _plan_payload_cleanup(payload_root, current_version, current_install, shortcut_targets, None)


def _plan_payload_cleanup(payload_root, current_version, current_install, shortcut_targets, candidate_to_check):
    if '..' in Path(payload_root).parts:
        return CleanupPlan(Path(payload_root), current_version, reason='invalid_root')
    root = Path(os.path.abspath(payload_root))
    try:
        current = parse_version(current_version)
        local = os.environ.get('LOCALAPPDATA')
        if local and root.resolve().is_relative_to((Path(local) / 'MarkAuto').resolve()):
            raise ValueError('user_workspace')
        _check_no_link_ancestors(root)
        resolved = root.resolve(strict=True)
        if not root.is_dir() or resolved != root:
            raise ValueError('invalid_root')
        versions = {}
        children = sorted(root.iterdir())
        for child in children:
            version = parse_version(child.name)
            if version in versions:
                raise ValueError('ambiguous_version')
            versions[version] = child
        if current not in versions or versions[current].name != current_version:
            raise ValueError('missing_current')
        identities = []
        if candidate_to_check is None:
            _inspect(root, resolved, identities)
        version_installs = {}
        complete = {}
        install_set = set()
        for version, v_dir in sorted(versions.items()):
            directory = v_dir.lstat()
            if _is_link(directory):
                raise ValueError('unsafe_link')
            if not stat.S_ISDIR(directory.st_mode):
                raise ValueError('invalid_version_directory')
            attempts = sorted(v_dir.iterdir())
            for attempt in attempts:
                info = attempt.lstat()
                if _is_link(info):
                    raise ValueError('unsafe_link')
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError('invalid_install_directory')
                _valid_install_name(attempt.name)
                stamp = _inventory_time(attempt)
                if stamp is not None:
                    complete[attempt] = (version, stamp)
                install_set.add(attempt)
            version_installs[version] = attempts
        current_vdir = versions[current]
        current_attempts = version_installs[current]
        if current_install is not None:
            if '..' in Path(current_install).parts:
                raise ValueError('invalid_current_install')
            running = Path(os.path.abspath(current_install))
            if running.resolve(strict=True) != running or running.parent != current_vdir or running not in current_attempts:
                raise ValueError('missing_current_install')
        else:
            if not current_attempts:
                raise ValueError('missing_current_install')
            if len(current_attempts) > 1:
                raise ValueError('ambiguous_current_install')
            running = current_attempts[0]
        resolved_shortcuts = ()
        shortcut_installs = set()
        if current_install is not None or shortcut_targets is not None:
            resolved_shortcuts, shortcut_installs = _resolve_shortcut_installs(shortcut_targets, resolved, install_set)
        kept = {running} | shortcut_installs
        rollback_pool = [
            (version, mtime_ns, attempt.name, attempt)
            for attempt, (version, mtime_ns) in complete.items()
            if attempt != running and version <= current
        ]
        if rollback_pool:
            kept.add(max(rollback_pool)[3])
        elif (
            current_install is None
            and shortcut_targets is None
            and not complete
            and all(len(attempts) == 1 for attempts in version_installs.values())
        ):
            older = [version for version in versions if version < current]
            if older:
                kept.add(version_installs[max(older)][0])
        candidates = []
        incomplete = []
        for version, v_dir in sorted(versions.items()):
            attempts = version_installs[version]
            unkept = [attempt for attempt in attempts if attempt not in kept]
            if not unkept:
                continue
            if current_install is None and shortcut_targets is None and len(unkept) == len(attempts):
                candidates.append(v_dir)
                if any(attempt not in complete for attempt in attempts):
                    incomplete.append(v_dir)
            else:
                for attempt in unkept:
                    candidates.append(attempt)
                    if attempt not in complete:
                        incomplete.append(attempt)
        if candidate_to_check is not None and candidate_to_check in candidates:
            _inspect(candidate_to_check, resolved, identities)
        reclaimable = _subtree_bytes(candidates, resolved, identities)
        return CleanupPlan(
            root,
            current_version,
            tuple(candidates),
            identities=tuple(identities),
            incomplete=tuple(incomplete),
            reclaimable_bytes=reclaimable,
            current_install=running if current_install is not None else None,
            shortcut_targets=resolved_shortcuts,
        )
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else 'filesystem_error'
        return CleanupPlan(root, current_version, reason=reason)


def execute_payload_cleanup(plan, *, shortcut_targets=None):
    """Delete only an unchanged, valid plan; stop on the first rmtree error."""
    if not isinstance(plan, CleanupPlan) or plan.reason:
        return CleanupResult(reason=getattr(plan, 'reason', '') or 'invalid_plan')
    targets_arg = shortcut_targets if shortcut_targets is not None else (plan.shortcut_targets or None)
    fresh = plan_payload_cleanup(plan.root, plan.current_version, current_install=plan.current_install, shortcut_targets=targets_arg)
    if fresh != plan:
        return CleanupResult(reason=fresh.reason or 'plan_changed')
    deleted = []
    current_vdir = plan.root / plan.current_version

    def stop_on_error(function, path, error):
        raise error[1]

    for index, candidate in enumerate(plan.candidates):
        # Recompute protection for all installs, but walk only the tree about to be removed.
        check = _plan_payload_cleanup(plan.root, plan.current_version, plan.current_install, targets_arg, candidate)
        rel = str(candidate.relative_to(plan.root))
        expected = tuple(row for row in plan.identities if row[0] == rel or row[0].startswith(rel + os.sep))
        valid_parent = candidate.parent == plan.root or candidate.parent.parent == plan.root
        if (
            check.reason
            or check.candidates != plan.candidates[index:]
            or check.shortcut_targets != plan.shortcut_targets
            or check.identities != expected
            or not valid_parent
            or candidate == current_vdir
            or candidate == plan.current_install
        ):
            return CleanupResult(tuple(deleted), check.reason or 'plan_changed')
        try:
            # Legacy candidates can be whole versions. Invalidate every install first.
            installs = candidate.iterdir() if candidate.parent == plan.root else (candidate,)
            for install in installs:
                (install / _INVENTORY_NAME).unlink(missing_ok=True)
            shutil.rmtree(candidate, onerror=stop_on_error)
        except (OSError, ValueError):
            return CleanupResult(tuple(deleted), 'delete_failed')
        deleted.append(candidate)
        if candidate.parent != plan.root and candidate.parent != current_vdir:
            try:
                if candidate.parent.is_dir() and not any(candidate.parent.iterdir()):
                    candidate.parent.rmdir()
            except OSError:
                pass
    return CleanupResult(tuple(deleted))
