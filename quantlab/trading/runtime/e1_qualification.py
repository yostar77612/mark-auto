"""Trusted host orchestration for prospective single-candidate E1 evaluation.

No method is an AI tool or IPC handler. Capture requires a separate explicit host
acquisition: a network action, or (minute plans) official archives already saved on this computer. Public operations return only a reference or no value, never OOS
results. Real data is used only when the owner later operates this host workflow.
"""

from quantlab.backtest import run_backtest
from quantlab.core import canonical_json, content_hash
from quantlab.research import _run_bounded
from quantlab.significance import mean_positive_test, required_observations
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.trading.runtime import e1_source as source
from quantlab.trading.runtime import e1_store as store
from quantlab.trading.runtime.v1_signal_source import validated_spec
from quantlab.verdict import LEVELS, half_sample_flags, judge
from pathlib import Path
import sqlite3
import time

# A reader (the operator's status) may hold a lock for a few milliseconds at the very moment a
# claim or write commits. Waiting briefly is what keeps such a collision from ending a plan.
WAIT = {'busy_ms': 2000, 'commit_busy_ms': 2000}


def _evaluate(dataset, spec_json, config):
    """One fixed spec, one full predeclared window; only minimal E1 leaves worker.

    Both chronological halves must also compound above 1 (policy regime_check).
    """
    result = run_backtest(dataset, validated_spec(spec_json), config)
    returns = [row['return'] for row in result.metrics['daily_returns']]
    stats = mean_positive_test(returns, n_bootstrap=protocol.POLICY['bootstrap_draws'], seed=protocol.POLICY['bootstrap_seed'])
    flags = half_sample_flags(returns)
    verdict = judge(stats, required_observations(returns), returns, flags, closed_trades=result.metrics['trade_count'])['level']
    return {'verdict': verdict, 'sample_count': len(returns), 'result_hash': content_hash(result)}


def _outcome(value):
    if (
        type(value) is not dict
        or set(value) != {'verdict', 'sample_count', 'result_hash'}
        or value['verdict'] not in LEVELS
        or type(value['sample_count']) is not int
        or not 1 <= value['sample_count'] <= protocol.POLICY['max_bars']
        or not protocol.is_hash(value['result_hash'])
    ):
        protocol.refuse()
    return value


