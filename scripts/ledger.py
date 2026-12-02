#!/usr/bin/env python3
"""cost-committee ledger: load exports into sqlite, run query/1 files, allocate and verify claim/1 files.

Also prices estimate/1 assumptions into usage CSVs for estimate mode.

Stdlib only, Python 3.9+. Every command prints one JSON document on stdout. ledger.py never parses
source code and never makes a network call; see skills/cost-committee/references/data-sources.md.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import IO, Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ledger_checks import check_attribution, check_claim, check_estimate, check_pricing, check_query

csv.field_size_limit(1 << 20)


def columns(spec: str) -> dict[str, str]:
    """'a b:REAL' -> {'a': 'TEXT', 'b': 'REAL'}; the fixed tables query/1 may name."""
    return {name: kind or "TEXT" for name, _, kind in (c.partition(":") for c in spec.split())}


MONEY = "quantity:REAL rate:REAL cost:REAL currency"
TABLES = {
    "cost_lines": columns(
        f"line_id source provider product usage_type sku resource account period charge_type unit {MONEY}"
    ),
    "usage": columns(f"line_id provider period sku unit {MONEY}"),
    "perf": columns("operation route fingerprint count:INTEGER duration_ms:REAL"),
    "traffic": columns("route period requests:INTEGER"),
    "utilisation": columns("resource metric period p95:REAL max:REAL"),
    "seats": columns(
        "line_id product plan user last_active period days_inactive:INTEGER never_active:INTEGER"
        " price:REAL currency"
    ),
}
KINDS = ("cur", "usage", "estimate", "seats", "perf", "traffic", "utilisation")
LEVELS = ("low", "high")
METRICS = ("cpu", "memory", "connections")
USAGE_COLUMNS = ("provider", "period", "sku", "unit", "quantity", "rate", "cost", "currency")
REQUIRED = {
    "cur": tuple(
        columns(
            "bill_billing_period_start_date line_item_line_item_type line_item_product_code"
            " line_item_usage_type line_item_unblended_cost line_item_currency_code"
        )
    ),
    "usage": USAGE_COLUMNS,
    "estimate": USAGE_COLUMNS,
    "seats": ("product", "price", "currency"),
    "perf": ("operation", "count"),
    "traffic": ("route", "requests"),
    "utilisation": ("resource", "metric", "p95", "max"),
}
CUR_CHARGE_TYPES = {
    "Usage": "usage",
    "DiscountedUsage": "reserved",
    "RIFee": "ri_fee",
    "Fee": "fee",
    "Tax": "tax",
    "Credit": "credit",
    "Refund": "refund",
    "Discount": "discount",
    "BundledDiscount": "discount",
    "EdpDiscount": "discount",
    "PrivateRateDiscount": "discount",
}
MONEY_COLUMNS = {"cost_lines": ("cost", "rate"), "usage": ("cost", "rate"), "seats": ("price",)}
NEVER_ACTIVE_DAYS = 99999
NUMBER = re.compile(r"-?\d+(\.\d+)?([eE][-+]?\d+)?")
PERIOD = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


class LedgerError(Exception):
    """Printed as {"error": ...} with exit code 1."""


class Skip(Exception):
    """A well-formed row the period or the v0.1 scope leaves out."""


class Reject(Exception):
    """A malformed row."""


class LoadError(Exception):
    """A file that cannot be loaded at all."""


def default_period(today: date) -> str:
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def line_id(*parts: str, resource: str = "") -> str:
    """kind:part:part[/resource]; disallowed characters become '-', over-long IDs end in a hash."""
    raw = ":".join(re.sub(r"[^A-Za-z0-9:_.-]", "-", p) for p in parts)
    if resource:
        raw += "/" + re.sub(r"[^A-Za-z0-9_.-]", "-", resource)
    return raw if len(raw) <= 128 else raw[:111] + "-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def redact(text: str) -> str:
    text = re.sub(r"[^\s@/?&=]+@[^\s@/?&=]+", "[email]", text)
    return re.sub(r"\+?\d[\d ().-]{6,}\d", "[number]", text)


def route_template(route: str) -> str:
    path = re.split(r"[?#]", route, maxsplit=1)[0]
    ident = re.compile(r"\d+|[0-9a-fA-F-]{8,}|.*@.*")
    return redact(
        "/".join(":id" if ident.fullmatch(s) and re.search(r"\d|@", s) else s for s in path.split("/"))
    )


def fingerprint(sql: str) -> str:
    """Strip comments and literals so no value from a query log reaches a seat."""
    for pattern, repl in (
        (r"--[^\n]*|/\*.*?\*/", " "),
        (r"\$\$.*?\$\$|'(?:[^']|'')*'|'[^']*$", "?"),
        (r"\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b", "?"),
        (r"\(\s*\?(?:\s*,\s*\?)*\s*\)", "(?)"),
        (r"\s+", " "),
    ):
        sql = re.sub(pattern, repl, sql, flags=re.S)
    return redact(sql.strip())


class Loader:
    """Turns one CSV row into (table, record) pairs, keeping only allowlisted columns."""

    def __init__(self, period: str, salt: bytes) -> None:
        self.period, self.salt = period, salt
        year, month = map(int, period.split("-"))
        self.period_end = date(year + month // 12, month % 12 + 1, 1)
        self.seat_currency: dict[str, str] = {}

    def hash(self, value: str) -> str:
        return hashlib.sha256(self.salt + value.encode()).hexdigest()[:16] if value else ""

    @staticmethod
    def num(row: dict[str, str], column: str, required: bool = True, minimum: float | None = None) -> float:
        value = (row.get(column) or "").strip()
        if not value and not required:
            return 0.0
        if not NUMBER.fullmatch(value) or (minimum is not None and float(value) < minimum):
            raise Reject(f"bad {column}")
        return float(value)

    @staticmethod
    def text(row: dict[str, str], column: str, pattern: str = r"[^\x00-\x1f]{1,128}") -> str:
        value = (row.get(column) or "").strip()
        if not re.fullmatch(pattern, value):
            raise Reject(f"bad {column}")
        return value

    def cur(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        if (row.get("bill_billing_period_start_date") or "")[:7] != self.period:
            raise Skip("outside period")
        kind = row.get("line_item_line_item_type") or ""
        if kind.startswith("SavingsPlan"):
            raise Skip("savings plans are out of v0.1")
        if kind == "Fee" and row.get("reservation_reservation_a_r_n"):
            raise Skip("RI upfront fee")
        if kind not in CUR_CHARGE_TYPES:
            raise Reject("unknown line item type")
        charge = CUR_CHARGE_TYPES[kind]
        if kind == "DiscountedUsage":
            cost = self.num(row, "reservation_effective_cost")
        elif kind == "RIFee":
            cost = self.num(row, "reservation_unused_amortized_upfront_fee_for_billing_period", False)
            cost += self.num(row, "reservation_unused_recurring_fee", False)
        else:
            cost = self.num(row, "line_item_unblended_cost")
        product, usage_type = self.text(row, "line_item_product_code"), row.get("line_item_usage_type") or ""
        resource = re.split(r"[:/]", row.get("line_item_resource_id") or "")[-1]
        record = {
            "line_id": line_id("cur", product, usage_type or charge, resource=resource),
            "source": "cur",
            "provider": "aws",
            "product": product,
            "usage_type": usage_type,
            "sku": row.get("product_instance_type") or usage_type,
            "resource": resource,
            "account": self.hash(row.get("line_item_usage_account_id") or ""),
            "period": self.period,
            "charge_type": charge,
            "unit": row.get("pricing_unit") or "",
            "quantity": self.num(row, "line_item_usage_amount", False),
            "rate": self.num(row, "line_item_unblended_rate", False),
            "cost": cost,
            "currency": self.text(row, "line_item_currency_code", r"[A-Z]{3}"),
        }
        return [("cost_lines", record)]

    def usage(self, row: dict[str, str], source: str = "usage") -> list[tuple[str, dict[str, Any]]]:
        record: dict[str, Any] = {
            "provider": self.text(row, "provider", r"[a-z0-9][a-z0-9-]{0,63}"),
            "period": self.text(row, "period", PERIOD.pattern),
            "sku": self.text(row, "sku"),
            "unit": self.text(row, "unit", r"[^\x00-\x1f]{1,64}"),
            "quantity": self.num(row, "quantity", minimum=0),
            "rate": self.num(row, "rate", minimum=0),
            "cost": self.num(row, "cost"),
            "currency": self.text(row, "currency", r"[A-Z]{3}"),
        }
        if record["period"] != self.period:
            raise Skip("outside period")
        record["line_id"] = line_id(source, record["provider"], record["period"], record["sku"])
        charge = "credit" if record["cost"] < 0 else "usage"
        line = {**record, "source": source, "charge_type": charge, "product": None, "usage_type": None}
        return [("usage", record), ("cost_lines", {**line, "resource": None, "account": None})]

    def estimate(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        """A usage CSV written by `ledger.py estimate`: same columns, but every line is estimated."""
        return self.usage(row, source="estimate")

    def seats(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        product = redact(self.text(row, "product"))
        currency = self.text(row, "currency", r"[A-Z]{3}")
        if self.seat_currency.setdefault(product, currency) != currency:
            raise Reject("currency differs from the product's other seats")
        last = (row.get("last_active") or "").strip()
        try:
            days = (self.period_end - date.fromisoformat(last)).days if last else NEVER_ACTIVE_DAYS
        except ValueError:
            raise Reject("bad last_active") from None
        price, lid = self.num(row, "price", minimum=0), line_id("seats", product, self.period)
        seat = {
            "line_id": lid,
            "product": product,
            "plan": redact((row.get("plan") or "").strip()),
            "user": self.hash((row.get("user_id") or row.get("email") or "").strip().lower()),
            "last_active": last or None,
            "period": self.period,
            "days_inactive": days,
            "never_active": int(not last),
            "price": price,
            "currency": currency,
        }
        line = {"line_id": lid, "source": "seats", "provider": product, "sku": seat["plan"], "unit": "seat"}
        line |= {"period": self.period, "charge_type": "usage", "quantity": 1, "rate": price, "cost": price}
        return [("seats", seat), ("cost_lines", {**line, "currency": currency})]

    def perf(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        record = {
            "operation": redact(self.text(row, "operation")),
            "route": route_template(row.get("route") or ""),
            "fingerprint": fingerprint(row.get("statement") or ""),
            "count": int(self.num(row, "count", minimum=0)),
            "duration_ms": self.num(row, "duration_ms", False, minimum=0),
        }
        return [("perf", record)]

    def traffic(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        period = (row.get("period") or self.period).strip()
        if period != self.period:
            raise Skip("outside period")
        record = {"route": route_template(self.text(row, "route", r"[^\x00-\x1f]{1,512}")), "period": period}
        return [("traffic", {**record, "requests": int(self.num(row, "requests", minimum=0))})]

    def utilisation(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
        resource = re.split(r"[:/]", (row.get("resource") or "").strip())[-1]
        if not re.fullmatch(r"[^\x00-\x1f]{1,128}", resource):
            raise Reject("bad resource")
        metric = (row.get("metric") or "").strip()
        if metric not in METRICS:
            raise Reject("bad metric")
        p95, peak = self.num(row, "p95", minimum=0), self.num(row, "max", minimum=0)
        for name, value in (("p95", p95), ("max", peak)):
            if value > 100:
                raise Reject(f"bad {name}")
        if p95 > peak:
            raise Reject("p95 above max")
        period = (row.get("period") or "").strip() or self.period
        if period != self.period:
            raise Skip("outside period")
        record = {"resource": resource, "metric": metric, "period": period, "p95": p95, "max": peak}
        return [("utilisation", record)]


def kind_of(relative: Path) -> str | None:
    if not relative.name.endswith((".csv", ".csv.gz")):
        return None
    for part in relative.parts:
        match = re.match(rf"({'|'.join(KINDS)})(?=$|[-_.])", part)
        if match:
            return match.group(1)
    return None


def open_text(path: Path) -> IO[str]:
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8-sig", newline="")
    return path.open(encoding="utf-8-sig", newline="")


def check_header(kind: str, header: list[str]) -> None:
    missing = [c for c in REQUIRED[kind] if c not in header]
    if kind in ("usage", "estimate"):
        unknown = [c for c in header if c not in USAGE_COLUMNS]
        if unknown or len(header) != len(set(header)):
            raise LoadError(f"unknown column: {', '.join(unknown) or 'duplicate column'}")
    if missing:
        raise LoadError(f"missing column: {', '.join(missing)}")


def load_file(con: sqlite3.Connection, path: Path, kind: str, loader: Loader, caps: tuple[int, int]) -> Any:
    report: dict[str, Any] = {"read": 0, "loaded": 0, "skipped": Counter(), "rejected": Counter()}
    convert: Callable[[dict[str, str]], list[tuple[str, dict[str, Any]]]] = getattr(loader, kind)
    try:
        if path.stat().st_size > caps[1]:
            raise LoadError(f"over byte cap ({path.stat().st_size} > {caps[1]} bytes)")
        with open_text(path) as handle:
            reader = csv.DictReader(handle)
            check_header(kind, list(reader.fieldnames or []))
            for row in reader:
                report["read"] += 1
                if report["read"] > caps[0]:
                    raise LoadError(f"over row cap ({caps[0]} rows)")
                try:
                    for table, record in convert(row):
                        columns = ", ".join(f'"{c}"' for c in record)
                        marks = ", ".join("?" * len(record))
                        con.execute(
                            f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(record.values())
                        )
                    report["loaded"] += 1
                except Skip as reason:
                    report["skipped"][str(reason)] += 1
                except Reject as reason:
                    report["rejected"][str(reason)] += 1
    except (LoadError, OSError, UnicodeDecodeError, csv.Error, EOFError) as error:
        report["error"] = str(error)
    return report


def money(value: float) -> float:
    """Round to cents; adding 0.0 turns -0.0 into 0.0."""
    return round(value + 0.0, 2)


def period_totals(con: sqlite3.Connection) -> dict[str, Any]:
    totals: dict[str, Any] = {}
    for currency, charge, cost in con.execute(
        "SELECT currency, charge_type, SUM(cost) FROM cost_lines GROUP BY currency, charge_type ORDER BY 1, 2"
    ):
        entry = totals.setdefault(currency, {"pre_tax": 0.0, "tax": 0.0, "by_charge_type": {}})
        entry["tax" if charge == "tax" else "pre_tax"] += cost
        if charge != "tax":
            entry["by_charge_type"][charge] = money(cost)
    for entry in totals.values():
        entry["pre_tax"], entry["tax"] = money(entry["pre_tax"]), money(entry["tax"])
    for currency, cost in con.execute(
        "SELECT currency, SUM(cost) FROM cost_lines WHERE source = 'estimate' AND charge_type != 'tax'"
        " GROUP BY currency"
    ):
        totals[currency]["estimated_pre_tax"] = money(cost)
    return totals


def double_counts(con: sqlite3.Connection) -> list[str]:
    """Seat products also billed in a usage CSV for the period (as provider or sku): warn, don't block."""
    rows = con.execute(
        "SELECT DISTINCT s.product, s.line_id, u.line_id FROM seats s JOIN usage u"
        " ON s.product IN (u.provider, u.sku) ORDER BY 1, 3"
    )
    return [
        f"seat product {product} ({seat_line}) is also billed in a usage CSV as {usage_line};"
        " its cost may be counted twice"
        for product, seat_line, usage_line in rows
    ]


