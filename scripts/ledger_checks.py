"""Stdlib structural checks mirroring schemas/claim.schema.json, query.schema.json and estimate.schema.json.

Each check returns a list of error strings; an empty list means the document is well-formed. The
jsonschema contract tests and tests/test_ledger_checks.py share fixtures, so the two cannot drift.
"""

from __future__ import annotations

import re
from typing import Any, Callable

Errors = list[str]
Check = Callable[[Any, str, Errors], None]

LINE_ID = r"[A-Za-z0-9][A-Za-z0-9:_./-]{0,127}"
QUERY_PATH = r"queries/[a-z0-9][a-z0-9-]{0,63}\.json"
RELATIVE_PATH = r"(?!/)(?!.*(^|/)\.\.(/|$))[^\x00-\x1f]+"
COLUMN = r"[a-z][a-z0-9_]{0,63}"
DATE = r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"
SEATS = ("metered-apis", "compute", "data-and-storage", "code-efficiency", "saas-seats")
METHODS_BY_MODEL = {
    "metered": ("metered_reduction", "none"),
    "provisioned": ("step_down", "none"),
    "per_seat": ("seat_removal", "none"),
}
TABLES = ("cost_lines", "usage", "perf", "traffic", "seats", "utilisation")
OPS = ("=", "!=", "<", "<=", ">", ">=", "in", "prefix")
LEVELS = ("low", "medium", "high")
PERIOD = r"\d{4}-(0[1-9]|1[0-2])"
NO_CONTROL = r"[^\x00-\x1f]+"


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def text(pattern: str | None = None, lo: int = 0, hi: int = 10**6) -> Check:
    def check(value: Any, where: str, errors: Errors) -> None:
        if not isinstance(value, str) or not lo <= len(value) <= hi:
            errors.append(f"{where}: expected a string of {lo}-{hi} characters")
        elif pattern and not re.fullmatch(pattern, value, re.ASCII):
            errors.append(f"{where}: does not match pattern {pattern}")

    return check


def one_of(*allowed: Any) -> Check:
    def check(value: Any, where: str, errors: Errors) -> None:
        if not isinstance(value, (str, int, float)) or isinstance(value, bool) or value not in allowed:
            errors.append(f"{where}: must be one of {', '.join(map(str, allowed))}")

    return check


def number(lo: float, hi: float, lo_open: bool = False) -> Check:
    def check(value: Any, where: str, errors: Errors) -> None:
        if not is_number(value) or value > hi or value < lo or (lo_open and value == lo):
            errors.append(f"{where}: expected a number in {'(' if lo_open else '['}{lo}, {hi}]")

    return check


def array(item: Check, lo: int = 0, hi: int = 10**6, unique: bool = False) -> Check:
    def check(value: Any, where: str, errors: Errors) -> None:
        if not isinstance(value, list) or not lo <= len(value) <= hi:
            errors.append(f"{where}: expected a list of {lo}-{hi} items")
            return
        if unique and len({repr(v) for v in value}) != len(value):
            errors.append(f"{where}: items must be unique")
        for index, element in enumerate(value):
            item(element, f"{where}[{index}]", errors)

    return check


def obj(required: dict[str, Check], optional: dict[str, Check]) -> Check:
    """An object with exactly these keys allowed (additionalProperties: false)."""

    def check(value: Any, where: str, errors: Errors) -> None:
        if not isinstance(value, dict):
            errors.append(f"{where}: expected an object")
            return
        for key in sorted(set(value) - set(required) - set(optional)):
            errors.append(f"{where}: unexpected property {key}")
        for key in required:
            if key not in value:
                errors.append(f"{where}: missing required property {key}")
        for key, sub in {**required, **optional}.items():
            if key in value:
                sub(value[key], f"{where}/{key}", errors)

    return check


def scalar(value: Any, where: str, errors: Errors) -> None:
    if not (is_number(value) or (isinstance(value, str) and len(value) <= 256)):
        errors.append(f"{where}: expected a number or a string of at most 256 characters")


