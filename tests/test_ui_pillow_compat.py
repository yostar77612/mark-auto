"""Pillow 13 override: static lock contract plus Streamlit image path when installed."""

import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import unittest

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

assert PIL.__version__ == '13.1.0', PIL.__version__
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
        self.assertIn('pillow==13.1.0', override.splitlines())
        self.assertNotIn('pillow==', ui_lock)
        self.assertIn('certifi==2026.10.19', ui_lock.splitlines())

    def test_audit_is_strict_without_exceptions(self):
        workflows = {path.name: path.read_text(encoding='utf-8') for path in (ROOT / '.github/workflows').glob('*.yml')}
        # argparse also accepts --ignore-vuln=X and abbreviations such as --ig X.
        ignored = {name: re.findall(r'--ig(?!nore-installed)[^\n]*', text) for name, text in workflows.items()}
        self.assertEqual({name: found for name, found in ignored.items() if found}, {})
        self.assertIn('audit-runtime/pillow-13.1.0.dist-info', workflows['quantlab.yml'])
        security = re.split(r'\n  (?=\S)', workflows['quantlab.yml'].partition('\n  security:\n')[2])[0]
        steps = re.split(r'\n(?=      - )', security.rstrip())
        self.assertEqual(
            steps[-2:],
            [
                '      - name: Install verified PyPA audit release\n        run: python -m pip install pip-audit==2.10.1',
                '      - name: Fail on known runtime vulnerabilities or audit errors\n'
                '        run: python -m pip_audit --path audit-runtime --cache-dir "${{ runner.temp }}/pip-audit-cache"'
                ' --progress-spinner off --strict',
            ],
        )
        self.assertNotIn('continue-on-error', security)

    def test_pillow_is_absent_from_non_ui_locks(self):
        locks = [path for path in ROOT.glob('requirements*') if not path.name.startswith('requirements-ui')]
        self.assertIn(ROOT / 'requirements-desktop.lock', locks)
        for path in locks:
            self.assertNotRegex(path.read_text(encoding='utf-8').lower(), r'(?m)^pillow\b', path.name)

    def test_streamlit_image_path_under_pillow_13_when_installed(self):
        if not HAS_STREAMLIT:
            return
        done = subprocess.run([sys.executable, '-c', CHILD, APP], capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn('ok', done.stdout)


if __name__ == '__main__':
    unittest.main()