def read_json(path: Path, limit: int = 1 << 20) -> Any:
    try:
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise LedgerError(f"{path}: larger than {limit} bytes")
        return json.loads(raw)
    except (OSError, ValueError) as error:
        raise LedgerError(f"{path}: {error}") from None


def connect(db: Path) -> sqlite3.Connection:
    """Read-only: query, allocate and verify never change the ledger."""
    if not db.is_file():
        raise LedgerError(f"no ledger db at {db}; run load first")
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)


def run_query(con: sqlite3.Connection, query: Any) -> dict[str, Any]:
    """Run a query/1 document. Identifiers come only from TABLES; every value is a parameter."""
    errors = check_query(query)
    if errors:
        raise LedgerError("invalid query: " + "; ".join(errors))
    table, measure = query["table"], query["measure"]
    where, groups = query.get("where", []), query.get("group_by", [])
    named = [measure.get("column"), *(w["column"] for w in where), *groups]
    unknown = [c for c in named if c is not None and c not in TABLES[table]]
    if unknown:
        raise LedgerError(f"unknown column for {table}: {', '.join(unknown)}")
    clauses, params = [], []
    for condition in where:
        column, op, value = f'"{condition["column"]}"', condition["op"], condition["value"]
        if op == "in":
            clauses.append(f"{column} IN ({', '.join('?' * len(value))})")
            params.extend(value)
        elif op == "prefix":
            clauses.append(f"substr({column}, 1, ?) = ?")
            params.extend([len(value), value])
        else:
            clauses.append(f"{column} {op} ?")
            params.append(value)
    filters = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    result: dict[str, Any] = {}
    if measure.get("column") in MONEY_COLUMNS.get(table, ()) and "currency" not in groups:
        currencies = [r[0] for r in con.execute(f"SELECT DISTINCT currency FROM {table}{filters}", params)]
        if len(currencies) > 1:
            raise LedgerError(
                f"{measure['column']} mixes currencies {currencies}; filter or group by currency"
            )
        result["currency"] = currencies[0] if currencies else None
    quoted = ", ".join(f'"{g}"' for g in groups)
    expr = f'{measure["fn"].upper()}("{measure["column"]}")' if "column" in measure else "COUNT(*)"
    sql = f"SELECT {quoted + ', ' if groups else ''}{expr} AS value FROM {table}{filters}"
    sql += f" GROUP BY {quoted}" if groups else ""
    sql += {"value_asc": " ORDER BY value ASC", "value_desc": " ORDER BY value DESC"}.get(
        query.get("order"), ""
    )
    cursor = con.execute(sql + " LIMIT ?", [*params, query.get("limit", 1000)])
    names = [d[0] for d in cursor.description]
    rows = [{n: round(v, 6) if isinstance(v, float) else v for n, v in zip(names, row)} for row in cursor]
    if groups:
        return {"rows": rows, **result}
    return {"value": rows[0]["value"] if rows else None, **result}


