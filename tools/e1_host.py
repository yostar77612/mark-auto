"""Host-only operator for the prospective E1 protocol (ADR 0008, ADR 0009).

Run it yourself on the machine that owns the research workspace; it is not an AI tool, not an
IPC operation and not a UI action, and nothing here runs by itself. Every irreversible step is a
dry run until you add --commit, and the only step that touches the network (capture) needs
--network.

    python -m tools.e1_host config-template
    python -m tools.e1_host freeze --spec SPEC.json --config CONFIG.json --campaign-ref REF \
        --contract TAIFEX:TMF:202701 --interval 1m --first 2027-01-04 --last 2027-06-30 \
        --holiday 2027-02-08 ... [--expiry 2027-01-20] [--commit]
    python -m tools.e1_host status
    python -m tools.e1_host capture --reference REF --network
    python -m tools.e1_host capture --reference REF --from-app-cache      (or --from-dir FOLDER)
    python -m tools.e1_host evaluate --reference REF --commit
    python -m tools.e1_host summary
    python -m tools.e1_host cancel --reference REF --commit

The workspace and the irreversible registry are the ones the research app uses (AppPaths state and
control); --bootstrap selects another AppPaths root. The trading calendar is yours to supply:
nothing is inferred, so check every date against TAIFEX's official calendar before --commit.
status shows calendar facts and plan states only, never prices, bars or verdicts.
Do not run status while a capture or an evaluation is running in another window.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from quantlab.configuration import config_from_json
from quantlab.core import content_hash
from quantlab.data import SessionCalendar
from quantlab.research_core.adapters.workspace_store import AppPaths
from quantlab.research_core.application.walk_forward_inputs import research_controls
from quantlab.strict_json import loads
from quantlab.taifex_expiries import lookup_expiry
from quantlab.trading.domain.automatic_calendar import TMF_CLOSE, TMF_EXPIRY_CLOSE, TMF_OPEN
from quantlab.trading.domain.validation import DomainError, identity
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.trading.runtime.e1_qualification import E1QualificationHost
from quantlab.trading.runtime.e1_reader import read_e1_summaries

TAIPEI = ZoneInfo('Asia/Taipei')
MAX_INPUT_BYTES = 256 * 1024
# The official page lists the last 30 trading dates, about six calendar weeks.
CAPTURE_SOON_DAYS = 28
CAPTURE_LOST_DAYS = 42
SHOWN_DATES = 40
LIVE_STATES = ('reserved', 'captured', 'capturing', 'evaluating')
PLACEHOLDER = 'REPLACE'
CONFIG_TEMPLATE = {
    'initial_cash': PLACEHOLDER,
    'costs': {
        'commission_per_side': PLACEHOLDER,
        'tax_rate': PLACEHOLDER,
        'slippage_ticks': 1,
        'tax_rounding': 'half_up_twd',
        'effective_from': PLACEHOLDER,
        'version': PLACEHOLDER,
    },
    'max_position': 1,
    'initial_margin_per_contract': PLACEHOLDER,
    'maintenance_margin_per_contract': PLACEHOLDER,
    'margin_version': PLACEHOLDER,
    'settlement_mode': 'unsettled_pnl',
    'source_commit': 'unrecorded',
}
STATE_TEXT = {
    'committing': '凍結中斷（無法繼續）',
    'reserved': '已凍結，等待擷取',
    'capturing': '擷取進行中或曾中斷（中斷後無法續跑，仍可取消）',
    'captured': '擷取中，可繼續擷取',
    'evaluating': '評估進行中或曾中斷（無法重來）',
    'completed': '已完成評估',
    'failed': '已失敗（無法繼續，日期視窗仍被占用）',
    'cancelled': '已取消（日期視窗仍被占用）',
    'unreadable': '資料無法驗證',
}
WARNING = '[警告]'


class Usage(Exception):
    """A mistake in what the operator supplied; nothing was changed."""


def _read(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_INPUT_BYTES:
        raise Usage(f'找不到檔案或檔案過大：{path}')
    try:
        return path.read_text(encoding='utf-8-sig')
    except UnicodeDecodeError:
        raise Usage(f'檔案必須是 UTF-8 文字（PowerShell 5 的 > 會寫成 UTF-16，請改用 Out-File -Encoding utf8）：{path}') from None


def _json(path):
    try:
        value = loads(_read(path))
    except Exception as error:
        if isinstance(error, Usage):
            raise
        raise Usage(f'不是有效的 JSON：{path}') from None
    if type(value) is not dict:
        raise Usage(f'內容必須是一個 JSON 物件：{path}')
    return value


def _placeholders(value, where=''):
    if value == PLACEHOLDER:
        yield where or '(root)'
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _placeholders(item, f'{where}.{key}' if where else key)


def authority(arguments):
    """The research app's own workspace and irreversible registry, never a guessed location."""
    paths = AppPaths(Path(arguments.bootstrap)) if arguments.bootstrap else AppPaths.discover()
    try:
        controls = research_controls(paths)
    except Exception:
        raise Usage('不可回復紀錄的位置不安全，或仍有舊版預算紀錄需要先搬移；請先在研究 App 處理。') from None
    workspace = Path(paths.state)
    if not workspace.is_dir():
        raise Usage(f'找不到研究工作區：{workspace}')
    return workspace, controls / 'holdout-registry.sqlite3'


