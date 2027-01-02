"""PR 8 acceptance tests for L10: long AI assistant replies truncate cleanly without refusal."""

import json
import multiprocessing as mp
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from desktop_app.features.assistant.assistant import AssistantPanel
from desktop_app.features.assistant.worker import ReplyProcess, chatgpt_reply
from desktop_app.strings.catalog import ui_text
from quantlab.agent_read_tools import ReadContext
from quantlab.agent_tools import _refusal
from quantlab.assistant.adapters.claude_code import reply as claude
from quantlab.assistant_chat import ChatDispatcher
from quantlab.errors import ERROR_TABLE

REFUSAL = _refusal()
CLAUDE_REQ = {'consent': True, 'prompt': '請摘要回測', 'provider': 'claude_code', 'model': 'sonnet'}
CHATGPT_REQ = {'consent': True, 'prompt': '請摘要回測', 'model': 'gpt-5', 'registration': 'opaque-ref'}


def _claude_completed(text: str, *, is_error: bool = False, subtype: str = 'success'):
    payload = {'type': 'result', 'subtype': subtype, 'is_error': is_error, 'result': text}
    return SimpleNamespace(returncode=0, stdout=json.dumps(payload, ensure_ascii=False), stderr='')


def _fake_claude_runner(response=None, error=None):
    def run(cmd, **kwargs):
        if error is not None:
            raise error
        return response

    return run


