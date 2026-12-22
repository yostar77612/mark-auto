"""Keep the one audit exception temporary: CVE-2026-137940 in Pillow 13.0.0, approved by the owner on 2026-12-22.

No fixed Pillow exists yet; every version up to 13.0.0 is affected. Only the developer Streamlit UI needs Pillow, the
desktop product does not contain it, and nothing in the audited runtime uses ImageMath, the affected part. This check
fails, and the audit with it, once one of these facts changes or the exception expires. Then pin the fixed version in
requirements-ui-pillow.lock, quantlab.yml and tests/test_ui_pillow_compat.py, and delete the exception in quantlab.yml
together with this file, its tests and its row in docs/analysis/08_REFACTOR_INVENTORY.md.
"""

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sys
from urllib.request import urlopen

ADVISORY = 'CVE-2026-137940'
PINNED = '13.0.0'
EXPIRES = date(2027, 1, 9)  # 13.1.0 is planned for 2027-01-02


def refusal(runtime: Path, newest: str, today: date) -> str:
    """Why the exception may no longer be used, or an empty text."""
    audited = [path.name for path in runtime.glob('pillow-*.dist-info')]
    if audited != [f'pillow-{PINNED}.dist-info']:
        return f'the exception covers Pillow {PINNED} only, audited: {audited}'
    if newest != PINNED:
        return f'Pillow {newest} is released: upgrade and remove the exception'
    if today > EXPIRES:
        return f'the exception expired on {EXPIRES}'
    affected = runtime / 'PIL' / 'ImageMath.py'
    users = [str(path) for path in runtime.rglob('*.py') if path != affected and b'ImageMath' in path.read_bytes()]
    return f'ImageMath is used by {users}' if users else ''


def main() -> int:
    with urlopen('https://pypi.org/pypi/pillow/json', timeout=30) as response:
        newest = json.load(response)['info']['version']
    reason = refusal(Path(sys.argv[1]), newest, datetime.now(timezone.utc).date())
    print(f'{ADVISORY}: {reason or f"exception valid until {EXPIRES}"}')
    return 1 if reason else 0


if __name__ == '__main__':
    sys.exit(main())