def app_cache(arguments):
    """The app's own download cache: AppPaths.cache of the same root the registry comes from."""
    paths = AppPaths(Path(arguments.bootstrap)) if arguments.bootstrap else AppPaths.discover()
    return Path(paths.cache)


def host_for(arguments):
    workspace, registry = authority(arguments)
    try:
        return E1QualificationHost(workspace, registry_path=registry)
    except DomainError:
        raise Usage('工作區或登記庫位置被拒絕（不可為符號連結，且登記庫不可放在工作區內）。') from None


def trading_days(arguments):
    """Explicit days only: a file of dates, or weekdays of a range minus the holidays you list."""
    if arguments.dates_file:
        found = []
        for line in _read(arguments.dates_file).splitlines():
            text = line.split('#', 1)[0].strip()
            if text:
                found.append(text)
    elif arguments.first and arguments.last:
        try:
            first, last = date.fromisoformat(arguments.first), date.fromisoformat(arguments.last)
            holidays = {date.fromisoformat(text) for text in arguments.holiday}
        except ValueError:
            raise Usage('日期必須是 YYYY-MM-DD。') from None
        if first > last or (last - first).days > 1000:
            raise Usage('--first 必須不晚於 --last，且範圍不超過 1000 天。')
        found = [
            (first + timedelta(days=n)).isoformat()
            for n in range((last - first).days + 1)
            if (first + timedelta(days=n)).weekday() < 5 and (first + timedelta(days=n)) not in holidays
        ]
    else:
        raise Usage('請用 --dates-file，或同時給 --first 與 --last（可加 --holiday）。')
    try:
        days = sorted({date.fromisoformat(text).isoformat() for text in found})
    except ValueError:
        raise Usage('交易日清單裡有無法解析的日期（需 YYYY-MM-DD）。') from None
    if len(days) != len(found):
        raise Usage('交易日清單裡有重複的日期。')
    weekend = [day for day in days if date.fromisoformat(day).weekday() >= 5]
    if weekend:
        raise Usage('清單裡有週六或週日（期貨日盤不開市，多一個不開市的日子會讓計畫永遠無法完成）：' + '、'.join(weekend[:10]))
    return days


def unlisted_weekdays(days):
    """Weekdays between the first and last day that the calendar leaves out: the holidays to double check."""
    if not days:
        return []
    first, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    listed = set(days)
    return [
        (first + timedelta(days=n)).isoformat()
        for n in range((last - first).days + 1)
        if (first + timedelta(days=n)).weekday() < 5 and (first + timedelta(days=n)).isoformat() not in listed
    ]


