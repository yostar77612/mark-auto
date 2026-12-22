"""Pillow 13 override: static lock contract plus Streamlit image path when installed."""

from datetime import timedelta
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from tools.check_pillow_exception import ADVISORY, EXPIRES, PINNED, refusal

ROOT = Path(__file__).resolve().parents[1]
HAS_STREAMLIT = importlib.util.find_spec('streamlit') is not None and importlib.util.find_spec('PIL') is not None

APP = """
import io

import numpy as np
import streamlit as st
from PIL import Image

pil = Image.new('RGBA', (16, 8), (10, 20, 30, 128))
buffer = io.BytesIO()
pil.save(buffer, format='PNG')
st.image(pil)
st.image(np.zeros((8, 16, 3), dtype=np.uint8))
st.image(buffer.getvalue(), width=8)
st.image(pil.convert('P'), output_format='PNG')
"""

# Runs in a child interpreter: AppTest rewrites __main__, which would otherwise
# break later multiprocessing 'spawn' tests in this process.
CHILD = """
import hashlib
import sys

import PIL
from PIL import Image
from streamlit.runtime.caching.hashing import update_hash
from streamlit.testing.v1 import AppTest

assert int(PIL.__version__.split('.')[0]) >= 13, PIL.__version__
app = AppTest.from_string(sys.argv[1]).run(timeout=30)
assert not app.exception, app.exception
assert len(app.get('image')) == 4
digest = hashlib.new('md5', usedforsecurity=False)
update_hash(Image.new('RGB', (2, 2)), digest, 'test', None)
assert digest.hexdigest()
print('ok')
"""


class PillowOverrideTests(unittest.TestCase):
    """Never skipped: the core coverage gate pins the exact set of allowed skips."""

    def test_override_lock_is_separate_and_ui_lock_has_no_conflicting_pin(self):
        override = (ROOT / 'requirements-ui-pillow.lock').read_text(encoding='utf-8')
        ui_lock = (ROOT / 'requirements-ui.lock').read_text(encoding='utf-8')
        self.assertIn('pillow==13.0.0', override.splitlines())
        self.assertNotIn('pillow==', ui_lock)
        self.assertIn('certifi==2026.10.19', ui_lock.splitlines())

    def test_the_only_audit_exception_is_the_approved_one_and_its_check_runs_first(self):
        workflows = {path.name: path.read_text(encoding='utf-8') for path in (ROOT / '.github/workflows').glob('*.yml')}
        self.assertEqual(
            {name: re.findall(r'--ignore-vuln\s+(\S+)', text) for name, text in workflows.items() if 'ignore-vuln' in text}, {'quantlab.yml': [ADVISORY]}
        )
        security = workflows['quantlab.yml'].partition('\n  security:')[2]
        check, audit = security.index('tools/check_pillow_exception.py audit-runtime'), security.index('python -m pip_audit --path')
        self.assertLess(check, audit)
        self.assertIn(f'pillow=={PINNED}', (ROOT / 'requirements-ui-pillow.lock').read_text(encoding='utf-8').splitlines())

    def test_the_audit_exception_ends_with_its_date_a_newer_release_or_a_use_of_the_affected_part(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            for path, text in ((f'pillow-{PINNED}.dist-info/METADATA', ''), ('PIL/ImageMath.py', '# ImageMath'), ('streamlit/image.py', 'import PIL')):
                (runtime / path).parent.mkdir(exist_ok=True)
                (runtime / path).write_text(text, encoding='utf-8')
            self.assertEqual(refusal(runtime, PINNED, EXPIRES), '')
            self.assertIn('expired', refusal(runtime, PINNED, EXPIRES + timedelta(days=1)))
            self.assertIn('upgrade', refusal(runtime, '13.1.0', EXPIRES))
            (runtime / 'streamlit/image.py').write_text('from PIL import ImageMath', encoding='utf-8')
            self.assertIn('used by', refusal(runtime, PINNED, EXPIRES))
            (runtime / 'streamlit/image.py').write_text('', encoding='utf-8')
            (runtime / f'pillow-{PINNED}.dist-info').rename(runtime / 'pillow-12.3.0.dist-info')
            self.assertIn('covers', refusal(runtime, PINNED, EXPIRES))

    def test_the_product_and_the_tools_do_not_use_the_affected_part(self):
        own = Path('tools/check_pillow_exception.py')
        used = [path for part in ('quantlab', 'desktop_app', 'tools', 'packaging') for path in (ROOT / part).rglob('*.py') if b'ImageMath' in path.read_bytes()]
        self.assertEqual([path.relative_to(ROOT) for path in used], [own])
        for name in ('requirements-desktop.txt', 'requirements-shioaji-v2.lock'):
            self.assertNotIn('pillow', (ROOT / name).read_text(encoding='utf-8').lower())

    def test_streamlit_image_path_under_pillow_13_when_installed(self):
        if not HAS_STREAMLIT:
            return
        done = subprocess.run([sys.executable, '-c', CHILD, APP], capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn('ok', done.stdout)


if __name__ == '__main__':
    unittest.main()
