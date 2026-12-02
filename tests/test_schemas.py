"""Contract tests for the versioned schemas in schemas/.

Every file under tests/fixtures/schemas/<schema>/valid must validate. Every file under .../invalid
is a wrapper {"why", "expect", "instance"} and must fail, with `expect` appearing in the failing
error's schema path or message, so a fixture can't pass by breaking a different rule than the one
it names. The same fixtures are reused by ledger.py's stdlib checks (spec rev 10, build step 3).
"""

from __future__ import annotations

import contextlib
import copy
import csv
import json
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "schemas"
FIXTURES = ROOT / "tests" / "fixtures" / "schemas"
SCHEMA_NAMES = ("claim", "query", "usage-csv", "estimate")
JSON_SCHEMAS = ("claim", "query", "estimate")
USAGE_NUMBER_COLUMNS = ("quantity", "rate", "cost")


def load_schema(name: str) -> dict[str, Any]:
    schema: dict[str, Any] = json.loads((SCHEMAS / f"{name}.schema.json").read_text())
    return schema


def validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(load_schema(name))


def usage_rows(path: Path) -> Iterator[dict[str, Any]]:
    """Parse a usage CSV the way the schema sees it: numeric columns as numbers when they parse."""
    with path.open(newline="") as handle:
        for raw in csv.DictReader(handle):
            row: dict[str, Any] = dict(raw)
            for column in USAGE_NUMBER_COLUMNS:
                if column in row:
                    with contextlib.suppress(TypeError, ValueError):
                        row[column] = float(row[column])
            yield row


def describe(error: ValidationError) -> str:
    parts = [error.message, "/".join(str(p) for p in error.absolute_schema_path)]
    parts.extend(describe(sub) for sub in error.context or ())
    return " | ".join(parts)


class SchemaDocumentsTest(unittest.TestCase):
    def test_every_schema_is_valid_draft_2020_12(self) -> None:
        for name in SCHEMA_NAMES:
            with self.subTest(schema=name):
                Draft202012Validator.check_schema(load_schema(name))

    def test_every_schema_is_versioned(self) -> None:
        for name in SCHEMA_NAMES:
            with self.subTest(schema=name):
                schema = load_schema(name)
                self.assertRegex(schema["$id"], rf"/{name}/\d+$")

    def test_every_schema_has_valid_and_invalid_fixtures(self) -> None:
        for name in SCHEMA_NAMES:
            for kind in ("valid", "invalid"):
                with self.subTest(schema=name, kind=kind):
                    self.assertTrue(any((FIXTURES / name / kind).iterdir()))


class JsonFixturesTest(unittest.TestCase):
    def test_valid_fixtures_pass(self) -> None:
        for name in JSON_SCHEMAS:
            check = validator(name)
            for path in sorted((FIXTURES / name / "valid").glob("*.json")):
                with self.subTest(fixture=f"{name}/{path.name}"):
                    errors = [describe(e) for e in check.iter_errors(json.loads(path.read_text()))]
                    self.assertEqual(errors, [])

    def test_invalid_fixtures_fail_for_the_named_reason(self) -> None:
        for name in JSON_SCHEMAS:
            check = validator(name)
            for path in sorted((FIXTURES / name / "invalid").glob("*.json")):
                case = json.loads(path.read_text())
                with self.subTest(fixture=f"{name}/{path.name}", why=case["why"]):
                    errors = " || ".join(describe(e) for e in check.iter_errors(case["instance"]))
                    self.assertNotEqual(errors, "", "fixture unexpectedly validated")
                    self.assertIn(case["expect"], errors)


class ClaimRulesAreLoadBearingTest(unittest.TestCase):
    """Mutation check: deleting any cross-field rule must let at least one invalid fixture through.

    A rule no fixture depends on is untested; add a fixture that breaks only that rule.
    """

    def invalid_instances(self) -> list[Any]:
        paths = (FIXTURES / "claim" / "invalid").glob("*.json")
        return [json.loads(p.read_text())["instance"] for p in paths]

    def mutants(self) -> Iterator[tuple[str, dict[str, Any]]]:
        schema = load_schema("claim")
        locations: list[tuple[str, list[str]]] = [
            ("allOf", ["allOf"]),
            ("allocation", ["properties", "allocation", "allOf"]),
            ("saving", ["properties", "saving", "allOf"]),
        ]
        for label, keys in locations:
            node: Any = schema
            for key in keys:
                node = node[key]
            for index in range(len(node)):
                mutant = copy.deepcopy(schema)
                target: Any = mutant
                for key in keys:
                    target = target[key]
                del target[index]
                yield f"{label}[{index}]", mutant
        mutant = copy.deepcopy(schema)
        del mutant["additionalProperties"]
        yield "additionalProperties", mutant

    def test_every_rule_is_needed_by_some_invalid_fixture(self) -> None:
        instances = self.invalid_instances()
        for label, mutant in self.mutants():
            with self.subTest(rule=label):
                check = Draft202012Validator(mutant)
                slipped = [i for i in instances if not list(check.iter_errors(i))]
                self.assertNotEqual(slipped, [], f"removing {label} changes no fixture's outcome")


class EstimateRulesAreLoadBearingTest(unittest.TestCase):
    """Mutation check for estimate/1: every `required` list and every `additionalProperties: false` must be
    needed by some invalid fixture, so no rule (such as "no price field") can be dropped unnoticed."""

    def mutants(self) -> Iterator[tuple[str, dict[str, Any]]]:
        schema = load_schema("estimate")

        def walk(node: Any, path: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in ("required", "additionalProperties"):
                        yield (*path, key)
                    yield from walk(value, (*path, key))

        for keys in walk(schema, ()):
            mutant = copy.deepcopy(schema)
            target: Any = mutant
            for key in keys[:-1]:
                target = target[key]
            del target[keys[-1]]
            yield "/".join(keys), mutant

    def test_every_rule_is_needed_by_some_invalid_fixture(self) -> None:
        paths = (FIXTURES / "estimate" / "invalid").glob("*.json")
        instances = [json.loads(p.read_text())["instance"] for p in paths]
        labels = []
        for label, mutant in self.mutants():
            labels.append(label)
            with self.subTest(rule=label):
                check = Draft202012Validator(mutant)
                slipped = [i for i in instances if not list(check.iter_errors(i))]
                self.assertNotEqual(slipped, [], f"removing {label} changes no fixture's outcome")
        self.assertEqual(len(labels), 8)


class UsageCsvFixturesTest(unittest.TestCase):
    def test_valid_csv_rows_pass(self) -> None:
        check = validator("usage-csv")
        for path in sorted((FIXTURES / "usage-csv" / "valid").glob("*.csv")):
            for number, row in enumerate(usage_rows(path), start=2):
                with self.subTest(fixture=path.name, line=number):
                    self.assertEqual([describe(e) for e in check.iter_errors(row)], [])

    def test_invalid_csv_fails_for_the_named_reason(self) -> None:
        check = validator("usage-csv")
        for path in sorted((FIXTURES / "usage-csv" / "invalid").glob("*.csv")):
            meta = json.loads(path.with_suffix(".json").read_text())
            with self.subTest(fixture=path.name, why=meta["why"]):
                errors = " || ".join(describe(e) for row in usage_rows(path) for e in check.iter_errors(row))
                self.assertNotEqual(errors, "", "fixture unexpectedly validated")
                self.assertIn(meta["expect"], errors)


if __name__ == "__main__":
    unittest.main()