def expiry_for(arguments, config):
    month = arguments.contract.rsplit(':', 1)[-1]
    known = lookup_expiry('TMF', month)
    declared = config.get('instrument_expiries', {})
    if type(declared) is not dict or any(type(value) is not str for value in declared.values()):
        raise Usage('設定檔的 instrument_expiries 必須是 {合約: "YYYY-MM-DD"} 物件。')
    chosen = {value for value in (arguments.expiry, declared.get(arguments.contract), known and known['expiry_date']) if value}
    if len(chosen) != 1:
        raise Usage('到期日缺少或互相矛盾；請用 --expiry 給出期交所公告的最後交易日，並與設定檔、內建已驗證資料一致。')
    expiry = chosen.pop()
    try:
        date.fromisoformat(expiry)
    except (TypeError, ValueError):
        raise Usage('到期日必須是 YYYY-MM-DD。') from None
    return expiry


def calendar_for_days(days, contract, interval, expiry):
    rows = []
    for day in days:
        moment = date.fromisoformat(day)
        close = TMF_EXPIRY_CLOSE if day == expiry else TMF_CLOSE
        row = {
            'open': datetime.combine(moment, TMF_OPEN, tzinfo=TAIPEI).astimezone(timezone.utc),
            'end': datetime.combine(moment, close, tzinfo=TAIPEI).astimezone(timezone.utc),
            'trade_date': day,
            'session': 'day',
            'contract_id': contract,
            'source': 'operator-supplied-trading-days',
        }
        if interval != '1d':
            row['include_end'] = True
        rows.append(row)
    return SessionCalendar(rows, version='e1-operator-days-' + content_hash(days)[:16])


def problems_of(arguments, days, expiry):
    """What would make the protocol refuse, said in words before anything is attempted."""
    found = []
    today = protocol.utc_now().astimezone(TAIPEI).date()
    minimum = protocol.POLICY['minimum_observations']
    if len(days) < minimum:
        found.append(f'交易日只有 {len(days)} 天，至少需要 {minimum} 天（約六個月），否則永遠無法合格。')
    if arguments.interval != '1d' and len(days) > protocol.POLICY['max_minute_sessions']:
        found.append(f'分 K 計畫最多 {protocol.POLICY["max_minute_sessions"]} 個交易日。')
    if days and date.fromisoformat(days[0]) <= today:
        found.append('第一個交易日必須晚於今天（台北時間）：計畫要在任何一天發生之前凍結。')
    if days and arguments.interval != '1d' and days[-1] >= expiry:
        found.append('分 K 計畫不可包含到期日當天或之後（到期日提早收盤，引擎無法評分）。')
    if days and days[-1] > expiry:
        found.append('有交易日晚於到期日。')
    return found


def _listing(days):
    shown = '、'.join(days[:SHOWN_DATES])
    return shown + (f'……（共 {len(days)} 天）' if len(days) > SHOWN_DATES else '')


