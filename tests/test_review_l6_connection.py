"""Offline acceptance for startup and explicit OAuth refresh."""

from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from desktop_app.features.assistant import states
from desktop_app.features.assistant.connection_presenter import ConnectionController
from quantlab.assistant.adapters.chatgpt import auth, connection_worker, identity, vault
from quantlab.assistant.application import connection_controller
from quantlab.assistant.application.connection_contracts import ConnectionRequest
from quantlab.assistant.domain.auth_protocol import ISSUER, SCOPES, TOKEN, HttpResponse
from quantlab.errors import ERROR_TABLE
from quantlab.research_core.adapters.event_log import RedactedEventLog
from tests import test_chatgpt_auth

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

REF = 'a' * 32
OTHER = 'b' * 32
ACCOUNT = 'l6-synthetic@example.invalid'
TOKEN_SECRET = 'l6-synthetic-refresh-token'
OFFLINE = 'refresh_endpoint_unreachable'
ADDRESS = ('192.0.2.1', 443)
V6_INFO = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('2001:db8::1', 443, 0, 0))
V6_BLACKHOLE_INFO = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('2001:db8::2', 443, 0, 0))
V4_INFO = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ADDRESS)


class SerializedVault:
    """Synthetic serialized credential data, reopened for each worker request."""

    def __init__(self):
        self.save(
            {
                'schema': 2,
                'host_id': 'urn:uuid:12345678-1234-4234-8234-123456789abc',
                'active': REF,
                'registrations': {
                    REF: {
                        'identity': {'issuer': ISSUER, 'client_id': 'fixture-client', 'subject': ACCOUNT},
                        'tokens': {
                            'access_token': 'l6-synthetic-access-token',
                            'refresh_token': TOKEN_SECRET,
                            'id_token': 'l6-synthetic-id-token',
                            'scopes': SCOPES.split(),
                            'expires_at': 0,
                            'earliest_refresh_at': 0,
                        },
                        'generation': 1,
                        'operation': None,
                    },
                },
                'registration_retries': {},
            }
        )

    def lock(self):
        return nullcontext()

    def save(self, record):
        self.raw = json.dumps(record, separators=(',', ':')).encode()

    def load(self):
        return json.loads(self.raw)


