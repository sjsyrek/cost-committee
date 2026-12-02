#!/usr/bin/env python3
"""Map a provider's own usage or cost export into usage-csv/1 (see references/data-sources.md).

    map_usage.py {anthropic,openai,stripe,twilio} INPUT > usage-<provider>.csv

Rows are summed per (period, sku, unit, currency). Python 3.9+ standard library only. On a bad input it
prints {"error": ...} on stdout and exits 1, like ledger.py; warnings go to stderr.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

COLUMNS = ("provider", "period", "sku", "unit", "quantity", "rate", "cost", "currency")
MAX_BYTES = 256 << 20
COST_UNIT = "cost"

Row = tuple[str, str, str, str, Decimal, Decimal]  # period, sku, unit, currency, quantity, cost


class MappingError(ValueError):
    pass


def slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9.]+", "-", text.lower()).strip("-")
    if not out:
        raise MappingError(f"empty sku from {text!r}")
    return out[:128]


def decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise MappingError(f"{field} is missing")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise MappingError(f"{field} is not a number: {value!r}") from exc
    if not number.is_finite():
        raise MappingError(f"{field} is not finite")
    return number


def field(record: dict[str, Any], name: str) -> Any:
    if name not in record:
        raise MappingError(f"field {name!r} is missing")
    return record[name]


def currency(value: Any) -> str:
    code = str(value or "").upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise MappingError(f"currency {value!r} is not an ISO 4217 code")
    return code


def month(text: Any, name: str) -> str:
    match = re.match(r"(\d{4}-(0[1-9]|1[0-2]))", str(text or ""))
    if not match:
        raise MappingError(f"{name} {text!r} is not a date")
    return match.group(1)


def cost_only(period: str, sku: str, code: str, cost: Decimal) -> Row:
    """A line with no unit count is counted in its own currency: quantity = cost, rate = 1."""
    return period, sku, COST_UNIT, code, max(cost, Decimal(0)), cost


def buckets(document: Any) -> Iterator[dict[str, Any]]:
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, list):
        raise MappingError("expected an object with a 'data' list of buckets")
    for bucket in data:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("results"), list):
            raise MappingError("each bucket needs a 'results' list")
        yield bucket


def anthropic(path: Path) -> Iterator[Row]:
    """Admin API cost report (GET /v1/organizations/cost_report). `amount` is in cents, a decimal string."""
    for bucket in buckets(read_json(path)):
        period = month(field(bucket, "starting_at"), "starting_at")
        for result in bucket["results"]:
            model, token_type = result.get("model"), result.get("token_type")
            if model:
                name = f"{model}-{token_type}" if token_type else str(model)
            else:
                name = str(field(result, "cost_type") or field(result, "description"))
            if result.get("service_tier") == "batch":
                name += "-batch"
            cost = decimal(field(result, "amount"), "amount") / 100
            yield cost_only(period, slug(name), currency(field(result, "currency")), cost)


def openai(path: Path) -> Iterator[Row]:
    """Costs API (GET /v1/organization/costs). `amount.value` is taken as major units (unverified)."""
    for bucket in buckets(read_json(path)):
        start = decimal(field(bucket, "start_time"), "start_time")
        period = datetime.fromtimestamp(int(start), tz=timezone.utc).strftime("%Y-%m")
        for result in bucket["results"]:
            amount = field(result, "amount")
            if not isinstance(amount, dict):
                raise MappingError("amount must be an object with value and currency")
            cost = decimal(field(amount, "value"), "amount.value")
            code = currency(field(amount, "currency"))
            sku = slug(str(field(result, "line_item") or "unlabelled"))
            quantity, unit = result.get("quantity"), result.get("quantity_unit")
            if quantity is None or not unit:
                yield cost_only(period, sku, code, cost)
            else:
                yield period, sku, str(unit), code, decimal(quantity, "quantity"), cost


def stripe(path: Path) -> Iterator[Row]:
    """Itemized balance change report CSV. `fee` is in major units; one transaction per row."""
    standalone = 0
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = {"created_utc", "currency", "fee", "reporting_category"} - set(reader.fieldnames or ())
        if missing:
            raise MappingError(f"missing columns: {', '.join(sorted(missing))}")
        for row in reader:
            category = row["reporting_category"]
            if category == "fee":
                standalone += 1
                continue
            fee = decimal(row["fee"], "fee")
            if fee == 0:
                continue
            period = month(row["created_utc"], "created_utc")
            yield period, slug(f"{category}-fee"), "transaction", currency(row["currency"]), Decimal(1), fee
    if standalone:
        print(
            f"warning: {standalone} row(s) with reporting_category fee left out; "
            "their amount column and sign are unverified, add them by hand",
            file=sys.stderr,
        )


def twilio(path: Path) -> Iterator[Row]:
    """Usage Records API (Usage/Records.json). Each record must fall within one calendar month."""
    document = read_json(path)
    records = document.get("usage_records") if isinstance(document, dict) else document
    if not isinstance(records, list):
        raise MappingError("expected a list of usage records, or an object with 'usage_records'")
    for record in records:
        start = month(field(record, "start_date"), "start_date")
        if month(field(record, "end_date"), "end_date") != start:
            raise MappingError(f"record {record.get('category')!r} spans two months; export per month")
        quantity = decimal(field(record, "count"), "count")
        cost = decimal(field(record, "price"), "price")
        if quantity == 0 and cost == 0:
            continue
        unit = str(field(record, "count_unit") or "unit")
        code = currency(field(record, "price_unit"))
        yield start, slug(str(field(record, "category"))), unit, code, quantity, cost


MAPPERS: dict[str, Callable[[Path], Iterator[Row]]] = {
    "anthropic": anthropic,
    "openai": openai,
    "stripe": stripe,
    "twilio": twilio,
}


def read_json(path: Path) -> Any:
    if path.stat().st_size > MAX_BYTES:
        raise MappingError(f"{path.name} is larger than {MAX_BYTES} bytes")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MappingError(f"{path.name} is not JSON: {exc.msg}") from exc


def plain(number: Decimal) -> str:
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "") else text


def summarise(provider: str, rows: Iterable[Row]) -> list[dict[str, str]]:
    totals: dict[tuple[str, str, str, str], list[Decimal]] = {}
    for period, sku, unit, code, quantity, cost in rows:
        entry = totals.setdefault((period, sku, unit, code), [Decimal(0), Decimal(0)])
        entry[0] += quantity
        entry[1] += cost
    out = []
    for (period, sku, unit, code), (quantity, cost) in sorted(totals.items()):
        rate = (cost / quantity).quantize(Decimal("1e-12")) if quantity > 0 and cost > 0 else Decimal(0)
        values = (provider, period, sku, unit, plain(quantity), plain(rate), plain(cost), code)
        out.append(dict(zip(COLUMNS, values)))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Map a provider export into usage-csv/1.")
    parser.add_argument("provider", choices=sorted(MAPPERS))
    parser.add_argument("input", type=Path)
    args = parser.parse_args(argv)
    try:
        rows = summarise(args.provider, MAPPERS[args.provider](args.input))
    except (MappingError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    writer = csv.DictWriter(sys.stdout, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
