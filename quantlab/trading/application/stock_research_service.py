"""A bounded stock job publishes one durable artifact only after complete success."""

from dataclasses import replace
from hashlib import sha256
from time import monotonic

from .codec import dumps, loads
from .stock_research import (
    CASH_METHOD,
    CASH_PRODUCER,
    PRODUCER,
    CashStockResearchArtifact,
    StockResearchArtifact,
    artifact_material,
    backtest_stock,
    cash_entitlements,
    validate_request,
)
from .research import BROKER_GENERATED_SPEC_VERSION, research_fingerprint
from quantlab.trading.domain.strategy import ResearchEvidence
from quantlab.trading.domain.validation import DomainError

MAX_SECONDS = 15 * 60
EVENT_KIND = 'official_stock_training_completed'


class StockResearchService:
    def __init__(self, sync, journal, clock, calendar, profile, *, timer=monotonic, profile_reader=None):
        self.sync, self.journal, self.clock = sync, journal, clock
        self.calendar, self.profile, self.timer = calendar, profile, timer
        self.profile_reader = profile_reader

    def run(self, strategy, spec, start, end, fees, treatment, *, partition='TRAINING', cancelled=lambda: False, max_seconds=MAX_SECONDS):
        validate_request(strategy, spec, treatment, fees, partition)
        if type(max_seconds) not in (int, float) or not 0 < max_seconds <= MAX_SECONDS:
            raise DomainError('validation_failed', 'bounded stock job deadline required')
        started = self.timer()
        heartbeat_at = started

        def checkpoint():
            nonlocal heartbeat_at
            now = self.timer()
            if cancelled():
                raise DomainError('research_cancelled', 'stock training cancelled without evidence')
            if now - started >= max_seconds:
                raise DomainError('research_timeout', 'stock training deadline exceeded')
            if now - heartbeat_at >= 5:
                self.journal.heartbeat(self.clock.now())
                heartbeat_at = now

        checkpoint()
        inputs = self.sync.research_inputs(spec.instrument_id, start, end, self.calendar, fees)
        if any(self.calendar.day_session(bar.trade_date).closes_at >= self.clock.now() for bar in inputs.batch.bars):
            raise DomainError('official_stock_coverage_missing', 'only completed training observations may enter research')
        prior = self.journal.replay()
        checkpoint()
        result = backtest_stock(strategy, spec, self.calendar, inputs, profile=self.profile, checkpoint=checkpoint)
        metadata = (
            *inputs.evidence(),
            ('stock_kind', treatment.stock_kind),
            ('day_trade', str(treatment.day_trade)),
            ('pnl_basis', 'raw-price-pnl; unmodeled entitlement crossings refused'),
            ('sizing', 'one instrument lot within raw-price entry cash allocation'),
            ('calendar_digest', sha256(dumps(self.calendar).encode()).hexdigest()),
        )
        cash_accounting = None
        if result.producer == CASH_PRODUCER:
            cash_accounting = cash_entitlements(result, inputs, checkpoint)
            metadata = tuple((key, 'raw-price-only; cash accrual reported separately' if key == 'pnl_basis' else value) for key, value in metadata) + (
                ('cash_method', CASH_METHOD),
                (
                    'cash_basis',
                    'gross issuer distribution; excludes personal withholding and remittance fees; '
                    'unrounded per-share arithmetic; issuer-specific rounding not modeled',
                ),
                ('cash_payable_basis', 'supplied payment schedule; not verified bank settlement'),
                ('cash_horizon', cash_accounting.as_of.isoformat()),
                ('cash_sizing', 'neither payable nor receivable funds entries; static allocation unchanged'),
                ('cash_performance', 'separate accrual total only; standard result and drawdown remain raw-price-only'),
            )
        clean_strategy = replace(strategy, evidence='', evidence_hash='', research_blob='')
        material = artifact_material(
            result, metadata, inputs.batch.events, fees, treatment, clean_strategy, spec, self.calendar, self.profile, cash_accounting=cash_accounting
        )
        result_hash = sha256(dumps(material).encode()).hexdigest()
        strategy_hash = strategy.definition.fingerprint if strategy.definition else sha256(dumps((strategy.form, strategy.policy)).encode()).hexdigest()
        evidence = ResearchEvidence('BACKTEST', strategy_hash, result.dataset_id, result.producer, self.clock.now(), 'TRAINING', result_hash)
        values = evidence, result, fees, treatment, metadata, inputs.batch.events, clean_strategy, spec, self.calendar, self.profile
        artifact = StockResearchArtifact(*values) if cash_accounting is None else CashStockResearchArtifact(*values, cash_accounting)
        payload = dumps(artifact)
        checkpoint()
        if self.profile_reader is not None and self.profile_reader() != self.profile:
            raise DomainError('source_invalid_evidence', 'stock source changed before publication')
        checkpoint()
        self.journal.append(EVENT_KIND, payload, self.clock.now(), expected_sequence=len(prior))
        return artifact

    def history(self):
        artifacts = []
        for event in self.journal.replay():
            if event.kind != EVENT_KIND:
                raise DomainError('source_invalid_evidence', 'unexpected stock evidence journal event')
            artifact = loads(event.payload)
            if type(artifact) not in (StockResearchArtifact, CashStockResearchArtifact):
                raise DomainError('source_invalid_evidence', 'stock artifact required')
            cash_accounting = artifact.cash_accounting if isinstance(artifact, CashStockResearchArtifact) else None
            material = artifact_material(
                artifact.result,
                artifact.metadata,
                artifact.events,
                artifact.fees,
                artifact.treatment,
                artifact.strategy,
                artifact.instrument,
                artifact.calendar,
                artifact.profile,
                cash_accounting=cash_accounting,
            )
            expected = sha256(dumps(material).encode()).hexdigest()
            strategy = artifact.strategy
            strategy_hash = strategy.definition.fingerprint if strategy.definition else sha256(dumps((strategy.form, strategy.policy)).encode()).hexdigest()
            fingerprints = (
                research_fingerprint(strategy, artifact.instrument, artifact.calendar, artifact.fees, artifact.result.dataset_id, artifact.profile),
            )
            if artifact.instrument.version == BROKER_GENERATED_SPEC_VERSION:
                # Accept artifacts persisted before broker-spec effective_at was normalized in fingerprints.
                fingerprints = (
                    *fingerprints,
                    research_fingerprint(
                        strategy,
                        artifact.instrument,
                        artifact.calendar,
                        artifact.fees,
                        artifact.result.dataset_id,
                        artifact.profile,
                        keep_effective_at=True,
                    ),
                )
            if (
                expected != artifact.evidence.result_hash
                or artifact.result.partition != 'TRAINING'
                or artifact.evidence.partition != 'TRAINING'
                or artifact.evidence.stage != 'BACKTEST'
                or artifact.evidence.dataset_id != artifact.result.dataset_id
                or artifact.evidence.producer != (CASH_PRODUCER if cash_accounting is not None else PRODUCER)
                or artifact.result.producer != artifact.evidence.producer
                or artifact.evidence.strategy_fingerprint != strategy_hash
                or artifact.result.fingerprint not in fingerprints
            ):
                raise DomainError('source_invalid_evidence', 'stock artifact integrity mismatch')
            artifacts.append(artifact)
        return tuple(artifacts)
