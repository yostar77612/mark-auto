"""Python 3.11 dataclass compatibility regression tests for _NoticeFacts."""

from dataclasses import MISSING, FrozenInstanceError, fields, is_dataclass, replace
from datetime import datetime, timezone
from types import MappingProxyType
import unittest

from quantlab.trading.runtime.manual_trading import _EMPTY_ADOPTED, _EMPTY_REFUSALS, _NoticeFacts


class ManualNoticeFactsCompatTests(unittest.TestCase):
    def test_no_field_uses_unhashable_bare_default(self):
        self.assertTrue(is_dataclass(_NoticeFacts))
        self.assertTrue(_NoticeFacts.__dataclass_params__.frozen)
        field_map = {item.name: item for item in fields(_NoticeFacts)}
        for item in field_map.values():
            if item.default is not MISSING:
                # Python 3.11 dataclasses rejects bare defaults whose type sets __hash__ = None (e.g. mappingproxy).
                self.assertIsNotNone(item.default.__class__.__hash__, msg=f'field {item.name} has unhashable bare default')
                self.assertNotIsInstance(item.default, MappingProxyType, msg=f'field {item.name} uses bare mappingproxy default')
        for name, sentinel in (('quote_refusals', _EMPTY_REFUSALS), ('adopted_as_of', _EMPTY_ADOPTED)):
            item = field_map[name]
            self.assertIs(item.default, MISSING)
            self.assertIsNot(item.default_factory, MISSING)
            self.assertTrue(callable(item.default_factory))
            self.assertIs(item.default_factory(), sentinel)

    def test_omitted_defaults_stay_immutable_typed_sentinels(self):
        facts = _NoticeFacts()
        self.assertIsNone(facts.stamp)
        self.assertEqual(facts.observed, ())
        self.assertFalse(facts.unrecognized)
        self.assertEqual(facts.error, '')
        self.assertIsInstance(facts.quote_refusals, MappingProxyType)
        self.assertIsInstance(facts.adopted_as_of, MappingProxyType)
        self.assertIs(facts.quote_refusals, _EMPTY_REFUSALS)
        self.assertIs(facts.adopted_as_of, _EMPTY_ADOPTED)
        self.assertEqual(dict(facts.quote_refusals), {})
        self.assertEqual(dict(facts.adopted_as_of), {})
        with self.assertRaises(TypeError):
            facts.quote_refusals['2330'] = 'limit_locked'  # type: ignore[index]
        with self.assertRaises(TypeError):
            facts.adopted_as_of['sim'] = datetime(2026, 1, 2, tzinfo=timezone.utc)  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            facts.error = 'mutated'  # type: ignore[misc]

    def test_explicit_maps_and_replace_preserve_behavior(self):
        moment = datetime(2026, 1, 2, 1, 30, tzinfo=timezone.utc)
        refusals = MappingProxyType({'TXF': 'limit_locked'})
        adopted = MappingProxyType({'sim-fut': moment})

        omitted = _NoticeFacts(error='not_connected')
        self.assertIs(omitted.quote_refusals, _EMPTY_REFUSALS)
        self.assertIs(omitted.adopted_as_of, _EMPTY_ADOPTED)
        self.assertEqual(omitted.error, 'not_connected')

        explicit = _NoticeFacts(
            stamp=(1, 2, ('sim-fut',), object()),
            quote_refusals=refusals,
            unrecognized=True,
            error='operation_failed',
            adopted_as_of=adopted,
        )
        self.assertIs(explicit.quote_refusals, refusals)
        self.assertIs(explicit.adopted_as_of, adopted)
        self.assertTrue(explicit.unrecognized)

        updated = replace(explicit, error='', adopted_as_of=_EMPTY_ADOPTED)
        self.assertEqual(updated.error, '')
        self.assertIs(updated.quote_refusals, refusals)
        self.assertIs(updated.adopted_as_of, _EMPTY_ADOPTED)
        self.assertEqual(updated.stamp, explicit.stamp)
        self.assertTrue(updated.unrecognized)
        with self.assertRaises(FrozenInstanceError):
            updated.unrecognized = False  # type: ignore[misc]

        cleared = replace(omitted, error='')
        self.assertEqual(cleared.error, '')
        self.assertIs(cleared.quote_refusals, _EMPTY_REFUSALS)
        self.assertIs(cleared.adopted_as_of, _EMPTY_ADOPTED)


if __name__ == '__main__':
    unittest.main()
