from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.application.context import QuoteBatch
from quantlab.trading.application.workflows import fill_local_pending
from quantlab.trading.domain.models import Environment, OrderStatus
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.protocol import Operation, Request
from quantlab.trading.runtime.server import _dispatch
from tests import test_trading_application as local


class QuoteTests(unittest.TestCase):
    def test_only_local_can_trigger_stop_even_at_entry_limit(self):
        case = local.ApplicationLifecycleTests()
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        with patch.object(local, 'WORKSPACE', Path(workspace.name)):
            case.setUp()
        self.addCleanup(case.tearDown)
        engine = case.engine
        engine.research_runner = None
        _, plan = case.submit(case.deploy(local.Market.INDEX_FUTURE))
        fill_local_pending(engine)
        local.grow_snapshot(engine, local.NEARLY_FULL)
        previous = engine.quotes.copy()
        quote = previous[plan.instrument_id]
        stop = replace(quote, last=plan.stop_price, bid=plan.stop_price, sequence=(quote.sequence or 0) + 1)
        version = engine.state.version
        gateway = engine.gateways[plan.account_ref]
        with patch.object(gateway, 'submit', wraps=gateway.submit) as send:
            for environment in (Environment.BROKER_SIMULATION, Environment.LIVE, Environment.LOCAL):
                bundle = SimpleNamespace(launch=SimpleNamespace(environment=environment), account_refs=(plan.account_ref,), engine=engine)
                request = Request(
                    'batch', environment, plan.account_ref, datetime.now(timezone.utc) + timedelta(seconds=10), Operation.QUOTES, quotes=QuoteBatch((stop,))
                )
                if environment is Environment.LOCAL:
                    result = _dispatch(bundle, request)
                    self.assertIsNotNone(result.metrics)
                    self.assertEqual(engine.quotes[plan.instrument_id], stop)
                    send.assert_called_once()
                    fill_local_pending(engine)
                    self.assertEqual(len(engine.state.orders), 2)
                    self.assertEqual(engine.state.orders[-1].status, OrderStatus.FILLED)
                    self.assertFalse(any(lot.quantity for lot in engine.state.positions))
                else:
                    with self.assertRaises(DomainError) as error:
                        _dispatch(bundle, request)
                    self.assertEqual(error.exception.code, 'capability_missing')
                    self.assertEqual(engine.quotes, previous)
                    self.assertEqual((engine.state.version, len(engine.state.orders)), (version, 1))
                    send.assert_not_called()
