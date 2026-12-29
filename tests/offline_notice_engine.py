"""Real notice engine/IPC test with only the unrelated official daily fetch made offline."""

from pathlib import Path
import sys
from unittest.mock import patch

from tools.owned_trading_engine import OwnedEngineProcesses


RECEIPT = 'notice-fixture-daily-refused.txt'


class OfflineDailyNoticeEngine(OwnedEngineProcesses):
    def _start(self, arguments, **options):
        args = list(arguments)
        if Path(args[1]).resolve() != Path(__file__).resolve().parents[1] / 'desktop.py' or args[2] != '--trading-engine':
            raise AssertionError('Expected the source desktop engine entry.')
        args[1] = str(Path(__file__).resolve())
        return super()._start(args, **options)


def run_engine():
    from desktop import main
    from quantlab.trading.domain.validation import DomainError
    from quantlab.trading.runtime import market_daily

    args = sys.argv[1:]
    if not args or args[0] != '--trading-engine' or not Path(args[1]).is_absolute():
        raise AssertionError('The notice fixture only launches an explicitly scoped source engine.')
    receipt = Path(args[1]) / RECEIPT

    def offline_daily(url):
        # Keep the genuine worker and its normal refused-fetch path. Never contact a provider.
        market_daily.validate_daily_url(url)
        receipt.write_text('OFFLINE_DAILY_REFUSED', encoding='ascii')
        raise DomainError('official_stock_invalid', 'offline daily provider fixture')

    with patch.object(market_daily, 'fetch_daily_official', offline_daily):
        return main(args)


if __name__ == '__main__':
    raise SystemExit(run_engine())