def _chatgpt_transport(text: str, *, thinking: str = '', captured_payloads=None, error=None, event_type: str = 'response.completed'):
    output = []
    if thinking:
        output.append({'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': thinking}]})
    output.append({'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]})
    response = {'status': 'completed', 'output': output}

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = iter(chunks)

        def __iter__(self):
            return self

        def __next__(self):
            if error is not None:
                raise error
            return next(self._chunks)

        def close(self):
            pass

    transport = Mock()

    def stream(reference, payload, limits):
        if captured_payloads is not None:
            captured_payloads.append((payload, limits))
        if event_type != 'response.completed':
            body = b'data: ' + json.dumps({'type': event_type}).encode('utf-8') + b'\n\n'
        else:
            body = b'data: ' + json.dumps({'type': 'response.completed', 'response': response}).encode('utf-8') + b'\n\n'
        return FakeStream([body])

    transport.stream.side_effect = stream
    return transport


class ReviewPr8L10Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self):
        temp = tempfile.TemporaryDirectory(prefix='pr8-l10-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        host = SimpleNamespace(
            root=root, paths=SimpleNamespace(bootstrap=root), settings=None, chatgpt_controller=SimpleNamespace(active_registration='opaque-ref')
        )
        worker = Mock()
        worker.active = False
        panel = AssistantPanel(host, dispatcher=ChatDispatcher(ReadContext(root)), worker=worker, consent=lambda: True)
        self.addCleanup(panel.deleteLater)
        return panel

    def _fake_which(self):
        temp = tempfile.TemporaryDirectory(prefix='pr8-l10-bin-')
        self.addCleanup(temp.cleanup)
        exe = Path(temp.name) / 'claude.exe'
        exe.write_text('stub', encoding='ascii')
        return lambda name: str(exe) if name == 'claude' else None

    def test_l10_1_2700_2800_20000_cjk_chars_both_sources(self):
        which = self._fake_which()
        refused_text = ERROR_TABLE['agent_tool_refused'].explanation
        # Verify model instructions ask to stay within the answer length limit and security caps remain unchanged.
        self.assertEqual(claude.MAX_OUTPUT_BYTES, 1024 * 1024)
        self.assertEqual(claude.TIMEOUT_SECONDS, 90)
        cmd = claude.command('claude', 'sonnet')
        self.assertIn('--tools', cmd)
        self.assertEqual(cmd[cmd.index('--tools') + 1], '')
        self.assertTrue(any(token in claude.INSTRUCTIONS for token in ('8192', '8,192', '2500', '2,500', 'concise', 'under')))

        chatgpt_payloads = []
        for count, expect_truncated in ((2700, False), (2800, True), (20000, True)):
            body = '研' * count
            with self.subTest(source='claude_code', chars=count):
                result = claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(_claude_completed(body)), which=which)
                self.assertTrue(result.get('ok'), result)
                self.assertLessEqual(len(result['text'].encode('utf-8')), 8192)
                self.assertEqual(bool(result.get('truncated')), expect_truncated)
                self.assertTrue(result['text'].startswith('研' * 2700))
                panel = self._panel()
                panel._pending_claude = True
                panel.worker.poll.return_value = result
                panel.poll()
                shown = panel.transcript.toPlainText()
                self.assertIn('研' * 100, shown)
                self.assertNotIn(refused_text, shown)
                if expect_truncated:
                    self.assertIn('回答過長，已截斷', shown)
                else:
                    self.assertNotIn('回答過長，已截斷', shown)

            with self.subTest(source='chatgpt', chars=count):
                transport = _chatgpt_transport(body, captured_payloads=chatgpt_payloads)
                result = chatgpt_reply(CHATGPT_REQ, None, transport=transport, reference_factory=lambda *args: Mock())
                self.assertTrue(result.get('ok'), result)
                self.assertLessEqual(len(result['text'].encode('utf-8')), 8192)
                self.assertEqual(bool(result.get('truncated')), expect_truncated)
                self.assertTrue(result['text'].startswith('研' * 2700))
                panel = self._panel()
                panel._pending_claude = False
                panel.worker.poll.return_value = result
                panel.poll()
                shown = panel.transcript.toPlainText()
                self.assertIn('研' * 100, shown)
                self.assertNotIn(refused_text, shown)
                if expect_truncated:
                    self.assertIn('回答過長，已截斷', shown)
                else:
                    self.assertNotIn('回答過長，已截斷', shown)

        self.assertTrue(chatgpt_payloads)
        instructions = chatgpt_payloads[0][0]['instructions']
        self.assertTrue(any(token in instructions for token in ('8192', '8,192', '2500', '2,500', 'concise', 'under')))

    def test_l10_2_truncation_mid_multibyte_char_no_garbled_text(self):
        which = self._fake_which()
        samples = (
            ('3byte_offset_1', 'a' + '中' * 2731),  # 1 + 8193 = 8194 bytes -> cut splits a 3-byte char
            ('3byte_offset_2', 'aa' + '中' * 2731),  # 2 + 8193 = 8195 bytes -> cut splits at 2nd byte
            ('4byte_emoji', 'a' + '📈' * 2048),  # 1 + 8192 = 8193 bytes -> cut splits a 4-byte emoji
        )
        for label, sample in samples:
            with self.subTest(source='claude_code', sample=label):
                result = claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(_claude_completed(sample)), which=which)
                self.assertTrue(result.get('ok'), result)
                self.assertTrue(result.get('truncated'))
                self.assertNotIn('\ufffd', result['text'])
                self.assertLessEqual(len(result['text'].encode('utf-8')), 8192)
                self.assertTrue(sample.startswith(result['text']))

            with self.subTest(source='chatgpt', sample=label):
                transport = _chatgpt_transport(sample)
                result = chatgpt_reply(CHATGPT_REQ, None, transport=transport, reference_factory=lambda *args: Mock())
                self.assertTrue(result.get('ok'), result)
                self.assertTrue(result.get('truncated'))
                self.assertNotIn('\ufffd', result['text'])
                self.assertLessEqual(len(result['text'].encode('utf-8')), 8192)
                self.assertTrue(sample.startswith(result['text']))

    def test_l10_3_answer_and_thinking_both_at_limit_survive_ipc_pipe(self):
        answer_raw = '答' * 3000
        thinking_raw = '思' * 3000
        transport = _chatgpt_transport(answer_raw, thinking=thinking_raw)
        result = chatgpt_reply(CHATGPT_REQ, None, transport=transport, reference_factory=lambda *args: Mock())
        self.assertTrue(result.get('ok'), result)
        self.assertTrue(result.get('truncated'))
        self.assertTrue(result.get('thinking_truncated'))
        self.assertLessEqual(len(result['text'].encode('utf-8')), 8192)
        self.assertLessEqual(len(result['thinking'].encode('utf-8')), 8192)

        # Must pass through ReplyProcess.poll() even when JSON escapes CJK as \uXXXX (>32,768 bytes!).
        for ensure_ascii in (True, False):
            with self.subTest(ensure_ascii=ensure_ascii):
                receiver, sender = mp.Pipe(duplex=False)
                self.addCleanup(receiver.close)
                self.addCleanup(sender.close)
                encoded = json.dumps(result, ensure_ascii=ensure_ascii).encode('utf-8')
                if ensure_ascii:
                    self.assertGreater(len(encoded), 32768)
                writer = threading.Thread(target=sender.send_bytes, args=(encoded,), daemon=True)
                writer.start()
                proc = ReplyProcess(None)
                proc.receiver = receiver
                proc.deadline = time.monotonic() + 5
                proc.process = SimpleNamespace(is_alive=lambda: writer.is_alive(), pid=None, close=lambda: None)
                polled = None
                deadline = time.monotonic() + 5
                while polled is None and time.monotonic() < deadline:
                    polled = proc.poll()
                    if polled is None:
                        time.sleep(0.01)
                writer.join(timeout=5)
                self.assertEqual(polled, result)

        # UI displays both truncated answer and truncated thinking summary without turning into refusal.
        panel = self._panel()
        panel._pending_claude = False
        panel.worker.poll.return_value = result
        panel.poll()
        self.assertIn('答' * 100, panel.transcript.toPlainText())
        self.assertIn('回答過長，已截斷', panel.transcript.toPlainText())
        self.assertNotIn(ERROR_TABLE['agent_tool_refused'].explanation, panel.transcript.toPlainText())
        self.assertIn('思' * 100, panel.thinking.body.toPlainText())
        self.assertIn('截斷', panel.thinking.body.toPlainText())

        # ASCII thinking right at 8,192 bytes must not lose the truncation notice in assistant.py.
        ascii_result = {'ok': True, 'text': 'a' * 8192, 'truncated': True, 'thinking': 't' * 8192, 'thinking_truncated': True}
        panel.worker.poll.return_value = ascii_result
        panel.poll()
        self.assertIn('截斷', panel.thinking.body.toPlainText())

    def test_l10_4_real_errors_signed_out_and_timeout_unchanged(self):
        which = self._fake_which()
        # Claude Code unavailable, login required, timeout, real error, oversized total output.
        self.assertEqual(claude.claude_code_reply(CLAUDE_REQ, which=lambda _: None), claude.UNAVAILABLE)
        signed_out = _claude_completed('Not logged in · Please run /login', is_error=True)
        self.assertEqual(claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(signed_out), which=which), claude.LOGIN_REQUIRED)
        self.assertEqual(
            claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(error=subprocess.TimeoutExpired('claude', 90)), which=which),
            REFUSAL,
        )
        self.assertEqual(
            claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(_claude_completed('x', is_error=True)), which=which),
            REFUSAL,
        )
        oversized = SimpleNamespace(returncode=0, stdout='{' + ' ' * (claude.MAX_OUTPUT_BYTES + 10) + '}', stderr='')
        self.assertEqual(claude.claude_code_reply(CLAUDE_REQ, runner=_fake_claude_runner(oversized), which=which), REFUSAL)

        # Panel renders exact historical messages for unavailable / login required / refusal.
        panel = self._panel()
        panel._pending_claude = True
        for payload, expected in (
            (claude.UNAVAILABLE, ui_text('assistant.claude_unavailable')),
            (claude.LOGIN_REQUIRED, ui_text('assistant.claude_login_required')),
            (REFUSAL, ERROR_TABLE['agent_tool_refused'].explanation),
        ):
            panel.worker.poll.return_value = payload
            panel.poll()
            self.assertIn(expected, panel.transcript.toPlainText())

        # ChatGPT real error and timeout.
        self.assertEqual(
            chatgpt_reply(CHATGPT_REQ, None, transport=_chatgpt_transport('x', event_type='response.failed'), reference_factory=lambda *args: Mock()),
            REFUSAL,
        )
        self.assertEqual(
            chatgpt_reply(CHATGPT_REQ, None, transport=_chatgpt_transport('x', error=TimeoutError('timed out')), reference_factory=lambda *args: Mock()),
            REFUSAL,
        )


if __name__ == '__main__':
    unittest.main()
