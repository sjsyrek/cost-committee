"""`ledger.py query`: query/1 files run as parameterised SQL against the fixed tables."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ledger_support import FIXTURES, WORKSPACE, load_fixture_db, run

QUERIES = WORKSPACE / "queries"


class QueryTest(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory[str]
    db: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "ledger.db"
        load_fixture_db(cls.db)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def query(self, name: str) -> tuple[int, Any]:
        return run("query", str(QUERIES / f"{name}.json"), "--db", str(self.db))

    def write(self, query: dict[str, Any]) -> Path:
        path = Path(self.tmp.name) / "q.json"
        path.write_text(json.dumps(query))
        return path

    def test_scalar_sum_carries_its_currency(self) -> None:
        self.assertEqual(self.query("orders-db-cost"), (0, {"value": 360.0, "currency": "USD"}))

    def test_prefix_matches_literally(self) -> None:
        self.assertEqual(self.query("orders-queries")[1]["value"], 6000)
        self.assertEqual(self.query("orders-db-cost-sum")[1]["value"], 371.5)

    def test_count_with_filters(self) -> None:
        self.assertEqual(self.query("design-seats-inactive-90d")[1]["value"], 3)

    def test_grouped_rows_are_ordered_and_limited(self) -> None:
        code, result = self.query("perf-by-route")
        self.assertEqual(code, 0)
        self.assertEqual(
            result["rows"],
            [{"route": "/login/resend", "value": 9642}, {"route": "/orders/:id", "value": 6000}],
        )

    def test_money_across_currencies_is_refused_unless_grouped_by_currency(self) -> None:
        code, result = self.query("all-cost")
        self.assertEqual(code, 1)
        self.assertIn("currencies", result["error"])
        code, result = self.query("cost-by-currency")
        self.assertEqual(code, 0)
        self.assertEqual([r["currency"] for r in result["rows"]], ["USD", "EUR"])

    def test_utilisation_is_queryable(self) -> None:
        self.assertEqual(self.query("orders-primary-cpu-p95"), (0, {"value": 38.5}))

    def test_values_are_parameters_never_sql(self) -> None:
        self.assertEqual(self.query("ec2-cost")[1]["value"], 49.12)

    def test_unknown_column_for_the_table_is_named(self) -> None:
        self.assertEqual(self.query("unknown-column"), (1, {"error": "unknown column for perf: cost"}))

    def test_schema_invalid_queries_are_refused(self) -> None:
        for path in sorted((FIXTURES.parent / "schemas" / "query" / "invalid").glob("*.json")):
            with self.subTest(fixture=path.name):
                code, result = run(
                    "query", str(self.write(json.loads(path.read_text())["instance"])), "--db", str(self.db)
                )
                self.assertEqual(code, 1)
                self.assertIn("error", result)

    def test_missing_db_is_an_error_not_a_new_file(self) -> None:
        missing = Path(self.tmp.name) / "missing.db"
        code, result = run("query", str(QUERIES / "orders-db-cost.json"), "--db", str(missing))
        self.assertEqual(code, 1)
        self.assertIn("run load first", result["error"])
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
