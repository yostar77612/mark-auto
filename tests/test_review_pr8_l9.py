"""PR 8 acceptance tests for L9: HTML extractor must not lose article body on embed/form/unclosed nav."""

import io
import unittest

from quantlab.web_fetch import Fetcher, extract_text


class _MemorySocket:
    """In-memory HTTP/1.1 response stream for offline Fetcher tests with zero OS socket calls."""

    def __init__(self, raw_response: bytes):
        self._buf = io.BytesIO(raw_response)

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def makefile(self, mode='r', buffering=None):
        return self._buf

    def close(self):
        self._buf.close()


class _MemorySite:
    def __init__(self):
        self.routes: dict[str, bytes] = {}

    def page(self, path: str, body: str, *, content_type: str = 'text/html; charset=utf-8'):
        raw = body.encode('utf-8')
        header = (f'HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n').encode('ascii')
        self.routes[path] = header + raw

    def fetcher(self) -> Fetcher:
        site = self

        class _TLS:
            def wrap_socket(self, sock, server_hostname=None):
                return sock

        def opener(address, timeout):
            return _MemorySocket(site._current_response), '93.184.216.34'

        return Fetcher(
            resolver=lambda host: ['93.184.216.34'],
            opener=opener,
            tls_context=_TLS(),
            proxies=lambda: {},
        )

    def fetch(self, path: str) -> dict:
        self._current_response = self.routes[path]
        return self.fetcher().fetch('https://alpha.example.org' + path)