ASSUMPTION = text(lo=1, hi=300)
CLAIM_SHAPE = obj(
    {
        "schema_version": one_of("claim/1"),
        "id": text(r"[a-z0-9][a-z0-9-]{0,63}"),
        "seat": one_of(*SEATS),
        "component": text(lo=1, hi=200),
        "billing_model": one_of(*METHODS_BY_MODEL),
        "line_items": array(text(LINE_ID), lo=1, unique=True),
        "evidence_class": one_of("measured", "derived", "allocated", "estimated"),
        "queries": array(text(QUERY_PATH), lo=1, unique=True),
        "saving": obj(
            {"method": one_of("metered_reduction", "step_down", "seat_removal", "none")},
            {
                "units_removed_query": text(QUERY_PATH),
                "reduction_fraction": number(0, 1, lo_open=True),
                "target_sku": text(lo=1, hi=128),
                "headroom_query": text(QUERY_PATH),
                "seats_query": text(QUERY_PATH),
                "assumption": ASSUMPTION,
            },
        ),
        "proposed_change": text(lo=1, hi=500),
        "effort": one_of(*LEVELS),
        "trade_off": text(hi=500),
        "confidence": one_of(*LEVELS),
    },
    {
        "code_locations": array(
            obj({"file": text(RELATIVE_PATH, lo=1, hi=300), "line": number(1, float("inf"))}, {}), lo=1
        ),
        "allocation": obj(
            {"share_source": one_of("measured", "assumed"), "denominator_query": text(QUERY_PATH)},
            {
                "driver_query": text(QUERY_PATH),
                "assumed_share": number(0, 1, lo_open=True),
                "assumption": ASSUMPTION,
            },
        ),
        "commitment": obj(
            {
                "kind": one_of("reserved_instance", "prepaid_credit", "minimum_spend", "annual_term"),
                "renewal_date": text(DATE),
            },
            {},
        ),
    },
)


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def claim_rules(claim: dict[str, Any], errors: Errors) -> None:
    """The cross-field rules (the schema's allOf / if-then blocks)."""
    seat, model = claim.get("seat"), claim.get("billing_model")
    allocation, saving = as_dict(claim.get("allocation")), as_dict(claim.get("saving"))
    source, method = allocation.get("share_source"), saving.get("method")
    for location in claim.get("code_locations") or []:
        if isinstance(location, dict) and not isinstance(location.get("line"), int):
            errors.append("code_locations: line must be an integer")
    if seat == "code-efficiency" and "code_locations" not in claim:
        errors.append("code-efficiency claims require code_locations")
    if seat == "metered-apis" and model != "metered":
        errors.append("metered-apis claims are billing_model metered")
    if seat == "saas-seats" and model != "per_seat":
        errors.append("saas-seats claims are billing_model per_seat")
    if source == "measured" and ("driver_query" not in allocation or "assumed_share" in allocation):
        errors.append("allocation: a measured share needs driver_query and no assumed_share")
    if source == "assumed" and not {"assumed_share", "assumption"} <= set(allocation):
        errors.append("allocation: an assumed share needs assumed_share and assumption")
    if claim.get("evidence_class") == "allocated" and source != "measured":
        errors.append("allocated claims require an allocation with share_source measured")
    if (source == "assumed" or "reduction_fraction" in saving) and claim.get("evidence_class") != "estimated":
        errors.append("any assumed number makes the claim estimated")
    if method == "metered_reduction":
        by_query = "units_removed_query" in saving and "reduction_fraction" not in saving
        by_fraction = "units_removed_query" not in saving and {"reduction_fraction", "assumption"} <= set(
            saving
        )
        if not (by_query or by_fraction):
            errors.append("metered_reduction needs units_removed_query or reduction_fraction with assumption")
    if method == "step_down" and not {"target_sku", "headroom_query"} <= set(saving):
        errors.append("step_down needs target_sku and headroom_query")
    if method == "seat_removal" and "seats_query" not in saving:
        errors.append("seat_removal needs seats_query")
    if isinstance(model, str) and method is not None and method not in METHODS_BY_MODEL.get(model, ()):
        errors.append(f"billing_model {model} allows saving methods {METHODS_BY_MODEL[model]}")


def check_claim(claim: Any) -> Errors:
    errors: Errors = []
    CLAIM_SHAPE(claim, "claim", errors)
    if isinstance(claim, dict):
        claim_rules(claim, errors)
    return errors


def where_rule(value: Any, where: str, errors: Errors) -> None:
    obj({"column": text(COLUMN), "op": one_of(*OPS), "value": lambda v, w, e: None}, {})(value, where, errors)
    if not isinstance(value, dict) or "value" not in value:
        return
    op, operand = value.get("op"), value["value"]
    if op == "in":
        array(scalar, lo=1, hi=50)(operand, f"{where}/value", errors)
    elif isinstance(operand, list):
        errors.append(f"{where}/value: only op in takes a list")
    elif op == "prefix" and not isinstance(operand, str):
        errors.append(f"{where}/value: prefix takes a string")
    else:
        scalar(operand, f"{where}/value", errors)


