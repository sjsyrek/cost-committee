"""`ledger.py load`: streaming exports into sqlite with caps, allowlists and per-currency totals."""

from __future__ import annotations

import contextlib
import gzip
import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from ledger_support import EXPORTS, FIXTURES, ledger, run


def dump(db: Path) -> str:
    with contextlib.closing(sqlite3.connect(db)) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return "\n".join(repr(row) for t in tables for row in con.execute(f'SELECT * FROM "{t}"'))


class LoadTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "ledger.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def load(self, folder: Path = EXPORTS, *extra: str) -> tuple[int, Any]:
        return run("load", str(folder), "--db", str(self.db), "--period", "2026-11", *extra)

    def files(self, report: Any) -> dict[str, Any]:
        return {f["file"]: f for f in report["files"]}


class LoadTotalsTest(LoadTestCase):
    def test_one_pre_tax_subtotal_per_currency_never_summed(self) -> None:
        code, report = self.load()
        self.assertEqual(code, 0)
        self.assertEqual(report["period"], "2026-11")
        self.assertEqual(set(report["totals"]), {"USD", "EUR"})
        usd = report["totals"]["USD"]
        self.assertEqual(usd["pre_tax"], 1550.98)
        self.assertEqual(usd["tax"], 30.0)
        self.assertEqual(
            usd["by_charge_type"], {"usage": 1655.98, "reserved": 100.0, "ri_fee": 15.0, "credit": -220.0}
        )
        self.assertEqual(
            report["totals"]["EUR"], {"pre_tax": 936.0, "tax": 0.0, "by_charge_type": {"usage": 936.0}}
        )

    def test_rows_read_skipped_and_rejected_per_file(self) -> None:
        files = self.files(self.load()[1])
        cur = files["cur-2026-11.csv"]
        self.assertEqual((cur["kind"], cur["read"], cur["loaded"]), ("cur", 12, 8))
        self.assertEqual(
            cur["skipped"], {"outside period": 1, "savings plans are out of v0.1": 1, "RI upfront fee": 1}
        )
        self.assertEqual(cur["rejected"], {"bad line_item_unblended_cost": 1})
        usage = files["usage-2026-11.csv"]
        self.assertEqual((usage["read"], usage["loaded"]), (7, 5))
        self.assertEqual(usage["rejected"], {"bad quantity": 1})
        self.assertEqual(files["traffic.csv"]["skipped"], {"outside period": 1})
        utilisation = files["utilisation-cloudwatch.csv"]
        self.assertEqual(
            (utilisation["kind"], utilisation["read"], utilisation["loaded"]), ("utilisation", 9, 3)
        )
        self.assertEqual(utilisation["skipped"], {"outside period": 1})
        self.assertEqual(
            utilisation["rejected"],
            {"bad metric": 1, "bad p95": 2, "p95 above max": 1, "bad resource": 1},
        )

    def test_a_seat_product_also_billed_in_usage_csv_is_a_warning_not_an_error(self) -> None:
        self.assertEqual(self.load()[1]["warnings"], [])
        folder = Path(self.tmp.name) / "double"
        shutil.copytree(EXPORTS, folder)
        (folder / "usage-design.csv").write_text(
            "provider,period,sku,unit,quantity,rate,cost,currency\n"
            "design-tool,2026-11,pro-seat,seat,4,15,60,USD\n"
            "design-tool,2026-10,pro-seat,seat,4,15,60,USD\n"
        )
        code, report = self.load(folder)
        self.assertEqual(code, 0)
        self.assertEqual(
            report["warnings"],
            [
                "seat product design-tool (seats:design-tool:2026-11) is also billed in a usage CSV as"
                " usage:design-tool:2026-11:pro-seat; its cost may be counted twice"
            ],
        )

    def test_unrecognised_files_are_listed_not_read(self) -> None:
        self.assertEqual(self.load()[1]["ignored"], ["notes.txt"])

    def test_hidden_files_and_folders_are_never_read(self) -> None:
        folder = Path(self.tmp.name) / "hidden"
        (folder / ".cache").mkdir(parents=True)
        shutil.copy(EXPORTS / "usage-2026-11.csv", folder / ".cache" / "usage-copy.csv")
        shutil.copy(EXPORTS / "usage-2026-11.csv", folder / ".usage.csv")
        shutil.copy(EXPORTS / "usage-2026-11.csv", folder)
        report = self.load(folder)[1]
        self.assertEqual([f["file"] for f in report["files"]], ["usage-2026-11.csv"])
        self.assertEqual(report["ignored"], [])

    def test_default_period_is_the_last_full_calendar_month(self) -> None:
        self.assertEqual(ledger.default_period(date(2026, 12, 2)), "2026-11")
        self.assertEqual(ledger.default_period(date(2027, 1, 31)), "2026-12")

    def test_reloading_replaces_the_previous_data(self) -> None:
        self.load()
        self.assertEqual(self.load()[1]["totals"]["USD"]["pre_tax"], 1550.98)

    def test_gzipped_cur_is_read(self) -> None:
        folder = Path(self.tmp.name) / "gz" / "cur"
        folder.mkdir(parents=True)
        with gzip.open(folder / "part-00001.csv.gz", "wb") as out:
            out.write((EXPORTS / "cur-2026-11.csv").read_bytes())
        code, report = self.load(folder.parent)
        self.assertEqual((code, report["files"][0]["kind"]), (0, "cur"))
        self.assertEqual(report["totals"]["USD"]["pre_tax"], 585.62)