class ReviewPr8L9Tests(unittest.TestCase):
    def test_line_break_inside_skipped_button_does_not_split_text(self):
        _, text, _ = extract_text('<p>Click <button>Save<br>Now</button> to continue.</p>', 'text/html')
        self.assertEqual(text, 'Click Save\nNow to continue.')

    def setUp(self):
        self.site = _MemorySite()

    def test_l9_1_embed_before_body_preserves_content(self):
        html = (
            '<html><head><title>嵌入頁</title><meta charset="utf-8"><link rel="stylesheet" href="a.css"></head>'
            '<body>'
            '<embed src="chart.swf" type="application/x-shockwave-flash">'
            '<hr><br><img src="logo.png">'
            '<article><h1>20日突破策略</h1><p>收盤突破二十日高點進場，跌破十日低點出場。</p></article>'
            '</body></html>'
        )
        title, text, password = extract_text(html, 'text/html')
        self.assertEqual(title, '嵌入頁')
        self.assertFalse(password)
        self.assertIn('20日突破策略', text)
        self.assertIn('收盤突破二十日高點進場', text)

        self.site.page('/embed', html)
        fetched = self.site.fetch('/embed')
        self.assertEqual((fetched['state'], fetched['error']), ('read', None))
        self.assertIn('收盤突破二十日高點進場', fetched['text'])

    def test_l9_2_whole_page_in_form_extracts_body_excluding_controls(self):
        html = (
            '<html><head><title>ASP.NET 策略頁</title></head>'
            '<body><form id="aspnetForm" method="post">'
            '<input type="hidden" name="__VIEWSTATE" value="secret">'
            '<input type="text" value="輸入框文字">'
            '<button type="submit">送出查詢按鈕</button>'
            '<select name="market"><option>選單項目甲</option><optgroup label="分組"><option>選單項目乙</option></optgroup></select>'
            '<select name="unclosed"><option>未閉合選項一<option>未閉合選項二</select>'
            '<textarea>多行輸入預設文字</textarea>'
            '<datalist><option>自動完成建議</option></datalist>'
            '<main><h1>均線多頭動能</h1><p>五日均線上穿二十日均線時建立多單。</p></main>'
            '</form></body></html>'
        )
        title, text, password = extract_text(html, 'text/html')
        self.assertEqual(title, 'ASP.NET 策略頁')
        self.assertFalse(password)
        self.assertIn('均線多頭動能', text)
        self.assertIn('五日均線上穿二十日均線時建立多單。', text)
        for excluded in ('送出查詢按鈕', '選單項目甲', '選單項目乙', '未閉合選項一', '未閉合選項二', '多行輸入預設文字', '自動完成建議'):
            self.assertNotIn(excluded, text)

        self.site.page('/aspnet', html)
        fetched = self.site.fetch('/aspnet')
        self.assertEqual((fetched['state'], fetched['error']), ('read', None))
        self.assertIn('五日均線上穿二十日均線時建立多單。', fetched['text'])
        self.assertNotIn('送出查詢按鈕', fetched['text'])

    def test_l9_3_unclosed_nav_or_footer_recovers_at_main_article_or_parent_end(self):
        cases = (
            (
                'unclosed_nav_before_main',
                '<html><body><nav><a href="/">導覽選單一</a><main><p>主文區塊一</p></main></body></html>',
                '主文區塊一',
                '導覽選單一',
            ),
            (
                'unclosed_nav_closed_by_parent_header',
                '<html><body><header><nav>導覽選單二</header><article><p>文章區塊二</p></article></body></html>',
                '文章區塊二',
                '導覽選單二',
            ),
            (
                'unclosed_nav_closed_by_parent_div',
                '<html><body><div class="sidebar"><nav>側欄連結三</div><p>容器外正文三</p></body></html>',
                '容器外正文三',
                '側欄連結三',
            ),
            (
                'unclosed_footer_before_article',
                '<html><body><div class="f"><footer>頁尾雜訊四</div><article><p>正文區塊四</p></article></body></html>',
                '正文區塊四',
                '頁尾雜訊四',
            ),
        )
        for name, html, expected_body, excluded_nav in cases:
            with self.subTest(case=name):
                _, text, _ = extract_text(html, 'text/html')
                self.assertIn(expected_body, text)
                self.assertNotIn(excluded_nav, text)

        self.site.page('/unclosed-nav', cases[0][1])
        fetched = self.site.fetch('/unclosed-nav')
        self.assertEqual((fetched['state'], fetched['error']), ('read', None))
        self.assertIn('主文區塊一', fetched['text'])
        self.assertNotIn('導覽選單一', fetched['text'])

    def test_controls_outside_forms_preserve_text_and_paywall(self):
        html = '<button>Question</button> <select><option>Period</option></select><button>Open<p>Body</p>'
        self.assertEqual(extract_text(html, 'text/html')[1], 'Question PeriodOpen\nBody')
        self.site.page('/button', '<p>Teaser</p><button>Subscribe to continue reading</button>')
        self.assertEqual(self.site.fetch('/button')['error'], 'paywall')
        self.assertEqual(extract_text('<form><button>Submit</form><p>Body</p>', 'text/html')[1], 'Body')

    def test_closed_sections_hide_nested_content_and_tail(self):
        for section in ('nav', 'footer'):
            for content in ('article', 'main'):
                html = f'<{section}><{content}>Card</{content}>Tail</{section}><p>Body</p>'
                self.assertEqual(extract_text(html, 'text/html')[1], 'Body')

    def test_l9_4_normal_webpage_unchanged(self):
        html = (
            '<html><head><title>Normal Strategy</title>'
            '<style>.hidden{display:none}</style>'
            '<script>var secret = "never_include";</script></head>'
            '<body>'
            '<nav>Home | About</nav>'
            '<article><h1>Trend Following</h1><p>Buy on 20-day breakout.</p><p>Exit on 10-day low.</p></article>'
            '<noscript>Enable JS</noscript><template><p>Template text</p></template>'
            '<svg><text>SVG label</text></svg><iframe>Frame text</iframe>'
            '<object>Object text</object><canvas>Canvas text</canvas>'
            '<footer>Copyright 2027</footer>'
            '</body></html>'
        )
        title, text, password = extract_text(html, 'text/html')
        self.assertEqual(title, 'Normal Strategy')
        self.assertFalse(password)
        self.assertEqual(text, 'Trend Following\n\nBuy on 20-day breakout.\n\nExit on 10-day low.')
        for excluded in (
            'Home',
            'never_include',
            'display:none',
            'Enable JS',
            'Template text',
            'SVG label',
            'Frame text',
            'Object text',
            'Canvas text',
            'Copyright',
        ):
            self.assertNotIn(excluded, text)

        plain_title, plain_text, plain_pw = extract_text('Plain text strategy notes.', 'text/plain')
        self.assertEqual((plain_title, plain_text, plain_pw), ('', 'Plain text strategy notes.', False))

    def test_form_prompts_do_not_block_readable_articles(self):
        for prompt in ('Subscribe to read our newsletter', 'Log in to continue'):
            with self.subTest(prompt=prompt):
                self.site.page('/article', f'<p>Market report</p><form>{prompt}</form>')
                result = self.site.fetch('/article')
                self.assertEqual(result['state'], 'read')
                self.assertIn(prompt, result['text'])
                self.site.page('/wrapped', f'<form>{prompt}</form>')
                self.assertEqual(self.site.fetch('/wrapped')['error'], 'paywall')

    def test_form_text_does_not_dilute_a_short_paywall(self):
        self.site.page('/wall', '<p>Subscribe to read</p><form>' + 'x' * 3000 + '</form>')
        self.assertEqual(self.site.fetch('/wall')['error'], 'paywall')

    def test_l9_5_login_paywall_and_script_only_pages_unchanged(self):
        login_html = '<html><body><form><input type="text" name="u"><input type="password" name="p"><p>Sign in to view your account.</p></form></body></html>'
        paywall_html = '<html><body><article><p>Subscribe to continue reading this research report.</p></article></body></html>'
        script_only_html = (
            '<html><head><style>body{margin:0}</style></head>'
            '<body><script>const msg = "only script";</script>'
            '<noscript>JS required</noscript><template><span>Hidden</span></template>'
            '</body></html>'
        )
        self.site.page('/login', login_html)
        self.site.page('/paywall', paywall_html)
        self.site.page('/script-only', script_only_html)

        login = self.site.fetch('/login')
        self.assertEqual((login['state'], login['error']), ('blocked', 'login_required'))

        paywall = self.site.fetch('/paywall')
        self.assertEqual((paywall['state'], paywall['error']), ('blocked', 'paywall'))

        script_only = self.site.fetch('/script-only')
        self.assertEqual((script_only['state'], script_only['error']), ('failed', 'empty_text'))


if __name__ == '__main__':
    unittest.main()