def freeze(arguments, out):
    host = host_for(arguments)
    try:
        identity(arguments.campaign_ref)
        protocol.validate_contract(arguments.contract)
    except Exception:
        raise Usage('--campaign-ref 或 --contract 格式不正確。') from None
    config = _json(arguments.config)
    unfilled = list(_placeholders(config))
    if unfilled:
        raise Usage('設定檔還有未填的欄位：' + '、'.join(unfilled))
    expiry = expiry_for(arguments, config)
    config['instrument_expiries'] = {arguments.contract: expiry}
    days = trading_days(arguments)
    found = problems_of(arguments, days, expiry)
    if found:
        raise Usage('\n'.join(found))
    try:
        built = config_from_json(config)
        calendar = calendar_for_days(days, arguments.contract, arguments.interval, expiry)
        spec = _read(arguments.spec)
        # Validate exactly what a real freeze would, and read (never write) whether its window is taken.
        plan = protocol.make_plan(
            workspace=host.workspace,
            registry=host.registry,
            campaign_ref=arguments.campaign_ref,
            contract_id=arguments.contract,
            signal_spec_json=spec,
            calendar=calendar,
            config=built,
            evidence_mode='synthetic_validation' if arguments.synthetic else 'production',
            dataset_interval=arguments.interval,
        )
    except Usage:
        raise
    except Exception:
        raise Usage('協定拒絕這份計畫（候選規格、設定檔或日曆不合格；設定檔裡的小數請寫成字串，例如 "0.00002"）。沒有寫入任何東西。') from None
    try:
        taken = host.window_taken(plan)
    except DomainError:
        raise Usage('無法讀取既有登記庫，所以無法確認日期視窗是否已被占用；沒有寫入任何東西。') from None
    if taken:
        raise Usage('這段日期與既有計畫重疊（同一商品的所有月份共用，取消或失敗的計畫也仍占用）；沒有寫入任何東西。')
    skipped = unlisted_weekdays(days)
    print('計畫預覽（尚未凍結，沒有寫入任何東西）', file=out)
    print(f'  合約 {arguments.contract}　週期 {arguments.interval}　模式 {"合成驗證（不構成證據）" if arguments.synthetic else "正式"}', file=out)
    print(f'  交易日 {len(days)} 天：{days[0]} ～ {days[-1]}　到期日 {expiry}', file=out)
    print(f'  範圍內沒有列入的平日 {len(skipped)} 天（視為休市）：{_listing(skipped) if skipped else "無"}', file=out)
    print('  日曆是你提供的；請對照期交所官方行事曆逐一核對上面的休市日與所有交易日，缺一天、多一天都會讓這個計畫永遠無法完成。', file=out)
    print(
        '  計畫綁定凍結當下的程式版本：之後任何更新只要動到 E1 相關原始碼，這個計畫就無法再擷取、評估或讀取結果；請固定在這個版本上操作，直到完成並記下 summary。',
        file=out,
    )
    if not arguments.commit:
        print('確認無誤後加上 --commit 才會凍結。凍結後無法修改，這段日期也不能再用於其他計畫。', file=out)
        return 0
    try:
        reference = host.freeze(
            campaign_ref=arguments.campaign_ref,
            contract_id=arguments.contract,
            signal_spec_json=spec,
            calendar=calendar,
            config=built,
            evidence_mode='synthetic_validation' if arguments.synthetic else 'production',
            dataset_interval=arguments.interval,
        )
    except DomainError:
        print('凍結被拒絕：可能是日期視窗剛被占用、時間已不在第一個交易日之前，或登記庫無法使用。沒有凍結任何東西。', file=out)
        return 1
    print(f'已凍結。計畫編號：{reference}', file=out)
    print('下一步：至少每週執行一次 capture，直到 status 顯示「已到期可擷取」為 0（期交所只保留最近 30 個交易日，漏掉就補不回來）。', file=out)
    return 0


