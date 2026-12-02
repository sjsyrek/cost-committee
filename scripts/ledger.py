#!/usr/bin/env python3
"""cost-committee ledger: load exports into sqlite, run query/1 files, allocate and verify claim/1 files.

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

from ledger_checks import check_query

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
    "seats": columns(
        "line_id product plan user last_active period days_inactive:INTEGER never_active:INTEGER"
        " price:REAL currency"
    ),
}
KINDS = ("cur", "usage", "seats", "perf", "traffic")
USAGE_COLUMNS = ("provider", "period", "sku", "unit", "quantity", "rate", "cost", "currency")
REQUIRED = {
    "cur": tuple(
        columns(
            "bill_billing_period_start_date line_item_line_item_type line_item_product_code"
            " line_item_usage_type line_item_unblended_cost line_item_currency_code"
        )
    ),
    "usage": USAGE_COLUMNS,
    "seats": ("product", "price", "currency"),
    "perf": ("operation", "count"),
    "traffic": ("route", "requests"),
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

    def usage(self, row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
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
        record["line_id"] = line_id("usage", record["provider"], record["period"], record["sku"])
        charge = "credit" if record["cost"] < 0 else "usage"
        line = {**record, "source": "usage", "charge_type": charge, "product": None, "usage_type": None}
        return [("usage", record), ("cost_lines", {**line, "resource": None, "account": None})]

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
    if kind == "usage":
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
    return totals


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
            kind = kind_of(relative)
            if relative.name.startswith("."):
                continue
            if kind is None:
                ignored.append(relative.as_posix())
                continue
            report = load_file(con, path, kind, loader, (args.max_rows, args.max_bytes))
            files.append({"file": relative.as_posix(), "kind": kind, **report})
        ok = not any("error" in f for f in files)
        con.execute("COMMIT" if ok else "ROLLBACK")
        result = {"ok": ok, "period": args.period, "db": str(args.db), "files": files, "ignored": ignored}
        if ok:
            result["totals"] = period_totals(con)
    return (0 if ok else 1), result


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
    args = parser.parse_args(argv)
    try:
        code, result = {"load": cmd_load, "query": cmd_query}[args.command](args)
    except LedgerError as error:
        code, result = 1, {"error": str(error)}
    json.dump(result, sys.stdout, indent=2, default=dict)
    sys.stdout.write("\n")
    return code


def period_arg(value: str) -> str:
    if not PERIOD.fullmatch(value):
        raise argparse.ArgumentTypeError("period is YYYY-MM")
    return value


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
