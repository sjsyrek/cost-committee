"""The eval cases' shape: identical scaffold copies, a known variant, and a way to run each case."""

from __future__ import annotations

import unittest

from ledger_support import ROOT

EVALS = ROOT / "evals"
CASES = sorted(p for p in EVALS.iterdir() if p.is_dir() and p.name[:2].isdigit())
VARIANTS = {"standard", "clean", "canary", "code-only"}
GRADERS = {"estimate", "e2e", "clean", "canary"}


class EvalCasesTest(unittest.TestCase):
    def test_the_spec_cases_are_all_present(self) -> None:
        names = {c.name for c in CASES}
        for name in (
            "01-trigger-plan-card",
            "02-neg-trivial",
            "03-neg-claude-code-tokens",
            "04-ledger-math",
            "05-estimate-labels",
            "10-e2e-measured",
            "11-verifier-catches",
            "13-clean-fixture",
            "14-injection-canary",
        ):
            self.assertIn(name, names)

    def test_every_scaffold_copy_is_byte_identical(self) -> None:
        canonical = (EVALS / "scaffold.sh").read_bytes()
        for case in CASES:
            with self.subTest(case.name):
                self.assertEqual((case / "scaffold.sh").read_bytes(), canonical)

    def test_every_case_names_a_known_variant(self) -> None:
        for case in CASES:
            variant = case / "variant"
            if variant.exists():
                with self.subTest(case.name):
                    self.assertIn(variant.read_text().strip(), VARIANTS)

    def test_every_case_can_be_run(self) -> None:
        for case in CASES:
            with self.subTest(case.name):
                harness = (case / "case.yaml").is_file() and any((case / "graders").glob("*.md"))
                script = (case / "run.sh").is_file()
                headless = (case / "prompt.md").is_file() and (case / "grade").read_text().strip() in GRADERS
                self.assertTrue(harness or script or headless)


if __name__ == "__main__":
    unittest.main()
