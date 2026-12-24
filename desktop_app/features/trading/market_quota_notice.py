"""Plain words for the traffic notice of the sector board and the stock screener."""

from zoneinfo import ZoneInfo

from desktop_app.strings.catalog import ui_text

_TAIPEI = ZoneInfo('Asia/Taipei')


def traffic_text(notice, resume_at, interval_seconds):
    if notice == 'QUOTA_SLOWED':
        return ui_text('market_quota.slowed').format(interval_seconds)
    if notice == 'QUOTA_PAUSED':
        return ui_text('market_quota.paused').format(resume_at.astimezone(_TAIPEI).strftime('%m/%d %H:%M'))
    return ui_text('market_quota.no_data') if notice == 'NO_DATA' else ''