def describe(row, today, out):
    if row['status'] == 'unreadable':
        print(f'{row["reference"]}　{STATE_TEXT["unreadable"]}', file=out)
        return
    print(f'{row["reference"]}', file=out)
    print(
        f'  {row["contract_id"]}　週期 {row["interval"]}　{"合成驗證" if row["evidence_mode"] != "production" else "正式"}　{STATE_TEXT.get(row["status"], row["status"])}',
        file=out,
    )
    if not row['source_current']:
        if row['status'] in LIVE_STATES:
            print(
                f'  {WARNING} 這個計畫是用舊版程式凍結的（凍結 {row["frozen_digest"]}、目前 {protocol.RUNTIME_SOURCE_DIGEST[:12]}）：'
                '目前安裝的程式無法再擷取或評估它（已存資料仍在，日期視窗仍被占用）。',
                file=out,
            )
        elif row['status'] == 'completed':
            print(
                f'  {WARNING} 這個計畫完成後程式版本又變了（凍結 {row["frozen_digest"]}、目前 {protocol.RUNTIME_SOURCE_DIGEST[:12]}）：summary 讀不到它的結果。',
                file=out,
            )
    pending = row['pending_dates']
    print(f'  交易日 {row["sessions"]} 天（{row["first_date"]} ～ {row["last_date"]}），已擷取 {row["captured"]} 天，待擷取 {len(pending)} 天', file=out)
    past = [day for day in pending if date.fromisoformat(day) < today]
    if past and row['status'] in ('reserved', 'captured'):
        age = (today - date.fromisoformat(past[0])).days
        runs = -(-len(past) // protocol.POLICY['max_capture_sessions'])
        print(
            f'  最早待擷取：{past[0]}（已過 {age} 天）；已到期可擷取 {len(past)} 天，每次最多 {protocol.POLICY["max_capture_sessions"]} 天，約需執行 capture {runs} 次（檔案已存在本機時，--from-dir 或 --from-app-cache 一次讀完）',
            file=out,
        )
        if age > CAPTURE_LOST_DAYS:
            print(
                f'  {WARNING} 這一天的檔案可能已從期交所頁面消失（遇長假時 30 個交易日會超過 42 天，所以不一定）：先執行 capture 確認（本機已存的檔案可用 --from-dir 或 --from-app-cache 補上）；仍取不到才考慮取消。',
                file=out,
            )
        elif age >= CAPTURE_SOON_DAYS:
            print(f'  {WARNING} 請盡快執行 capture：期交所只保留最近 30 個交易日。', file=out)


def status(arguments, out):
    host = host_for(arguments)
    try:
        rows = host.overview()
    except DomainError:
        print('無法讀取登記庫（尚未凍結任何計畫，或登記庫不可用）。', file=out)
        return 1
    today = protocol.utc_now().astimezone(TAIPEI).date()
    wanted = [row for row in rows if not arguments.reference or row['reference'] == arguments.reference]
    if not wanted:
        print('沒有計畫。', file=out)
        return 0
    for row in wanted:
        describe(row, today, out)
    return 0


def _row(host, reference):
    try:
        return next((row for row in host.overview() if row['reference'] == reference), None)
    except DomainError:
        return None


LOCAL_CAPTURE_CALLS = 40


def capture(arguments, out):
    chosen = [bool(arguments.network), bool(arguments.from_dir), bool(arguments.from_app_cache)]
    if sum(chosen) != 1:
        raise Usage(
            '請指定一個擷取來源：--network（連線到 www.taifex.com.tw 下載官方逐筆檔，每次最多 8 個交易日）、'
            '--from-dir 資料夾（讀取該資料夾裡已存的官方檔，不連線），或 --from-app-cache（讀取 App 自己的下載存檔，不連線）。'
        )
    directory = None
    if arguments.from_dir or arguments.from_app_cache:
        directory = Path(arguments.from_dir) if arguments.from_dir else app_cache(arguments)
        if not directory.is_absolute() or not directory.is_dir():
            raise Usage(f'找不到資料夾（需要完整路徑）：{directory}')
    host = host_for(arguments)
    # Reading local files costs no request, so a call keeps going while it still adds sessions.
    calls = 1 if directory is None else LOCAL_CAPTURE_CALLS
    before = None
    for _ in range(calls):
        try:
            host.capture(arguments.reference, network_authorized=directory is None, archive_directory=directory)
        except DomainError:
            print(
                (
                    '這次沒有擷取。可能原因：來源連不上（計畫保持原狀，可稍後重試）、計畫已終止、計畫是用舊版程式凍結的，或檔案內容不合格。'
                    if directory is None
                    else '這次沒有擷取。可能原因：資料夾無法讀取、資料夾太大（最多讀 5000 個檔案與 5000 個資料夾；計畫保持原狀，整理後可重試）、'
                    '計畫已終止、計畫是用舊版程式凍結的，或這是日 K 計畫（讀取本機檔案只支援分 K 計畫）。'
                )
                + '請執行 status 查看計畫狀態。',
                file=out,
            )
            return 1
        row = _row(host, arguments.reference)
        count = None if row is None else row['captured']
        if count == before:
            break
        before = count
    print(
        '擷取完成。'
        if directory is None
        else f'擷取完成（讀取資料夾 {directory}，沒有連線）。資料夾裡沒有、檔案損壞或不是該日的完整日盤、'
        '或同一天有多個不同檔案（例如 App 下載存檔同一天留有兩個版本，請只留一份）的日期會維持待擷取；整理後再執行一次即可。',
        file=out,
    )
    return status(arguments, out)


def evaluate(arguments, out):
    if not arguments.commit:
        raise Usage('評估只有一次機會，失敗或中斷後不能重來；確認所有交易日都已擷取、且最後一天已收盤後，加上 --commit。')
    host = host_for(arguments)
    row = _row(host, arguments.reference)
    if row is None or row['status'] == 'unreadable':
        print('找不到這個計畫，或它無法驗證。沒有評估，計畫沒有被消耗。', file=out)
        return 1
    reasons = []
    if row['status'] not in ('reserved', 'captured'):
        reasons.append(f'計畫狀態是「{STATE_TEXT.get(row["status"], row["status"])}」，不能評估。')
    elif not row['source_current']:
        reasons.append('計畫是用舊版程式凍結的，目前的程式無法評估它。')
    else:
        if row['pending_dates']:
            reasons.append(f'還有 {len(row["pending_dates"])} 天沒有擷取（{_listing(row["pending_dates"])}）；現在評估會讓計畫作廢。')
        today = protocol.utc_now().astimezone(TAIPEI).date()
        if date.fromisoformat(row['last_date']) >= today:
            reasons.append(f'最後一個交易日 {row["last_date"]} 還沒過完。')
    if reasons:
        print('沒有評估，計畫沒有被消耗：\n' + '\n'.join(reasons), file=out)
        return 1
    print('評估進行中，最長約 15 分鐘；請勿中斷，也不要同時執行其他指令（中斷會讓計畫作廢）。', file=out)
    try:
        host.evaluate(arguments.reference)
    except DomainError:
        after = _row(host, arguments.reference)
        if after is not None and after['status'] in ('failed', 'evaluating'):
            print('評估沒有完成，這個計畫已被消耗。請執行 status 查看計畫狀態。', file=out)
        elif after is not None and after['status'] == 'cancelled':
            print('評估期間這個計畫被取消了：評估已經跑過，但結果被丟棄，計畫已被消耗。', file=out)
        else:
            print('評估沒有開始，計畫沒有被消耗；請執行 status 查看計畫狀態後再試。', file=out)
        return 1
    print('評估完成。請執行 summary 查看結果，並立刻記下結論。', file=out)
    return 0


def summary(arguments, out):
    host = host_for(arguments)
    try:
        rows = read_e1_summaries(host.workspace, registry_path=host.registry)
    except DomainError:
        print('無法讀取評估結果（登記庫不可用，或有紀錄無法驗證）。', file=out)
        return 1
    if not rows:
        print('沒有已完成的正式評估。', file=out)
    for row in rows:
        print(
            f'{row.candidate_ref}　週期 {row.dataset_interval}　結論 {row.verdict}　樣本 {row.sample_count} 天　完成於 {row.completed_at.isoformat()}', file=out
        )
    try:
        stranded = [r for r in host.overview() if r['status'] == 'completed' and r['evidence_mode'] == 'production' and not r['source_current']]
    except DomainError:
        stranded = []
    if stranded:
        print(f'{WARNING} 另有 {len(stranded)} 個已完成的正式計畫因程式版本與凍結時不同而讀不到結果（資料仍在登記庫，請用凍結時的版本讀取）。', file=out)
    return 0


def cancel(arguments, out):
    if not arguments.commit:
        raise Usage('取消後計畫無法恢復，且日期視窗仍被占用；確定要取消請加上 --commit。')
    host = host_for(arguments)
    row = _row(host, arguments.reference)
    if row is None:
        print('找不到這個計畫。', file=out)
        return 1
    if row['status'] not in LIVE_STATES:
        print(f'計畫狀態是「{STATE_TEXT.get(row["status"], row["status"])}」，不能也不需要取消；沒有改動任何東西。', file=out)
        return 1
    try:
        host.cancel(arguments.reference)
    except DomainError:
        print('取消沒有成功；請執行 status 查看計畫狀態。', file=out)
        return 1
    print('已取消。', file=out)
    return 0


def template(arguments, out):
    print(json.dumps(CONFIG_TEMPLATE, indent=2, ensure_ascii=False), file=out)
    print('# 把每個 REPLACE 換成你確認過的數字（手續費、期交稅、保證金等）；範本刻意不能直接使用。', file=sys.stderr)
    print('# 小數請寫成字串，例如 "tax_rate": "0.00002"（JSON 的小數會被拒絕）；整數可以直接寫。', file=sys.stderr)
    return 0


def parser():
    root = argparse.ArgumentParser(prog='python -m tools.e1_host', description=__doc__.split('\n', 1)[0])
    root.add_argument('--bootstrap', help='AppPaths 根目錄；省略時使用研究 App 的預設位置')
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('config-template', help='印出回測設定檔範本（需自行填值）')
    first = commands.add_parser('freeze', help='凍結計畫（預設只預覽，--commit 才寫入）')
    first.add_argument('--spec', required=True, help='候選規格 JSON 檔')
    first.add_argument('--config', required=True, help='回測設定 JSON 檔')
    first.add_argument('--campaign-ref', required=True)
    first.add_argument('--contract', required=True, help='例如 TAIFEX:TMF:202701')
    first.add_argument('--interval', required=True, choices=protocol.POLICY['dataset_intervals'])
    first.add_argument('--dates-file', help='每行一個 YYYY-MM-DD 的交易日清單（# 開頭為註解）')
    first.add_argument('--first', help='範圍起日（含）；與 --last 併用，取週一到週五')
    first.add_argument('--last', help='範圍迄日（含）')
    first.add_argument('--holiday', action='append', default=[], help='範圍內要排除的休市日，可重複')
    first.add_argument('--expiry', help='最後交易日 YYYY-MM-DD（已內建驗證資料之外的月份必填）')
    first.add_argument('--synthetic', action='store_true', help='合成驗證模式：不構成證據')
    first.add_argument('--commit', action='store_true')
    listing = commands.add_parser('status', help='列出計畫與日曆事實（不含價格或結果）')
    listing.add_argument('--reference')
    taking = commands.add_parser('capture', help='擷取已收盤的交易日（--network 連線官方網站，或讀取已存的官方檔）')
    taking.add_argument('--reference', required=True)
    taking.add_argument('--network', action='store_true', help='連線到期交所官方網站下載')
    taking.add_argument('--from-dir', help='讀取這個資料夾裡已存的官方檔（Daily_YYYY_MM_DD.zip，或 App 下載存檔的版面）；不連線')
    taking.add_argument('--from-app-cache', action='store_true', help='讀取 App 自己的下載存檔（AppPaths.cache）；不連線')
    scoring = commands.add_parser('evaluate', help='評估（只有一次機會，需 --commit）')
    scoring.add_argument('--reference', required=True)
    scoring.add_argument('--commit', action='store_true')
    commands.add_parser('summary', help='列出已完成的正式評估結論')
    stopping = commands.add_parser('cancel', help='取消計畫（需 --commit）')
    stopping.add_argument('--reference', required=True)
    stopping.add_argument('--commit', action='store_true')
    return root


COMMANDS = {
    'config-template': template,
    'freeze': freeze,
    'status': status,
    'capture': capture,
    'evaluate': evaluate,
    'summary': summary,
    'cancel': cancel,
}


def main(argv=None, *, out=None):
    out = out or sys.stdout
    arguments = parser().parse_args(argv)
    try:
        return COMMANDS[arguments.command](arguments, out)
    except Usage as error:
        print(str(error), file=out)
        return 2


if __name__ == '__main__':
    sys.exit(main())