def cmd_query(args: argparse.Namespace) -> tuple[int, Any]:
    with contextlib.closing(connect(args.db)) as con:
        return 0, run_query(con, read_json(args.query))


USAGE_CHARGES = "charge_type IN ('usage', 'reserved')"
EPSILON = 1e-9


class ClaimError(Exception):
    """Rejects one claim; the reason is reported."""


def fetch_line(con: sqlite3.Connection, lid: str) -> dict[str, Any]:
    """Net pre-tax cost of one billed line, its usage quantity, marginal (lowest non-zero) rate and SKU."""
    rows = con.execute(
        f"SELECT currency, SUM(cost), SUM(CASE WHEN {USAGE_CHARGES} THEN quantity END),"
        f" MIN(CASE WHEN {USAGE_CHARGES} AND rate > 0 THEN rate END),"
        f" MAX(CASE WHEN {USAGE_CHARGES} THEN sku END), MAX(source)"
        " FROM cost_lines WHERE line_id = ? AND charge_type != 'tax' GROUP BY currency",
        [lid],
    ).fetchall()
    if len(rows) != 1:
        raise ClaimError(f"unknown line item {lid}" if not rows else f"line item {lid} spans currencies")
    currency, cost, quantity, rate, sku, source = rows[0]
    line = {"currency": currency, "cost": cost, "quantity": quantity or 0.0, "rate": rate, "sku": sku}
    return line | {"source": source}


