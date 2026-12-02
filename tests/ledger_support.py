"""Shared helpers for the ledger.py tests: run the CLI in-process and build the fixture db."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ledger  # noqa: E402

__all__ = ["EXPORTS", "FIXTURES", "ROOT", "WORKSPACE", "ledger", "load_fixture_db", "run"]

FIXTURES = ROOT / "tests" / "fixtures" / "ledger"
EXPORTS = FIXTURES / "exports"
WORKSPACE = FIXTURES / "workspace"


def run(*argv: str) -> tuple[int, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = ledger.main(list(argv))
    return code, json.loads(out.getvalue())


def load_fixture_db(db: Path) -> None:
    code, report = run("load", str(EXPORTS), "--db", str(db), "--period", "2026-11")
    if code != 0:
        raise AssertionError(report)