class E1QualificationHost:
    """Host composition supplies authoritative bootstrap controls, never user JSON."""

    def __init__(self, workspace, *, registry_path):
        self.workspace, self.registry = store.safe_paths(workspace, registry_path)

    def freeze(self, *, campaign_ref, contract_id, signal_spec_json, calendar, config, evidence_mode='production', dataset_interval='1d'):
        """Freeze candidate, future calendar, source, costs and policy; consume once.

        The data interval is frozen with the plan: '1d' reads the official daily report,
        '1m' and '5m' the official tick archives, and a receipt qualifies only that interval.
        """
        try:
            plan = protocol.make_plan(
                workspace=self.workspace,
                registry=self.registry,
                campaign_ref=campaign_ref,
                contract_id=contract_id,
                signal_spec_json=signal_spec_json,
                calendar=calendar,
                config=config,
                evidence_mode=evidence_mode,
                dataset_interval=dataset_interval,
            )
            return store.reserve(self.registry, self.workspace, plan)
        except Exception:
            raise DomainError('candidate_unavailable') from None

    def _load(self, reference, *, statuses):
        with store.connection(self.registry, busy_ms=2000) as db:
            plan, status, binding, receipt = store.load(db, reference, self.workspace)
        if status not in statuses or receipt is not None:
            protocol.refuse()
        calendar, config = protocol.validate_plan(plan, workspace=self.workspace, registry=self.registry)
        return plan, calendar, config, binding

    def _fail(self, reference):
        # Failure to update is still fail-closed: evaluating/capturing are not
        # admissible evidence and their already committed coverage is never freed.
        try:
            store.terminate(self.registry, self.workspace, reference, 'failed')
        except Exception:
            pass

    def _release(self, reference, status):
        try:
            store.release_capture(self.registry, self.workspace, reference, status)
        except Exception:
            return False
        return True

    @staticmethod
    def _acquire(plan, have, request_started_at, directory):
        """slot -> (row, archive digest) for every session the chosen source can show now."""
        if plan['dataset_interval'] != '1d':
            return source.minute_rows(plan, have, request_started_at, directory=directory)
        selected, response_digest = source.projected_rows(source.fetch_daily(), plan, request_started_at)
        return {slot: (row, response_digest) for slot, row in selected.items()}

    def capture(self, reference, *, network_authorized=False, archive_directory=None):
        """One explicit acquisition; append immutable planned sessions, never overwrite.

        A no-new-session response does not evaluate or retry evaluation. Each
        later acquisition is a new explicit host call, with the same frozen plan.
        ``archive_directory`` (minute plans only) replaces the request: the official archives already saved there,
        in the official file name or in the app's download cache layout, are read instead and nothing is fetched.
        A minute plan asks for at most a few sessions per call. When the official source cannot
        be reached, nothing is written and the claim is handed back, so a flaky connection never
        ends a window that took months to observe; sessions it does not list yet stay pending.
        """
        # Exactly one source: an explicit network action, or official archives already on this computer.
        if (network_authorized is True) == (archive_directory is not None) or (archive_directory is not None and not isinstance(archive_directory, Path)):
            protocol.refuse()
        claimed = False
        prior_status = None
        try:
            plan, _, _, _ = self._load(reference, statuses=('reserved', 'captured'))
            if archive_directory is not None and plan['dataset_interval'] == '1d':
                protocol.refuse()  # before the claim: a refusal after it would end the plan
            with store.connection(self.registry, write=True, **WAIT) as db:
                _, status, _, _ = store.load(db, reference, self.workspace)
                if status not in ('reserved', 'captured'):
                    protocol.refuse()
                prior_status = status
                have = {slot for (slot,) in db.execute('SELECT slot FROM e1_captures WHERE reference=?', (reference,))}
                db.execute("UPDATE e1_plans SET status='capturing' WHERE reference=?", (reference,))
            # Only a claim that committed is a claim: a lock that stopped the commit leaves the plan untouched.
            claimed = True
            request_started_at = protocol.utc_now()
            selected = self._acquire(plan, have, request_started_at, archive_directory)
            captured_at = protocol.utc_now()
            if captured_at < request_started_at:
                protocol.refuse()
            try:
                with store.connection(self.registry, write=True, **WAIT) as db:
                    _, status, _, _ = store.load(db, reference, self.workspace)
                    if status != 'capturing':
                        protocol.refuse()
                    for slot, (row, response_digest) in selected.items():
                        prior = db.execute('SELECT payload FROM e1_captures WHERE reference=? AND slot=?', (reference, slot)).fetchone()
                        if prior is not None:
                            if protocol.decode(prior[0])['row'] != row:
                                protocol.refuse()
                            continue
                        payload = {'row': row, 'response_digest': response_digest}
                        db.execute(
                            'INSERT INTO e1_captures VALUES (?,?,?,?,?)',
                            (reference, slot, canonical_json(payload), protocol.text_time(captured_at), content_hash(payload)),
                        )
                    db.execute("UPDATE e1_plans SET status='captured' WHERE reference=?", (reference,))
            except sqlite3.OperationalError:
                # The write rolled back as a whole (a lock that outlasted the wait): nothing was kept, so hand the claim back.
                raise source.SourceUnavailable from None
        except source.SourceUnavailable:
            if claimed and not self._release(reference, prior_status):
                self._fail(reference)
            raise DomainError('candidate_unavailable') from None
        except BaseException:
            if claimed:
                self._fail(reference)
            raise DomainError('candidate_unavailable') from None

    def evaluate(self, reference):
        """Consume a single attempt before starting; no resume/retry of unknown work."""
        started = time.monotonic()
        claimed = False
        try:
            plan, calendar, config, _ = self._load(reference, statuses=('reserved', 'captured'))
            if max(row['end'] for row in calendar.sessions) > protocol.utc_now():
                protocol.refuse()
            with store.connection(self.registry, write=True, **WAIT) as db:
                _, status, _, _ = store.load(db, reference, self.workspace)
                if status not in ('reserved', 'captured'):
                    protocol.refuse()
                db.execute("UPDATE e1_plans SET status='evaluating' WHERE reference=?", (reference,))
            # Only a claim that committed consumes the plan: a lock that stopped the commit leaves it untouched.
            claimed = True
            # The single attempt is claimed and durable. Rebuilding the dataset replays every captured
            # bar (seconds for a minute plan), far past a connection's own deadline, so no lock is held.
            with store.connection(self.registry, busy_ms=2000) as db:
                captures = db.execute('SELECT slot,payload,captured_at,digest FROM e1_captures WHERE reference=? ORDER BY slot', (reference,)).fetchall()
            dataset, dataset_binding = source.captured_dataset(plan, captures)
            dataset_binding['evaluation_started_at'] = protocol.text_time(protocol.utc_now())
            with store.connection(self.registry, write=True, **WAIT) as db:
                bound = db.execute(
                    "UPDATE e1_plans SET dataset_binding=? WHERE reference=? AND status='evaluating' AND dataset_binding IS NULL",
                    (canonical_json(dataset_binding), reference),
                )
                if bound.rowcount != 1:
                    protocol.refuse()
            # Exact input dataset and one-attempt state are durable BEFORE scoring.
            outcome = _outcome(
                _run_bounded(
                    _evaluate,
                    (dataset, plan['spec_json'], config),
                    deadline=started + protocol.POLICY['max_runtime_seconds'],
                    config={
                        'process_start_method': 'spawn',
                        'worker_memory_mb': protocol.POLICY['worker_memory_mb'],
                        'max_ipc_bytes': protocol.POLICY['max_ipc_bytes'],
                    },
                )['value']
            )
            if outcome['sample_count'] != len({bar.trade_date for bar in dataset.bars}):
                protocol.refuse()
            completed = protocol.utc_now()
            if completed < protocol.timestamp(dataset_binding['evaluation_started_at']):
                protocol.refuse()
            receipt = {
                'protocol': protocol.PROTOCOL,
                'reference': reference,
                'plan_hash': content_hash(plan),
                'dataset_binding_hash': content_hash(dataset_binding),
                'source_digest': plan['source_digest'],
                'completed_at': protocol.text_time(completed),
                'outcome': outcome,
            }
            receipt['receipt_hash'] = content_hash(receipt)
            with store.connection(self.registry, write=True, **WAIT) as db:
                stored, status, binding, previous = store.load(db, reference, self.workspace)
                if status != 'evaluating' or previous is not None or binding != dataset_binding or stored != plan:
                    protocol.refuse()
                # Atomic terminal receipt, never a replaceable UI/export sidecar.
                db.execute("UPDATE e1_plans SET status='completed',receipt=? WHERE reference=?", (canonical_json(receipt), reference))
        except BaseException:
            if claimed:
                self._fail(reference)
            raise DomainError('candidate_unavailable') from None

    def overview(self):
        """Plan states and calendar facts for the operator; never prices, bars, verdicts or counts of results."""
        try:
            return store.overview(self.registry, self.workspace)
        except Exception:
            raise DomainError('candidate_unavailable') from None

    def window_taken(self, plan):
        """Read-only: is this plan's date window already consumed by an earlier plan or campaign?"""
        try:
            return store.window_taken(self.registry, plan)
        except Exception:
            raise DomainError('candidate_unavailable') from None

    def cancel(self, reference):
        try:
            store.terminate(self.registry, self.workspace, reference, 'cancelled')
        except Exception:
            raise DomainError('candidate_unavailable') from None
