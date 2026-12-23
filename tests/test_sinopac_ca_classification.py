"""No credential store writes, network or certificate activation in these tests."""

from datetime import datetime, timezone
from io import BytesIO, StringIO
import ssl
from types import SimpleNamespace
import unittest
from urllib.error import URLError
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.secrets import WindowsSecretResolver
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import sinopac_classification
from quantlab.trading.runtime.sinopac_classification import load_classification
from tools import store_sinopac_ca


class ReferenceAndClassificationTests(unittest.TestCase):
    def test_password_only_new_schema_and_original_certificate_triple_remain_distinct(self):
        backend = SimpleNamespace(read=lambda target: b'{"ca_password":"FAKE_PASSWORD"}')
        resolver = WindowsSecretResolver(backend)
        self.assertEqual(resolver.certificate_password(store_sinopac_ca.TARGET), 'FAKE_PASSWORD')
        with self.assertRaises(DomainError):
            resolver.certificate_credentials(store_sinopac_ca.TARGET)
        backend.read = lambda target: b'{"ca_path":"C:/fake.pfx","ca_password":"FAKE_PASSWORD","person_id":"FAKE_PERSON"}'
        self.assertEqual(resolver.certificate_credentials(store_sinopac_ca.TARGET).person_id, 'FAKE_PERSON')

    def test_tool_writes_only_password_reference_and_never_echoes_it(self):
        output = StringIO()
        with (
            patch.object(store_sinopac_ca, 'getpass', return_value='FAKE_PASSWORD'),
            patch('tools.store_sinopac_key._write') as writer,
            patch('sys.stdout', output),
        ):
            self.assertEqual(store_sinopac_ca.main(), 0)
        self.assertEqual(writer.call_args.args, (store_sinopac_ca.TARGET, b'{"ca_password": "FAKE_PASSWORD"}'))
        self.assertNotIn('FAKE_PASSWORD', output.getvalue())

    def test_public_classification_uses_published_date_not_industry_or_symbol_guess(self):
        document = b'Date Stock Updated:2026/10/30<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'
        evidence = load_classification('2330', 'TSE', datetime(2026, 11, 1, tzinfo=timezone.utc), opener=lambda *args, **kw: BytesIO(document))
        self.assertEqual(evidence.product_class, 'COMMON_STOCK')
        self.assertEqual(evidence.source_version, '2026-10-30')
        self.assertEqual(evidence.isin, 'TW0002330008')
        missing = document.replace(b'ESVUFR', b'UNKNOWN')
        with self.assertRaises(DomainError):
            load_classification('2330', 'TSE', datetime(2026, 11, 1, tzinfo=timezone.utc), opener=lambda *args, **kw: BytesIO(missing))

    def test_the_exchange_is_read_with_the_verified_trust_of_the_other_official_downloads(self):
        """Its certificate names no subject key, which the default context refuses since Python 3.13. The engine did not start."""
        document = b'Date Stock Updated:2026/10/30<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with (
            patch.object(sinopac_classification, 'build_trust_context', return_value=context),
            patch.object(sinopac_classification, 'urlopen', return_value=BytesIO(document)) as opened,
        ):
            load_classification('2330', 'TSE', datetime(2026, 11, 1, tzinfo=timezone.utc))
        opened.assert_called_once_with('https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2', timeout=2.5, context=context)

    def test_the_announcement_is_dated_in_taipei(self):
        """Before eight in the morning the date in Taipei is a day ahead of the clock of the engine."""
        early = datetime(2026, 11, 1, 23, 30, tzinfo=timezone.utc)
        row = b'<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'
        today = lambda *args, **kw: BytesIO(b'Date Stock Updated:2026/11/02' + row)
        self.assertEqual(load_classification('2330', 'TSE', early, opener=today).source_version, '2026-11-02')
        with self.assertRaises(DomainError):
            load_classification('2330', 'TSE', early, opener=lambda *args, **kw: BytesIO(b'Date Stock Updated:2026/11/03' + row))

    def test_an_unreadable_site_and_a_contradicting_row_are_told_apart(self):
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        good = b'Date Stock Updated:2026/10/30<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>ESVUFR</td></tr></table>'

        def broken(*args, **kwargs):
            raise URLError(ssl.SSLCertVerificationError('certificate verify failed'))

        for document, code in (
            (broken, 'classification_unavailable'),
            (b'<html>maintenance</html>', 'classification_unavailable'),
            (good.replace(b'2026/10/30', b'2026/10/20'), 'classification_unavailable'),
            (
                good[: good.index(b'<tr>')] + b'<tr><td>1101 OTHER</td><td>TW0001101004</td><td>ESVUFR</td></tr><tr><td>23',
                'classification_unavailable',
            ),  # half a page
            (b'<table><tr><td>Date Stock Updated:2026/10/30</td></tr></table><table><tr><td>Code</td></tr></table>', 'classification_unavailable'),  # no list
            (good.replace(b'ESVUFR', b'UNKNOWN'), 'instrument_unresolved'),
            (good.replace(b'2330 TSMC', b'2331 OTHER'), 'instrument_unresolved'),
        ):
            with self.subTest(document=document), self.assertRaises(DomainError) as raised:
                load_classification('2330', 'TSE', now, opener=document if callable(document) else lambda *args, **kw: BytesIO(document))
            self.assertEqual(raised.exception.code, code)
        with self.assertRaises(DomainError) as raised:
            load_classification('2330', 'TSE', now, opener=broken)
        self.assertEqual(raised.exception.detail, 'SSLCertVerificationError', 'the engine log names what went wrong')


if __name__ == '__main__':
    unittest.main()