class RefreshReachabilityTests(unittest.TestCase):
    def setUp(self):
        self.vault = SerializedVault()
        self.transport = Mock(spec=identity.OfficialTransport)
        self.transport.request.return_value = HttpResponse(
            200,
            json.dumps(
                {
                    'access_token': 'l6-synthetic-new-access',
                    'refresh_token': 'l6-synthetic-new-refresh',
                    'token_type': 'Bearer',
                    'scope': SCOPES,
                    'expires_in': 3600,
                }
            ).encode(),
        )
        self.tcp = MagicMock(spec=socket.socket)
        self.tcp.__enter__.return_value = self.tcp
        self.tls = MagicMock(spec=ssl.SSLSocket)
        self.tls.__enter__.return_value = self.tls
        self.context = Mock(spec=ssl.SSLContext)
        self.context.wrap_socket.return_value = self.tls
        patches = self.enterContext(ExitStack())
        patches.enter_context(patch.object(vault, 'DPAPIVault', return_value=self.vault))
        patches.enter_context(patch.object(auth, 'OfficialTransport', return_value=self.transport))
        self.refresh = patches.enter_context(patch.object(auth.AuthSession, 'refresh', autospec=True, side_effect=auth.AuthSession.refresh))
        self.dns = patches.enter_context(
            patch.object(socket, 'getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ADDRESS)])
        )
        self.open_socket = patches.enter_context(patch.object(socket, 'socket', return_value=self.tcp))
        self.tls_context = patches.enter_context(patch.object(identity, 'official_tls_context', return_value=self.context))

    def worker(self, action='restore', *, request=None, **options):
        if request is None:
            request = ConnectionRequest(1, action, REF if action == 'refresh' else None, user_confirmed=action == 'refresh')
        return connection_worker.run_connection_request(request, bootstrap='/synthetic', emit=Mock(), cancelled=lambda: False, **options)

    def test_l6_1_offline_preserves_vault_and_recovers_after_restart(self):
        failures = (
            (self.dns, socket.gaierror('synthetic DNS failure')),
            (self.tcp.connect, ConnectionRefusedError('synthetic refusal')),
            (self.tls.do_handshake, ssl.SSLCertVerificationError('synthetic TLS failure')),
            (self.tcp.connect, TimeoutError('synthetic TCP timeout')),
        )
        original = self.vault.raw
        for action in ('restore', 'refresh'):
            for stub, failure in failures:
                with self.subTest(action=action, failure=type(failure).__name__):
                    self.vault.raw = original
                    self.refresh.reset_mock()
                    self.transport.request.reset_mock()
                    stub.side_effect = failure
                    try:
                        result = self.worker(action)
                    finally:
                        stub.side_effect = None
                    self.refresh.assert_not_called()
                    self.transport.request.assert_not_called()
                    self.assertEqual(self.vault.raw, original)
                    self.assertEqual((result.kind, result.state, result.error_code), ('error', 'refresh_required', OFFLINE))
                    recovered = self.worker(action)
                    self.refresh.assert_called_once()
                    self.transport.request.assert_called_once()
                    self.assertEqual((recovered.kind, recovered.state), ('result', 'plan_ready'))
                    self.assertEqual(self.vault.load()['registrations'][REF]['generation'], 2)

    def test_l6_1_probe_tries_later_address_when_first_is_unreachable(self):
        self.dns.return_value = [V6_INFO, V4_INFO]

        def connect(address):
            if address[0].startswith('2001:'):
                raise OSError(10051, 'unreachable')

        original = self.vault.raw
        self.tcp.connect.side_effect = connect
        for action in ('restore', 'refresh'):
            with self.subTest(action=action):
                self.vault.raw = original
                self.tcp.connect.reset_mock()
                self.refresh.reset_mock()
                self.transport.request.reset_mock()
                self.tls_context.reset_mock()
                result = self.worker(action)
                self.assertEqual([call.args[0][0] for call in self.tcp.connect.call_args_list], ['2001:db8::1', '192.0.2.1'])
                self.tls_context.assert_called_once_with()
                self.refresh.assert_called_once()
                self.transport.request.assert_called_once()
                self.assertEqual((result.kind, result.state, result.error_code), ('result', 'plan_ready', ''))

    def test_l6_1_blackhole_address_bounded_share_leaves_budget_for_working_address(self):
        attempts = []

        class FakeTCPSocket:
            def __init__(self, sleep_on_blackhole):
                self.timeout = None
                self.sleep_on_blackhole = sleep_on_blackhole

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, seconds):
                self.timeout = seconds

            def connect(self, address):
                attempts.append((address[0], self.timeout))
                if address[0].startswith('2001:'):
                    if self.sleep_on_blackhole and self.timeout:
                        time.sleep(self.timeout)
                    raise TimeoutError('synthetic blackhole timeout')

        # Through worker() with 10 s total budget: black-hole IPv6 gets a bounded share, IPv4 still connects.
        self.dns.return_value = [V6_INFO, V4_INFO]
        self.open_socket.side_effect = lambda *args, **kwargs: FakeTCPSocket(sleep_on_blackhole=False)
        result = self.worker()
        self.assertEqual([addr for addr, _ in attempts], ['2001:db8::1', '192.0.2.1'])
        self.assertGreater(attempts[0][1], 0)
        self.assertLessEqual(attempts[0][1], 5.5)
        self.refresh.assert_called_once()
        self.assertEqual((result.kind, result.state, result.error_code), ('result', 'plan_ready', ''))

        # With real wall-clock waiting across two black-hole addresses then a working address, all fit in one total budget.
        attempts.clear()
        self.dns.return_value = [V6_BLACKHOLE_INFO, V6_INFO, V4_INFO]
        self.open_socket.side_effect = lambda *args, **kwargs: FakeTCPSocket(sleep_on_blackhole=True)
        started = time.monotonic()
        ok = connection_worker._probe_refresh_endpoint(0.6)
        elapsed = time.monotonic() - started
        self.assertTrue(ok)
        self.assertLess(elapsed, 0.6)
        self.assertEqual([addr for addr, _ in attempts], ['2001:db8::2', '2001:db8::1', '192.0.2.1'])
        self.assertLessEqual(attempts[0][1], 0.25)
        self.assertLessEqual(attempts[1][1], 0.35)

        # When every address black-holes, all are attempted and the probe fails within the bounded total.
        attempts.clear()
        self.dns.return_value = [V6_BLACKHOLE_INFO, V6_INFO]
        started = time.monotonic()
        ok = connection_worker._probe_refresh_endpoint(0.3)
        elapsed = time.monotonic() - started
        self.assertFalse(ok)
        self.assertEqual([addr for addr, _ in attempts], ['2001:db8::2', '2001:db8::1'])
        self.assertLess(elapsed, 0.6)

    def test_l6_1_offline_manual_refresh_near_expiry_window_preserves_login(self):
        original = self.vault.raw
        variants = (
            ('plan_ready', SCOPES.split()),
            ('identity_only', ['openid', 'profile', 'email', 'offline_access']),
        )
        for row_state, scopes in variants:
            scope_text = ' '.join(scopes)
            for seconds in (59, 30, 6):
                with self.subTest(state=row_state, expires_in=seconds):
                    self.vault.raw = original
                    record = self.vault.load()
                    record['registrations'][REF]['tokens']['scopes'] = list(scopes)
                    record['registrations'][REF]['tokens']['expires_at'] = time.time() + seconds
                    self.vault.save(record)
                    before = self.vault.raw
                    self.dns.reset_mock()
                    self.refresh.reset_mock()
                    self.transport.request.reset_mock()
                    self.dns.side_effect = socket.gaierror('offline')
                    self.transport.request.side_effect = socket.gaierror('offline')
                    try:
                        result = self.worker('refresh')
                    finally:
                        self.dns.side_effect = None
                        self.transport.request.side_effect = None
                    self.refresh.assert_not_called()
                    self.transport.request.assert_not_called()
                    self.assertEqual(self.vault.raw, before)
                    self.assertIsNone(self.vault.load()['registrations'][REF]['operation'])
                    self.dns.assert_called_once()
                    self.assertEqual((result.kind, result.state, result.error_code), ('error', row_state, OFFLINE))

                    self.dns.reset_mock()
                    self.refresh.reset_mock()
                    self.transport.request.reset_mock()
                    self.transport.request.return_value = HttpResponse(
                        200,
                        json.dumps(
                            {
                                'access_token': 'l6-synthetic-new-access',
                                'refresh_token': 'l6-synthetic-new-refresh',
                                'token_type': 'Bearer',
                                'scope': scope_text,
                                'expires_in': 3600,
                            }
                        ).encode(),
                    )
                    recovered = self.worker('refresh')
                    self.dns.assert_called_once()
                    self.refresh.assert_called_once()
                    self.transport.request.assert_called_once()
                    self.assertEqual((recovered.kind, recovered.state, recovered.error_code), ('result', row_state, ''))
                    saved = self.vault.load()['registrations'][REF]
                    self.assertEqual(saved['generation'], 2)
                    self.assertIsNone(saved['operation'])

    def test_l6_refresh_probes_only_refreshable_registrations(self):
        original = self.vault.raw
        self.dns.side_effect = socket.gaierror('offline')

        for label, target, change, expected in (
            ('barrier already set', REF, lambda rec: rec['registrations'][REF].update(operation='refresh'), ('error', 'unknown', 'reauthorization_required')),
            ('tokens removed', REF, lambda rec: rec['registrations'][REF].update(tokens=None), ('error', 'unknown', 'reauthorization_required')),
            (
                'registration retry required',
                OTHER,
                lambda rec: rec['registration_retries'].update({OTHER: {'client_id': 'fixture-retry-client'}}),
                ('error', 'unknown', 'reauthorization_required'),
            ),
            ('unknown registration', OTHER, lambda rec: None, ('error', 'unknown', 'reauthorization_required')),
        ):
            with self.subTest(case=label):
                self.vault.raw = original
                record = self.vault.load()
                change(record)
                self.vault.save(record)
                before = self.vault.raw
                self.dns.reset_mock()
                self.transport.request.reset_mock()
                result = self.worker('refresh', request=ConnectionRequest(1, 'refresh', target, user_confirmed=True))
                self.dns.assert_not_called()
                self.transport.request.assert_not_called()
                self.assertEqual((result.kind, result.state, result.error_code), expected)
                self.assertEqual(self.vault.raw, before)

        with self.subTest(case='uninitialized host'):
            self.dns.reset_mock()
            self.transport.request.reset_mock()
            with patch.object(self.vault, 'load', return_value=None):
                result = self.worker('refresh')
            self.dns.assert_not_called()
            self.transport.request.assert_not_called()
            self.assertEqual((result.kind, result.state, result.error_code), ('error', 'unknown', 'host_initialization_required'))

        for label, expected_state, scopes in (
            ('token still valid', 'plan_ready', SCOPES.split()),
            ('identity only still valid', 'identity_only', ['openid', 'profile', 'email', 'offline_access']),
        ):
            with self.subTest(case=label):
                self.vault.raw = original
                record = self.vault.load()
                record['registrations'][REF]['tokens']['scopes'] = list(scopes)
                record['registrations'][REF]['tokens']['expires_at'] = time.time() + 3600
                self.vault.save(record)
                before = self.vault.raw
                self.dns.reset_mock()
                self.refresh.reset_mock()
                self.transport.request.reset_mock()
                self.dns.side_effect = socket.gaierror('offline')
                result = self.worker('refresh')
                self.dns.assert_called_once()
                self.refresh.assert_not_called()
                self.transport.request.assert_not_called()
                self.assertEqual((result.kind, result.state, result.error_code), ('error', expected_state, OFFLINE))
                self.assertEqual(self.vault.raw, before)

                self.dns.reset_mock()
                self.refresh.reset_mock()
                self.transport.request.reset_mock()
                self.dns.side_effect = None
                recovered = self.worker('refresh')
                self.dns.assert_called_once()
                self.refresh.assert_called_once()
                self.transport.request.assert_not_called()
                self.assertEqual((recovered.kind, recovered.state, recovered.error_code), ('result', expected_state, ''))
                self.assertEqual(self.vault.raw, before)

        self.dns.side_effect = socket.gaierror('offline')

        # Multi-registration check: probe depends on the targeted registration's state, not the active row's state.
        with self.subTest(case='active_refresh_required_target_reauth_required'):
            self.vault.raw = original
            record = self.vault.load()
            other_row = json.loads(json.dumps(record['registrations'][REF]))
            other_row['identity']['subject'] = 'l6-other@example.invalid'
            other_row['operation'] = 'refresh'
            record['registrations'][OTHER] = other_row
            self.vault.save(record)
            before = self.vault.raw
            self.dns.reset_mock()
            result = self.worker('refresh', request=ConnectionRequest(1, 'refresh', OTHER, user_confirmed=True))
            self.dns.assert_not_called()
            self.assertEqual((result.kind, result.state, result.error_code), ('error', 'unknown', 'reauthorization_required'))
            self.assertEqual(self.vault.raw, before)

        with self.subTest(case='active_valid_target_refresh_required'):
            self.vault.raw = original
            record = self.vault.load()
            other_row = json.loads(json.dumps(record['registrations'][REF]))
            other_row['identity']['subject'] = 'l6-other@example.invalid'
            record['registrations'][REF]['tokens']['expires_at'] = time.time() + 3600
            record['registrations'][OTHER] = other_row
            self.vault.save(record)
            before = self.vault.raw
            self.dns.reset_mock()
            self.refresh.reset_mock()
            result = self.worker('refresh', request=ConnectionRequest(1, 'refresh', OTHER, user_confirmed=True))
            self.dns.assert_called_once()
            self.refresh.assert_not_called()
            self.assertEqual((result.kind, result.error_code), ('error', OFFLINE))
            self.assertEqual(dict(result.registrations), {REF: 'plan_ready', OTHER: 'refresh_required'})
            self.assertEqual(self.vault.raw, before)

        with self.subTest(case='active_reauth_required_target_plan_ready'):
            self.vault.raw = original
            record = self.vault.load()
            other_row = json.loads(json.dumps(record['registrations'][REF]))
            other_row['identity']['subject'] = 'l6-other@example.invalid'
            other_row['tokens']['expires_at'] = time.time() + 30
            record['registrations'][REF]['operation'] = 'refresh'
            record['registrations'][OTHER] = other_row
            self.vault.save(record)
            before = self.vault.raw
            self.dns.reset_mock()
            self.refresh.reset_mock()
            self.transport.request.reset_mock()
            self.transport.request.side_effect = socket.gaierror('offline')
            try:
                result = self.worker('refresh', request=ConnectionRequest(1, 'refresh', OTHER, user_confirmed=True))
            finally:
                self.transport.request.side_effect = None
            self.dns.assert_called_once()
            self.refresh.assert_not_called()
            self.transport.request.assert_not_called()
            self.assertEqual((result.kind, result.state, result.error_code), ('error', 'reauthorization_required', OFFLINE))
            self.assertEqual(dict(result.registrations), {REF: 'reauthorization_required', OTHER: 'plan_ready'})
            self.assertEqual(self.vault.raw, before)

    def test_l6_2_after_probe_429_and_timeout_keep_the_replay_barrier(self):
        original = self.vault.raw
        for action in ('restore', 'refresh'):
            expected = ('reauthorization_required', 'restore_refresh_failed') if action == 'restore' else ('unknown', 'reauthorization_required')
            for status in (429, None):
                with self.subTest(action=action, status=status):
                    self.vault.raw = original
                    self.transport.request.reset_mock(side_effect=True)
                    if status is None:
                        self.transport.request.side_effect = TimeoutError('synthetic timeout after send')
                    else:
                        self.transport.request.return_value = HttpResponse(status, b'{"error":"rate_limit_exceeded"}')
                    result = self.worker(action)
                    self.assertEqual((result.state, result.error_code), expected)
                    self.assertEqual(self.vault.load()['registrations'][REF]['operation'], 'refresh')
                    self.assertEqual(self.worker().state, 'reauthorization_required')
                    self.assertEqual(self.worker('refresh').error_code, 'reauthorization_required')
                    self.transport.request.assert_called_once()
                    self.assertEqual(self.transport.request.call_args.args, ('POST', TOKEN))
                    self.assertEqual(self.transport.request.call_args.kwargs['form']['refresh_token'], TOKEN_SECRET)

    def test_l6_3_one_refresh_after_verified_tls_and_zero_http_bytes(self):
        def token_response(*args, **kwargs):
            self.tls.__exit__.assert_called_once()
            self.tcp.__exit__.assert_called_once()
            return self.transport.request.return_value

        self.transport.request.side_effect = token_response
        result = self.worker()
        self.dns.assert_called_once()
        self.assertEqual(self.dns.call_args.args[:2], ('auth.openai.com', 443))
        self.tls_context.assert_called_once_with()
        self.open_socket.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.tcp.connect.assert_called_once_with(ADDRESS)
        self.context.wrap_socket.assert_called_once_with(self.tcp, server_hostname='auth.openai.com', do_handshake_on_connect=False)
        self.tls.do_handshake.assert_called_once_with()
        for channel in (self.tcp, self.tls):
            channel.send.assert_not_called()
            channel.sendall.assert_not_called()
            channel.sendto.assert_not_called()
        self.tls.write.assert_not_called()
        self.refresh.assert_called_once()
        self.transport.request.assert_called_once()
        self.assertEqual((result.kind, result.state), ('result', 'plan_ready'))

    def test_l6_4_blocked_startup_dns_reports_offline_within_eleven_seconds(self):
        from PySide6.QtWidgets import QApplication
        from desktop_app.features.assistant.connection import ChatGPTConnectionPanel

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        release = threading.Event()
        finished = threading.Event()

        def stalled_dns(*args, **kwargs):
            release.wait(20)
            finished.set()
            return self.dns.return_value

        self.dns.side_effect = stalled_dns
        controller = ConnectionController()
        controller.set_host_available(True)
        panel = ChatGPTConnectionPanel(controller)
        self.addCleanup(panel.deleteLater)
        request = panel.start_auto_restore()
        self.assertIsNotNone(request)
        started = time.monotonic()
        try:
            result = self.worker(request=request)
            self.assertLess(time.monotonic() - started, 11)
            self.dns.assert_called_once()
            self.assertFalse(finished.is_set())
            self.assertEqual(result.error_code, OFFLINE)
            self.assertTrue(controller.apply_event(result))
            self.assertTrue(controller.worker_joined(request.request_id, joined=True))
            self.assertEqual(controller.state, 'refresh_required')
            self.assertEqual(controller.registrations, ((REF, 'refresh_required'),))
            self.assertEqual(controller.active_registration, REF)
            self.assertEqual(len(controller.account_labels), 1)
            self.assertEqual(controller.account_labels[0][0], REF)
            self.assertIn('目前離線，登入仍保留', controller.message)
            self.assertIn('目前離線，登入仍保留', panel.status.text())
            self.assertTrue(panel.active_account.text().startswith('目前登入：已驗證帳戶'))
            self.assertNotIn('尚未登入', panel.active_account.text())
            self.assertEqual(panel.account.count(), 1)
            self.assertEqual(panel.account.currentData(), REF)
            self.assertTrue(panel.buttons['refresh'].isEnabled())
            self.assertFalse(panel.buttons['sign_out'].isHidden())
            self.assertNotEqual(panel.primary_sign_in.text(), '重新授權')
            self.assertNotEqual(controller.outcome, 'auth_expired')
            self.assertIsNone(states.outcome_presentation(OFFLINE)[2])
            self.refresh.assert_not_called()
            self.open_socket.assert_not_called()
        finally:
            release.set()
            if self.dns.called:
                self.assertTrue(finished.wait(1))

    def test_l6_5_existing_ambiguity_test_passes_unmodified(self):
        case = test_chatgpt_auth.AuthTests('test_a6_refresh_network_ambiguity_persisted_across_restart')
        # This contract's legacy fixture needs the real AuthSession method.
        with patch.object(auth.AuthSession, 'refresh', self.refresh.side_effect):
            result = unittest.TestSuite([case]).run(unittest.TestResult())
        self.assertEqual((result.testsRun, result.skipped, result.errors, result.failures), (1, [], [], []))

    def test_l6_6_logs_and_messages_exclude_token_and_account(self):
        self.dns.side_effect = socket.gaierror(f'{TOKEN_SECRET} {ACCOUNT}')
        console = io.StringIO()
        with redirect_stderr(console), redirect_stdout(console):
            result = self.worker()
        self.assertEqual(result.error_code, OFFLINE)
        self.assertNotIn(OFFLINE, states.AUTH_CODES | connection_controller.AUTH_CODES)
        with tempfile.TemporaryDirectory() as directory:
            log = RedactedEventLog(Path(directory) / 'events.jsonl', error_codes=ERROR_TABLE)
            log.append('ui_chatgpt_auth', 'error', error_code=result.error_code)
            record = json.loads(log.tail()[0])
            self.assertEqual(set(record), {'time', 'operation', 'event', 'error_code'})
            self.assertEqual(record['error_code'], OFFLINE)
            output = log.path.read_text(encoding='utf-8') + states.outcome_message(result.error_code) + repr(result) + console.getvalue()
        for secret in (TOKEN_SECRET, ACCOUNT):
            self.assertNotIn(secret, output)

    def test_l6_7_all_g3_locked_sources_match_baseline(self):
        root = Path(__file__).resolve().parents[1]
        docs = (root / 'docs/CONTRIBUTING.md').read_text(encoding='utf-8')
        section = docs.split('The G3 locked file set', 1)[1].split('The owner approved relocation', 1)[0]
        paths = re.findall(r'^- `([^`]+)`', section, re.MULTILINE)
        self.assertEqual(len(paths), 30)
        attributes = (root / '.gitattributes').read_text(encoding='utf-8')
        platform_eol = set(re.findall(r'^(\S+) !eol$', attributes, re.MULTILINE))
        digest = hashlib.sha256()
        for path in paths:
            data = (root / path).read_bytes()
            if path in platform_eol:
                data = data.replace(b'\r\n', b'\n')
            digest.update(path.encode() + b'\0' + hashlib.sha256(data).digest())
        self.assertEqual(digest.hexdigest(), '6e07438a21e967d858f05d9827a7ce9e3bd9bbb638a8324e7383a007130af9cb')