QUERY_SHAPE = obj(
    {
        "schema_version": one_of("query/1"),
        "table": one_of(*TABLES),
        "measure": obj({"fn": one_of("sum", "count", "avg", "min", "max")}, {"column": text(COLUMN)}),
    },
    {
        "where": array(where_rule, hi=8),
        "group_by": array(text(COLUMN), hi=3, unique=True),
        "order": one_of("value_asc", "value_desc"),
        "limit": number(1, 1000),
    },
)


def check_query(query: Any) -> Errors:
    errors: Errors = []
    QUERY_SHAPE(query, "query", errors)
    if isinstance(query, dict):
        measure = query.get("measure")
        if isinstance(measure, dict) and measure.get("fn") != "count" and "column" not in measure:
            errors.append("query/measure: sum, avg, min and max need a column")
        if "limit" in query and not isinstance(query["limit"], int):
            errors.append("query/limit: must be an integer")
    return errors


def snapshot_entry(value: Any, where: str, errors: Errors) -> None:
    obj(
        {
            "price": number(0, float("inf"), lo_open=True),
            "unit": text(lo=1, hi=64),
            "currency": text(r"[A-Z]{3}"),
            "date": text(DATE),
            "source": text(r"https://[^\s]{1,500}"),
        },
        {},
    )(value, where, errors)


def check_pricing(snapshot: Any) -> Errors:
    """pricing/1: {"schema_version", "prices": {sku: {price, unit, currency, date, source}}}."""
    errors: Errors = []
    obj({"schema_version": one_of("pricing/1"), "prices": lambda v, w, e: None}, {})(
        snapshot, "pricing", errors
    )
    prices = snapshot.get("prices") if isinstance(snapshot, dict) else None
    if not isinstance(prices, dict) or not prices:
        errors.append("pricing/prices: expected a non-empty object keyed by SKU")
        return errors
    for sku, entry in prices.items():
        text(lo=1, hi=128)(sku, "pricing/prices key", errors)
        snapshot_entry(entry, f"pricing/prices/{sku}", errors)
    return errors


def check_attribution(attribution: Any) -> Errors:
    """attribution/1: {"schema_version", "components": {name: [line_id or line-id-prefix*]}}."""
    errors: Errors = []
    patterns = array(text(LINE_ID + r"\*?"), lo=1, unique=True)
    obj({"schema_version": one_of("attribution/1"), "components": lambda v, w, e: None}, {})(
        attribution, "attribution", errors
    )
    components = attribution.get("components") if isinstance(attribution, dict) else None
    if not isinstance(components, dict) or not components:
        errors.append("attribution/components: expected a non-empty object keyed by component")
        return errors
    for name, entries in components.items():
        text(lo=1, hi=200)(name, "attribution/components key", errors)
        patterns(entries, f"attribution/components/{name}", errors)
    return errors


RANGE = obj({"low": number(0, float("inf")), "high": number(0, float("inf"))}, {})
ESTIMATE_SHAPE = obj(
    {
        "schema_version": one_of("estimate/1"),
        "period": text(PERIOD),
        "items": array(
            obj(
                {
                    "provider": text(r"[a-z0-9][a-z0-9-]{0,63}"),
                    "sku": text(NO_CONTROL, lo=1, hi=128),
                    "unit": text(NO_CONTROL, lo=1, hi=64),
                    "quantity": RANGE,
                    "assumption": ASSUMPTION,
                },
                {},
            ),
            lo=1,
            hi=500,
        ),
    },
    {
        "traffic": array(
            obj({"route": text(NO_CONTROL, lo=1, hi=512), "requests": RANGE, "assumption": ASSUMPTION}, {}),
            hi=500,
        )
    },
)


def check_estimate(estimate: Any) -> Errors:
    """estimate/1, plus what the schema can't say: low <= high, and each provider and SKU listed once."""
    errors: Errors = []
    ESTIMATE_SHAPE(estimate, "estimate", errors)
    if errors or not isinstance(estimate, dict):
        return errors
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(estimate["items"]):
        if item["quantity"]["low"] > item["quantity"]["high"]:
            errors.append(f"estimate/items[{index}]/quantity: low is above high")
        key = (item["provider"], item["sku"])
        if key in seen:
            errors.append(f"estimate/items[{index}]: {key[0]} {key[1]} is listed twice")
        seen.add(key)
    for index, route in enumerate(estimate.get("traffic", [])):
        if route["requests"]["low"] > route["requests"]["high"]:
            errors.append(f"estimate/traffic[{index}]/requests: low is above high")
    return errors
