"""`ledger.py allocate`: current cost, share and saving per billing model, with the caps and checks.

Mutation requirement (spec build step 4): deleting the per-line cap, the split-rule check or the
100% check must each make a test here fail.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ledger_support import WORKSPACE, load_fixture_db, run

CLAIMS = WORKSPACE / "claims"
RDS = "cur:AmazonRDS:USE1-InstanceUsage:db.r6g.xlarge/orders-primary"


def claim(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((CLAIMS / f"{name}.json").read_text())
    return loaded


class AllocateTestCase(unittest.TestCase):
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

    def allocate(self, *claims: dict[str, Any], pricing: bool = True) -> dict[str, Any]:
        paths = []
        for index, document in enumerate(claims):
            path = Path(self.tmp.name) / f"claim-{index}.json"
            path.write_text(json.dumps(document))
            paths.append(str(path))
        extra = ["--pricing", str(WORKSPACE / "pricing.json")] if pricing else []
        code, result = run("allocate", *paths, "--db", str(self.db), "--workspace", str(WORKSPACE), *extra)
        self.assertEqual(code, 0, result)
        allocated: dict[str, Any] = result
        return allocated

    def one(self, document: dict[str, Any], pricing: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = self.allocate(document, pricing=pricing)["claims"][0]
        return result

    def assert_rejected(self, document: dict[str, Any], reason: str) -> None:
        result = self.one(document)
        self.assertEqual(result["status"], "rejected", result)
        self.assertIn(reason, result["reason"])


class BillingModelTest(AllocateTestCase):
    def test_metered_units_from_a_query_at_the_marginal_rate(self) -> None:
        result = self.one(claim("sms-otp-resend"))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(
            (result["saving_now"], result["saving_deferred"], result["currency"]), (76.17, 0, "USD")
        )
        self.assertEqual(result["current_cost"], 380.86)
        self.assertEqual(result["inputs"]["queries"]["queries/sms-duplicate-sends.json"], 9642)
        self.assertEqual(result["inputs"]["lines"]["usage:twilio:2026-11:sms-outbound-us"]["rate"], 0.0079)

    def test_metered_stated_fraction_is_estimated(self) -> None:
        result = self.one(claim("geocode-cache"))
        self.assertEqual((result["saving_now"], result["evidence_class"]), (240.0, "estimated"))

    def test_fraction_applies_to_the_allocated_units(self) -> None:
        document = claim("geocode-cache")
        document["allocation"] = {
            "share_source": "assumed",
            "denominator_query": "queries/geocode-total.json",
            "assumed_share": 0.5,
            "assumption": "Half the lookups come from checkout.",
        }
        result = self.one(document)
        self.assertEqual(
            (result["saving_now"], result["share"], result["attributed_cost"]), (120.0, 0.5, 300.0)
        )

    def test_provisioned_step_down_at_snapshot_prices_with_measured_share(self) -> None:
        result = self.one(claim("orders-n-plus-one"))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual((result["share"], result["attributed_cost"]), (0.6, 216.0))
        self.assertEqual((result["saving_now"], result["evidence_class"]), (180.0, "allocated"))
        self.assertEqual(result["inputs"]["pricing"]["db.r6g.large"]["date"], "2026-11-30")

    def test_a_measured_share_makes_the_claim_allocated_whatever_it_declares(self) -> None:
        document = claim("orders-n-plus-one")
        document["evidence_class"] = "derived"
        result = self.one(document)
        self.assertEqual(
            (result["evidence_class"], result["declared_evidence_class"]), ("allocated", "derived")
        )

    def test_provisioned_without_step_down_is_performance_only(self) -> None:
        result = self.one(claim("status-polling"))
        self.assertEqual((result["status"], result["saving_now"]), ("ok", 0))
        self.assertEqual(result["note"], "performance only")
        self.assertEqual(result["attributed_cost"], 14.74)

    def test_step_down_needs_a_snapshot_and_a_smaller_target(self) -> None:
        result = self.one(claim("orders-n-plus-one"), pricing=False)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("--pricing", result["reason"])
        bigger = claim("orders-n-plus-one")
        bigger["saving"]["target_sku"] = "db.r6g.2xlarge"
        self.assert_rejected(bigger, "not smaller")
        unknown = claim("orders-n-plus-one")
        unknown["saving"]["target_sku"] = "db.x9.huge"
        self.assert_rejected(unknown, "db.x9.huge")

    def test_step_down_without_headroom_evidence_saves_nothing(self) -> None:
        document = claim("orders-n-plus-one")
        document["queries"].append("queries/sms-total.json")
        document["saving"]["headroom_query"] = "queries/perf-by-route.json"
        document["queries"].append("queries/perf-by-route.json")
        result = self.one(document)
        self.assertEqual((result["status"], result["saving_now"]), ("ok", 0))
        self.assertIn("performance only", result["note"])

    def test_per_seat_saving_is_deferred_to_renewal_under_a_commitment(self) -> None:
        result = self.one(claim("design-tool-seats"))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual((result["saving_now"], result["saving_deferred"]), (0, 45.0))
        self.assertEqual(result["deferred_from"], "2027-03-01")
        self.assertEqual(result["inputs"]["seats"], 3)

    def test_totals_keep_verified_and_estimated_apart_per_currency(self) -> None:
        names = (
            "sms-otp-resend",
            "geocode-cache",
            "design-tool-seats",
            "orders-n-plus-one",
            "status-polling",
        )
        totals = self.allocate(*(claim(n) for n in names))["totals"]
        self.assertEqual(
            totals,
            {
                "USD": {
                    "verified": {"saving_now": 256.17, "saving_deferred": 45.0},
                    "estimated": {"saving_now": 240.0, "saving_deferred": 0},
                }
            },
        )


class CapTest(AllocateTestCase):
    def test_saving_is_capped_at_the_line_cost(self) -> None:
        document = claim("sms-otp-resend")
        document["queries"].append("queries/geocode-total.json")
        document["saving"]["units_removed_query"] = "queries/geocode-total.json"
        result = self.one(document)
        self.assertEqual(result["saving_now"], 380.86)
        self.assertEqual(result["inputs"]["capped"], ["usage:twilio:2026-11:sms-outbound-us"])


class SplitRuleTest(AllocateTestCase):
    def test_driver_must_come_from_performance_or_traffic_evidence(self) -> None:
        document = claim("orders-n-plus-one")
        document["queries"].append("queries/orders-db-cost-sum.json")
        document["allocation"]["driver_query"] = "queries/orders-db-cost.json"
        document["allocation"]["denominator_query"] = "queries/orders-db-cost-sum.json"
        self.assert_rejected(document, "split rule: queries/orders-db-cost.json must measure perf or traffic")

    def test_driver_and_denominator_must_measure_the_same_thing(self) -> None:
        document = claim("orders-n-plus-one")
        document["queries"].append("queries/orders-requests.json")
        document["allocation"]["driver_query"] = "queries/orders-requests.json"
        self.assert_rejected(document, "split rule: queries/orders-requests.json and")

    def test_share_above_one_is_rejected(self) -> None:
        document = claim("orders-n-plus-one")
        document["allocation"]["driver_query"] = "queries/db-queries-total.json"
        document["allocation"]["denominator_query"] = "queries/orders-queries.json"
        self.assert_rejected(document, "split rule: share 10000.0/6000.0 is outside 0-1")


class HundredPercentTest(AllocateTestCase):
    def test_over_100_percent_keeps_the_largest_saving_and_rejects_the_rest(self) -> None:
        first = claim("orders-n-plus-one")
        second = copy.deepcopy(first)
        second["id"] = "orders-n-plus-one-again"
        results = self.allocate(second, first)
        self.assertEqual([r["status"] for r in results["claims"]], ["rejected", "ok"])
        self.assertEqual(results["claims"][0]["reason"], f"overlaps orders-n-plus-one on {RDS}")
        self.assertEqual(results["totals"]["USD"]["verified"]["saving_now"], 180.0)

    def test_a_claim_without_allocation_counts_as_the_whole_line(self) -> None:
        cheap = claim("sms-otp-resend")
        broad = copy.deepcopy(cheap)
        broad["id"] = "sms-broad"
        broad["queries"].append("queries/geocode-total.json")
        broad["saving"]["units_removed_query"] = "queries/geocode-total.json"
        results = self.allocate(cheap, broad)["claims"]
        self.assertEqual([r["status"] for r in results], ["rejected", "ok"])
        self.assertEqual(results[0]["reason"], "overlaps sms-broad on usage:twilio:2026-11:sms-outbound-us")

    def test_shares_up_to_100_percent_are_fine(self) -> None:
        first = claim("status-polling")
        second = copy.deepcopy(first)
        second["id"] = "status-polling-again"
        second["allocation"]["assumed_share"] = 0.7
        self.assertEqual([r["status"] for r in self.allocate(first, second)["claims"]], ["ok", "ok"])


class RejectionTest(AllocateTestCase):
    def test_structurally_invalid_claims_are_rejected(self) -> None:
        document = claim("sms-otp-resend")
        document["saving_now"] = 1000
        self.assert_rejected(document, "invalid claim")

    def test_unknown_line_items_are_rejected(self) -> None:
        document = claim("sms-otp-resend")
        document["line_items"] = ["usage:twilio:2026-11:nope"]
        self.assert_rejected(document, "unknown line item")

    def test_referenced_queries_must_be_cited(self) -> None:
        document = claim("sms-otp-resend")
        document["queries"] = ["queries/sms-total.json"]
        self.assert_rejected(document, "not cited")

    def test_every_cited_query_must_run(self) -> None:
        document = claim("sms-otp-resend")
        document["queries"].append("queries/does-not-exist.json")
        self.assert_rejected(document, "does-not-exist")
        document["queries"][-1] = "queries/unknown-column.json"
        self.assert_rejected(document, "unknown column")

    def test_scalar_inputs_must_be_single_numbers(self) -> None:
        document = claim("sms-otp-resend")
        document["queries"].append("queries/perf-by-route.json")
        document["saving"]["units_removed_query"] = "queries/perf-by-route.json"
        self.assert_rejected(document, "one number")

    def test_duplicate_claim_ids_are_rejected(self) -> None:
        results = self.allocate(claim("sms-otp-resend"), claim("sms-otp-resend"))["claims"]
        self.assertEqual([r["status"] for r in results], ["ok", "rejected"])
        self.assertEqual(results[1]["reason"], "duplicate claim id sms-otp-resend")

    def test_impossible_renewal_dates_are_rejected(self) -> None:
        document = claim("design-tool-seats")
        document["commitment"]["renewal_date"] = "2027-02-30"
        self.assert_rejected(document, "renewal_date")


if __name__ == "__main__":
    unittest.main()