def number_from(values: dict[str, Any], path: str) -> float:
    value = values[path].get("value") if isinstance(values[path], dict) else None
    if not isinstance(value, (int, float)):
        raise ClaimError(f"{path} must return one number")
    return float(value)


def measured_share(allocation: dict[str, Any], values: dict[str, Any], docs: dict[str, Any]) -> float:
    """The split rule: like-for-like driver / denominator from performance or traffic evidence."""
    driver, denominator = allocation["driver_query"], allocation["denominator_query"]
    if docs[driver]["table"] not in ("perf", "traffic"):
        raise ClaimError(f"split rule: {driver} must measure perf or traffic, not {docs[driver]['table']}")
    basis = [(docs[q]["table"], docs[q]["measure"]) for q in (driver, denominator)]
    if basis[0] != basis[1]:
        raise ClaimError(f"split rule: {driver} and {denominator} must measure the same column of one table")
    top, bottom = number_from(values, driver), number_from(values, denominator)
    if bottom <= 0 or not 0 <= top <= bottom:
        raise ClaimError(f"split rule: share {top}/{bottom} is outside 0-1")
    return top / bottom


def raw_savings(
    claim: dict[str, Any],
    lines: dict[str, Any],
    values: dict[str, Any],
    share: float,
    pricing: Any,
    inputs: Any,
) -> dict[str, float]:
    """Saving per line before the cap, by billing model; an empty dict means no saving is claimed."""
    saving, method = claim["saving"], claim["saving"]["method"]
    single = len(lines) == 1
    if method == "metered_reduction":
        if "units_removed_query" in saving and not single:
            raise ClaimError("units_removed_query prices exactly one line item")
        for lid, line in lines.items():
            if line["rate"] is None:
                raise ClaimError(f"line item {lid} has no marginal rate")
        if "units_removed_query" in saving:
            units = {lid: number_from(values, saving["units_removed_query"]) for lid in lines}
        else:
            units = {
                lid: saving["reduction_fraction"] * share * line["quantity"] for lid, line in lines.items()
            }
        inputs["units_removed"] = {lid: round(u, 6) for lid, u in units.items()}
        return {lid: units[lid] * line["rate"] for lid, line in lines.items()}
    if method == "seat_removal":
        (lid, line), seats = next(iter(lines.items())), number_from(values, saving["seats_query"])
        if not single or not line["quantity"]:
            raise ClaimError("seat_removal prices exactly one line item with seats")
        inputs["seats"], inputs["seat_price"] = seats, round(line["cost"] / line["quantity"], 6)
        return {lid: seats * line["cost"] / line["quantity"]}
    if method == "step_down":
        headroom = values[saving["headroom_query"]].get("value")
        if not isinstance(headroom, (int, float)):
            inputs["note"] = f"performance only: {saving['headroom_query']} shows no headroom figure"
            return {}
        if pricing is None:
            raise ClaimError("step_down needs a dated pricing snapshot (--pricing)")
        target = pricing["prices"].get(saving["target_sku"])
        if target is None:
            raise ClaimError(f"no snapshot price for target {saving['target_sku']}")
        result = {}
        for lid, line in lines.items():
            current = pricing["prices"].get(line["sku"])
            if current is None:
                continue
            if {current["currency"], target["currency"]} != {line["currency"]} or current["unit"] != target[
                "unit"
            ]:
                raise ClaimError(f"{line['sku']} and {saving['target_sku']} are priced in different units")
            if target["price"] >= current["price"]:
                raise ClaimError(f"{saving['target_sku']} is not smaller than {line['sku']}")
            inputs.setdefault("pricing", {}).update({line["sku"]: current, saving["target_sku"]: target})
            result[lid] = line["cost"] * (1 - target["price"] / current["price"])
        if not result:
            raise ClaimError("no snapshot price for the current SKU of any cited line item")
        return result
    inputs["note"] = "performance only" if claim["billing_model"] == "provisioned" else "no saving claimed"
    return {}


