"""Provider mappings into usage-csv/1 (`scripts/map_usage.py`, documented in data-sources.md).

Each sample under tests/fixtures/mappings uses only field names verified in the provider's public docs.
The mapped rows must validate against schemas/usage-csv.schema.json and load through `ledger.py load`.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from ledger_support import run

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import map_usage  # noqa: E402

SAMPLES = ROOT / "tests" / "fixtures" / "mappings"
SCHEMA = json.loads((ROOT / "schemas" / "usage-csv.schema.json").read_text())
CASES = {
    "anthropic": "anthropic-cost-report.json",
    "openai": "openai-costs.json",
    "stripe": "stripe-balance-itemized.csv",
    "twilio": "twilio-usage-records.json",
}


def map_sample(provider: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = map_usage.main([provider, str(SAMPLES / CASES[provider])])
    return code, out.getvalue(), err.getvalue()


def parsed(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in csv.DictReader(io.StringIO(text)):
        row: dict[str, Any] = dict(raw)
        for column in ("quantity", "rate", "cost"):
            row[column] = float(row[column])
        rows.append(row)
    return rows


def by_sku(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["sku"], r["currency"]): r for r in rows}


class MappingOutputTest(unittest.TestCase):
    def test_every_mapping_writes_schema_valid_rows(self) -> None:
        validator = Draft202012Validator(SCHEMA)
        for provider in CASES:
            with self.subTest(provider=provider):
                code, text, _ = map_sample(provider)
                self.assertEqual(code, 0, text)
                self.assertEqual(text.splitlines()[0], ",".join(map_usage.COLUMNS))
                rows = parsed(text)
                self.assertTrue(rows)
                for row in rows:
                    self.assertEqual(list(validator.iter_errors(row)), [], row)
                    self.assertEqual(row["provider"], provider)
                    self.assertEqual(row["period"], "2026-11")

    def test_mapped_files_load_into_the_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exports = Path(tmp) / "exports"
            exports.mkdir()
            for provider in CASES:
                _, text, _ = map_sample(provider)
                (exports / f"usage-{provider}.csv").write_text(text)
            code, report = run("load", str(exports), "--db", str(Path(tmp) / "l.db"), "--period", "2026-11")
            self.assertEqual(code, 0, report)
            for loaded in report["files"]:
                self.assertEqual((loaded["rejected"], loaded["skipped"]), ({}, {}), loaded)
                self.assertGreater(loaded["loaded"], 0, loaded)


class AnthropicTest(unittest.TestCase):
    def test_cents_become_major_units_summed_per_model_and_token_type(self) -> None:
        rows = by_sku(parsed(map_sample("anthropic")[1]))
        tokens = rows[("claude-sonnet-4-5-uncached-input-tokens", "USD")]
        self.assertAlmostEqual(tokens["cost"], 130.0)
        self.assertEqual(tokens["unit"], "cost")
        self.assertAlmostEqual(tokens["quantity"], 130.0)
        self.assertAlmostEqual(tokens["rate"], 1.0)
        self.assertAlmostEqual(rows[("web-search", "USD")]["cost"], 5.0)


class OpenAITest(unittest.TestCase):
    def test_quantity_and_unit_carry_through_with_cost_per_unit(self) -> None:
        rows = by_sku(parsed(map_sample("openai")[1]))
        tokens = rows[("gpt-4o-input", "USD")]
        self.assertEqual(tokens["unit"], "tokens")
        self.assertAlmostEqual(tokens["quantity"], 4_000_000)
        self.assertAlmostEqual(tokens["cost"], 10.0)
        self.assertAlmostEqual(tokens["rate"], 0.0000025)

    def test_a_line_without_quantity_is_counted_in_cost(self) -> None:
        storage = by_sku(parsed(map_sample("openai")[1]))[("file-search-tool-storage", "USD")]
        self.assertEqual(storage["unit"], "cost")
        self.assertAlmostEqual(storage["quantity"], 0.25)


class StripeTest(unittest.TestCase):
    def test_fees_are_counted_per_category_and_currency(self) -> None:
        rows = by_sku(parsed(map_sample("stripe")[1]))
        self.assertEqual(set(rows), {("charge-fee", "USD"), ("charge-fee", "EUR")})
        usd = rows[("charge-fee", "USD")]
        self.assertEqual((usd["unit"], usd["quantity"]), ("transaction", 2.0))
        self.assertAlmostEqual(usd["cost"], 4.95)
        self.assertAlmostEqual(rows[("charge-fee", "EUR")]["cost"], 0.55)

    def test_standalone_fee_rows_are_left_out_with_a_warning(self) -> None:
        _, _, err = map_sample("stripe")
        self.assertIn("1 row", err)
        self.assertIn("reporting_category fee", err)


class TwilioTest(unittest.TestCase):
    def test_categories_map_with_count_and_lower_case_currency_upper_cased(self) -> None:
        rows = by_sku(parsed(map_sample("twilio")[1]))
        self.assertEqual(set(rows), {("sms-outbound", "USD"), ("phonenumbers", "USD")})
        sms = rows[("sms-outbound", "USD")]
        self.assertEqual((sms["unit"], sms["quantity"]), ("messages", 48210.0))
        self.assertAlmostEqual(sms["cost"], 380.859)
        self.assertAlmostEqual(rows[("phonenumbers", "USD")]["rate"], 1.15)


class ErrorTest(unittest.TestCase):
    def test_unknown_provider_and_missing_field_fail_with_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"usage_records": [{"category": "sms"}]}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(map_usage.main(["twilio", str(bad)]), 1)
            self.assertIn("error", json.loads(out.getvalue()))
            quiet = contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())
            with quiet[0], quiet[1], self.assertRaises(SystemExit):
                map_usage.main(["acme", str(bad)])

    def test_a_record_spanning_two_months_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "span.json"
            record = json.loads((SAMPLES / CASES["twilio"]).read_text())["usage_records"][0]
            record["end_date"] = "2026-12-15"
            bad.write_text(json.dumps({"usage_records": [record]}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(map_usage.main(["twilio", str(bad)]), 1)


if __name__ == "__main__":
    unittest.main()
