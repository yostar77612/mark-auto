"""Full local combinations for A03, H04 and R02; no production edits or mocks."""

from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

import test_trading_application as support
from quantlab.trading.adapters.simulated.broker import FaultPlan
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import StrategyForm, UiAction
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.events import poll_events
from quantlab.trading.application.workflows import execute_day, fill_local_pending, mark_risk, step
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.build import create_engine


D = Decimal


class _OwnedWindowsCrashFixture:
    """Windows venv redirector only; no external process or production API.

    A private, unnamed Job is assigned to the exact suspended Popen launcher
    before its sole initial thread resumes. A marker never authorizes a PID
    by itself: the retained launcher and actual child handles, images, direct
    ancestry, creation times, and membership of this very Job must agree.
    """

    CREATE_SUSPENDED = 0x00000004
    _QUERY = 0x1000
    _SYNC = 0x00100000
    _TERMINATE = 0x0001

    @staticmethod
    def _path(value):
        return os.path.normcase(os.path.normpath(str(value)))

    @classmethod
    def required(cls):
        if os.name != 'nt':
            return False
        base = getattr(sys, '_base_executable', sys.executable)
        if cls._path(sys.executable) == cls._path(base):
            return False
        # A symlink/hardlink directly naming the same executable is the
        # original single-process case, not a proven redirector.
        return not os.path.samefile(sys.executable, base)

    @staticmethod
    def _need(condition, message):
        if not condition:
            raise AssertionError('owned Windows crash fixture: ' + message)

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        self.c, self.w = c, w
        self.kernel = c.WinDLL('kernel32', use_last_error=True)
        self.job = self.launcher = self.target = self.support = None
        self.assigned = False
        self.launcher_identity = self.target_identity = self.support_identity = None
        self.support_bound = False
        self.terminated = False
        self.evidence = None
        self.launcher_image = self._path(Path(sys.executable).resolve(strict=True))
        self.base_image = self._path(Path(sys._base_executable).resolve(strict=True))
        self._need(self.launcher_image != self.base_image and sys.prefix != sys.base_prefix, 'unproved venv redirector')
        self._need(self._path((Path(sys.prefix) / 'Scripts' / 'python.exe').resolve(strict=True)) == self.launcher_image, 'unexpected venv executable')
        self._need(self._path((Path(sys.base_prefix) / 'python.exe').resolve(strict=True)) == self.base_image, 'unexpected base executable')

        class Basic(c.Structure):
            _fields_ = [
                ('PerProcess', c.c_int64),
                ('PerJob', c.c_int64),
                ('LimitFlags', w.DWORD),
                ('MinWorkingSet', c.c_size_t),
                ('MaxWorkingSet', c.c_size_t),
                ('ActiveProcessLimit', w.DWORD),
                ('Affinity', c.c_size_t),
                ('PriorityClass', w.DWORD),
                ('SchedulingClass', w.DWORD),
            ]

        class Io(c.Structure):
            _fields_ = [
                (name, c.c_uint64)
                for name in (
                    'ReadOperationCount',
                    'WriteOperationCount',
                    'OtherOperationCount',
                    'ReadTransferCount',
                    'WriteTransferCount',
                    'OtherTransferCount',
                )
            ]

        class Limits(c.Structure):
            _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', Io)] + [
                (name, c.c_size_t) for name in ('ProcessMemoryLimit', 'JobMemoryLimit', 'PeakProcessMemoryUsed', 'PeakJobMemoryUsed')
            ]

        class JobPids(c.Structure):
            _fields_ = [('assigned', w.DWORD), ('listed', w.DWORD), ('ids', c.c_size_t * 16)]

        class ProcessEntry(c.Structure):
            _fields_ = [
                ('dwSize', w.DWORD),
                ('cntUsage', w.DWORD),
                ('th32ProcessID', w.DWORD),
                ('th32DefaultHeapID', c.c_size_t),
                ('th32ModuleID', w.DWORD),
                ('cntThreads', w.DWORD),
                ('th32ParentProcessID', w.DWORD),
                ('pcPriClassBase', w.LONG),
                ('dwFlags', w.DWORD),
                ('szExeFile', w.WCHAR * 260),
            ]

        class ThreadEntry(c.Structure):
            _fields_ = [
                ('dwSize', w.DWORD),
                ('cntUsage', w.DWORD),
                ('th32ThreadID', w.DWORD),
                ('th32OwnerProcessID', w.DWORD),
                ('tpBasePri', w.LONG),
                ('tpDeltaPri', w.LONG),
                ('dwFlags', w.DWORD),
            ]

        self.Limits = Limits
        self.JobPids, self.ProcessEntry, self.ThreadEntry = JobPids, ProcessEntry, ThreadEntry
        for name, result, args in (
            ('CreateJobObjectW', w.HANDLE, (w.LPVOID, w.LPCWSTR)),
            ('SetInformationJobObject', w.BOOL, (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)),
            ('AssignProcessToJobObject', w.BOOL, (w.HANDLE, w.HANDLE)),
            ('QueryInformationJobObject', w.BOOL, (w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPVOID)),
            ('IsProcessInJob', w.BOOL, (w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))),
            ('GetCurrentProcess', w.HANDLE, ()),
            ('GetSystemDirectoryW', w.UINT, (w.LPWSTR, w.UINT)),
            ('GetProcessId', w.DWORD, (w.HANDLE,)),
            ('GetProcessTimes', w.BOOL, (w.HANDLE,) + (c.POINTER(w.FILETIME),) * 4),
            ('QueryFullProcessImageNameW', w.BOOL, (w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))),
            ('CreateToolhelp32Snapshot', w.HANDLE, (w.DWORD, w.DWORD)),
            ('Process32FirstW', w.BOOL, (w.HANDLE, c.POINTER(ProcessEntry))),
            ('Process32NextW', w.BOOL, (w.HANDLE, c.POINTER(ProcessEntry))),
            ('Thread32First', w.BOOL, (w.HANDLE, c.POINTER(ThreadEntry))),
            ('Thread32Next', w.BOOL, (w.HANDLE, c.POINTER(ThreadEntry))),
            ('OpenThread', w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)),
            ('GetProcessIdOfThread', w.DWORD, (w.HANDLE,)),
            ('GetThreadId', w.DWORD, (w.HANDLE,)),
            ('ResumeThread', w.DWORD, (w.HANDLE,)),
            ('OpenProcess', w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)),
            ('TerminateProcess', w.BOOL, (w.HANDLE, w.UINT)),
            ('TerminateJobObject', w.BOOL, (w.HANDLE, w.UINT)),
            ('WaitForSingleObject', w.DWORD, (w.HANDLE, w.DWORD)),
            ('GetExitCodeProcess', w.BOOL, (w.HANDLE, c.POINTER(w.DWORD))),
            ('CloseHandle', w.BOOL, (w.HANDLE,)),
        ):
            function = getattr(self.kernel, name)
            function.restype, function.argtypes = result, args

        # Exactly the native system-console executable, not an executable
        # basename, PATH search, or environment-controlled Windows directory.
        system_directory = c.create_unicode_buffer(32768)
        count = self.kernel.GetSystemDirectoryW(system_directory, len(system_directory))
        self._need(0 < count < len(system_directory) and Path(system_directory.value).is_absolute(), 'native system directory unknown')
        self.console_image = self._path(Path(system_directory.value) / 'conhost.exe')
        self._need(self.console_image not in (self.launcher_image, self.base_image), 'ambiguous console image')

        # Non-inherited, unnamed dedicated job: no lookup or attachment to an
        # arbitrary job; no breakaway flag. Failure cannot start the driver.
        self.job = self.kernel.CreateJobObjectW(None, None)
        self._need(bool(self.job), 'cannot create private Job')
        try:
            limits = Limits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            self._need(self.kernel.SetInformationJobObject(self.job, 9, c.byref(limits), c.sizeof(limits)), 'cannot set private Job limits')
            self._check_job_limits()
            self.test_identity = self._identity(self.kernel.GetCurrentProcess())
            self._need(
                self.test_identity[0] == os.getpid() and self.test_identity[1] == self.base_image and self.test_identity[3] == 0,
                'current test is not the expected actual venv base process',
            )
        except BaseException:
            try:
                closed = self.kernel.CloseHandle(self.job)
            finally:
                self.job = None
            self._need(closed, 'initializer private Job close failed')
            raise

    def _check_job_limits(self):
        k, c = self.kernel, self.c
        installed = self.Limits()
        self._need(k.QueryInformationJobObject(self.job, 9, c.byref(installed), c.sizeof(installed), None), 'actual private Job limits unavailable')
        # Require the installed flags, not merely the requested flags. Neither
        # BREAKAWAY_OK nor SILENT_BREAKAWAY_OK (nor other limits) is authorized.
        self._need(installed.BasicLimitInformation.LimitFlags == 0x2000, 'private Job limits changed or breakaway possible')

    def start(self, command):
        # Exact original argv, ordinary stdin/out/err and inherited environment.
        # Retain the original native Popen handle; suspend only its initial thread.
        self.launcher = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW | self.CREATE_SUSPENDED,
        )
        return self.launcher

    @property
    def launcher_handle(self):
        return int(self.launcher._handle)

    @staticmethod
    def _ft(value):
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    def _identity(self, handle):
        k, c, w = self.kernel, self.c, self.w
        pid = k.GetProcessId(handle)
        size = w.DWORD(32768)
        image = c.create_unicode_buffer(size.value)
        times = [w.FILETIME() for _ in range(4)]
        self._need(pid and k.QueryFullProcessImageNameW(handle, 0, image, c.byref(size)), 'cannot read retained process identity')
        self._need(k.GetProcessTimes(handle, *[c.byref(value) for value in times]), 'cannot read process creation/exit')
        return (pid, self._path(image.value), self._ft(times[0]), self._ft(times[1]))

    def _member(self, handle):
        flag = self.w.BOOL()
        self._need(self.kernel.IsProcessInJob(handle, self.job, self.c.byref(flag)) and flag.value, 'handle not in this private Job')

    def _members(self):
        k, c = self.kernel, self.c
        data = self.JobPids()
        self._need(k.QueryInformationJobObject(self.job, 3, c.byref(data), c.sizeof(data), None), 'private Job membership unavailable')
        self._need(data.assigned == data.listed <= 16, 'ambiguous private Job membership')
        members = tuple(int(pid) for pid in data.ids[: data.listed])
        self._need(len(set(members)) == len(members) and all(pid > 0 for pid in members), 'invalid private Job members')
        return set(members)

    def _snapshot(self, flag, entry_type, first, next_, project):
        k, c = self.kernel, self.c
        snapshot = k.CreateToolhelp32Snapshot(flag, 0)
        self._need(bool(snapshot) and snapshot != self.w.HANDLE(-1).value, 'process/thread ancestry unavailable')
        try:
            entry = entry_type()
            entry.dwSize = c.sizeof(entry)
            ok = getattr(k, first)(snapshot, c.byref(entry))
            self._need(ok, 'empty process/thread census')
            rows = []
            while ok:
                rows.append(project(entry))
                ok = getattr(k, next_)(snapshot, c.byref(entry))
            self._need(c.get_last_error() == 18, 'incomplete process/thread census')  # ERROR_NO_MORE_FILES
            return rows
        finally:
            self._need(k.CloseHandle(snapshot), 'process/thread census handle close failed')

    def _parents(self):
        rows = self._snapshot(2, self.ProcessEntry, 'Process32FirstW', 'Process32NextW', lambda e: (int(e.th32ProcessID), int(e.th32ParentProcessID)))
        parents = dict(rows)
        self._need(len(parents) == len(rows), 'ambiguous process census')
        return parents

    def _threads(self, pid):
        rows = self._snapshot(4, self.ThreadEntry, 'Thread32First', 'Thread32Next', lambda e: (int(e.th32ThreadID), int(e.th32OwnerProcessID)))
        return [tid for tid, owner in rows if owner == pid]

    def resume(self, deadline):
        k = self.kernel
        self._need(time.monotonic() < deadline and self.launcher.poll() is None, 'launcher not live inside original 15s cap')
        ident = self._identity(self.launcher_handle)
        self._need(
            ident[0] == self.launcher.pid
            and ident[1] == self.launcher_image
            and ident[3] == 0
            and ident[2] >= self.test_identity[2]
            and self._parents().get(ident[0]) == os.getpid(),
            'unproved retained launcher',
        )
        # Assignment MUST occur before the suspended launcher starts; if nested
        # Job assignment is unsupported, refuse instead of starting unowned work.
        self._need(k.AssignProcessToJobObject(self.job, self.launcher_handle), 'cannot assign private Job')
        self.assigned = True
        self._member(self.launcher_handle)
        self._need(self._members() == {ident[0]}, 'unexpected member before resume')
        self.launcher_identity = ident
        threads = self._threads(ident[0])
        self._need(len(threads) == 1, 'not exactly one suspended initial thread')
        thread = k.OpenThread(0x0002 | 0x0800, False, threads[0])  # SUSPEND_RESUME | QUERY_LIMITED_INFORMATION
        self._need(bool(thread), 'cannot open initial thread')
        try:
            self._need(
                k.GetThreadId(thread) == threads[0]
                and k.GetProcessIdOfThread(thread) == ident[0]
                and self._threads(ident[0]) == threads
                and self._identity(self.launcher_handle) == ident
                and time.monotonic() < deadline,
                'initial thread identity changed',
            )
            self._member(self.launcher_handle)
            self._check_job_limits()
            self._need(
                time.monotonic() < deadline and self._members() == {ident[0]} and k.ResumeThread(thread) == 1, 'initial thread was not uniquely suspended'
            )
        finally:
            self._need(k.CloseHandle(thread), 'initial thread handle close failed')
        self._need(time.monotonic() < deadline, 'resume exceeded original 15s cap')

    def _support_member(self, support_ids, launcher, actual, *, capture=False):
        # The observed redirector has at most one additional direct console
        # child. Capture only once, with QUERY/SYNC rights; never obtain a
        # support-process termination handle or allow a later new identity.
        self._need(len(support_ids) <= 1, 'multiple support members')
        if capture:
            self._need(not self.support_bound and self.support is None, 'support identity already captured')
            self.support_bound = True
            if not support_ids:
                return
            pid = next(iter(support_ids))
            k = self.kernel
            handle = k.OpenProcess(self._QUERY | self._SYNC, False, pid)
            self._need(bool(handle), 'cannot retain owned console query handle')
            try:
                self._member(handle)  # Same actual Job before image/time reads.
                ident = self._identity(handle)
                self._need(
                    ident[0] == pid and ident[1] == self.console_image and ident[3] == 0 and launcher[2] <= ident[2] <= actual[2],
                    'unproved owned console child',
                )
                self._member(handle)
                self._need(self._identity(handle) == ident, 'console identity changed during capture')
                self.support, self.support_identity = handle, ident
                handle = None
            finally:
                if handle:
                    self._need(k.CloseHandle(handle), 'console query handle close failed')
        self._need(self.support_bound, 'initial support identity not captured')
        if self.support is None:
            self._need(not support_ids and self.support_identity is None, 'new unproved support member')
            return
        ident = self.support_identity
        self._need(ident is not None and support_ids == {ident[0]}, 'console member missing or changed')
        self._member(self.support)
        self._need(
            self._identity(self.support) == ident and ident[1] == self.console_image and ident[3] == 0 and launcher[2] <= ident[2] <= actual[2],
            'retained console identity changed',
        )

    def _expected_members(self):
        self._need(self.support_bound, 'initial support identity unknown')
        members = {self.launcher_identity[0], self.target_identity[0]}
        if self.support_identity is not None:
            members.add(self.support_identity[0])
        return members

    def _validate_target(self, handle, pid, *, capture_support=False):
        self._need(self.assigned and self.launcher.poll() is None and pid != self.launcher.pid, 'missing live distinct launcher/driver')
        self._member(self.launcher_handle)
        self._member(handle)  # Handle-level membership before any process image/time read.
        l = self._identity(self.launcher_handle)
        actual = self._identity(handle)
        members = self._members()
        parents = self._parents()
        self._need(l == self.launcher_identity and l[3] == 0 and l[0] == self.launcher.pid and parents.get(l[0]) == os.getpid(), 'launcher identity changed')
        self._need(
            actual[0] == pid and actual[1] == self.base_image and actual[3] == 0 and l[2] <= actual[2], 'marker does not identify a live actual base process'
        )
        required = {l[0], pid}
        support_ids = members - required
        direct = {p for p, parent in parents.items() if parent == l[0]}
        self._need(
            required <= members and len(support_ids) <= 1 and parents.get(pid) == l[0] and direct == ({pid} | support_ids),
            'not a unique actual target plus optional owned console in the private Job',
        )
        # Any extra Job member must be a direct launcher child already in
        # the Job list. An outside direct child or a second child fails above.
        self._support_member(support_ids, l, actual, capture=capture_support)
        self._member(handle)
        self._member(self.launcher_handle)
        self._support_member(support_ids, l, actual)
        parents_after = self._parents()
        self._need(
            self._identity(handle) == actual
            and self._identity(self.launcher_handle) == l
            and self._members() == members
            and parents_after.get(l[0]) == os.getpid()
            and {p for p, parent in parents_after.items() if parent == l[0]} == direct,
            'process identity, ancestry or private Job changed during observation',
        )
        return actual

    def identify(self, pid, deadline):
        self._need(
            type(pid) is int and pid > 0 and pid != os.getpid() and pid != self.launcher.pid and self.target is None and time.monotonic() < deadline,
            'invalid/stale marker PID',
        )
        self._need(pid in self._members() and self._parents().get(pid) == self.launcher.pid, 'marker PID not a candidate owned direct child')
        k = self.kernel
        # First hold a query/synchronize-only handle. No termination authority is
        # obtained for a candidate whose actual membership/identity was uncertain.
        read_handle = k.OpenProcess(self._QUERY | self._SYNC, False, pid)
        self._need(bool(read_handle), 'cannot open marker process')
        kill_handle = None
        try:
            expected = self._validate_target(read_handle, pid, capture_support=True)
            kill_handle = k.OpenProcess(self._QUERY | self._SYNC | self._TERMINATE, False, pid)
            self._need(bool(kill_handle), 'cannot retain actual driver termination handle')
            self._need(
                self._validate_target(kill_handle, pid) == expected and self._validate_target(read_handle, pid) == expected and time.monotonic() < deadline,
                'marker target changed before retaining handle',
            )
            self.target, self.target_identity = kill_handle, expected
            kill_handle = None
        finally:
            # Always attempt both closes, even when the first check fails.
            try:
                kill_closed = not kill_handle or k.CloseHandle(kill_handle)
            finally:
                read_closed = k.CloseHandle(read_handle)
            self._need(kill_closed and read_closed, 'temporary driver handle close failed')

    def kill_actual(self):
        self._need(self.target is not None and self.target_identity is not None and not self.terminated, 'no retained actual crash target')
        self._need(self._validate_target(self.target, self.target_identity[0]) == self.target_identity, 'retained crash target changed')
        members = self._members()
        self._need(members == self._expected_members(), 'changed private Job before termination')
        self._member(self.target)
        self._member(self.launcher_handle)
        self._support_member(members - {self.launcher_identity[0], self.target_identity[0]}, self.launcher_identity, self.target_identity)
        self.members_at_kill = sorted(members)
        # Exactly the actual base process at the synthetic owned crash marker,
        # not merely the logical redirector, and never a PID-only termination.
        self._need(self.kernel.TerminateProcess(self.target, 1), 'actual parent-issued OS termination failed')
        self.terminated = True

    def _clear_known_console(self, initial_members, deadline, observation):
        # E06 only: the first original immediate sample is retained. No
        # other private Job member, later new identity, or general Job drain
        # is admitted. The support handle was opened QUERY/SYNC-only and
        # proved as the sole optional console immediately before actual kill.
        ident = self.support_identity
        self._need(
            self.support_bound
            and self.support is not None
            and ident is not None
            and ident[1] == self.console_image
            and ident[3] == 0
            and initial_members == {ident[0]}
            and set(self.members_at_kill) == self._expected_members()
            and ident[0] in self.members_at_kill,
            'not the pre-kill verified sole console member',
        )
        k, c, w = self.kernel, self.c, self.w

        def retained_exit():
            ts = [w.FILETIME() for _ in range(4)]
            self._need(
                k.GetProcessId(self.support) == ident[0] and k.GetProcessTimes(self.support, *[c.byref(value) for value in ts]) and self._ft(ts[0]) == ident[2],
                'retained console process identity changed',
            )
            return self._ft(ts[1])

        last = observation['original_checkpoint_monotonic']

        def remaining_budget():
            nonlocal last
            now = time.monotonic()
            self._need(last <= now <= deadline, 'original 5s budget exhausted or clock changed')
            last = now
            return deadline - now

        before = self._members()
        self._need(before <= initial_members, 'unproved private Job member changed after original checkpoint')
        remaining_budget()
        observation['private_job_members_before_console_wait'] = sorted(before)
        if before and retained_exit() == 0:
            flag = w.BOOL()
            self._need(k.IsProcessInJob(self.support, self.job, c.byref(flag)), 'console handle membership unavailable')
            if flag.value:
                current = self._members()
                self._need(current <= initial_members, 'extra or changed private Job member')
                if current:
                    # Use the retained exact owned handle, never reopen a PID.
                    # Its immutable PID/creation and previous exact image
                    # were proved before actual target termination.
                    retained_exit()
                    remaining = remaining_budget()
                    self._need(remaining > 0, 'original 5s budget exhausted before console natural clearance')
                    milliseconds = int(remaining * 1000)
                    observation['console_wait_call_monotonic'] = last
                    observation['console_wait_timeout_ms'] = milliseconds
                    observation['console_wait_used'] = True
                    self._need(k.WaitForSingleObject(self.support, milliseconds) == 0, 'owned console did not naturally exit inside original 5s')
            else:
                # It may have naturally exited between direct census, retained
                # time read and membership query. Prove that exact exit and
                # EMPTY same Job, never allow a live nonmember or unknown.
                self._need(retained_exit() > 0 and not self._members(), 'unproved live or foreign console handle')
        members_after = self._members()
        observation['private_job_members_after_console_clearance'] = sorted(members_after)
        self._need(not members_after, 'same private Job not empty within original 5s after console clearance')
        remaining_budget()
        observation['console_clearance_final_monotonic'] = last
        return members_after

    def wait_nonzero(self, deadline):
        self._need(self.terminated, 'actual crash termination not issued')
        k, c, w = self.kernel, self.c, self.w
        remaining = deadline - time.monotonic()
        self._need(remaining > 0 and k.WaitForSingleObject(self.target, int(remaining * 1000)) == 0, 'actual child did not exit inside the original 5s cap')
        status = w.DWORD()
        self._need(k.GetExitCodeProcess(self.target, c.byref(status)) and status.value not in (0, 259), 'actual child nonzero exit unproved')
        # Retain the already proved target handle; querying an exited image
        # is unnecessary (and not supported on all Windows versions).
        times = [w.FILETIME() for _ in range(4)]
        self._need(
            k.GetProcessId(self.target) == self.target_identity[0]
            and k.GetProcessTimes(self.target, *[c.byref(value) for value in times])
            and self._ft(times[0]) == self.target_identity[2]
            and self._ft(times[1]) > 0,
            'actual child exit time unproved',
        )
        # Both waits consume one original 5s budget, not 5s each.
        remaining = deadline - time.monotonic()
        self._need(remaining > 0, 'original 5s budget exhausted')
        code = self.launcher.wait(timeout=remaining)
        # Preserve the original immediate count after actual + launcher wait.
        # Zero follows the original path; only the narrowly approved exact
        # retained console residue can use the remaining ORIGINAL deadline.
        initial_members = self._members()
        initial_at = time.monotonic()
        members_after = initial_members
        observation = {
            'original_deadline_monotonic': deadline,
            'original_checkpoint_monotonic': initial_at,
            'private_job_members_at_original_checkpoint': sorted(initial_members),
            'original_immediate_job_count': len(initial_members),
            'original_remaining_at_checkpoint_seconds': deadline - initial_at,
            'actual_exit_code': status.value,
            'launcher_exit_code': code,
            'console_wait_used': False,
            'console_wait_timeout_ms': None,
        }
        self.wait_observation = observation
        try:
            self._need(code != 0 and initial_at <= deadline, 'launcher nonzero/empty private Job unproved')
            if initial_members:
                members_after = self._clear_known_console(initial_members, deadline, observation)
            console = None
            if self.support is not None:
                # Whether immediately absent or naturally cleared in the original
                # budget, prove exit using the original query/sync-only handle.
                # No support termination, no renewed deadline or further wait.
                console_status = w.DWORD()
                console_times = [w.FILETIME() for _ in range(4)]
                ident = self.support_identity
                self._need(
                    k.GetProcessId(self.support) == ident[0]
                    and k.GetExitCodeProcess(self.support, c.byref(console_status))
                    and console_status.value != 259
                    and k.GetProcessTimes(self.support, *[c.byref(value) for value in console_times])
                    and self._ft(console_times[0]) == ident[2]
                    and self._ft(console_times[1]) > 0
                    and time.monotonic() <= deadline
                    and not self._members(),
                    'owned console natural exit unproved inside original 5s',
                )
                if initial_members:
                    proof_at = time.monotonic()
                    self._need(
                        observation['console_clearance_final_monotonic'] <= proof_at <= deadline, 'console exit proof exceeded original 5s or clock changed'
                    )
                    observation['console_exit_proof_monotonic'] = proof_at
                console = {
                    'pid': ident[0],
                    'image': ident[1],
                    'creation_filetime': ident[2],
                    'exit_filetime': self._ft(console_times[1]),
                    'exit_code': console_status.value,
                    'query_only': True,
                }
            self.evidence = {
                'test_pid': self.test_identity[0],
                'test_creation_filetime': self.test_identity[2],
                'launcher_pid': self.launcher_identity[0],
                'launcher_image': self.launcher_identity[1],
                'launcher_creation_filetime': self.launcher_identity[2],
                'actual_pid': self.target_identity[0],
                'actual_image': self.target_identity[1],
                'actual_creation_filetime': self.target_identity[2],
                'actual_exit_filetime': self._ft(times[1]),
                'actual_exit_code': status.value,
                'launcher_exit_code': code,
                'optional_owned_console': console,
                'private_job_members_at_actual_kill': self.members_at_kill,
                'private_job_members_after_wait': sorted(members_after),
                'original_wait_observation': observation,
            }
        except BaseException:
            # Failure evidence only, including every later retained console
            # exit/identity/Job/deadline proof and evidence construction.
            # Keep the original exception and failure cleanup.
            try:
                print('OWNED_CRASH_WAIT_OBSERVATION_RED ' + json.dumps(observation, sort_keys=True))
            except BaseException:
                pass
            raise
        return code

    def close(self):
        if self.job is None:
            return
        k = self.kernel
        try:
            if self.launcher is not None:
                deadline = time.monotonic() + 5
                if self.assigned:
                    # Containment only after a failure; this cannot make any
                    # crash identity or acceptance assertion green.
                    if self._members():
                        self._need(k.TerminateJobObject(self.job, 1), 'owned failure containment failed')
                    if self.launcher.poll() is None:
                        self.launcher.wait(timeout=max(0.0, deadline - time.monotonic()))
                    while self._members() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self._need(not self._members(), 'owned failure cleanup did not drain')
                elif self.launcher.poll() is None:
                    # Assignment failed while launcher was still suspended:
                    # only this retained unstarted original Popen may be killed.
                    self.launcher.kill()
                    self.launcher.wait(timeout=max(0.0, deadline - time.monotonic()))
        finally:
            # Always attempt every close, even when another close fails.
            try:
                target_closed = not self.target or k.CloseHandle(self.target)
            finally:
                self.target = None
                try:
                    support_closed = not self.support or k.CloseHandle(self.support)
                finally:
                    self.support = None
                    try:
                        job_closed = k.CloseHandle(self.job)
                    finally:
                        self.job = None
            self._need(target_closed and support_closed and job_closed, 'owned handle cleanup failed')


class AcceptanceCombinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = support.ApplicationLifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    @property
    def engine(self):
        return self.fixture.engine

    def install_spec_data(self, spec) -> None:
        present = tuple(s for s in self.engine.catalog.instruments if s.instrument_id != spec.instrument_id)
        self.engine.catalog = Catalog((*present, spec))
        broker = self.engine.gateways['local-stock' if spec.market is Market.STOCK else 'local-futures']
        broker.instruments[spec.instrument_id] = spec

    def test_a03_data_only_new_stock_future_completes_shared_application_entry_and_exit(self) -> None:
        source = next(s for s in self.engine.catalog.instruments if s.market is Market.STOCK_FUTURE)
        added = replace(
            source,
            instrument_id='TAIFEX:2412F:202612',
            underlying='2412',
            version='A03-data-only-v1',
            source='LOCAL_SYNTHETIC_ACCEPTANCE_NOT_BROKER',
            margin=D('10000'),
        )
        self.install_spec_data(added)
        self.engine.history[added.instrument_id] = self.engine.history[source.instrument_id]
        current = self.engine.quotes[source.instrument_id]
        self.engine.quote(replace(current, instrument_id=added.instrument_id, source='LOCAL_SYNTHETIC_A03', sequence=self.engine.quote_count + 1))
        form = StrategyForm(
            'A03 added contract',
            Market.STOCK_FUTURE,
            HoldingKind.SWING,
            3,
            5,
            Side.BUY,
            added.instrument_id,
            'local-futures',
            Environment.LOCAL,
            D('30000'),
            D('0.02'),
            'BUY_AND_HOLD',
        )
        reference = self.fixture.command(UiAction.CREATE_STRATEGY, strategy=form).reference
        for action in (UiAction.VALIDATE, UiAction.RESEARCH, UiAction.DEPLOY):
            self.fixture.command(action, target_id=reference)
        order_id, _ = self.fixture.submit(reference)
        fill_local_pending(self.engine)
        position = next(p for p in self.engine.state.positions if p.lot_id == order_id)
        self.assertEqual((position.instrument_id, position.quantity), (added.instrument_id, 1))
        self.assertIs(self.engine.risk().fees, self.engine.fees)
        self.assertIn(added.instrument_id, {v.instrument_id for v in self.fixture.facade.snapshot().markets})
        for _ in range(3):
            step(self.engine, self.engine.history)
        exit_id = self.engine.exit_lot(position.lot_id)
        self.assertIsNotNone(exit_id)
        fill_local_pending(self.engine)
        self.assertEqual(next(p for p in self.engine.state.positions if p.lot_id == order_id).quantity, 0)
        self.assertEqual(next(o for o in self.engine.state.orders if o.order_id == exit_id).status, OrderStatus.FILLED)
        self.assertGreater(self.engine.state.costs, 0)

    def test_h04_session_close_exits_intraday_only_and_keeps_swing_on_same_account(self) -> None:
        # Explicit local fixture margins leave enough real simulated account cash
        # for both positions; neither the 100k pool nor risk limits are changed.
        for spec in tuple(self.engine.catalog.instruments):
            if spec.market in (Market.INDEX_FUTURE, Market.STOCK_FUTURE):
                self.install_spec_data(replace(spec, margin=D('10000'), version='H04-local-margin-v1', source='LOCAL_SYNTHETIC_MARGIN_NOT_BROKER'))
        swing_ref = self.fixture.deploy(Market.INDEX_FUTURE)
        day_ref = self.fixture.deploy(Market.STOCK_FUTURE, kind=HoldingKind.INTRADAY, max_days=0)
        swing_id, _ = self.fixture.submit(swing_ref, key='h04-swing')
        day_id, _ = self.fixture.submit(day_ref, key='h04-intraday')
        fill_local_pending(self.engine)
        self.assertEqual(len([p for p in self.engine.state.positions if p.quantity]), 2)
        self.assertEqual({p.account_ref for p in self.engine.state.positions}, {'local-futures'})
        self.engine.clock.current = self.engine.calendar.day_session(self.engine.state.trading_day).closes_at
        for quote in tuple(self.engine.quotes.values()):
            self.engine.quote(replace(quote, source_at=self.engine.clock.now(), received_at=self.engine.clock.now(), sequence=self.engine.quote_count + 1))
        execute_day(self.engine, self.engine.history, allow_entries=False)
        swing = next(p for p in self.engine.state.positions if p.lot_id == swing_id)
        intraday = next(p for p in self.engine.state.positions if p.lot_id == day_id)
        self.assertEqual(swing.quantity, 1)
        self.assertEqual(swing.policy.kind, HoldingKind.SWING)
        self.assertEqual(intraday.quantity, 0)
        self.assertEqual({o.plan.exit_lot_id for o in self.engine.state.orders if o.plan.reduce_only}, {day_id})

    def test_r02_unknown_entry_cancel_cannot_suppress_legal_protective_exit(self) -> None:
        future_ref = self.fixture.deploy(Market.INDEX_FUTURE)
        stock_ref = self.fixture.deploy()
        future_id, _ = self.fixture.submit(future_ref, key='r02-owned-future')
        fill_local_pending(self.engine)
        unknown_id, _ = self.fixture.submit(stock_ref, key='r02-unknown-stock', fault=FaultPlan(unknown_after_accept=True))
        unknown = next(o for o in self.engine.state.orders if o.order_id == unknown_id)
        self.assertEqual(unknown.status, OrderStatus.UNKNOWN)
        held_cash, held_risk = unknown.reservation.cash, unknown.reservation.risk
        self.assertGreater(held_cash, 0)
        future_lot = next(p for p in self.engine.state.positions if p.lot_id == future_id)
        current = self.engine.quotes[future_lot.instrument_id]
        price = current.last - D('1100')
        self.engine.quote(replace(current, bid=price, ask=price + D('1'), last=price, sequence=self.engine.quote_count + 1))
        mark_risk(self.engine)
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)
        self.assertTrue(self.engine.state.stopped)
        still_unknown = next(o for o in self.engine.state.orders if o.order_id == unknown_id)
        self.assertEqual((still_unknown.reservation.cash, still_unknown.reservation.risk), (held_cash, held_risk))
        exits = [o for o in self.engine.state.orders if o.plan.exit_lot_id == future_id]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].status, OrderStatus.ACCEPTED)
        exit_order = exits[0]
        spec = self.engine.catalog.resolve(exit_order.plan.instrument_id)
        fee = self.engine.fees.transaction(spec, exit_order.plan.side, exit_order.plan.limit_price, exit_order.plan.quantity)
        self.engine.simulation.fill('local-futures', exit_order.order_id, exit_order.plan.quantity, exit_order.plan.limit_price, fee)
        self.engine.simulation.persist_remote()
        self.assertEqual(self.engine.gateways['local-futures'].remote_state.orders[exit_order.order_id].status, OrderStatus.FILLED)
        self.engine.gateways['local-stock'].connect('local-simulation', Environment.LOCAL)
        poll_events(self.engine)
        self.assertEqual(next(p for p in self.engine.state.positions if p.lot_id == future_id).quantity, 0)
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)

    def test_e06_parent_os_kill_before_submit_and_after_remote_accept_preserves_unknown(self) -> None:
        fixtures = []
        children = []
        records = []
        windows_targets = []
        redirector = _OwnedWindowsCrashFixture.required()
        driver = Path(__file__).with_name('trading_crash_driver.py')
        try:
            for phase in ('before-submit', 'after-accept'):
                fixture = support.ApplicationLifecycleTests()
                fixture.setUp()
                fixtures.append(fixture)
                fixture.deploy()
                root = fixture.root / 'platform'
                marker = fixture.root / 'crash-ready.json'
                fixture.close_engine()
                if redirector:
                    target = _OwnedWindowsCrashFixture()
                    windows_targets.append(target)
                    child = target.start([sys.executable, str(driver), str(root), phase, str(marker)])
                else:
                    child = subprocess.Popen(
                        [sys.executable, str(driver), str(root), phase, str(marker)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    )
                children.append(child)
                deadline = time.monotonic() + 15
                if redirector:
                    target.resume(deadline)
                while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), f'owned crash driver failed at {phase}; exit={child.poll()}')
                record = json.loads(marker.read_text(encoding='utf-8'))
                if redirector:
                    self.assertEqual(record['phase'], phase)
                    target.identify(record['pid'], deadline)
                else:
                    self.assertEqual(record['pid'], child.pid)
                self.assertEqual(record['local_status'], 'SUBMITTING')
                self.assertEqual(record['remote_orders'], 0 if phase == 'before-submit' else 1)
                records.append(record)
            if redirector:
                for target in windows_targets:
                    target.kill_actual()  # Actual parent-issued OS termination, never os._exit.
                for target in windows_targets:
                    self.assertNotEqual(target.wait_nonzero(time.monotonic() + 5), 0)
            else:
                for child in children:
                    child.kill()  # Actual parent-issued OS termination, never os._exit.
                for child in children:
                    self.assertNotEqual(child.wait(timeout=5), 0)
            for fixture in fixtures:
                with self.assertRaises(DomainError) as refused:
                    create_engine(fixture.root / 'platform')
                self.assertEqual(refused.exception.code, 'ownership_conflict')
            started = time.monotonic()
            waiting = list(zip(fixtures, records))
            while waiting and time.monotonic() - started < 35:
                self._recover_killed(waiting)
                if waiting:
                    time.sleep(0.2)
            self.assertFalse(waiting, 'real lease did not expire within the 35 second bound')
            print('OS_CRASH_EVIDENCE ' + json.dumps({'lease_wait_seconds': time.monotonic() - started, 'scenarios': records}, sort_keys=True))
            if redirector:
                # Only publish test-local identity evidence after the original
                # lease/recovery assertions, never delay the crash boundary.
                print(
                    'OWNED_CRASH_PROCESS_EVIDENCE '
                    + json.dumps([{'phase': record['phase'], **target.evidence} for record, target in zip(records, windows_targets)], sort_keys=True)
                )
        finally:
            if redirector:
                # Close every privately owned scope, even if one containment
                # fails; original fixture teardown still follows owned drain.
                cleanup_errors = []
                for target in windows_targets:
                    try:
                        target.close()
                    except Exception as error:
                        cleanup_errors.append(error)
                if cleanup_errors:
                    raise RuntimeError('owned Windows crash fixture cleanup failed') from cleanup_errors[0]
                for fixture in fixtures:
                    fixture.tearDown()
            else:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
                for fixture in fixtures:
                    fixture.tearDown()

    def _recover_killed(self, waiting) -> None:
        for fixture, record in tuple(waiting):
            try:
                engine = create_engine(fixture.root / 'platform')
            except DomainError as exc:
                if exc.code != 'ownership_conflict':
                    raise
                continue
            fixture.engine, fixture.facade = engine, LocalFacade(engine)
            order = engine.state.orders[0]
            self.assertEqual(order.status, OrderStatus.UNKNOWN)
            self.assertTrue(engine.state.stopped)
            self.assertFalse(engine.state.reconciled)
            self.assertEqual(order.reservation.cash, D(record['reserved_cash']))
            self.assertEqual(order.reservation.risk, D(record['reserved_risk']))
            broker = engine.gateways['local-stock']
            self.assertEqual(len(broker.remote_state.orders), record['remote_orders'])
            self.assertEqual(broker.submission_count, 0)
            fixture.command(UiAction.RECONCILE, accepted=record['phase'] == 'after-accept')
            expected = OrderStatus.ACCEPTED if record['phase'] == 'after-accept' else OrderStatus.UNKNOWN
            self.assertEqual(engine.state.orders[0].status, expected)
            self.assertTrue(engine.state.stopped)
            self.assertEqual(broker.submission_count, 0)
            record.update(recovered_status=expected.value, resubmitted=0, startup_stopped=True)
            waiting.remove((fixture, record))


if __name__ == '__main__':
    unittest.main()