def price_claim(con: sqlite3.Connection, claim: Any, workspace: Path, pricing: Any) -> dict[str, Any]:
    errors = check_claim(claim)
    if errors:
        raise ClaimError("invalid claim: " + "; ".join(errors[:5]))
    allocation, saving = claim.get("allocation", {}), claim["saving"]
    refs = [allocation.get("driver_query"), allocation.get("denominator_query")]
    refs += [saving.get(k) for k in ("units_removed_query", "headroom_query", "seats_query")]
    uncited = sorted({r for r in refs if r and r not in claim["queries"]})
    if uncited:
        raise ClaimError(f"queries not cited in queries: {', '.join(uncited)}")
    docs, values = {}, {}
    for path in claim["queries"]:
        target = (workspace / path).resolve()
        if not target.is_relative_to(workspace.resolve()) or not target.is_file():
            raise ClaimError(f"{path}: no such query file in the workspace")
        try:
            docs[path] = read_json(target)
            values[path] = run_query(con, docs[path])
        except LedgerError as error:
            raise ClaimError(f"{path}: {error}") from None
    lines = {lid: fetch_line(con, lid) for lid in claim["line_items"]}
    currencies = sorted({line["currency"] for line in lines.values()})
    if len(currencies) > 1:
        raise ClaimError(f"line items span currencies {currencies}; split the claim")
    if not allocation:
        share = 1.0
    elif allocation["share_source"] == "assumed":
        share = allocation["assumed_share"]
    else:
        share = measured_share(allocation, values, docs)
    inputs: dict[str, Any] = {"queries": {p: v.get("value", v.get("rows")) for p, v in values.items()}}
    inputs["lines"] = {
        lid: {k: line[k] for k in ("cost", "quantity", "rate", "sku")} for lid, line in lines.items()
    }
    raw = raw_savings(claim, lines, values, share, pricing, inputs)
    capped = {lid: min(value, max(lines[lid]["cost"], 0.0)) for lid, value in raw.items()}
    inputs["capped"] = sorted(lid for lid in raw if capped[lid] < raw[lid])
    total = sum(capped.values())
    commitment = claim.get("commitment")
    if commitment:
        try:
            date.fromisoformat(commitment["renewal_date"])
        except ValueError:
            raise ClaimError(f"impossible renewal_date {commitment['renewal_date']}") from None
    assumed = allocation.get("share_source") == "assumed" or "reduction_fraction" in saving
    assumed = assumed or any(line["source"] == "estimate" for line in lines.values())
    declared = claim["evidence_class"]
    measured = allocation.get("share_source") == "measured"
    evidence = "estimated" if assumed or declared == "estimated" else "allocated" if measured else declared
    current = sum(line["cost"] for line in lines.values())
    return {
        "status": "ok",
        "line_items": claim["line_items"],
        "evidence_class": evidence,
        "declared_evidence_class": declared,
        "currency": currencies[0],
        "current_cost": money(current),
        "share": round(share, 6),
        "attributed_cost": money(share * current),
        "saving_now": 0 if commitment else money(total),
        "saving_deferred": money(total) if commitment else 0,
        "deferred_from": commitment["renewal_date"] if commitment else None,
        "note": inputs.pop("note", None),
        "inputs": inputs,
    }


