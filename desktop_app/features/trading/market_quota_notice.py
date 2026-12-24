"""Plain words for the traffic notice of the sector board and the stock screener: a short line and its full tooltip."""

from zoneinfo import ZoneInfo

from desktop_app.strings.catalog import ui_text

_TAIPEI = ZoneInfo('Asia/Taipei')


def _back_at(resume_at):
    return '' if resume_at is None else resume_at.astimezone(_TAIPEI).strftime('%m/%d %H:%M')


def traffic_text(notice, resume_at):
    if notice == 'QUOTA_PAUSED':
        return ui_text('market_quota.paused').format(_back_at(resume_at))
    return {'QUOTA_SLOWED': ui_text('market_quota.slowed'), 'NO_DATA': ui_text('market_quota.no_data')}.get(notice, '')


def board_tip(view):
    """The whole explanation: why now, the broker's rule, and what it means for the alerts."""
    reason = {
        'QUOTA_SLOWED': ui_text('market_quota.slowed_tip').format(view.interval_seconds),
        'QUOTA_PAUSED': ui_text('market_quota.paused_tip').format(_back_at(view.resume_at)),
        'NO_DATA': ui_text('market_quota.no_data_tip'),
    }.get(view.notice, '')
    alerts = ui_text('market_quota.no_burst' if view.notice else 'market_quota.alert_delay')  # any notice means minutes without quotes
    return '\n'.join(line for line in (reason, ui_text('market_quota.rule') + '。', alerts) if line)
