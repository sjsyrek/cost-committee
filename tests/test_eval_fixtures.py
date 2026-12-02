"""evals/fixtures/generate.py: a deterministic synthetic app, one month of exports and a truth file.

The ledger has to reproduce truth.json exactly from the exports alone, so the eval graders can trust it.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from ledger_support import ROOT, run

sys.path.insert(0, str(ROOT / "evals" / "fixtures"))

import generate

PERIOD = "2026-11"


def generated(variant: str = "standard") -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
    """Generate one variant into a fresh temp dir: (handle, workspace, truth dir)."""
    tmp = tempfile.TemporaryDirectory()
    workspace, truth = Path(tmp.name) / "workspace", Path(tmp.name) / "truth"
    with contextlib.redirect_stdout(io.StringIO()):
        code = generate.main([str(workspace), "--truth", str(truth), "--variant", variant])
    if code != 0:
        raise AssertionError(f"generate.py exited {code}")
    return tmp, workspace, truth


def snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()
    }


class GeneratorTest(unittest.TestCase):
    def test_two_runs_are_byte_identical(self) -> None:
        first, second = generated(), generated()
        with first[0], second[0]:
            self.assertEqual(snapshot(first[1]), snapshot(second[1]))
            self.assertEqual(snapshot(first[2]), snapshot(second[2]))

    def test_truth_is_written_outside_the_workspace(self) -> None:
        tmp, workspace, truth = generated()
        with tmp:
            self.assertTrue((truth / "truth.json").is_file())
            self.assertFalse(any(p.name == "truth.json" for p in workspace.rglob("*")))

    def test_refuses_a_truth_dir_inside_the_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            with contextlib.redirect_stderr(io.StringIO()):
                code = generate.main([str(workspace), "--truth", str(workspace / "truth")])
            self.assertEqual(code, 2)
            self.assertFalse((workspace / "truth" / "truth.json").exists())

    def test_workspace_has_app_and_every_export_kind(self) -> None:
        tmp, workspace, _ = generated()
        with tmp:
            exports = {p.name for p in (workspace / "exports").iterdir()}
            for kind in ("cur-", "usage-", "seats-", "perf-", "traffic-"):
                self.assertTrue(any(name.startswith(kind) for name in exports), kind)
            self.assertIn("pricing.json", exports)
            self.assertTrue((workspace / "app" / "infra" / "main.tf").is_file())

    def test_terraform_declares_the_billed_resources_except_the_gap(self) -> None:
        tmp, workspace, _ = generated()
        with tmp:
            terraform = (workspace / "app" / "infra" / "main.tf").read_text()
            app_text = "".join(p.read_text() for p in (workspace / "app").rglob("*") if p.is_file())
        for declared in (
            '"c5.4xlarge"',
            '"m5.large"',
            '"m5.xlarge"',
            '"db.r6g.xlarge"',
            "retention_in_days = 365",
        ):
            self.assertIn(declared, terraform)
        self.assertNotIn("legacy-search", app_text)
        self.assertNotIn("cache_control", app_text)


class LedgerAgreesWithTruthTest(unittest.TestCase):
    def load(self, variant: str) -> tuple[dict[str, Any], dict[str, Any]]:
        tmp, workspace, truth_dir = generated(variant)
        with tmp:
            db = Path(tmp.name) / "ledger.db"
            code, report = run("load", str(workspace / "exports"), "--db", str(db), "--period", PERIOD)
            truth = json.loads((truth_dir / "truth.json").read_text())
        self.assertEqual(code, 0, report)
        return report, truth

    def test_load_succeeds_with_nothing_rejected_or_skipped(self) -> None:
        report, _ = self.load("standard")
        self.assertTrue(report["ok"])
        self.assertEqual(report["warnings"], [])
        for entry in report["files"]:
            self.assertEqual((entry["rejected"], entry["skipped"]), ({}, {}), entry["file"])
            self.assertGreater(entry["loaded"], 0, entry["file"])

    def test_period_totals_equal_truth_exactly(self) -> None:
        report, truth = self.load("standard")
        self.assertEqual(report["totals"], truth["totals"])
        self.assertEqual(sorted(truth["totals"]), ["EUR", "USD"])

    def test_gap_is_eight_percent_of_the_bill(self) -> None:
        report, truth = self.load("standard")
        gap = truth["gap"]
        self.assertEqual(gap["currency"], "USD")
        self.assertAlmostEqual(gap["cost"] / report["totals"]["USD"]["pre_tax"], 0.08, places=6)


if __name__ == "__main__":
    unittest.main()