def allocate(
    con: sqlite3.Connection, paths: list[Path], workspace: Path, pricing: Any
) -> list[dict[str, Any]]:
    """Price every claim. On a line whose shares (1 without an allocation) exceed 100%, keep the claim with
    the largest saving (ties by id) and reject the rest."""
    results: list[dict[str, Any]] = []
    claims: list[Any] = []
    for path in paths:
        claim: Any = None
        result: dict[str, Any] = {"id": None, "file": str(path)}
        try:
            claim = read_json(path)
            result["id"] = claim.get("id") if isinstance(claim, dict) else None
            if result["id"] is not None and result["id"] in {r["id"] for r in results}:
                raise ClaimError(f"duplicate claim id {result['id']}")
            result |= price_claim(con, claim, workspace, pricing)
        except (LedgerError, ClaimError) as error:
            result |= {"status": "rejected", "reason": str(error)}
        results.append(result)
        claims.append(claim)
    lines: dict[str, list[tuple[float, dict[str, Any]]]] = {}
    for claim, result in zip(claims, results):
        if result["status"] == "ok":
            share = result["share"] if "allocation" in claim else 1.0
            for lid in claim["line_items"]:
                lines.setdefault(lid, []).append((share, result))
    for lid, entries in lines.items():
        live = [(share, r) for share, r in entries if r["status"] == "ok"]
        if sum(share for share, _ in live) > 1 + EPSILON:
            ranked = sorted(
                (r for _, r in live), key=lambda r: (-(r["saving_now"] + r["saving_deferred"]), r["id"])
            )
            for result in ranked[1:]:
                result["status"], result["reason"] = "rejected", f"overlaps {ranked[0]['id']} on {lid}"
    return results