class LineIdTest(LoadTestCase):
    def line_ids(self) -> set[str]:
        self.load()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            return {r[0] for r in con.execute("SELECT line_id FROM cost_lines")}

    def test_line_ids_follow_the_documented_scheme(self) -> None:
        ids = self.line_ids()
        for expected in (
            "cur:AmazonRDS:USE1-InstanceUsage:db.r6g.xlarge/orders-primary",
            "cur:AmazonEC2:USE1-BoxUsage:m5.large/i-0abc123",
            "cur:AmazonCloudWatch:USE1-TimedStorage-ByteHrs",
            "usage:twilio:2026-11:sms-outbound-us",
            "seats:design-tool:2026-11",
        ):
            self.assertIn(expected, ids)

    def test_line_ids_are_valid_claim_line_items(self) -> None:
        for line_id in self.line_ids():
            self.assertRegex(line_id, r"^[A-Za-z0-9][A-Za-z0-9:_./-]{0,127}$")

    def test_long_parts_are_shortened_with_a_hash(self) -> None:
        long_id = ledger.line_id("cur", "AmazonS3", "x" * 200)
        self.assertLessEqual(len(long_id), 128)
        self.assertNotEqual(long_id, ledger.line_id("cur", "AmazonS3", "x" * 199))


class PrivacyTest(LoadTestCase):
    def test_account_ids_names_emails_phones_and_tags_never_reach_the_db(self) -> None:
        self.load()
        text = dump(self.db)
        for secret in ("123456789012", "999988887777", "Alice", "example.com", "415 555", "IGNORE", "web-1"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, text)

    def test_account_ids_are_hashed_consistently(self) -> None:
        self.load()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            accounts = {r[0] for r in con.execute("SELECT account FROM cost_lines WHERE source = 'cur'")}
        self.assertEqual(len(accounts), 1)
        self.assertRegex(accounts.pop(), r"^[0-9a-f]{16}$")

    def test_perf_keeps_operation_count_duration_route_template_and_fingerprint(self) -> None:
        self.load()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute("SELECT * FROM perf ORDER BY rowid")]
        self.assertEqual(set(rows[0]), {"operation", "route", "fingerprint", "count", "duration_ms"})
        self.assertEqual(rows[0]["route"], "/orders/:id")
        self.assertEqual(rows[1]["route"], "/orders/:id")
        self.assertEqual(rows[0]["fingerprint"], "SELECT * FROM order_lines WHERE order_id = ? AND sku = ?")
        self.assertEqual(
            rows[1]["fingerprint"], "SELECT * FROM order_lines WHERE order_id = ? AND sku IN (?)"
        )
        self.assertEqual(rows[2]["fingerprint"], "SELECT count(*) FROM orders WHERE created_at > ?")
        self.assertEqual(rows[3]["fingerprint"], "")

    def test_utilisation_keeps_resource_metric_period_p95_and_max(self) -> None:
        self.load()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute("SELECT * FROM utilisation ORDER BY rowid")]
        self.assertEqual(
            rows,
            [
                {
                    "resource": "orders-primary",
                    "metric": "cpu",
                    "period": "2026-11",
                    "p95": 38.5,
                    "max": 61.2,
                },
                {"resource": "i-0abc123", "metric": "cpu", "period": "2026-11", "p95": 2.1, "max": 4.0},
                {"resource": "i-0abc123", "metric": "memory", "period": "2026-11", "p95": 30.0, "max": 35.0},
            ],
        )

    def test_seats_hash_the_user_and_compute_days_inactive(self) -> None:
        self.load()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            rows = list(con.execute("SELECT user, days_inactive, never_active FROM seats ORDER BY rowid"))
        self.assertEqual([(r[1], r[2]) for r in rows], [(3, 0), (153, 0), (169, 0), (99999, 1)])
        self.assertTrue(all(len(r[0]) == 16 for r in rows))


class RejectionTest(LoadTestCase):
    def test_usage_header_must_be_exactly_the_eight_columns(self) -> None:
        code, report = self.load(FIXTURES / "bad-usage")
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        files = self.files(report)
        self.assertEqual(files["usage-extra.csv"]["error"], "unknown column: customer_email")
        self.assertEqual(files["usage-missing.csv"]["error"], "missing column: currency")
        self.assertEqual(files["usage-good.csv"]["loaded"], 5)

    def test_row_cap_fails_the_load_and_names_the_file(self) -> None:
        code, report = self.load(EXPORTS, "--max-rows", "3")
        self.assertEqual(code, 1)
        self.assertIn("row cap", json.dumps(report))

    def test_byte_cap_rejects_the_file_before_reading(self) -> None:
        folder = Path(self.tmp.name) / "one"
        folder.mkdir()
        shutil.copy(EXPORTS / "usage-2026-11.csv", folder)
        code, report = self.load(folder, "--max-bytes", "10")
        self.assertEqual(code, 1)
        self.assertIn("byte cap", report["files"][0]["error"])
        self.assertEqual(report["files"][0]["read"], 0)


if __name__ == "__main__":
    unittest.main()
