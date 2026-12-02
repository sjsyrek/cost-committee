"""The stdlib structural checks in scripts/ledger_checks.py mirror claim/1, query/1 and estimate/1.

They reuse the schema contract fixtures: every valid fixture passes and every invalid one fails, so
ledger.py can refuse a malformed claim or query without the jsonschema package.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from ledger_checks import check_claim, check_estimate, check_pricing, check_query  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "schemas"


def load(path: Path) -> Any:
    return json.loads(path.read_text())


class ClaimCheckTest(unittest.TestCase):
    def test_every_valid_claim_fixture_passes(self) -> None:
        for path in sorted((FIXTURES / "claim" / "valid").glob("*.json")):
            with self.subTest(fixture=path.name):
                self.assertEqual(check_claim(load(path)), [])

    def test_every_invalid_claim_fixture_fails(self) -> None:
        for path in sorted((FIXTURES / "claim" / "invalid").glob("*.json")):
            case = load(path)
            with self.subTest(fixture=path.name, why=case["why"]):
                self.assertNotEqual(check_claim(case["instance"]), [])

    def test_non_object_and_wrong_types_fail(self) -> None:
        valid = load(FIXTURES / "claim" / "valid" / "metered-sms-redundant-calls.json")
        self.assertNotEqual(check_claim([valid]), [])
        for key, bad in (("line_items", "usage:x"), ("effort", 3), ("queries", ["queries/a.json"] * 2)):
            with self.subTest(key=key):
                self.assertNotEqual(check_claim({**valid, key: bad}), [])

    def test_boolean_is_not_a_line_number(self) -> None:
        valid = load(FIXTURES / "claim" / "valid" / "code-polling-estimated-performance-only.json")
        valid["code_locations"] = [{"file": "a.py", "line": True}]
        self.assertNotEqual(check_claim(valid), [])

    def test_trailing_newline_does_not_satisfy_an_anchored_pattern(self) -> None:
        valid = load(FIXTURES / "claim" / "valid" / "metered-sms-redundant-calls.json")
        self.assertNotEqual(check_claim({**valid, "id": "sms\n"}), [])


class QueryCheckTest(unittest.TestCase):
    def test_every_valid_query_fixture_passes(self) -> None:
        for path in sorted((FIXTURES / "query" / "valid").glob("*.json")):
            with self.subTest(fixture=path.name):
                self.assertEqual(check_query(load(path)), [])

    def test_every_invalid_query_fixture_fails(self) -> None:
        for path in sorted((FIXTURES / "query" / "invalid").glob("*.json")):
            case = load(path)
            with self.subTest(fixture=path.name, why=case["why"]):
                self.assertNotEqual(check_query(case["instance"]), [])

    def test_prefix_needs_a_string_and_group_by_is_unique(self) -> None:
        base: dict[str, Any] = {"schema_version": "query/1", "table": "perf", "measure": {"fn": "count"}}
        bad_prefix = {**base, "where": [{"column": "route", "op": "prefix", "value": 3}]}
        self.assertNotEqual(check_query(bad_prefix), [])
        self.assertNotEqual(check_query({**base, "group_by": ["route", "route"]}), [])
        self.assertEqual(check_query({**base, "group_by": ["route"], "order": "value_asc"}), [])


class EstimateCheckTest(unittest.TestCase):
    def test_every_valid_estimate_fixture_passes(self) -> None:
        for path in sorted((FIXTURES / "estimate" / "valid").glob("*.json")):
            with self.subTest(fixture=path.name):
                self.assertEqual(check_estimate(load(path)), [])

    def test_every_invalid_estimate_fixture_fails(self) -> None:
        for path in sorted((FIXTURES / "estimate" / "invalid").glob("*.json")):
            case = load(path)
            with self.subTest(fixture=path.name, why=case["why"]):
                self.assertNotEqual(check_estimate(case["instance"]), [])

    def test_low_above_high_fails(self) -> None:
        doc = load(FIXTURES / "estimate" / "valid" / "sms-and-database-with-traffic.json")
        doc["items"][0]["quantity"] = {"low": 5, "high": 4}
        self.assertIn("items[0]/quantity: low is above high", " ".join(check_estimate(doc)))
        doc = load(FIXTURES / "estimate" / "valid" / "sms-and-database-with-traffic.json")
        doc["traffic"][0]["requests"] = {"low": 5, "high": 4}
        self.assertIn("traffic[0]/requests: low is above high", " ".join(check_estimate(doc)))

    def test_repeated_provider_and_sku_fails(self) -> None:
        doc = load(FIXTURES / "estimate" / "valid" / "minimal.json")
        doc["items"].append(dict(doc["items"][0]))
        self.assertIn("twilio sms-outbound-us is listed twice", " ".join(check_estimate(doc)))

    def test_boolean_is_not_a_quantity(self) -> None:
        doc = load(FIXTURES / "estimate" / "valid" / "minimal.json")
        doc["items"][0]["quantity"]["low"] = True
        self.assertNotEqual(check_estimate(doc), [])


class PricingCheckTest(unittest.TestCase):
    def test_fixture_snapshot_passes_and_each_field_is_required(self) -> None:
        snapshot = load(ROOT / "tests" / "fixtures" / "ledger" / "workspace" / "pricing.json")
        self.assertEqual(check_pricing(snapshot), [])
        entry = snapshot["prices"]["db.r6g.large"]
        for key, bad in (
            ("source", "http://example.com"),
            ("date", "2026-13-01"),
            ("price", 0),
            ("unit", ""),
        ):
            with self.subTest(key=key):
                self.assertNotEqual(check_pricing({**snapshot, "prices": {"x": {**entry, key: bad}}}), [])
        self.assertNotEqual(check_pricing({**snapshot, "prices": {}}), [])
        self.assertNotEqual(check_pricing({**snapshot, "schema_version": "pricing/2"}), [])


if __name__ == "__main__":
    unittest.main()