def savings_totals(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Verified and estimated savings per currency, never added together or across currencies."""
    totals: dict[str, Any] = {}
    for result in results:
        if result["status"] != "rejected":
            bucket = "estimated" if result["evidence_class"] == "estimated" else "verified"
            entry = totals.setdefault(result["currency"], {})
            for kind in ("verified", "estimated"):
                entry.setdefault(kind, {"saving_now": 0, "saving_deferred": 0})
            for key in ("saving_now", "saving_deferred"):
                entry[bucket][key] = money(entry[bucket][key] + result[key])
    return totals


def load_pricing(path: Path | None) -> Any:
    if path is None:
        return None
    snapshot = read_json(path)
    errors = check_pricing(snapshot)
    if errors:
        raise LedgerError("invalid pricing snapshot: " + "; ".join(errors[:5]))
    return snapshot


def cmd_allocate(args: argparse.Namespace) -> tuple[int, Any]:
    pricing = load_pricing(args.pricing)
    with contextlib.closing(connect(args.db)) as con:
        results = allocate(con, args.claims, args.workspace, pricing)
    return 0, {"claims": results, "totals": savings_totals(results)}


def verdict(result: dict[str, Any], reported: dict[str, Any] | None) -> dict[str, Any]:
    """accepted, corrected (the ledger's figures replace the reported ones) or rejected, with a reason."""
    if result["status"] == "rejected":
        return {"verdict": "rejected", **result}
    reasons = []
    declared, computed = result["declared_evidence_class"], result["evidence_class"]
    if declared != computed:
        reasons.append(f"evidence_class declared {declared}, computed {computed}")
    if reported is not None:
        entry = reported.get(result["id"])
        if entry is None:
            reasons.append("no reported figures")
        else:
            for key in ("saving_now", "saving_deferred", "evidence_class", "currency"):
                said, computed = entry.get(key), result[key]
                numeric = all(isinstance(v, (int, float)) for v in (said, computed))
                if (abs(said - computed) > 0.005) if numeric else said != computed:
                    reasons.append(f"{key} reported {said}, recomputed {computed}")
    return {"verdict": "corrected" if reasons else "accepted", "reason": "; ".join(reasons) or None, **result}


def owner_of(lid: str, components: dict[str, list[str]]) -> tuple[str, str] | None:
    """The first (component, pattern) whose exact line ID or 'prefix*' matches."""
    for name, patterns in components.items():
        for pattern in patterns:
            if lid == pattern or (pattern.endswith("*") and lid.startswith(pattern[:-1])):
                return name, pattern
    return None


def reconcile(
    con: sqlite3.Connection, components: dict[str, list[str]], pct: float, absolute: float
) -> tuple[dict[str, Any], list[str]]:
    """Attributed vs billed pre-tax cost per currency; a gap above min(pct of bill, absolute) is flagged."""
    used: set[str] = set()
    report: dict[str, Any] = {}
    for lid, currency, cost, source in con.execute(
        "SELECT line_id, currency, SUM(cost), MAX(source) FROM cost_lines WHERE charge_type != 'tax'"
        " GROUP BY line_id, currency ORDER BY SUM(cost) DESC, line_id"
    ):
        entry = report.setdefault(currency, {"billed": 0.0, "attributed": 0.0, "by_component": Counter()})
        entry.setdefault("unattributed", [])
        entry["billed"] += cost
        if source == "estimate":
            entry["estimated_billed"] = entry.get("estimated_billed", 0.0) + cost
        owner = owner_of(lid, components)
        if owner is None:
            entry["unattributed"].append({"line_id": lid, "cost": money(cost)})
        else:
            used.add(owner[1])
            entry["attributed"] += cost
            entry["by_component"][owner[0]] += cost
    for entry in report.values():
        gap, threshold = (
            entry["billed"] - entry["attributed"],
            min(pct / 100 * abs(entry["billed"]), absolute),
        )
        entry["by_component"] = {name: money(cost) for name, cost in entry["by_component"].items()}
        entry["unattributed"] = entry["unattributed"][:10]
        entry |= {
            "billed": money(entry["billed"]),
            "attributed": money(entry["attributed"]),
            "gap": money(gap),
        }
        entry |= {"threshold": money(threshold), "flagged": abs(gap) > threshold}
        if "estimated_billed" in entry:
            entry["estimated_billed"] = money(entry["estimated_billed"])
    unmatched = [p for patterns in components.values() for p in patterns if p not in used]
    return report, unmatched


def cmd_verify(args: argparse.Namespace) -> tuple[int, Any]:
    pricing = load_pricing(args.pricing)
    reported = None
    if args.reported is not None:
        document = read_json(args.reported)
        entries = document.get("claims") if isinstance(document, dict) else None
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise LedgerError('reported figures must be allocate output: {"claims": [...]}')
        reported = {e.get("id"): e for e in entries}
    components = None
    if args.attribution is not None:
        components = read_json(args.attribution)
        errors = check_attribution(components)
        if errors:
            raise LedgerError("invalid attribution: " + "; ".join(errors[:5]))
    with contextlib.closing(connect(args.db)) as con:
        results = [verdict(r, reported) for r in allocate(con, args.claims, args.workspace, pricing)]
        if components is None:
            claimed = sorted({lid for r in results if r["verdict"] != "rejected" for lid in r["line_items"]})
            components = {"claimed": claimed} if claimed else {}
            attribution_source = "line items of verified claims"
        else:
            components, attribution_source = components["components"], str(args.attribution)
        reconciliation, unmatched = reconcile(con, components, args.gap_pct, args.gap_abs)
    return 0, {
        "claims": results,
        "rejected": [r["id"] for r in results if r["verdict"] == "rejected"],
        "totals": savings_totals(results),
        "reconciliation": reconciliation,
        "attribution": attribution_source,
        "attribution_unmatched": unmatched if args.attribution is not None else [],
    }


def cmd_load(args: argparse.Namespace) -> tuple[int, Any]:
    folder: Path = args.exports
    if not folder.is_dir():
        return 1, {"error": f"not a folder: {folder}"}
    loader, files, ignored = Loader(args.period, os.urandom(16)), [], []
    with contextlib.closing(sqlite3.connect(args.db, isolation_level=None)) as con:
        con.execute("BEGIN")
        for table, columns in TABLES.items():
            con.execute(f"DROP TABLE IF EXISTS {table}")
            definition = ", ".join(f'"{c}" {t}' for c, t in columns.items())
            con.execute(f"CREATE TABLE {table} ({definition})")
        for path in sorted(p for p in folder.rglob("*") if p.is_file() and not p.is_symlink()):
            relative = path.relative_to(folder)
            if any(part.startswith(".") for part in relative.parts):
                continue
            kind = kind_of(relative)
            if kind is None:
                ignored.append(relative.as_posix())
                continue
            report = load_file(con, path, kind, loader, (args.max_rows, args.max_bytes))
            files.append({"file": relative.as_posix(), "kind": kind, **report})
        ok = not any("error" in f for f in files)
        con.execute("COMMIT" if ok else "ROLLBACK")
        result = {"ok": ok, "period": args.period, "db": str(args.db), "files": files, "ignored": ignored}
        if ok:
            result |= {"totals": period_totals(con), "warnings": double_counts(con)}
    return (0 if ok else 1), result


def number_text(value: float) -> str:
    """A CSV number load accepts: 40000, 0.0083, 332 (12 significant digits, no float noise)."""
    return f"{value:.12g}"


def cmd_estimate(args: argparse.Namespace) -> tuple[int, Any]:
    """Price estimate/1 assumptions from the snapshot into <out>/low and <out>/high, one usage CSV each."""
    document = read_json(args.assumptions)
    errors = check_estimate(document)
    if errors:
        raise LedgerError("invalid estimate: " + "; ".join(errors[:5]))
    prices = load_pricing(args.pricing)["prices"]
    problems = []
    for item in document["items"]:
        entry = prices.get(item["sku"])
        if entry is None:
            problems.append(f"no snapshot price for {item['sku']}")
        elif entry["unit"] != item["unit"]:
            problems.append(f"{item['sku']} is priced per {entry['unit']}, not per {item['unit']}")
    if problems:
        raise LedgerError("; ".join(problems))
    levels: dict[str, Any] = {}
    for level in LEVELS:
        folder: Path = args.out / level
        folder.mkdir(parents=True, exist_ok=True)
        totals: Counter[str] = Counter()
        with (folder / "estimate-usage.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=USAGE_COLUMNS, lineterminator="\n")
            writer.writeheader()
            for item in document["items"]:
                entry, quantity = prices[item["sku"]], item["quantity"][level]
                cost = quantity * entry["price"]
                totals[entry["currency"]] += cost
                writer.writerow(
                    {
                        "provider": item["provider"],
                        "period": document["period"],
                        "sku": item["sku"],
                        "unit": item["unit"],
                        "quantity": number_text(quantity),
                        "rate": number_text(entry["price"]),
                        "cost": number_text(cost),
                        "currency": entry["currency"],
                    }
                )
        files = ["estimate-usage.csv"]
        if document.get("traffic"):
            with (folder / "traffic.csv").open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=("route", "requests"), lineterminator="\n")
                writer.writeheader()
                for route in document["traffic"]:
                    writer.writerow(
                        {"route": route["route"], "requests": number_text(route["requests"][level])}
                    )
            files.append("traffic.csv")
        levels[level] = {
            "folder": str(folder),
            "files": files,
            "totals": {currency: money(cost) for currency, cost in sorted(totals.items())},
        }
    stated = [{k: i[k] for k in ("provider", "sku", "assumption")} for i in document["items"]]
    stated += [{k: r[k] for k in ("route", "assumption")} for r in document.get("traffic", [])]
    return 0, {
        "evidence_class": "estimated",
        "period": document["period"],
        "levels": levels,
        "assumptions": stated,
        "pricing": {i["sku"]: prices[i["sku"]] for i in document["items"]},
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("load", help="stream an exports folder into a fresh sqlite db")
    load.add_argument("exports", type=Path)
    load.add_argument("--db", type=Path, required=True)
    load.add_argument("--period", type=period_arg, default=default_period(date.today()))
    load.add_argument("--max-rows", type=int, default=2_000_000, help="per file (default 2,000,000)")
    load.add_argument("--max-bytes", type=int, default=1 << 30, help="per file on disk (default 1 GiB)")
    query = commands.add_parser("query", help="run one query/1 JSON file")
    query.add_argument("query", type=Path)
    query.add_argument("--db", type=Path, required=True)
    allocate = commands.add_parser("allocate", help="compute cost, share and saving for claim/1 files")
    allocate.add_argument("claims", type=Path, nargs="+")
    allocate.add_argument("--db", type=Path, required=True)
    allocate.add_argument("--workspace", type=Path, default=Path.cwd(), help="folder holding queries/")
    allocate.add_argument("--pricing", type=Path, help="dated pricing/1 snapshot for step-downs")
    verify = commands.add_parser(
        "verify", help="re-run every claim, compare with reported figures, reconcile"
    )
    verify.add_argument("claims", type=Path, nargs="+")
    verify.add_argument("--db", type=Path, required=True)
    verify.add_argument("--workspace", type=Path, default=Path.cwd(), help="folder holding queries/")
    verify.add_argument("--pricing", type=Path, help="dated pricing/1 snapshot for step-downs")
    verify.add_argument("--reported", type=Path, help="allocate output whose figures are checked")
    verify.add_argument("--attribution", type=Path, help="attribution/1 map of line IDs to components")
    verify.add_argument("--gap-pct", type=float, default=5.0, help="flag a gap above this %% of the bill")
    verify.add_argument(
        "--gap-abs", type=float, default=1000.0, help="... or above this amount, whichever is lower"
    )
    estimate = commands.add_parser(
        "estimate", help="price estimate/1 assumptions into low and high usage CSVs"
    )
    estimate.add_argument("assumptions", type=Path)
    estimate.add_argument("--pricing", type=Path, required=True, help="dated pricing/1 snapshot")
    estimate.add_argument("--out", type=Path, required=True, help="folder for the low/ and high/ exports")
    args = parser.parse_args(argv)
    commands_by_name = {
        "load": cmd_load,
        "query": cmd_query,
        "allocate": cmd_allocate,
        "verify": cmd_verify,
        "estimate": cmd_estimate,
    }
    try:
        code, result = commands_by_name[args.command](args)
    except LedgerError as error:
        code, result = 1, {"error": str(error)}
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return code


def period_arg(value: str) -> str:
    if not PERIOD.fullmatch(value):
        raise argparse.ArgumentTypeError("period is YYYY-MM")
    return value


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
