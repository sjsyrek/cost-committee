"""`ledger.py estimate`: price stated assumptions into one usage CSV per traffic level, labelled estimated.

The Comptroller states quantities, never prices or costs. The script prices them from the pricing/1
snapshot, and `load` keeps every line from an estimate file labelled estimated through query, allocate,
verify and the totals, so no estimate-mode figure can be presented as measured.
"""

from __future__ import annotations

import contextlib
import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ledger_support import ROOT, ledger, run

ESTIMATES = ROOT / "tests" / "fixtures" / "schemas" / "estimate"
FULL = ESTIMATES / "valid" / "sms-and-database-with-traffic.json"
CLAIM = ROOT / "tests" / "fixtures" / "schemas" / "claim" / "valid" / "metered-sms-redundant-calls.json"
SMS_LINE = "estimate:twilio:2026-11:sms-outbound-us"


def price(value: float, unit: str, currency: str = "USD") -> dict[str, Any]:
    source = "https://www.twilio.com/en-us/sms/pricing/us"
    return {"price": value, "unit": unit, "currency": currency, "date": "2026-11-01", "source": source}


SNAPSHOT: dict[str, Any] = {
    "schema_version": "pricing/1",
    "prices": {"sms-outbound-us": price(0.0083, "segment"), "db.r6g.large": price(0.24, "hour")},
}


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


class EstimateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.out = self.dir / "estimate"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, document: Any) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document))
        return path

    def estimate(self, assumptions: Any = None, snapshot: Any = None) -> tuple[int, Any]:
        source = FULL if assumptions is None else self.write("assumptions.json", assumptions)
        pricing = self.write("pricing.json", SNAPSHOT if snapshot is None else snapshot)
        return run("estimate", str(source), "--pricing", str(pricing), "--out", str(self.out))


class EstimateCommandTest(EstimateTestCase):
    def test_one_usage_csv_per_level_priced_from_the_snapshot(self) -> None:
        code, result = self.estimate()
        self.assertEqual(code, 0, result)
        for level, sms_quantity, sms_cost in (("low", "40000", "332"), ("high", "160000", "1328")):
            with self.subTest(level=level):
                found = rows(self.out / level / "estimate-usage.csv")
                self.assertEqual(list(found[0]), list(ledger.USAGE_COLUMNS))
                sms = next(r for r in found if r["sku"] == "sms-outbound-us")
                self.assertEqual(
                    (sms["provider"], sms["period"], sms["unit"], sms["currency"]),
                    ("twilio", "2026-11", "segment", "USD"),
                )
                self.assertEqual((sms["quantity"], sms["rate"]), (sms_quantity, "0.0083"))
                self.assertAlmostEqual(float(sms["cost"]), float(sms_cost))
                database = next(r for r in found if r["sku"] == "db.r6g.large")
                self.assertAlmostEqual(float(database["cost"]), 175.2)

    def test_stated_traffic_is_written_per_level(self) -> None:
        self.assertEqual(self.estimate()[0], 0)
        self.assertEqual(
            rows(self.out / "high" / "traffic.csv"), [{"route": "/orders/:id", "requests": "2000000"}]
        )
        self.assertEqual(
            rows(self.out / "low" / "traffic.csv"), [{"route": "/orders/:id", "requests": "500000"}]
        )

    def test_report_names_files_totals_and_every_assumption(self) -> None:
        result = self.estimate()[1]
        self.assertEqual(result["evidence_class"], "estimated")
        self.assertEqual(result["levels"]["low"]["totals"], {"USD": 507.2})
        self.assertEqual(result["levels"]["high"]["totals"], {"USD": 1503.2})
        self.assertEqual(result["levels"]["high"]["folder"], str(self.out / "high"))
        self.assertEqual(len(result["assumptions"]), 3)
        self.assertEqual(
            result["pricing"]["sms-outbound-us"]["source"], SNAPSHOT["prices"]["sms-outbound-us"]["source"]
        )

    def test_currency_comes_from_the_snapshot(self) -> None:
        snapshot = {**SNAPSHOT, "prices": {**SNAPSHOT["prices"], "db.r6g.large": price(0.22, "hour", "EUR")}}
        code, result = self.estimate(snapshot=snapshot)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["levels"]["low"]["totals"], {"EUR": 160.6, "USD": 332.0})

    def test_sku_missing_from_the_snapshot_is_refused_and_named(self) -> None:
        snapshot = {**SNAPSHOT, "prices": {"db.r6g.large": SNAPSHOT["prices"]["db.r6g.large"]}}
        code, result = self.estimate(snapshot=snapshot)
        self.assertEqual(code, 1)
        self.assertIn("no snapshot price for sms-outbound-us", result["error"])
        self.assertFalse(self.out.exists())

    def test_unit_that_differs_from_the_snapshot_is_refused(self) -> None:
        document = json.loads(FULL.read_text())
        document["items"][0]["unit"] = "message"
        code, result = self.estimate(document)
        self.assertEqual(code, 1)
        self.assertIn("sms-outbound-us is priced per segment, not per message", result["error"])

    def test_invalid_assumptions_are_refused(self) -> None:
        document = json.loads(FULL.read_text())
        document["items"][0]["quantity"] = {"low": 9, "high": 1}
        code, result = self.estimate(document)
        self.assertEqual(code, 1)
        self.assertIn("low is above high", result["error"])
        document = json.loads(FULL.read_text())
        document["items"][0]["price"] = 0.0083
        self.assertIn("unexpected property price", self.estimate(document)[1]["error"])

    def test_invalid_snapshot_is_refused(self) -> None:
        code, result = self.estimate(snapshot={"schema_version": "pricing/1", "prices": {}})
        self.assertEqual(code, 1)
        self.assertIn("invalid pricing snapshot", result["error"])


