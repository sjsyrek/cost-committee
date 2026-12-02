"""`ledger.py verify`: re-run every claim, compare with reported figures, reconcile with the bill."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ledger_support import WORKSPACE, load_fixture_db, run

CLAIMS = WORKSPACE / "claims"
NAMES = ("sms-otp-resend", "geocode-cache", "design-tool-seats", "orders-n-plus-one", "status-polling")


def claim(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((CLAIMS / f"{name}.json").read_text())
    return loaded


class VerifyTestCase(unittest.TestCase):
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

    def write(self, name: str, document: Any) -> str:
        path = Path(self.tmp.name) / name
        path.write_text(json.dumps(document))
        return str(path)

    def verify(self, claims: list[dict[str, Any]], *extra: str) -> dict[str, Any]:
        paths = [self.write(f"claim-{i}.json", c) for i, c in enumerate(claims)]
        base = [
            "--db",
            str(self.db),
            "--workspace",
            str(WORKSPACE),
            "--pricing",
            str(WORKSPACE / "pricing.json"),
        ]
        code, result = run("verify", *paths, *base, *extra)
        self.assertEqual(code, 0, result)
        verified: dict[str, Any] = result
        return verified

    def verdicts(self, result: dict[str, Any]) -> dict[str, str]:
        return {c["id"]: c["verdict"] for c in result["claims"]}


class VerdictTest(VerifyTestCase):
    def test_sound_claims_are_accepted(self) -> None:
        result = self.verify([claim(n) for n in NAMES])
        self.assertEqual(set(self.verdicts(result).values()), {"accepted"})
        self.assertEqual(result["totals"]["USD"]["verified"]["saving_now"], 256.17)

    def test_overstated_reported_saving_is_corrected(self) -> None:
        reported = {"claims": [{"id": "sms-otp-resend", "saving_now": 228.51, "saving_deferred": 0}]}
        reported["claims"][0] |= {"evidence_class": "derived", "currency": "USD"}
        result = self.verify([claim("sms-otp-resend")], "--reported", self.write("reported.json", reported))
        entry = result["claims"][0]
        self.assertEqual((entry["verdict"], entry["saving_now"]), ("corrected", 76.17))
        self.assertEqual(entry["reason"], "saving_now reported 228.51, recomputed 76.17")

    def test_claim_missing_from_reported_figures_is_corrected(self) -> None:
        result = self.verify(
            [claim("sms-otp-resend")], "--reported", self.write("empty.json", {"claims": []})
        )
        self.assertEqual(result["claims"][0]["reason"], "no reported figures")

    def test_mislabelled_evidence_class_is_corrected(self) -> None:
        document = claim("orders-n-plus-one")
        document["evidence_class"] = "derived"
        entry = self.verify([document])["claims"][0]
        self.assertEqual(entry["verdict"], "corrected")
        self.assertEqual(entry["reason"], "evidence_class declared derived, computed allocated")

    def test_over_allocated_line_is_rejected_and_left_out_of_totals(self) -> None:
        first = claim("orders-n-plus-one")
        second = copy.deepcopy(first)
        second["id"] = "orders-again"
        result = self.verify([first, second, claim("sms-otp-resend")])
        self.assertEqual(
            self.verdicts(result),
            {"orders-n-plus-one": "rejected", "orders-again": "rejected", "sms-otp-resend": "accepted"},
        )
        self.assertIn("allocated 120%", result["claims"][0]["reason"])
        self.assertEqual(result["totals"]["USD"]["verified"]["saving_now"], 76.17)
        self.assertEqual(result["rejected"], ["orders-n-plus-one", "orders-again"])


class ReconciliationTest(VerifyTestCase):
    def test_gap_is_always_printed_and_flagged_above_min_of_pct_and_abs(self) -> None:
        usd = self.verify([claim(n) for n in NAMES])["reconciliation"]["USD"]
        self.assertEqual((usd["billed"], usd["attributed"], usd["gap"]), (1550.98, 1449.98, 101.0))
        self.assertEqual((usd["threshold"], usd["flagged"]), (77.55, True))
        self.assertEqual(
            usd["unattributed"][0], {"line_id": "usage:anthropic:2026-11:claude-sonnet-input", "cost": 124.5}
        )

    def test_both_thresholds_are_flags(self) -> None:
        claims = [claim(n) for n in NAMES]
        loose = self.verify(claims, "--gap-pct", "10")["reconciliation"]["USD"]
        self.assertEqual((loose["gap"], loose["threshold"], loose["flagged"]), (101.0, 155.1, False))
        tight = self.verify(claims, "--gap-pct", "10", "--gap-abs", "50")["reconciliation"]["USD"]
        self.assertEqual((tight["threshold"], tight["flagged"]), (50.0, True))

    def test_each_currency_reconciles_separately(self) -> None:
        eur = self.verify([claim("sms-otp-resend")])["reconciliation"]["EUR"]
        self.assertEqual(
            (eur["billed"], eur["attributed"], eur["gap"], eur["flagged"]), (936.0, 0, 936.0, True)
        )

    def test_attribution_file_assigns_lines_to_components(self) -> None:
        result = self.verify([claim("sms-otp-resend")], "--attribution", str(WORKSPACE / "attribution.json"))
        usd, eur = result["reconciliation"]["USD"], result["reconciliation"]["EUR"]
        self.assertEqual((usd["gap"], usd["flagged"], eur["gap"]), (0, False, 0))
        self.assertEqual(usd["by_component"]["orders-api"], 935.62)
        self.assertEqual(usd["by_component"]["messaging"], 380.86)
        self.assertEqual(result["attribution_unmatched"], ["cur:AmazonEMR:*"])

    def test_invalid_attribution_is_an_error(self) -> None:
        bad = self.write(
            "attribution.json", {"schema_version": "attribution/1", "components": {"x": ["bad id!"]}}
        )
        paths = [self.write("c.json", claim("sms-otp-resend"))]
        code, result = run(
            "verify", *paths, "--db", str(self.db), "--workspace", str(WORKSPACE), "--attribution", bad
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid attribution", result["error"])


if __name__ == "__main__":
    unittest.main()