class EstimateLabelTest(EstimateTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.estimate()[0], 0)
        self.db = self.dir / "ledger-low.db"
        code, self.load_report = run(
            "load", str(self.out / "low"), "--db", str(self.db), "--period", "2026-11"
        )
        self.assertEqual(code, 0, self.load_report)

    def claim(self, evidence_class: str) -> Path:
        self.write(
            "workspace/queries/sms-units.json",
            {
                "schema_version": "query/1",
                "table": "usage",
                "measure": {"fn": "sum", "column": "quantity"},
                "where": [{"column": "line_id", "op": "=", "value": SMS_LINE}],
            },
        )
        claim = json.loads(CLAIM.read_text())
        claim |= {
            "line_items": [SMS_LINE],
            "evidence_class": evidence_class,
            "queries": ["queries/sms-units.json"],
        }
        claim["saving"] = {"method": "metered_reduction", "units_removed_query": "queries/sms-units.json"}
        return self.write("workspace/claims/sms.json", claim)

    def test_load_reads_the_file_as_kind_estimate(self) -> None:
        files = {f["file"]: f for f in self.load_report["files"]}
        self.assertEqual(files["estimate-usage.csv"]["kind"], "estimate")
        self.assertEqual(files["traffic.csv"]["kind"], "traffic")

    def test_totals_say_how_much_is_estimated(self) -> None:
        self.assertEqual(self.load_report["totals"]["USD"]["pre_tax"], 507.2)
        self.assertEqual(self.load_report["totals"]["USD"]["estimated_pre_tax"], 507.2)

    def test_measured_loads_carry_no_estimated_total(self) -> None:
        code, report = run(
            "load", str(ROOT / "tests/fixtures/ledger/exports"), "--db", str(self.dir / "m.db")
        )
        self.assertEqual(code, 0, report)
        for totals in report["totals"].values():
            self.assertNotIn("estimated_pre_tax", totals)

    def test_lines_are_sourced_estimate_and_queryable_like_usage(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            sources = {r[0] for r in con.execute("SELECT DISTINCT source FROM cost_lines")}
            ids = {r[0] for r in con.execute("SELECT line_id FROM usage")}
        self.assertEqual(sources, {"estimate"})
        self.assertIn(SMS_LINE, ids)

    def test_a_claim_on_an_estimate_line_is_estimated_whatever_it_declares(self) -> None:
        claim = self.claim("measured")
        workspace = str(self.dir / "workspace")
        code, result = run("allocate", str(claim), "--db", str(self.db), "--workspace", workspace)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["claims"][0]["evidence_class"], "estimated")
        self.assertEqual(result["totals"]["USD"]["estimated"]["saving_now"], 332.0)
        self.assertEqual(result["totals"]["USD"]["verified"]["saving_now"], 0)

    def test_verify_corrects_a_claim_that_calls_an_estimate_measured(self) -> None:
        claim = self.claim("measured")
        workspace = str(self.dir / "workspace")
        code, result = run("verify", str(claim), "--db", str(self.db), "--workspace", workspace)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["claims"][0]["verdict"], "corrected")
        self.assertIn("evidence_class declared measured, computed estimated", result["claims"][0]["reason"])
        self.assertEqual(result["reconciliation"]["USD"]["estimated_billed"], 507.2)

    def test_a_claim_declared_estimated_is_accepted(self) -> None:
        claim = self.claim("estimated")
        workspace = str(self.dir / "workspace")
        result = run("verify", str(claim), "--db", str(self.db), "--workspace", workspace)[1]
        self.assertEqual(result["claims"][0]["verdict"], "accepted")


if __name__ == "__main__":
    unittest.main()
